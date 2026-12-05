from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from treefort import ui
from treefort.command import Arg, Command, Completion, command
from treefort.config import RepositoryConfig
from treefort.errors import CommandError, WorktreeNotFoundError
from treefort.git import (
    LOCAL_BRANCH_REF_PREFIX,
    FastForwardStatus,
    GitCLI,
    ManagedWorktree,
    managed_worktrees,
)
from treefort.hooks import POST_CHECKOUT, PRE_CHECKOUT
from treefort.refs import CheckoutInput
from treefort.runtime import Runtime
from treefort.utils import normalize_worktree_name


def _find_open_worktree(
    git: GitCLI, target_branch: str, project_dir: Path
) -> ManagedWorktree | None:
    """Return the managed worktree already holding the target branch, if any.

    :param git: The Git CLI to list worktrees with
    :param target_branch: The branch the checkout targets
    :param project_dir: The project directory
    :return: The open worktree, or ``None`` when no open worktree holds the branch
    """
    branch_ref = f"{LOCAL_BRANCH_REF_PREFIX}{target_branch}"
    for worktree in managed_worktrees(git.list_worktrees(), project_dir):
        if worktree.branch == branch_ref:
            return worktree
    return None


@dataclass(frozen=True, slots=True)
class PreparedCheckout:
    """The state a checkout target resolves before its worktree opens.

    ``warning`` and ``notice`` carry user-facing messages so the command can log
    them outside the spinner that wrapped the target's preparation.
    """

    branch: str
    """The branch the worktree opens on."""

    open_worktree: ManagedWorktree | None = None
    """The managed worktree already holding the branch, when one is open."""

    track_remote: str | None = None
    """The remote to track, when the branch only exists remotely."""

    warning: str | None = None
    """A warning to log after preparation, such as an ignored fetch failure."""

    notice: str | None = None
    """An informational message to log after preparation, such as preserved local commits."""


class CheckoutTarget(ABC):
    """A branch or pull request that checkout resolves into a worktree.

    Subclasses own the parts that vary between a plain branch and a pull request:
    how the target syncs with its remote and which branch it records as its stack
    parent. The command runs one linear workflow, so no caller classifies the
    input by kind.
    """

    __slots__ = ("inpt", "runtime")

    def __init__(self, inpt: CheckoutInput, runtime: Runtime) -> None:
        self.inpt = inpt
        self.runtime = runtime

    @abstractmethod
    def prepare(self, project_dir: Path, ui_enabled: bool) -> PreparedCheckout:
        """Resolve the target against local Git state, ready for a worktree open.

        :param project_dir: The project directory
        :param ui_enabled: Whether transient UI such as spinners may render
        :return: The prepared checkout state
        """

    @abstractmethod
    def parent_branch(self, config: RepositoryConfig) -> str:
        """Return the branch the target records as its stack parent.

        :param config: The repository configuration
        :return: The parent branch name
        """


class BranchTarget(CheckoutTarget):
    """A checkout of an existing local or remote branch."""

    __slots__ = ()

    def prepare(self, project_dir: Path, ui_enabled: bool) -> PreparedCheckout:
        target_branch = self.inpt.worktree_name
        existing = _find_open_worktree(self.runtime.git, target_branch, project_dir)
        if existing is not None:
            return PreparedCheckout(branch=target_branch, open_worktree=existing)
        return self._sync_branch(target_branch, ui_enabled)

    def parent_branch(self, config: RepositoryConfig) -> str:
        return config.default_branch

    def _sync_branch(self, target_branch: str, ui_enabled: bool) -> PreparedCheckout:
        """Sync a branch with its remote and decide whether the worktree must track it.

        :param target_branch: The branch to open as a worktree
        :param ui_enabled: Whether transient UI such as spinners may render
        :return: The prepared checkout state, carrying any warning from a failed fetch
        """
        git = self.runtime.git
        fetch_warning = None
        with ui.spinner(f"Fetching {self.inpt.branch_or_pr}...", enabled=ui_enabled):
            try:
                git.fetch(self.inpt.remote)
            except (CommandError, OSError) as e:
                fetch_warning = "Ignoring git fetch error, attempting to open worktree"
                self.runtime.logger.debug(f"Ignoring fetch failure: {e}")

        remote_ref = f"refs/remotes/{self.inpt.remote}/{target_branch}"
        local_exists = git.ref_exists(f"{LOCAL_BRANCH_REF_PREFIX}{target_branch}")
        remote_exists = git.ref_exists(remote_ref)
        if local_exists and remote_exists:
            notice = self._fast_forward_or_preserve(target_branch, remote_ref)
            return PreparedCheckout(branch=target_branch, warning=fetch_warning, notice=notice)
        if remote_exists:
            return PreparedCheckout(
                branch=target_branch, track_remote=self.inpt.remote, warning=fetch_warning
            )
        if local_exists:
            return PreparedCheckout(branch=target_branch, warning=fetch_warning)
        if fetch_warning is not None:
            self.runtime.logger.warning(fetch_warning)
        raise WorktreeNotFoundError(
            f"Branch '{target_branch}' not found locally or on remote '{self.inpt.remote}'"
        )

    def _fast_forward_or_preserve(self, target_branch: str, remote_ref: str) -> str | None:
        """Fast-forward a behind local branch, or note its commits missing from the remote."""
        status = self.runtime.git.fast_forward_branch(target_branch, remote_ref)
        if status == FastForwardStatus.DIVERGED:
            return (
                f"Local branch '{target_branch}' has commits not on "
                f"'{self.inpt.remote}/{target_branch}', keeping the local branch"
            )
        return None


