from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from treefort import ui
from treefort.command import Arg, Command, Completion, command
from treefort.errors import BranchInputError, RemoteNotFoundError
from treefort.git import LOCAL_BRANCH_REF_PREFIX
from treefort.hooks import POST_CREATE, PRE_CREATE
from treefort.refs import CheckoutInput
from treefort.utils import normalize_worktree_name


@dataclass(frozen=True)
class ResolvedBaseRef:
    """The resolved outcome of a base ref input."""

    git_ref: str
    """The Git ref the new branch is cut from."""

    parent_branch: str
    """The branch name recorded as the stack parent."""

    parent_sha: str | None = None
    """The parent fork-point SHA, when already known."""


@command("create")
class CreateCommand(Command):
    def __call__(
        self,
        worktree_name: str,
        base_ref: Annotated[str | None, Arg(complete=Completion.BASE_REF)] = None,
        *,
        yes: Annotated[bool, Arg(short="-y")] = False,
        no_hooks: bool = False,
        no_cd: bool = False,
    ):
        """
        Create a new worktree in the current project.

        This will add a new directory to your project directory with the name provided to
        `worktree_name`. By default, the worktree branch will be based off the default GitHub
        repository branch. To base it off something else, specify it as the second argument:
        `^` for the default branch, `@` for the current worktree's HEAD, a Pull Request number
        or URL, a local branch name, or `<remote>/<branch>` for a branch on a specific remote.

        Examples:
            treefort create testing-create
            treefort create testing-create ^
            treefort create testing-create @
            treefort create testing-create 123
            treefort create testing-create https://github.com/octo/repo/pull/123
            treefort create testing-create my-local-branch
            treefort create testing-create upstream/main
            treefort create testing-create upstream/some/other/branch

        :param worktree_name: The name of the worktree
        :param base_ref: The base reference to create the worktree from
        :param yes: Perform any action automatically without asking (execute new or modified hooks)
        :type yes: bool
        :param no_hooks: Skip every hook without prompting or running anything
        :type no_hooks: bool
        :param no_cd: Skip recording the previous worktree and requesting a directory change
        :type no_cd: bool
        """
        self._context.assert_within_project()
        project_dir = self._context.project_dir.resolve()
        prev_wt = self._context.current_worktree_name()
        if base_ref == "@" and prev_wt is None:
            raise BranchInputError("Cannot use '@' outside an active worktree")

        normalized_name = normalize_worktree_name(worktree_name)

        with self._context.use(project_dir):
            base = self._resolve_base_ref(base_ref, prev_wt, project_dir)
            self._runtime.hooks.fire(
                PRE_CREATE,
                worktree_name,
                base.git_ref,
                normalized_name,
                bypass_allowlist=yes,
                no_hooks=no_hooks,
            )
            self._runtime.git.add_worktree(worktree_name, base.git_ref)
            if base.parent_branch != worktree_name:
                self._runtime.git.set_branch_parent(
                    worktree_name,
                    base.parent_branch,
                    base.parent_sha or self._runtime.git.get_branch_head(base.git_ref),
                )
            self._runtime.templates.copy(worktree_name)
            self._runtime.hooks.fire(
                POST_CREATE,
                worktree_name,
                base.git_ref,
                normalized_name,
                bypass_allowlist=yes,
                no_hooks=no_hooks,
            )

            self._logger.info(
                ui.success(
                    f"Created worktree {ui.bold(worktree_name)} "
                    f"(from {ui.dim(base.parent_branch)}) "
                    f"at {ui.dim(str(project_dir / worktree_name))}"
                )
            )
            if not no_cd:
                self._navigate_to_worktree(worktree_name, project_dir / worktree_name, prev_wt)

    def _resolve_base_ref(
        self, base_ref: str | None, prev_wt: str | None, project_dir: Path
    ) -> ResolvedBaseRef:
        """Resolve a base ref input into a Git ref, a parent branch name, and a parent SHA.

        :param base_ref: The user-provided base ref, or ``None`` for the default branch
        :param prev_wt: The managed worktree the command was invoked from, if any
        :param project_dir: The resolved project directory
        :return: The resolved base ref the new worktree branches from
        """
        if base_ref is None or base_ref == "^":
            return self._resolve_default_base_ref()
        if base_ref == "@":
            current = self._runtime.git.current_branch_or_head(project_dir / prev_wt)
            return ResolvedBaseRef(git_ref=current, parent_branch=current)
        inpt = CheckoutInput(self._runtime, base_ref)
        if inpt.pr_number:
            return self._resolve_pr_base_ref(inpt)
        if "/" in base_ref:
            return self._resolve_remote_base_ref(base_ref)
        return self._resolve_plain_base_ref(base_ref)

    def _default_remote_name(self) -> str:
        """The default remote's local name, failing loudly when it is missing."""
        remote = self._runtime.get_default_remote()
        if remote is None:
            raise RemoteNotFoundError("Couldn't find a remote matching the repository owner")
        return remote.name

    def _resolve_default_base_ref(self) -> ResolvedBaseRef:
        """Resolve ``None`` and ``^`` to the default remote's default branch."""
        remote = self._default_remote_name()
        branch = self._context.get_config().default_branch
        with ui.spinner(f"Fetching {remote}...", enabled=self._ui_enabled):
            self._runtime.git.fetch(remote)
        return ResolvedBaseRef(git_ref=f"{remote}/{branch}", parent_branch=branch)

    def _resolve_pr_base_ref(self, inpt: CheckoutInput) -> ResolvedBaseRef:
        """Resolve a PR number or URL to its head commit SHA and branch name."""
        inpt.validate()
        with ui.spinner(f"Fetching {inpt.branch_or_pr}...", enabled=self._ui_enabled):
            # The refspec omits a local branch target so sibling checkouts of the PR branch
            # never hold the ref lock, and FETCH_HEAD resolves to its SHA inside the spinner
            # so a pre_create hook fetching again cannot replace the commit we branched from.
            self._runtime.git.fetch(inpt.remote, f"pull/{inpt.pr_number}/head")
            parent_branch = inpt.worktree_name
            pr_sha = self._runtime.git.get_branch_head("FETCH_HEAD")
        return ResolvedBaseRef(git_ref=pr_sha, parent_branch=parent_branch, parent_sha=pr_sha)

    def _resolve_remote_base_ref(self, base_ref: str) -> ResolvedBaseRef:
        """Resolve a slashed ref to an existing local branch or a remote branch."""
        if self._runtime.git.ref_exists(f"{LOCAL_BRANCH_REF_PREFIX}{base_ref}"):
            return ResolvedBaseRef(git_ref=base_ref, parent_branch=base_ref)
        remote, branch = base_ref.split("/", 1)
        with ui.spinner(f"Fetching {remote}...", enabled=self._ui_enabled):
            self._runtime.git.fetch(remote)
        return ResolvedBaseRef(git_ref=f"{remote}/{branch}", parent_branch=branch)

    def _resolve_plain_base_ref(self, base_ref: str) -> ResolvedBaseRef:
        """Resolve a bare branch name to a local branch or the default remote's branch."""
        remote = self._default_remote_name()
        with ui.spinner(f"Fetching {remote}...", enabled=self._ui_enabled):
            self._runtime.git.fetch(remote)
        remote_ref = f"refs/remotes/{remote}/{base_ref}"
        local_ref = f"{LOCAL_BRANCH_REF_PREFIX}{base_ref}"
        if not self._runtime.git.ref_exists(remote_ref) and self._runtime.git.ref_exists(local_ref):
            return ResolvedBaseRef(git_ref=base_ref, parent_branch=base_ref)
        return ResolvedBaseRef(git_ref=f"{remote}/{base_ref}", parent_branch=base_ref)
