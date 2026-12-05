"""Offline integration coverage for `create` and `checkout` ergonomics.

Every test runs against the local-Git fixture in :mod:`tests.integration.base`, so no test
reaches the network, the developer's ``HOME``, or the developer's Git configuration.
"""

import io
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from unittest.mock import patch

from treefort.commands.checkout import CheckoutCommand
from treefort.commands.create import CreateCommand
from treefort.context import CD_FILE_ENV_VAR
from treefort.errors import BranchInputError, WorktreeNotFoundError

from .base import LocalRepoIntegrationTestCase


class _CreateCheckoutIntegrationBase(LocalRepoIntegrationTestCase):
    """Shared helpers for driving `create` and `checkout` against real Git state."""

    def setUp(self):
        super().setUp()
        self.runtime.git.fetch()

    def enter(self, path: Path) -> None:
        """Change into ``path`` and keep the context's recorded directory in step."""
        os.chdir(path)
        self.runtime.context.cwd = Path.cwd()

    def run_command(self, command, *args, **kwargs):
        """Run a command with captured streams."""
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            command(*args, **kwargs)
        return stdout.getvalue(), stderr.getvalue()

    def directive_file(self) -> Path:
        """Return a fresh directive file the shell wrapper would have created."""
        path = self.temp_path / "cd-directive"
        path.write_text("", encoding="utf-8")
        return path

    def git_config_value(self, key: str) -> str | None:
        """Read a value from the shared repository config, or ``None`` when unset."""
        result = self._run_git(["config", "--get", key], check=False)
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None

    def rev_parse(self, ref: str, cwd: Path | None = None) -> str:
        """Resolve a ref to its commit SHA."""
        return self._run_git(["rev-parse", ref], cwd=cwd).stdout.strip()

    def run_command_capturing_logs(self, command, *args, level="INFO", **kwargs):
        """Run a command and capture its log records alongside the redirected streams.

        The console handlers bind the real streams at setup time, so redirected streams
        never see log records; ``assertLogs`` observes them at the logger itself.
        """
        with self.assertLogs(self.runtime.logger.name, level=level) as captured:
            stdout, stderr = self.run_command(command, *args, **kwargs)
        return stdout, stderr, captured.output

    @staticmethod
    def matching_logs(logs: list[str], fragment: str) -> list[str]:
        """Return the captured log records containing ``fragment``."""
        return [record for record in logs if fragment in record]


