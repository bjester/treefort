from typing import Annotated

from treefort import ui
from treefort.command import Arg, Command, Completion, command
from treefort.errors import CommandError
from treefort.hooks import POST_CHECKOUT, PRE_CHECKOUT
from treefort.refs import CheckoutInput
from treefort.utils import normalize_worktree_name


@command("checkout")
class CheckoutCommand(Command):
    def __call__(
        self,
        branch_or_pr: Annotated[str, Arg(complete=Completion.BRANCH_REF)],
        *,
        remote: Annotated[str | None, Arg(short="-r", complete=Completion.REMOTE)] = None,
        yes: Annotated[bool, Arg(short="-y")] = False,
        no_hooks: bool = False,
    ):
        """
        Checkout an existing branch or PR as a worktree.

        This accepts a PR number which will be looked up on the GitHub repository the project was
        initialized with. It will also accept a GitHub PR URL. Lastly, it will accept a branch
        name, if the branch is already tracked in your local repository. You may specify a remote
        to fetch the latest version of the branch with `--remote`, and that flag only works when
        passing a branch name.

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
        """
        self._context.assert_within_project()

        inpt = CheckoutInput(self._runtime, branch_or_pr, remote_name=remote)
        inpt.validate()

        fetch_error = False
        with ui.spinner(f"Fetching {inpt.branch_or_pr}...", enabled=self._ui_enabled):
            if inpt.pr_number:
                self._runtime.git.fetch(
                    inpt.remote, f"pull/{inpt.pr_number}/head:{inpt.worktree_name}"
                )
            else:
                # TODO: is this good to detect if it's local only?
                try:
                    self._runtime.git.fetch(
                        inpt.remote, f"{inpt.worktree_name}:{inpt.worktree_name}"
                    )
                except (CommandError, OSError) as e:
                    fetch_error = True
                    self._logger.debug(f"Ignoring fetch failure: {e}")

        if fetch_error:
            self._logger.warning("Ignoring git fetch error, attempting to open worktree")

        normalized_name = normalize_worktree_name(inpt.worktree_name)

        with self._context.use(self._context.project_dir):
            self._runtime.hooks.fire(
                PRE_CHECKOUT,
                inpt.worktree_name,
                f"{inpt.remote}/{inpt.worktree_name}",
                normalized_name,
                bypass_allowlist=yes,
                no_hooks=no_hooks,
            )
            self._runtime.git.open_worktree(inpt.worktree_name)
            self._runtime.templates.copy(inpt.worktree_name)
            self._runtime.hooks.fire(
                POST_CHECKOUT,
                inpt.worktree_name,
                f"{inpt.remote}/{inpt.worktree_name}",
                normalized_name,
                bypass_allowlist=yes,
                no_hooks=no_hooks,
            )

            self._logger.info(
                ui.success(
                    f"Checked out worktree {ui.bold(inpt.worktree_name)} "
                    f"at {ui.dim(str(self._context.project_dir / inpt.worktree_name))}"
                )
            )
