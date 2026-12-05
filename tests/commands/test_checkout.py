import inspect
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import get_args
from unittest import TestCase
from unittest.mock import ANY, Mock, patch

from treefort.command import Arg, Completion
from treefort.commands.checkout import CheckoutCommand
from treefort.errors import (
    BranchInputError,
    CommandError,
    RemoteNotFoundError,
    WorktreeNotFoundError,
)
from treefort.git import (
    LOCAL_BRANCH_REF_PREFIX,
    BranchParent,
    FastForwardStatus,
    GitRemote,
)
from treefort.hooks import POST_CHECKOUT, PRE_CHECKOUT
from treefort.refs import CheckoutInput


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


class CheckoutInputTestCase(TestCase):
    def setUp(self):
        self.config = SimpleNamespace(
            url="https://github.com/Octo/Repo",
            owner="Octo",
            name="Repo",
        )
        self.context = StubContext(Path("/repo"), self.config)
        self.runtime = SimpleNamespace(
            context=self.context,
            get_remote=Mock(return_value=None),
        )

    def test_validate__accepts_a_hyphenated_branch_name(self):
        CheckoutInput(self.runtime, "my-branch").validate()

    def test_validate__accepts_a_dotted_release_branch(self):
        CheckoutInput(self.runtime, "release-0.5.x").validate()

    def test_validate__rejects_an_input_that_is_not_a_branch(self):
        with self.assertRaises(BranchInputError):
            CheckoutInput(self.runtime, "not a branch").validate()

    def test_validate__rejects_a_bare_dash(self):
        with self.assertRaises(BranchInputError):
            CheckoutInput(self.runtime, "-").validate()

    def test_branch_or_pr__normalizes_non_string_input(self):
        inpt = CheckoutInput(self.runtime, 1234)

        self.assertEqual("1234", inpt.branch_or_pr)
        self.assertEqual("1234", inpt.pr_number)

    def test_pr_info__is_none_for_branch_input(self):
        self.assertIsNone(CheckoutInput(self.runtime, "my-branch").pr_info)

    def test_pr_info__caches_the_pr_lookup(self):
        self.runtime.gh = SimpleNamespace(
            pr_status=Mock(return_value={"headRefName": "feature", "baseRefName": "main"})
        )

        inpt = CheckoutInput(self.runtime, "1234")

        self.assertEqual({"headRefName": "feature", "baseRefName": "main"}, inpt.pr_info)
        self.assertEqual("feature", inpt.worktree_name)
        self.assertEqual({"headRefName": "feature", "baseRefName": "main"}, inpt.pr_info)

        self.runtime.gh.pr_status.assert_called_once_with("1234", owner_repo="Octo/Repo")

    def test_owner__pr_number_returns_config_owner(self):
        inpt = CheckoutInput(self.runtime, "1234")
        self.assertEqual(inpt.owner, "Octo")

    def test_owner__pr_url_matches_config_url_case_insensitively(self):
        inpt = CheckoutInput(self.runtime, "https://github.com/octo/repo/pull/1234")
        self.assertEqual(inpt.owner, "Octo")

    def test_owner__pr_url_extracts_fork_owner(self):
        inpt = CheckoutInput(self.runtime, "https://github.com/fork-owner/repo/pull/1234")
        self.assertEqual(inpt.owner, "fork-owner")

    def test_owner__pr_url_does_not_match_prefixed_repo_name_as_config_url(self):
        inpt = CheckoutInput(self.runtime, "https://github.com/octo/Repo-fork/pull/1234")
        self.assertEqual(inpt.owner, "octo")

    def test_owner__remote_name_extracts_owner_from_ssh_remote(self):
        self.runtime.get_remote.return_value = GitRemote(
            "upstream", "git@github.com:fork-owner/repo.git", "fetch"
        )
        inpt = CheckoutInput(self.runtime, "feature", remote_name="upstream")
        self.assertEqual(inpt.owner, "fork-owner")
        self.runtime.get_remote.assert_called_once_with(name="upstream")

    def test_owner__remote_name_extracts_owner_from_https_remote(self):
        self.runtime.get_remote.return_value = GitRemote(
            "upstream", "https://github.com/fork-owner/repo.git", "fetch"
        )
        inpt = CheckoutInput(self.runtime, "feature", remote_name="upstream")
        self.assertEqual(inpt.owner, "fork-owner")
        self.runtime.get_remote.assert_called_once_with(name="upstream")

    def test_owner__remote_name_raises_when_remote_not_found(self):
        self.runtime.get_remote.return_value = None
        inpt = CheckoutInput(self.runtime, "feature", remote_name="missing")
        with self.assertRaises(RemoteNotFoundError):
            _ = inpt.owner


