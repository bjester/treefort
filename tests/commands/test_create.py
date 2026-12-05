import inspect
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import get_args
from unittest import TestCase
from unittest.mock import Mock, patch

from treefort.command import Arg, Completion
from treefort.commands.create import CreateCommand
from treefort.errors import BranchInputError, RemoteNotFoundError
from treefort.git import GitRemote
from treefort.hooks import POST_CREATE, PRE_CREATE


class StubContext:
    def __init__(self, project_dir, config):
        self.project_dir = project_dir
        self._config = config
        self.assert_called = False
        self.current_worktree_name = Mock(return_value=None)
        self.request_cd = Mock(return_value=True)
        self.set_config = Mock()

    def assert_within_project(self):
        self.assert_called = True

    def get_config(self):
        return self._config

    @contextmanager
    def use(self, cwd):
        yield


class CreateCommandTestCase(TestCase):
    def setUp(self):
        self.config = SimpleNamespace(
            default_branch="main",
            url="https://github.com/octo/repo",
            owner="octo",
            name="repo",
            update=Mock(),
        )
        self.context = StubContext(Path("/repo"), self.config)
        self.hooks = SimpleNamespace(fire=Mock())
        self.git = SimpleNamespace(
            fetch=Mock(),
            add_worktree=Mock(),
            ref_exists=Mock(return_value=False),
            current_branch_or_head=Mock(return_value="feat-1"),
            get_branch_head=Mock(return_value="abc123"),
            set_branch_parent=Mock(),
        )
        self.templates = SimpleNamespace(copy=Mock())
        self.runtime = SimpleNamespace(
            logger=Mock(),
            context=self.context,
            hooks=self.hooks,
            git=self.git,
            gh=SimpleNamespace(pr_status=Mock(return_value={"headRefName": "pr-branch"})),
            templates=self.templates,
            get_remote=Mock(return_value=GitRemote("origin", "uri", "fetch")),
            get_default_remote=Mock(return_value=GitRemote("upstream", "uri", "fetch")),
        )
        self.command = CreateCommand(self.runtime)

    def test_call__uses_default_branch_and_remote(self):
        self.command("feature")

        self.assertTrue(self.context.assert_called)
        self.runtime.get_default_remote.assert_called_once_with()
        self.git.fetch.assert_called_once_with("upstream")
        self.git.add_worktree.assert_called_once_with("feature", "upstream/main")
        self.templates.copy.assert_called_once_with("feature")
        self.hooks.fire.assert_any_call(
            PRE_CREATE,
            "feature",
            "upstream/main",
            "feature",
            bypass_allowlist=False,
            no_hooks=False,
        )
        self.hooks.fire.assert_any_call(
            POST_CREATE,
            "feature",
            "upstream/main",
            "feature",
            bypass_allowlist=False,
            no_hooks=False,
        )

    def test_call__declares_base_ref_as_an_optional_positional(self):
        parameter = inspect.signature(CreateCommand.__call__).parameters["base_ref"]

        self.assertIs(inspect.Parameter.POSITIONAL_OR_KEYWORD, parameter.kind)
        self.assertIsNone(parameter.default)
        self.assertEqual(
            (str | None, Arg(complete=Completion.BASE_REF)),
            get_args(parameter.annotation),
        )

    def test_call__declares_yes_as_a_keyword_only_short_flag(self):
        parameter = inspect.signature(CreateCommand.__call__).parameters["yes"]

        self.assertIs(inspect.Parameter.KEYWORD_ONLY, parameter.kind)
        self.assertIs(False, parameter.default)
        self.assertEqual((bool, Arg(short="-y")), get_args(parameter.annotation))

    def test_call__uses_default_remote(self):
        self.command("feature", "release-x")

        self.assertTrue(self.context.assert_called)
        self.runtime.get_default_remote.assert_called_once_with()
        self.git.fetch.assert_called_once_with("upstream")
        self.git.add_worktree.assert_called_once_with("feature", "upstream/release-x")
        self.templates.copy.assert_called_once_with("feature")
        self.hooks.fire.assert_any_call(
            PRE_CREATE,
            "feature",
            "upstream/release-x",
            "feature",
            bypass_allowlist=False,
            no_hooks=False,
        )
        self.hooks.fire.assert_any_call(
            POST_CREATE,
            "feature",
            "upstream/release-x",
            "feature",
            bypass_allowlist=False,
            no_hooks=False,
        )

    def test_call__respects_explicit_remote_and_ref(self):
        self.command("feature", "alt/dev")

        self.assertTrue(self.context.assert_called)
        self.runtime.get_remote.assert_not_called()
        self.runtime.get_default_remote.assert_not_called()
        self.git.fetch.assert_called_once_with("alt")
        self.git.add_worktree.assert_called_once_with("feature", "alt/dev")
        self.templates.copy.assert_called_once_with("feature")
        self.hooks.fire.assert_any_call(
            PRE_CREATE,
            "feature",
            "alt/dev",
            "feature",
            bypass_allowlist=False,
            no_hooks=False,
        )
        self.hooks.fire.assert_any_call(
            POST_CREATE,
            "feature",
            "alt/dev",
            "feature",
            bypass_allowlist=False,
            no_hooks=False,
        )

    def test_call__handles_ref_with_slashes(self):
        self.command("feature", "upstream/some/nested/branch")

        self.assertTrue(self.context.assert_called)
        self.runtime.get_remote.assert_not_called()
        self.git.fetch.assert_called_once_with("upstream")
        self.git.add_worktree.assert_called_once_with("feature", "upstream/some/nested/branch")
        self.templates.copy.assert_called_once_with("feature")
        self.hooks.fire.assert_any_call(
            PRE_CREATE,
            "feature",
            "upstream/some/nested/branch",
            "feature",
            bypass_allowlist=False,
            no_hooks=False,
        )
        self.hooks.fire.assert_any_call(
            POST_CREATE,
            "feature",
            "upstream/some/nested/branch",
            "feature",
            bypass_allowlist=False,
            no_hooks=False,
        )

    def test_call__logs_completion_milestone(self):
        with patch("treefort.ui.is_color_enabled", return_value=False):
            self.command("feature")

        self.runtime.logger.info.assert_called_once_with(
            "✓ Created worktree feature (from main) at /repo/feature"
        )

    def test_call__spins_while_fetching(self):
        with patch("treefort.commands.create.ui.spinner") as spinner:
            self.command("feature")

        spinner.assert_called_once_with("Fetching upstream...", enabled=True)

    def test_call__disables_spinner_when_verbose(self):
        self.runtime.verbose = True

        with patch("treefort.commands.create.ui.spinner") as spinner:
            self.command("feature")

        spinner.assert_called_once_with("Fetching upstream...", enabled=False)

    def test_call__runs_hooks_outside_spinner(self):
        events = []
        self.hooks.fire.side_effect = lambda hook, *args, **kwargs: events.append(hook.name)

        with patch("treefort.commands.create.ui.spinner") as spinner:
            spinner.return_value.__exit__.side_effect = lambda *args: events.append("exit")
            self.command("feature")

        self.assertEqual(events, ["exit", "pre_create", "post_create"])

    def test_call__yes_true_sets_bypass_allowlist_true(self):
        self.command("feature", yes=True)

        self.hooks.fire.assert_any_call(
            PRE_CREATE,
            "feature",
            "upstream/main",
            "feature",
            bypass_allowlist=True,
            no_hooks=False,
        )
        self.hooks.fire.assert_any_call(
            POST_CREATE,
            "feature",
            "upstream/main",
            "feature",
            bypass_allowlist=True,
            no_hooks=False,
        )

    def test_call__declares_no_hooks_as_a_keyword_only_flag(self):
        parameter = inspect.signature(CreateCommand.__call__).parameters["no_hooks"]

        self.assertIs(inspect.Parameter.KEYWORD_ONLY, parameter.kind)
        self.assertIs(False, parameter.default)
        self.assertIs(bool, parameter.annotation)

    def test_call__no_hooks_true_forwards_to_every_hook(self):
        self.command("feature", no_hooks=True)

        self.hooks.fire.assert_any_call(
            PRE_CREATE,
            "feature",
            "upstream/main",
            "feature",
            bypass_allowlist=False,
            no_hooks=True,
        )
        self.hooks.fire.assert_any_call(
            POST_CREATE,
            "feature",
            "upstream/main",
            "feature",
            bypass_allowlist=False,
            no_hooks=True,
        )

    def test_call__declares_no_cd_as_a_keyword_only_flag(self):
        parameter = inspect.signature(CreateCommand.__call__).parameters["no_cd"]

        self.assertIs(inspect.Parameter.KEYWORD_ONLY, parameter.kind)
        self.assertIs(False, parameter.default)
        self.assertIs(bool, parameter.annotation)

    def test_call__resolves_caret_to_default_branch(self):
        self.command("feature", "^")

        self.git.fetch.assert_called_once_with("upstream")
        self.git.add_worktree.assert_called_once_with("feature", "upstream/main")
        self.git.set_branch_parent.assert_called_once_with("feature", "main", "abc123")

    def test_call__resolves_at_from_current_worktree_head(self):
        self.context.current_worktree_name.return_value = "feat-1"
        self.git.current_branch_or_head.return_value = "feat-1-branch"

        self.command("feat-2", "@")

        self.git.fetch.assert_not_called()
        self.git.current_branch_or_head.assert_called_once_with(Path("/repo/feat-1"))
        self.git.add_worktree.assert_called_once_with("feat-2", "feat-1-branch")
        self.git.set_branch_parent.assert_called_once_with("feat-2", "feat-1-branch", "abc123")

    def test_call__rejects_at_outside_a_worktree(self):
        self.context.current_worktree_name.return_value = None

        with self.assertRaisesRegex(BranchInputError, "Cannot use '@' outside an active worktree"):
            self.command("feat-2", "@")

        self.git.fetch.assert_not_called()
        self.git.add_worktree.assert_not_called()

    def test_call__resolves_bare_pr_number(self):
        self.command("feature", "123")

        self.runtime.gh.pr_status.assert_called_once_with("123", owner_repo="octo/repo")
        self.git.fetch.assert_called_once_with("origin", "pull/123/head")
        self.git.get_branch_head.assert_called_once_with("FETCH_HEAD")
        self.git.add_worktree.assert_called_once_with("feature", "abc123")
        self.git.set_branch_parent.assert_called_once_with("feature", "pr-branch", "abc123")

    def test_call__resolves_pr_url_and_captures_fetch_head_inside_spinner(self):
        events = []

        def record_pr_status(*args, **kwargs):
            events.append("pr_status")
            return {"headRefName": "pr-branch"}

        def record_get_branch_head(*args, **kwargs):
            events.append(f"get_branch_head:{args[0]}")
            return "prsha123"

        self.runtime.gh.pr_status.side_effect = record_pr_status
        self.git.fetch.side_effect = lambda *args, **kwargs: events.append("fetch")
        self.git.get_branch_head.side_effect = record_get_branch_head
        self.hooks.fire.side_effect = lambda hook, *args, **kwargs: events.append(hook.name)

        with patch("treefort.commands.create.ui.spinner") as spinner:
            spinner.return_value.__enter__.side_effect = lambda *args: events.append("enter")
            spinner.return_value.__exit__.side_effect = lambda *args: events.append("exit")
            self.command("feature", "https://github.com/octo/repo/pull/123")

        self.assertEqual(
            events,
            [
                "enter",
                "fetch",
                "pr_status",
                "get_branch_head:FETCH_HEAD",
                "exit",
                "pre_create",
                "post_create",
            ],
        )
        spinner.assert_called_once_with(
            "Fetching https://github.com/octo/repo/pull/123...", enabled=True
        )

    def test_call__resolves_local_slash_branch_without_fetch(self):
        self.git.ref_exists.return_value = True

        self.command("feature", "feat/part1")

        self.git.fetch.assert_not_called()
        self.git.add_worktree.assert_called_once_with("feature", "feat/part1")
        self.git.set_branch_parent.assert_called_once_with("feature", "feat/part1", "abc123")

    def test_call__resolves_local_only_branch(self):
        self.git.ref_exists.side_effect = lambda ref: ref == "refs/heads/local-only"

        self.command("feature", "local-only")

        self.git.fetch.assert_called_once_with("upstream")
        self.git.add_worktree.assert_called_once_with("feature", "local-only")
        self.git.set_branch_parent.assert_called_once_with("feature", "local-only", "abc123")

    def test_call__prefers_remote_ref_when_present(self):
        self.git.ref_exists.side_effect = lambda ref: ref == "refs/remotes/upstream/release-x"

        self.command("feature", "release-x")

        self.git.fetch.assert_called_once_with("upstream")
        self.git.add_worktree.assert_called_once_with("feature", "upstream/release-x")

    def test_call__skips_self_parent_cycle(self):
        self.command("main")

        self.git.add_worktree.assert_called_once_with("main", "upstream/main")
        self.git.set_branch_parent.assert_not_called()

    def test_call__records_last_worktree_and_requests_cd(self):
        self.context.current_worktree_name.return_value = "feat-1"

        self.command("feat-2")

        self.config.update.assert_called_once_with(last_worktree="feat-1")
        self.context.set_config.assert_called_once_with(self.config)
        self.context.request_cd.assert_called_once_with(Path("/repo/feat-2"))

    def test_call__skips_last_worktree_when_create_matches_prev(self):
        self.context.current_worktree_name.return_value = "feature"

        self.command("feature")

        self.config.update.assert_not_called()
        self.context.set_config.assert_not_called()
        self.context.request_cd.assert_called_once_with(Path("/repo/feature"))

    def test_call__requests_cd_without_last_worktree_from_project_root(self):
        self.context.current_worktree_name.return_value = None

        self.command("feature")

        self.config.update.assert_not_called()
        self.context.request_cd.assert_called_once_with(Path("/repo/feature"))

    def test_call__no_cd_skips_last_worktree_and_request_cd(self):
        self.context.current_worktree_name.return_value = "feat-1"

        self.command("feat-2", no_cd=True)

        self.config.update.assert_not_called()
        self.context.set_config.assert_not_called()
        self.context.request_cd.assert_not_called()

    def test_call__raises_when_default_remote_is_missing(self):
        self.runtime.get_default_remote.return_value = None

        with self.assertRaisesRegex(RemoteNotFoundError, "Couldn't find a remote matching"):
            self.command("feature")

        self.git.add_worktree.assert_not_called()