class CreateIntegrationTestCase(_CreateCheckoutIntegrationBase):
    """Exercises ``treefort create`` ref resolution and stack parent recording."""

    def setUp(self):
        super().setUp()
        self.runtime.git.add_worktree("feat-1", f"origin/{self.default_branch}")
        self.feat_1_head = self.commit_in_worktree("feat-1", {"feat-1.txt": "work"}, "feat-1 work")

    def test_create__branches_from_current_worktree_head(self):
        self.enter(self.project_dir / "feat-1")

        with patch.dict(os.environ, {CD_FILE_ENV_VAR: str(self.directive_file())}):
            _, _, logs = self.run_command_capturing_logs(CreateCommand(self.runtime), "feat-2", "@")

        self.assertEqual(self.feat_1_head, self.rev_parse("HEAD", cwd=self.project_dir / "feat-2"))
        self.assertEqual("feat-1", self.git_config_value("branch.feat-2.treefort-parent"))
        self.assertEqual(
            self.feat_1_head, self.git_config_value("branch.feat-2.treefort-parent-sha")
        )
        self.assertTrue(self.matching_logs(logs, "(from feat-1)"))

    def test_create__resolves_at_from_a_worktree_subdirectory(self):
        nested = self.project_dir / "feat-1" / "src"
        nested.mkdir()
        self.enter(nested)

        self.run_command(CreateCommand(self.runtime), "feat-2", "@")

        self.assertEqual(self.feat_1_head, self.rev_parse("HEAD", cwd=self.project_dir / "feat-2"))
        self.assertEqual("feat-1", self.git_config_value("branch.feat-2.treefort-parent"))

    def test_create__rejects_at_outside_a_worktree(self):
        self.enter(self.project_dir)

        with self.assertRaisesRegex(BranchInputError, "Cannot use '@' outside an active worktree"):
            self.run_command(CreateCommand(self.runtime), "feat-2", "@")

        self.assertFalse((self.project_dir / "feat-2").exists())

    def test_create__records_default_branch_parent_and_requests_cd(self):
        directive = self.directive_file()
        origin_main = self.rev_parse(f"origin/{self.default_branch}")

        with patch.dict(os.environ, {CD_FILE_ENV_VAR: str(directive)}):
            self.run_command(CreateCommand(self.runtime), "feature")

        self.assertEqual(origin_main, self.rev_parse("HEAD", cwd=self.project_dir / "feature"))
        self.assertEqual("main", self.git_config_value("branch.feature.treefort-parent"))
        self.assertEqual(origin_main, self.git_config_value("branch.feature.treefort-parent-sha"))
        self.assertEqual(f"{self.project_dir / 'feature'}\n", directive.read_text(encoding="utf-8"))
        self.assertIsNone(self.runtime.context.get_config().last_worktree)

    def test_create__uses_local_slash_branch_base(self):
        topic_head = self.commit_on_origin("topic", {"topic.txt": "1"}, "topic work")
        self.runtime.git.fetch()
        self._run_git(["branch", "feat/part1", "origin/topic"])

        self.run_command(CreateCommand(self.runtime), "feature", "feat/part1")

        self.assertEqual(topic_head, self.rev_parse("HEAD", cwd=self.project_dir / "feature"))
        self.assertEqual("feat/part1", self.git_config_value("branch.feature.treefort-parent"))
        self.assertEqual(topic_head, self.git_config_value("branch.feature.treefort-parent-sha"))

    def test_create__pr_from_inside_a_worktree_uses_bare_fetch_head(self):
        pr_head = self.commit_on_origin("refs/pull/7/head", {"pr.txt": "1"}, "PR 7")
        self.runtime.gh.pr_status.return_value = {
            "headRefName": "pr-branch",
            "baseRefName": "main",
        }
        self.enter(self.project_dir / "feat-1")

        self.run_command(CreateCommand(self.runtime), "new-pr", "7")

        self.assertEqual(pr_head, self.rev_parse("HEAD", cwd=self.project_dir / "new-pr"))
        self.assertEqual("pr-branch", self.git_config_value("branch.new-pr.treefort-parent"))
        self.assertEqual(pr_head, self.git_config_value("branch.new-pr.treefort-parent-sha"))
        self.assertTrue((self.project_dir / ".bare" / "FETCH_HEAD").exists())
        self.assertFalse(
            (self.project_dir / ".bare" / "worktrees" / "feat-1" / "FETCH_HEAD").exists()
        )

    def test_create__records_last_worktree_and_requests_cd(self):
        directive = self.directive_file()
        self.enter(self.project_dir / "feat-1")

        with patch.dict(os.environ, {CD_FILE_ENV_VAR: str(directive)}):
            self.run_command(CreateCommand(self.runtime), "feat-2")

        self.assertEqual("feat-1", self.runtime.context.get_config().last_worktree)
        self.assertEqual(f"{self.project_dir / 'feat-2'}\n", directive.read_text(encoding="utf-8"))

    def test_create__no_cd_skips_last_worktree_and_request_cd(self):
        directive = self.directive_file()
        self.enter(self.project_dir / "feat-1")

        with patch.dict(os.environ, {CD_FILE_ENV_VAR: str(directive)}):
            self.run_command(CreateCommand(self.runtime), "feat-2", no_cd=True)

        self.assertEqual("", directive.read_text(encoding="utf-8"))
        self.assertIsNone(self.runtime.context.get_config().last_worktree)