class PullRequestTarget(CheckoutTarget):
    """A checkout of a pull request head."""

    __slots__ = ()

    def prepare(self, project_dir: Path, ui_enabled: bool) -> PreparedCheckout:
        notice = None
        with ui.spinner(f"Fetching {self.inpt.branch_or_pr}...", enabled=ui_enabled):
            target_branch = self.inpt.worktree_name
            existing = _find_open_worktree(self.runtime.git, target_branch, project_dir)
            if existing is None:
                if self._sync_pr_branch(target_branch):
                    notice = (
                        f"Local branch '{target_branch}' has commits not in the PR, "
                        f"keeping the local branch"
                    )
                self._fetch_pr_base_ref(target_branch)
        return PreparedCheckout(branch=target_branch, open_worktree=existing, notice=notice)

    def parent_branch(self, config: RepositoryConfig) -> str:
        return (self.inpt.pr_info or {}).get("baseRefName") or config.default_branch

    def _sync_pr_branch(self, target_branch: str) -> bool:
        """Fetch a PR head, fast-forwarding a matching local branch when possible.

        The fetch never forces a diverged local branch, so unpushed commits survive.

        :param target_branch: The PR head branch name
        :return: Whether local commits were preserved instead of fast-forwarded
        """
        git = self.runtime.git
        local_ref = f"{LOCAL_BRANCH_REF_PREFIX}{target_branch}"
        if not git.ref_exists(local_ref):
            git.fetch(self.inpt.remote, f"pull/{self.inpt.pr_number}/head:{target_branch}")
            return False
        git.fetch(self.inpt.remote, f"pull/{self.inpt.pr_number}/head")
        return git.fast_forward_branch(target_branch, "FETCH_HEAD") == FastForwardStatus.DIVERGED

    def _fetch_pr_base_ref(self, target_branch: str) -> None:
        """Fetch the PR base branch so its merge-base with the head can be recorded.

        A transient or missing-base fetch failure never aborts the checkout; parent
        recording falls back to the target branch head.

        :param target_branch: The PR head branch name
        """
        git = self.runtime.git
        if git.get_branch_parent(target_branch).branch is not None:
            return
        config = self.runtime.context.get_config()
        base_ref = self.parent_branch(config)
        if base_ref == target_branch:
            return
        if git.ref_exists(f"refs/remotes/{self.inpt.remote}/{base_ref}"):
            return
        try:
            git.fetch(self.inpt.remote)
        except (CommandError, OSError) as e:
            self.runtime.logger.debug(f"Ignoring base ref fetch failure: {e}")