class CheckoutCommandTestCase(TestCase):
    def setUp(self):
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.project_dir = Path(self.temp_dir.name) / "repo"
        self.project_dir.mkdir()

        self.config = SimpleNamespace(
            url="https://github.com/octo/repo",
            owner="octo",
            name="repo",
            default_branch="main",
            update=Mock(),
        )
        self.context = StubContext(self.project_dir, self.config)
        self.hooks = SimpleNamespace(fire=Mock())
        self.git = SimpleNamespace(
            fetch=Mock(),
            open_worktree=Mock(),
            list_worktrees=Mock(return_value=[]),
            ref_exists=Mock(return_value=True),
            fast_forward_branch=Mock(return_value=FastForwardStatus.UPDATED),
            get_branch_parent=Mock(return_value=BranchParent(None, None)),
            get_branch_head=Mock(return_value="head123"),
            set_branch_parent=Mock(),
            merge_base=Mock(return_value="base123"),
        )
        self.gh = SimpleNamespace(pr_status=Mock(return_value={"headRefName": "feature"}))
        self.templates = SimpleNamespace(copy=Mock())
        self.runtime = SimpleNamespace(
            logger=Mock(),
            context=self.context,
            hooks=self.hooks,
            git=self.git,
            gh=self.gh,
            templates=self.templates,
            get_remote=Mock(return_value=GitRemote("origin", "uri", "fetch")),
            get_default_remote=Mock(return_value=GitRemote("origin", "uri", "fetch")),
        )
        self.command = CheckoutCommand(self.runtime)

    def test_call__uses_branch_name(self):
        self.command("feature")

        self.assertTrue(self.context.assert_called)

        self.git.fetch.assert_called_once_with("origin")
        self.runtime.get_remote.assert_called_once_with(owner_name="octo")
        self.git.open_worktree.assert_called_once_with("feature", track_remote=None)
        self.templates.copy.assert_called_once_with("feature")
        self.hooks.fire.assert_any_call(
            PRE_CHECKOUT, "feature", ANY, "feature", bypass_allowlist=False, no_hooks=False
        )
        self.hooks.fire.assert_any_call(
            POST_CHECKOUT, "feature", ANY, "feature", bypass_allowlist=False, no_hooks=False
        )

    def test_call__uses_a_hyphenated_branch_name(self):
        self.command("my-branch")

        self.git.fetch.assert_called_once_with("origin")
        self.git.open_worktree.assert_called_once_with("my-branch", track_remote=None)

    def test_call__uses_remote_and_branch_name(self):
        self.command("feature", remote="aremote")

        self.assertTrue(self.context.assert_called)

        self.git.fetch.assert_called_once_with("aremote")
        self.git.open_worktree.assert_called_once_with("feature", track_remote=None)
        self.templates.copy.assert_called_once_with("feature")
        self.hooks.fire.assert_any_call(
            PRE_CHECKOUT, "feature", ANY, "feature", bypass_allowlist=False, no_hooks=False
        )
        self.hooks.fire.assert_any_call(
            POST_CHECKOUT, "feature", ANY, "feature", bypass_allowlist=False, no_hooks=False
        )

    def test_call__uses_pr_number(self):
        self.command("1234")

        self.assertTrue(self.context.assert_called)
        self.gh.pr_status.assert_called_once_with("1234", owner_repo="octo/repo")
        self.runtime.get_remote.assert_called_once_with(owner_name="octo")
        self.git.open_worktree.assert_called_once_with("feature", track_remote=None)
        self.templates.copy.assert_called_once_with("feature")
        self.hooks.fire.assert_any_call(
            PRE_CHECKOUT, "feature", ANY, "feature", bypass_allowlist=False, no_hooks=False
        )
        self.hooks.fire.assert_any_call(
            POST_CHECKOUT, "feature", ANY, "feature", bypass_allowlist=False, no_hooks=False
        )

    def test_call__uses_pr_url(self):
        self.command("https://github.com/octo/repo/pull/1234")

        self.assertTrue(self.context.assert_called)
        self.gh.pr_status.assert_called_once_with("1234", owner_repo="octo/repo")
        self.runtime.get_remote.assert_called_once_with(owner_name="octo")
        self.git.open_worktree.assert_called_once_with("feature", track_remote=None)
        self.templates.copy.assert_called_once_with("feature")
        self.hooks.fire.assert_any_call(
            PRE_CHECKOUT, "feature", ANY, "feature", bypass_allowlist=False, no_hooks=False
        )
        self.hooks.fire.assert_any_call(
            POST_CHECKOUT, "feature", ANY, "feature", bypass_allowlist=False, no_hooks=False
        )

    def test_call__raises_on_missing_remote(self):
        self.runtime.get_remote.return_value = None

        with self.assertRaises(RemoteNotFoundError, msg="Couldn't find matching remote"):
            self.command("feature")

    def test_call__rejects_invalid_pull_url(self):
        with self.assertRaises(BranchInputError, msg="Couldn't parse input. Must be"):
            self.command("https://github.com/octo/repo/issues/12")

    def test_call__runs_hooks_outside_spinner(self):
        events = []
        self.hooks.fire.side_effect = lambda hook, *args, **kwargs: events.append(hook.name)

        with patch("treefort.commands.checkout.ui.spinner") as spinner:
            spinner.return_value.__exit__.side_effect = lambda *args: events.append("exit")
            self.command("feature")

        self.assertEqual(events, ["exit", "pre_checkout", "post_checkout"])

    def test_call__yes_true_sets_bypass_allowlist_true(self):
        self.command("1234", yes=True)

        self.hooks.fire.assert_any_call(
            PRE_CHECKOUT, "feature", ANY, "feature", bypass_allowlist=True, no_hooks=False
        )
        self.hooks.fire.assert_any_call(
            POST_CHECKOUT, "feature", ANY, "feature", bypass_allowlist=True, no_hooks=False
        )

    def test_call__ignores_fetch_error(self):
        self.git.fetch.side_effect = CommandError("fetch failed")

        self.command("feature")

        self.git.open_worktree.assert_called_once_with("feature", track_remote=None)
        self.runtime.logger.warning.assert_called_once_with(
            "Ignoring git fetch error, attempting to open worktree"
        )

    def test_call__logs_fetch_failure_at_debug(self):
        self.git.fetch.side_effect = CommandError("fetch failed")

        self.command("feature")

        self.runtime.logger.debug.assert_called_once_with("Ignoring fetch failure: fetch failed")

    def test_call__warns_outside_spinner_when_fetch_fails(self):
        events = []
        self.git.fetch.side_effect = CommandError("fetch failed")
        self.runtime.logger.warning.side_effect = lambda *args, **kwargs: events.append("warning")

        with patch("treefort.commands.checkout.ui.spinner") as spinner:
            spinner.return_value.__exit__.side_effect = lambda *args: events.append("exit")
            self.command("feature")

        self.assertEqual(events, ["exit", "warning"])

    def test_call__logs_completion_milestone(self):
        with patch("treefort.ui.is_color_enabled", return_value=False):
            self.command("feature")

        self.runtime.logger.info.assert_called_once_with(
            f"✓ Checked out worktree feature at {self.project_dir / 'feature'}"
        )

    def test_call__spins_while_fetching(self):
        with patch("treefort.commands.checkout.ui.spinner") as spinner:
            self.command("feature")

        spinner.assert_called_once_with("Fetching feature...", enabled=True)

    def test_call__resolves_pr_inside_spinner(self):
        events = []

        def record_pr_status(*args, **kwargs):
            events.append("pr_status")
            return {"headRefName": "feature"}

        self.gh.pr_status.side_effect = record_pr_status

        with patch("treefort.commands.checkout.ui.spinner") as spinner:
            spinner.return_value.__enter__.side_effect = lambda *args: events.append("enter")
            spinner.return_value.__exit__.side_effect = lambda *args: events.append("exit")
            self.command("1234")

        self.assertEqual(events, ["enter", "pr_status", "exit"])
        spinner.assert_called_once_with("Fetching 1234...", enabled=True)

    def test_call__disables_spinner_when_verbose(self):
        self.runtime.verbose = True

        with patch("treefort.commands.checkout.ui.spinner") as spinner:
            self.command("feature")

        spinner.assert_called_once_with("Fetching feature...", enabled=False)

    def test_call__declares_the_cli_contract(self):
        parameters = inspect.signature(CheckoutCommand.__call__).parameters

        self.assertIs(inspect.Parameter.POSITIONAL_OR_KEYWORD, parameters["branch_or_pr"].kind)
        self.assertEqual(
            (str, Arg(complete=Completion.BRANCH_REF)),
            get_args(parameters["branch_or_pr"].annotation),
        )
        self.assertIs(inspect.Parameter.KEYWORD_ONLY, parameters["remote"].kind)
        self.assertEqual(
            (str | None, Arg(short="-r", complete=Completion.REMOTE)),
            get_args(parameters["remote"].annotation),
        )
        self.assertIs(inspect.Parameter.KEYWORD_ONLY, parameters["yes"].kind)
        self.assertEqual((bool, Arg(short="-y")), get_args(parameters["yes"].annotation))

    def test_call__declares_no_hooks_as_a_keyword_only_flag(self):
        parameter = inspect.signature(CheckoutCommand.__call__).parameters["no_hooks"]

        self.assertIs(inspect.Parameter.KEYWORD_ONLY, parameter.kind)
        self.assertIs(False, parameter.default)
        self.assertIs(bool, parameter.annotation)

    def test_call__declares_no_cd_as_a_keyword_only_flag(self):
        parameter = inspect.signature(CheckoutCommand.__call__).parameters["no_cd"]

        self.assertIs(inspect.Parameter.KEYWORD_ONLY, parameter.kind)
        self.assertIs(False, parameter.default)
        self.assertIs(bool, parameter.annotation)

    def test_call__no_hooks_true_forwards_to_every_hook(self):
        self.command("feature", no_hooks=True)

        self.hooks.fire.assert_any_call(
            PRE_CHECKOUT,
            "feature",
            ANY,
            "feature",
            bypass_allowlist=False,
            no_hooks=True,
        )
        self.hooks.fire.assert_any_call(
            POST_CHECKOUT,
            "feature",
            ANY,
            "feature",
            bypass_allowlist=False,
            no_hooks=True,
        )

    def test_call__switches_to_already_open_worktree(self):
        existing_dir = self.project_dir / "existing"
        existing_dir.mkdir()
        self.git.list_worktrees.return_value = [
            {
                "path": str(existing_dir),
                "branch": f"{LOCAL_BRANCH_REF_PREFIX}existing",
                "is_bare": False,
            }
        ]
        self.context.current_worktree_name.return_value = "feat-1"

        self.command("existing")

        self.runtime.logger.info.assert_called_once_with(
            f"Worktree 'existing' is already checked out at {existing_dir.resolve()}"
        )
        self.config.update.assert_called_once_with(last_worktree="feat-1")
        self.context.set_config.assert_called_once_with(self.config)
        self.context.request_cd.assert_called_once_with(existing_dir.resolve())
        self.hooks.fire.assert_not_called()
        self.git.open_worktree.assert_not_called()
        self.git.fetch.assert_not_called()

    def test_call__switches_to_open_pr_worktree_without_hooks(self):
        existing_dir = self.project_dir / "pr-branch"
        existing_dir.mkdir()
        self.git.list_worktrees.return_value = [
            {
                "path": str(existing_dir),
                "branch": f"{LOCAL_BRANCH_REF_PREFIX}pr-branch",
                "is_bare": False,
            }
        ]
        self.gh.pr_status.return_value = {"headRefName": "pr-branch"}
        self.context.current_worktree_name.return_value = "feat-1"

        self.command("1234")

        self.runtime.logger.info.assert_any_call(
            f"Worktree 'pr-branch' is already checked out at {existing_dir.resolve()}"
        )
        self.context.request_cd.assert_called_once_with(existing_dir.resolve())
        self.hooks.fire.assert_not_called()
        self.git.open_worktree.assert_not_called()
        self.git.fetch.assert_not_called()

    def test_call__skips_last_worktree_when_switching_from_the_same_worktree(self):
        existing_dir = self.project_dir / "existing"
        existing_dir.mkdir()
        self.git.list_worktrees.return_value = [
            {
                "path": str(existing_dir),
                "branch": f"{LOCAL_BRANCH_REF_PREFIX}existing",
                "is_bare": False,
            }
        ]
        self.context.current_worktree_name.return_value = "existing"

        self.command("existing")

        self.config.update.assert_not_called()
        self.context.request_cd.assert_called_once_with(existing_dir.resolve())

    def test_call__open_worktree_switch_honors_no_cd(self):
        existing_dir = self.project_dir / "existing"
        existing_dir.mkdir()
        self.git.list_worktrees.return_value = [
            {
                "path": str(existing_dir),
                "branch": f"{LOCAL_BRANCH_REF_PREFIX}existing",
                "is_bare": False,
            }
        ]
        self.context.current_worktree_name.return_value = "feat-1"

        self.command("existing", no_cd=True)

        self.config.update.assert_not_called()
        self.context.request_cd.assert_not_called()

    def test_call__ignores_deleted_and_bare_worktree_entries(self):
        self.git.list_worktrees.return_value = [
            {
                "path": str(self.project_dir / "deleted"),
                "branch": f"{LOCAL_BRANCH_REF_PREFIX}existing",
                "is_bare": False,
            },
            {
                "path": str(self.project_dir / ".bare"),
                "branch": f"{LOCAL_BRANCH_REF_PREFIX}existing",
                "is_bare": True,
            },
        ]

        self.command("existing")

        self.git.open_worktree.assert_called_once_with("existing", track_remote=None)
        self.context.request_cd.assert_called_once_with(self.project_dir / "existing")

    def test_call__fetches_pr_branch_when_local_missing(self):
        self.gh.pr_status.return_value = {"headRefName": "pr-branch"}
        self.git.ref_exists.return_value = False

        self.command("1234")

        self.git.fetch.assert_any_call("origin", "pull/1234/head:pr-branch")
        self.git.fetch.assert_any_call("origin")
        self.git.open_worktree.assert_called_once_with("pr-branch", track_remote=None)

    def test_call__fast_forwards_existing_local_pr_branch(self):
        self.gh.pr_status.return_value = {"headRefName": "pr-branch", "baseRefName": "main"}

        self.command("1234")

        self.git.fetch.assert_called_once_with("origin", "pull/1234/head")
        self.git.fast_forward_branch.assert_called_once_with("pr-branch", "FETCH_HEAD")
        self.git.open_worktree.assert_called_once_with("pr-branch", track_remote=None)

    def test_call__preserves_diverged_local_pr_branch(self):
        self.gh.pr_status.return_value = {"headRefName": "pr-branch"}
        self.git.fast_forward_branch.return_value = FastForwardStatus.DIVERGED

        self.command("1234")

        self.git.fast_forward_branch.assert_called_once_with("pr-branch", "FETCH_HEAD")
        self.git.open_worktree.assert_called_once_with("pr-branch", track_remote=None)
        self.runtime.logger.info.assert_any_call(
            "Local branch 'pr-branch' has commits not in the PR, keeping the local branch"
        )

    def test_call__base_ref_fetch_failure_does_not_abort_checkout(self):
        self.gh.pr_status.return_value = {"headRefName": "pr-branch"}
        self.git.ref_exists.return_value = False
        self.git.fetch.side_effect = [None, CommandError("fetch failed")]

        self.command("1234")

        self.git.open_worktree.assert_called_once_with("pr-branch", track_remote=None)
        self.git.set_branch_parent.assert_called_once_with("pr-branch", "main", "base123")

    def test_call__pr_lookup_runs_once_for_worktree_name_and_base_ref(self):
        self.gh.pr_status.return_value = {"headRefName": "pr-branch", "baseRefName": "develop"}

        self.command("1234")

        self.gh.pr_status.assert_called_once_with("1234", owner_repo="octo/repo")
        self.git.set_branch_parent.assert_called_once_with("pr-branch", "develop", "base123")
        self.git.merge_base.assert_called_once_with("origin/develop", "pr-branch")

    def test_call__opens_local_only_branch_without_warnings(self):
        self.git.ref_exists.side_effect = lambda ref: ref == f"{LOCAL_BRANCH_REF_PREFIX}local-only"

        self.command("local-only")

        self.git.fetch.assert_called_once_with("origin")
        self.git.open_worktree.assert_called_once_with("local-only", track_remote=None)
        self.runtime.logger.warning.assert_not_called()

    def test_call__opens_offline_previously_pushed_branch_without_second_fetch(self):
        self.git.fetch.side_effect = CommandError("fetch failed")
        self.git.fast_forward_branch.return_value = FastForwardStatus.UP_TO_DATE

        self.command("feature")

        self.git.fetch.assert_called_once_with("origin")
        self.git.fast_forward_branch.assert_called_once_with(
            "feature", "refs/remotes/origin/feature"
        )
        self.git.open_worktree.assert_called_once_with("feature", track_remote=None)

    def test_call__fast_forwards_behind_local_branch(self):
        self.command("feature")

        self.git.fast_forward_branch.assert_called_once_with(
            "feature", "refs/remotes/origin/feature"
        )
        self.git.open_worktree.assert_called_once_with("feature", track_remote=None)

    def test_call__preserves_diverged_local_branch(self):
        self.git.fast_forward_branch.return_value = FastForwardStatus.DIVERGED

        self.command("feature")

        self.git.fast_forward_branch.assert_called_once_with(
            "feature", "refs/remotes/origin/feature"
        )
        self.git.open_worktree.assert_called_once_with("feature", track_remote=None)
        self.runtime.logger.info.assert_any_call(
            "Local branch 'feature' has commits not on 'origin/feature', keeping the local branch"
        )

    def test_call__tracks_remote_only_branch(self):
        self.git.ref_exists.side_effect = lambda ref: ref == "refs/remotes/origin/remote-only"

        self.command("remote-only")

        self.git.open_worktree.assert_called_once_with("remote-only", track_remote="origin")

    def test_call__raises_worktree_not_found_for_unknown_branch(self):
        self.git.ref_exists.return_value = False

        with self.assertRaisesRegex(
            WorktreeNotFoundError, "Branch 'missing' not found locally or on remote 'origin'"
        ):
            self.command("missing")

    def test_call__warns_before_raising_when_offline_and_branch_is_missing(self):
        self.git.fetch.side_effect = CommandError("fetch failed")
        self.git.ref_exists.return_value = False

        with self.assertRaises(WorktreeNotFoundError):
            self.command("missing")

        self.runtime.logger.warning.assert_called_once_with(
            "Ignoring git fetch error, attempting to open worktree"
        )
        self.git.open_worktree.assert_not_called()

    def test_call__warns_before_notice_when_offline_and_branch_diverged(self):
        events = []
        self.git.fetch.side_effect = CommandError("fetch failed")
        self.git.fast_forward_branch.return_value = FastForwardStatus.DIVERGED
        self.runtime.logger.warning.side_effect = lambda *args, **kwargs: events.append("warning")
        self.runtime.logger.info.side_effect = lambda *args, **kwargs: events.append("info")

        self.command("feature")

        self.assertEqual(["warning", "info"], events[:2])

    def test_call__records_parent_for_branch_checkout(self):
        self.command("feature")

        self.git.merge_base.assert_called_once_with("origin/main", "feature")
        self.git.set_branch_parent.assert_called_once_with("feature", "main", "base123")

    def test_call__falls_back_to_head_when_merge_base_fails(self):
        self.git.merge_base.side_effect = CommandError("no merge base")

        self.command("feature")

        self.git.set_branch_parent.assert_called_once_with("feature", "main", "head123")

    def test_call__skips_parent_recording_when_already_configured(self):
        self.git.get_branch_parent.return_value = BranchParent("main", "abc123")

        self.command("feature")

        self.git.set_branch_parent.assert_not_called()

    def test_call__skips_self_parent_cycle_for_default_branch(self):
        self.command("main")

        self.git.set_branch_parent.assert_not_called()
        self.git.open_worktree.assert_called_once_with("main", track_remote=None)

    def test_call__records_last_worktree_and_requests_cd(self):
        self.context.current_worktree_name.return_value = "feat-1"

        self.command("feature")

        self.config.update.assert_called_once_with(last_worktree="feat-1")
        self.context.set_config.assert_called_once_with(self.config)
        self.context.request_cd.assert_called_once_with(self.project_dir / "feature")

    def test_call__no_cd_skips_last_worktree_and_request_cd(self):
        self.context.current_worktree_name.return_value = "feat-1"

        self.command("feature", no_cd=True)

        self.config.update.assert_not_called()
        self.context.set_config.assert_not_called()
        self.context.request_cd.assert_not_called()