class CheckoutIntegrationTestCase(_CreateCheckoutIntegrationBase):
    """Exercises ``treefort checkout`` branch syncing, switching, and parent recording."""

    def setUp(self):
        super().setUp()
        self.runtime.git.add_worktree("feat-1", f"origin/{self.default_branch}")

    def test_checkout__opens_local_only_branch_without_warnings(self):
        self._run_git(["branch", "local-only", f"origin/{self.default_branch}"])

        _, _, logs = self.run_command_capturing_logs(CheckoutCommand(self.runtime), "local-only")

        self.assertEqual([], self.matching_logs(logs, "Ignoring git fetch error"))
        worktree = self.project_dir / "local-only"
        self.assertTrue(worktree.is_dir())
        self.assertEqual(
            self.rev_parse("refs/heads/local-only"), self.rev_parse("HEAD", cwd=worktree)
        )

    def test_checkout__opens_offline_previously_pushed_branch(self):
        pushed_head = self.commit_on_origin("pushed", {"pushed.txt": "1"}, "pushed work")
        self.runtime.git.fetch()
        self._run_git(["branch", "pushed", "origin/pushed"])
        self._run_git(["remote", "set-url", "origin", str(self.temp_path / "missing.git")])

        _, _, logs = self.run_command_capturing_logs(
            CheckoutCommand(self.runtime), "pushed", level="WARNING"
        )

        self.assertTrue(self.matching_logs(logs, "Ignoring git fetch error"))
        worktree = self.project_dir / "pushed"
        self.assertTrue(worktree.is_dir())
        self.assertEqual(pushed_head, self.rev_parse("HEAD", cwd=worktree))

    def test_checkout__fast_forwards_behind_local_branch(self):
        self.commit_on_origin("feature", {"feature.txt": "v1"}, "feature v1")
        self.runtime.git.fetch()
        self._run_git(["branch", "feature", "origin/feature"])
        v2 = self.commit_on_origin("feature", {"feature.txt": "v2"}, "feature v2")

        _, _, logs = self.run_command_capturing_logs(CheckoutCommand(self.runtime), "feature")

        self.assertEqual([], self.matching_logs(logs, "keeping the local branch"))
        worktree = self.project_dir / "feature"
        self.assertEqual(v2, self.rev_parse("HEAD", cwd=worktree))
        self.assertEqual(v2, self.rev_parse("refs/heads/feature"))

    def test_checkout__preserves_diverged_local_commits(self):
        self.runtime.git.add_worktree("diverged", f"origin/{self.default_branch}")
        local_head = self.commit_in_worktree("diverged", {"local.txt": "1"}, "local work")
        self.commit_on_origin("diverged", {"remote.txt": "1"}, "remote work")
        self.runtime.git.remove_worktree("diverged")

        _, _, logs = self.run_command_capturing_logs(CheckoutCommand(self.runtime), "diverged")

        self.assertTrue(self.matching_logs(logs, "keeping the local branch"))
        worktree = self.project_dir / "diverged"
        self.assertEqual(local_head, self.rev_parse("HEAD", cwd=worktree))
        self.assertEqual(local_head, self.rev_parse("refs/heads/diverged"))

    def test_checkout__tracks_remote_only_branch(self):
        remote_head = self.commit_on_origin("remote-only", {"remote.txt": "1"}, "remote work")
        self.runtime.git.fetch()

        self.run_command(CheckoutCommand(self.runtime), "remote-only")

        worktree = self.project_dir / "remote-only"
        self.assertTrue(worktree.is_dir())
        self.assertEqual(remote_head, self.rev_parse("HEAD", cwd=worktree))
        upstream = self._run_git(
            ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"], cwd=worktree
        )
        self.assertEqual("origin/remote-only", upstream.stdout.strip())

    def test_checkout__pr_records_base_ref_parent(self):
        pr_head = self.commit_on_origin("refs/pull/9/head", {"pr.txt": "1"}, "PR 9")
        self.runtime.gh.pr_status.return_value = {
            "headRefName": "pr-branch",
            "baseRefName": "main",
        }
        main_head = self.rev_parse(f"origin/{self.default_branch}")

        self.run_command(CheckoutCommand(self.runtime), "9")

        worktree = self.project_dir / "pr-branch"
        self.assertEqual(pr_head, self.rev_parse("HEAD", cwd=worktree))
        self.assertEqual("main", self.git_config_value("branch.pr-branch.treefort-parent"))
        self.assertEqual(main_head, self.git_config_value("branch.pr-branch.treefort-parent-sha"))

    def test_checkout__pr_fast_forwards_existing_local_branch(self):
        self.commit_on_origin("refs/pull/10/head", {"pr.txt": "v1"}, "PR 10 v1")
        self._run_git(["fetch", "--quiet", "origin", "pull/10/head:pr-branch"])
        v2 = self.commit_on_origin("refs/pull/10/head", {"pr.txt": "v2"}, "PR 10 v2")
        self.runtime.gh.pr_status.return_value = {
            "headRefName": "pr-branch",
            "baseRefName": "main",
        }

        self.run_command(CheckoutCommand(self.runtime), "10")

        worktree = self.project_dir / "pr-branch"
        self.assertEqual(v2, self.rev_parse("HEAD", cwd=worktree))
        self.assertEqual(v2, self.rev_parse("refs/heads/pr-branch"))

    def test_checkout__pr_preserves_diverged_local_branch(self):
        self.commit_on_origin("refs/pull/11/head", {"pr.txt": "v1"}, "PR 11 v1")
        self._run_git(["fetch", "--quiet", "origin", "pull/11/head:pr-branch"])
        self._run_git(["worktree", "add", "--", "pr-branch", "pr-branch"])
        local_head = self.commit_in_worktree("pr-branch", {"local.txt": "1"}, "local pr work")
        self.commit_on_origin("refs/pull/11/head", {"pr.txt": "v2"}, "PR 11 v2")
        self._run_git(["worktree", "remove", "--", "pr-branch"])
        self.runtime.gh.pr_status.return_value = {
            "headRefName": "pr-branch",
            "baseRefName": "main",
        }

        _, _, logs = self.run_command_capturing_logs(CheckoutCommand(self.runtime), "11")

        self.assertTrue(self.matching_logs(logs, "keeping the local branch"))
        worktree = self.project_dir / "pr-branch"
        self.assertEqual(local_head, self.rev_parse("HEAD", cwd=worktree))

    def test_checkout__default_branch_records_no_self_parent(self):
        self.run_command(CheckoutCommand(self.runtime), "main")

        worktree = self.project_dir / "main"
        self.assertTrue(worktree.is_dir())
        self.assertIsNone(self.git_config_value("branch.main.treefort-parent"))
        self.assertIsNone(self.git_config_value("branch.main.treefort-parent-sha"))

    def test_checkout__switches_to_already_open_worktree(self):
        self.commit_on_origin("feature", {"feature.txt": "1"}, "feature work")
        self.runtime.git.fetch()
        self.run_command(CheckoutCommand(self.runtime), "feature")
        directive = self.directive_file()
        self.enter(self.project_dir / "feat-1")

        with mock.patch.object(self.runtime.hooks, "fire") as fire:
            with patch.dict(os.environ, {CD_FILE_ENV_VAR: str(directive)}):
                _, _, logs = self.run_command_capturing_logs(
                    CheckoutCommand(self.runtime), "feature"
                )

        self.assertTrue(self.matching_logs(logs, "already checked out"))
        self.assertEqual(f"{self.project_dir / 'feature'}\n", directive.read_text(encoding="utf-8"))
        self.assertEqual("feat-1", self.runtime.context.get_config().last_worktree)
        fire.assert_not_called()

    def test_checkout__open_worktree_switch_from_same_worktree_keeps_last_worktree(self):
        self.commit_on_origin("feature", {"feature.txt": "1"}, "feature work")
        self.runtime.git.fetch()
        self.run_command(CheckoutCommand(self.runtime), "feature")
        directive = self.directive_file()
        self.enter(self.project_dir / "feature")

        with patch.dict(os.environ, {CD_FILE_ENV_VAR: str(directive)}):
            self.run_command(CheckoutCommand(self.runtime), "feature")

        self.assertEqual(f"{self.project_dir / 'feature'}\n", directive.read_text(encoding="utf-8"))
        self.assertIsNone(self.runtime.context.get_config().last_worktree)

    def test_checkout__records_last_worktree_and_requests_cd(self):
        self.commit_on_origin("feature", {"feature.txt": "1"}, "feature work")
        self.runtime.git.fetch()
        directive = self.directive_file()
        self.enter(self.project_dir / "feat-1")

        with patch.dict(os.environ, {CD_FILE_ENV_VAR: str(directive)}):
            self.run_command(CheckoutCommand(self.runtime), "feature")

        self.assertEqual("feat-1", self.runtime.context.get_config().last_worktree)
        self.assertEqual(f"{self.project_dir / 'feature'}\n", directive.read_text(encoding="utf-8"))

    def test_checkout__no_cd_skips_last_worktree_and_request_cd(self):
        self.commit_on_origin("feature", {"feature.txt": "1"}, "feature work")
        self.runtime.git.fetch()
        directive = self.directive_file()
        self.enter(self.project_dir / "feat-1")

        with patch.dict(os.environ, {CD_FILE_ENV_VAR: str(directive)}):
            self.run_command(CheckoutCommand(self.runtime), "feature", no_cd=True)

        self.assertEqual("", directive.read_text(encoding="utf-8"))
        self.assertIsNone(self.runtime.context.get_config().last_worktree)

    def test_checkout__open_worktree_switch_honors_no_cd(self):
        self.commit_on_origin("feature", {"feature.txt": "1"}, "feature work")
        self.runtime.git.fetch()
        self.run_command(CheckoutCommand(self.runtime), "feature")
        directive = self.directive_file()
        self.enter(self.project_dir / "feat-1")

        with patch.dict(os.environ, {CD_FILE_ENV_VAR: str(directive)}):
            self.run_command(CheckoutCommand(self.runtime), "feature", no_cd=True)

        self.assertEqual("", directive.read_text(encoding="utf-8"))
        self.assertIsNone(self.runtime.context.get_config().last_worktree)

    def test_checkout__raises_when_branch_is_missing_everywhere(self):
        with self.assertRaisesRegex(
            WorktreeNotFoundError, "Branch 'missing' not found locally or on remote 'origin'"
        ):
            self.run_command(CheckoutCommand(self.runtime), "missing")