@command("checkout")
class CheckoutCommand(Command):
    def __call__(
        self,
        branch_or_pr: Annotated[str, Arg(complete=Completion.BRANCH_REF)],
        *,
        remote: Annotated[str | None, Arg(short="-r", complete=Completion.REMOTE)] = None,
        yes: Annotated[bool, Arg(short="-y")] = False,
        no_hooks: bool = False,
        no_cd: bool = False,
    ):
        """
        Checkout an existing branch or PR as a worktree.

        This accepts a PR number which will be looked up on the GitHub repository the project was
        initialized with. It will also accept a GitHub PR URL. Lastly, it will accept a branch
        name, whether it is local-only or tracked on a remote. You may specify a remote to fetch
        the latest version of the branch with `--remote`, and that flag only works when passing
        a branch name. When the branch is already checked out in another worktree, this switches
        to that worktree instead of creating a new one.

        Examples:
            treefort checkout 1234
            treefort checkout https://github.com/octo/repo/pull/1234
            treefort checkout my-local-branch
            treefort checkout a-branch --remote upstream

        :param branch_or_pr: The branch, PR number, or PR URL to create as a worktree
        :param remote: If `branch_or_pr` is a branch, this may be set to choose the remote to use
        :param yes: Perform any action automatically without asking (execute new or modified hooks)
        :type yes: bool
        :param no_hooks: Skip every hook without prompting or running anything
        :type no_hooks: bool
        :param no_cd: Skip recording the previous worktree and requesting a directory change
        :type no_cd: bool
        """
        self._context.assert_within_project()

        inpt = CheckoutInput(self._runtime, branch_or_pr, remote_name=remote)
        inpt.validate()

        project_dir = self._context.project_dir.resolve()
        prev_wt = self._context.current_worktree_name()
        config = self._context.get_config()

        with self._context.use(project_dir):
            target = self._checkout_target(inpt)
            prepared = target.prepare(project_dir, self._ui_enabled)

            if prepared.open_worktree is not None:
                self._switch_to_open_worktree(prepared.open_worktree, prev_wt, no_cd)
                return

            if prepared.warning is not None:
                self._logger.warning(prepared.warning)
            if prepared.notice is not None:
                self._logger.info(prepared.notice)

            normalized_name = normalize_worktree_name(prepared.branch)

            self._runtime.hooks.fire(
                PRE_CHECKOUT,
                prepared.branch,
                f"{inpt.remote}/{prepared.branch}",
                normalized_name,
                bypass_allowlist=yes,
                no_hooks=no_hooks,
            )
            self._runtime.git.open_worktree(prepared.branch, track_remote=prepared.track_remote)
            self._record_parent(target, prepared.branch, config)
            self._runtime.templates.copy(prepared.branch)
            self._runtime.hooks.fire(
                POST_CHECKOUT,
                prepared.branch,
                f"{inpt.remote}/{prepared.branch}",
                normalized_name,
                bypass_allowlist=yes,
                no_hooks=no_hooks,
            )

            self._logger.info(
                ui.success(
                    f"Checked out worktree {ui.bold(prepared.branch)} "
                    f"at {ui.dim(str(project_dir / prepared.branch))}"
                )
            )
            if not no_cd:
                self._navigate_to_worktree(prepared.branch, project_dir / prepared.branch, prev_wt)

    def _checkout_target(self, inpt: CheckoutInput) -> CheckoutTarget:
        """Build the target matching the input kind.

        :param inpt: The checkout input
        :return: The branch or pull request target
        """
        if inpt.pr_number:
            return PullRequestTarget(inpt, self._runtime)
        return BranchTarget(inpt, self._runtime)

    def _switch_to_open_worktree(
        self, existing: ManagedWorktree, prev_wt: str | None, no_cd: bool
    ) -> None:
        """Switch to a worktree that already holds the target branch, without running hooks.

        :param existing: The open worktree
        :param prev_wt: The managed worktree the command was invoked from, if any
        :param no_cd: Skip recording the previous worktree and requesting a directory change
        """
        self._logger.info(f"Worktree '{existing.name}' is already checked out at {existing.path}")
        if no_cd:
            return
        self._navigate_to_worktree(existing.name, existing.path, prev_wt)

    def _record_parent(
        self,
        target: CheckoutTarget,
        target_branch: str,
        config: RepositoryConfig,
    ) -> None:
        """Record the stack parent for a branch when no parent is configured yet.

        The parent is read again here rather than during preparation because pre_checkout
        hooks run in between and may have recorded a parent of their own.

        :param target: The checkout target owning the remote and parent branch choice
        :param target_branch: The branch being checked out
        :param config: The repository configuration
        """
        git = self._runtime.git
        if git.get_branch_parent(target_branch).branch is not None:
            return
        parent_branch = target.parent_branch(config)
        if parent_branch == target_branch:
            return
        try:
            parent_sha = git.merge_base(f"{target.inpt.remote}/{parent_branch}", target_branch)
        except CommandError:
            parent_sha = git.get_branch_head(target_branch)
        git.set_branch_parent(target_branch, parent_branch, parent_sha)
