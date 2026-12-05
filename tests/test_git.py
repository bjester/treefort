import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from treefort.errors import CommandError, WorktreeNameError
from treefort.git import (
    LOCAL_BRANCH_REF_PREFIX,
    BranchParent,
    FastForwardStatus,
    GitCLI,
    GitRemote,
    GitTreeEntry,
    GitUri,
    ManagedWorktree,
    managed_worktrees,
)
from treefort.logger import setup_logger


class GitUriTestCase(TestCase):
    def test_path__https_with_git_ext(self):
        uri = GitUri("https://github.com/octo/repo.git")
        self.assertEqual(uri.path, "octo/repo")
        self.assertEqual(uri.owner, "octo")
        self.assertEqual(uri.name, "repo")
        self.assertTrue(uri.is_valid)

    def test_path__https_without_git_ext_and_trailing_slash(self):
        uri = GitUri("https://github.com/octo/repo/")
        self.assertEqual(uri.path, "octo/repo")
        self.assertEqual(uri.owner, "octo")
        self.assertEqual(uri.name, "repo")
        self.assertTrue(uri.is_valid)

    def test_path__https_uppercase_git_ext_and_trailing_slash(self):
        uri = GitUri("https://github.com/Octo/Repo.GIT/")
        self.assertEqual(uri.path, "Octo/Repo")
        self.assertEqual(uri.owner, "Octo")
        self.assertEqual(uri.name, "Repo")
        self.assertTrue(uri.is_valid)

    def test_path__ssh_scp_style(self):
        uri = GitUri("git@github.com:octo/repo.git")
        self.assertEqual(uri.path, "octo/repo")
        self.assertEqual(uri.owner, "octo")
        self.assertEqual(uri.name, "repo")
        self.assertTrue(uri.is_valid)

    def test_path__ssh_scheme_url(self):
        uri = GitUri("ssh://git@github.com/octo/repo.git")
        self.assertEqual(uri.path, "octo/repo")
        self.assertEqual(uri.owner, "octo")
        self.assertEqual(uri.name, "repo")
        self.assertTrue(uri.is_valid)

    def test_path__shorthand_owner_repo(self):
        uri = GitUri("octo/repo")
        self.assertEqual(uri.path, "octo/repo")
        self.assertEqual(uri.owner, "octo")
        self.assertEqual(uri.name, "repo")
        self.assertTrue(uri.is_valid)

    def test_is_valid__rejects_multi_segment_and_single_segment_paths(self):
        pr_uri = GitUri("https://github.com/octo/repo/pull/1234")
        self.assertEqual(pr_uri.owner, "octo")
        self.assertEqual(pr_uri.name, "repo")
        self.assertFalse(pr_uri.is_valid)

        single_uri = GitUri("uri")
        self.assertEqual(single_uri.owner, "uri")
        self.assertEqual(single_uri.name, "")
        self.assertFalse(single_uri.is_valid)

    def test_matches__case_insensitive_and_strict_boundaries(self):
        uri = GitUri("git@github.com:LearningEquality/Kolibri.git")
        self.assertTrue(uri.matches("learningequality", "kolibri"))
        self.assertTrue(uri.matches("LEARNINGEQUALITY", "KOLIBRI"))
        self.assertFalse(uri.matches("my-learningequality", "kolibri"))
        self.assertFalse(uri.matches("learningequality", "kolibri-ghsa-1234"))

        pr_uri = GitUri("https://github.com/octo/repo/pull/1234")
        self.assertFalse(pr_uri.matches("octo", "repo"))

    def test_eq_hash_and_repr(self):
        uri_a = GitUri("https://github.com/octo/repo.git")
        uri_b = GitUri("https://github.com/octo/repo.git")
        uri_c = GitUri("git@github.com:octo/repo.git")
        self.assertEqual(uri_a, uri_b)
        self.assertNotEqual(uri_a, uri_c)
        self.assertNotEqual(uri_a, "https://github.com/octo/repo.git")
        self.assertEqual(hash(uri_a), hash(uri_b))
        self.assertEqual(len({uri_a, uri_b, uri_c}), 2)
        self.assertEqual(repr(uri_a), "GitUri(uri='https://github.com/octo/repo.git')")


class GitRemoteTestCase(TestCase):
    def test_properties_and_matches(self):
        remote = GitRemote("origin", "git@github.com:Octo/Repo.git", "fetch")
        self.assertEqual(remote.git_uri, GitUri("git@github.com:Octo/Repo.git"))
        self.assertEqual(remote.owner, "Octo")
        self.assertEqual(remote.repo_name, "Repo")
        self.assertTrue(remote.matches("octo", "repo"))
        self.assertFalse(remote.matches("other", "repo"))

    def test_eq_hash_and_repr(self):
        remote_a = GitRemote("origin", "https://github.com/octo/repo.git", "fetch")
        remote_b = GitRemote("origin", "https://github.com/octo/repo.git", "fetch")
        remote_c = GitRemote("origin", "https://github.com/octo/repo.git", "push")
        self.assertEqual(remote_a, remote_b)
        self.assertNotEqual(remote_a, remote_c)
        self.assertNotEqual(remote_a, ("origin", "https://github.com/octo/repo.git", "fetch"))
        self.assertEqual(hash(remote_a), hash(remote_b))
        self.assertEqual(len({remote_a, remote_b, remote_c}), 2)
        self.assertEqual(
            repr(remote_a),
            "GitRemote(name='origin', uri='https://github.com/octo/repo.git', type='fetch')",
        )


class GitTreeEntryTestCase(TestCase):
    def test_is_executable__true_for_100755(self):
        entry = GitTreeEntry("100755", "blob", "abc123", ".treefort/templates/script.sh")
        self.assertTrue(entry.is_executable)

    def test_is_executable__false_for_100644(self):
        entry = GitTreeEntry("100644", "blob", "abc123", ".treefort/templates/plain.txt")
        self.assertFalse(entry.is_executable)

    def test_is_executable__false_for_symlink_mode(self):
        entry = GitTreeEntry("120000", "blob", "abc123", ".treefort/templates/link")
        self.assertFalse(entry.is_executable)


class GitCLITestCase(TestCase):
    def setUp(self):
        self.context = SimpleNamespace(cwd=Path("/test/tmp"))
        self.logger = setup_logger("test")
        self.cli = GitCLI(self.context, self.logger)

        stream_exec_patcher = mock.patch("treefort.git.SubprocessOperator.stream_exec")
        self.mock_stream_exec = stream_exec_patcher.start()
        self.addCleanup(stream_exec_patcher.stop)
        self.mock_stream_exec.return_value = 0

        iter_output_patcher = mock.patch("treefort.git.SubprocessOperator.iter_output")
        self.mock_iter_output = iter_output_patcher.start()
        self.addCleanup(iter_output_patcher.stop)

    def test_stream_exec(self):
        self.cli.stream_exec(["foo", "bar"])
        self.mock_stream_exec.assert_called_once_with(["foo", "bar"], cwd=None)

    def test_stream_exec__cwd_passthrough(self):
        self.cli.stream_exec(["foo", "bar"], cwd="/tmp")
        self.mock_stream_exec.assert_called_once_with(["foo", "bar"], cwd="/tmp")

    def test_stream_exec__non_zero_exit(self):
        self.mock_stream_exec.return_value = 1
        with self.assertRaises(CommandError):
            self.cli.stream_exec(["foo", "bar"], cwd=None)

    def test_stream_exec__non_zero_exit_includes_last_output(self):
        self.mock_stream_exec.return_value = 128
        self.cli.last_output = ["fatal: a branch named 'foo' already exists"]

        with self.assertRaises(CommandError) as ctx:
            self.cli.stream_exec(["worktree", "add", "-b", "foo", "--", "foo", "main"])

        self.assertIn("Command failed, with exit status 128", str(ctx.exception))
        self.assertIn("fatal: a branch named 'foo' already exists", str(ctx.exception))

    def test_clone(self):
        self.cli.clone("src_uri", "dest_dir")
        self.mock_stream_exec.assert_called_once_with(
            ["clone", "--bare", "src_uri", "dest_dir"], cwd=None
        )

    def test_config(self):
        self.cli.config("user.name", "foo")
        self.mock_stream_exec.assert_called_once_with(["config", "user.name", "foo"], cwd=None)

    def test_ls_tree(self):
        self.mock_iter_output.return_value = ["line1", "line2"]
        lines = list(self.cli.ls_tree("main", "path/to/file"))
        self.mock_iter_output.assert_called_once_with(
            ["ls-tree", "-r", "main", "--", "path/to/file"],
        )
        self.assertEqual(lines, ["line1", "line2"])

    def test_cat_file(self):
        self.mock_iter_output.return_value = ["content"]
        lines = list(self.cli.cat_file("main", "file.txt"))
        self.mock_iter_output.assert_called_once_with(["cat-file", "-p", "main:file.txt"])
        self.assertEqual(lines, ["content"])

    def test_ls_tree_entries__parses_null_delimited_records(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        mock_process = mock.MagicMock()
        mock_process.stdout = (
            "100644 blob aaaa\t.treefort/templates/plain.txt\x00"
            "100755 blob bbbb\t.treefort/templates/with space.sh\x00"
        )
        mock_run.return_value.__enter__.return_value = mock_process

        entries = self.cli.ls_tree_entries("origin/main", ".treefort/templates")

        mock_run.assert_called_once_with(
            ["ls-tree", "-r", "-z", "origin/main", "--", ".treefort/templates"]
        )
        self.assertEqual(
            entries,
            [
                GitTreeEntry("100644", "blob", "aaaa", ".treefort/templates/plain.txt"),
                GitTreeEntry("100755", "blob", "bbbb", ".treefort/templates/with space.sh"),
            ],
        )

    def test_ls_tree_entries__skips_empty_trailing_records(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        mock_process = mock.MagicMock()
        mock_process.stdout = "100644 blob aaaa\t.treefort/hooks/pre_init\x00\x00"
        mock_run.return_value.__enter__.return_value = mock_process

        entries = self.cli.ls_tree_entries("main", ".treefort/hooks")

        self.assertEqual(
            entries, [GitTreeEntry("100644", "blob", "aaaa", ".treefort/hooks/pre_init")]
        )

    def test_ls_tree_entries__empty_output(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        mock_process = mock.MagicMock()
        mock_process.stdout = ""
        mock_run.return_value.__enter__.return_value = mock_process

        self.assertEqual([], self.cli.ls_tree_entries("main", ".treefort/hooks"))

    def test_ls_tree_entries__rejects_malformed_record(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        mock_process = mock.MagicMock()
        mock_process.stdout = "100644 blob aaaa .treefort/hooks/pre_init\x00"
        mock_run.return_value.__enter__.return_value = mock_process

        with self.assertRaisesRegex(CommandError, "Unexpected git ls-tree record"):
            self.cli.ls_tree_entries("main", ".treefort/hooks")

    def test_ls_tree_entries__rejects_leading_dash_ref(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        with self.assertRaisesRegex(CommandError, "Invalid ref"):
            self.cli.ls_tree_entries("--output=/tmp/pwned", ".treefort/hooks")

        mock_run.assert_not_called()

    def test_ls_tree_entries__translates_called_process_error_with_last_output(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        self.cli.last_output = ["fatal: Not a valid object name missing"]
        mock_run.return_value.__enter__.side_effect = subprocess.CalledProcessError(
            returncode=128,
            cmd=["git", "ls-tree", "-r", "-z", "missing", "--", ".treefort/hooks"],
        )

        with self.assertRaises(CommandError) as ctx:
            self.cli.ls_tree_entries("missing", ".treefort/hooks")

        self.assertIn(
            "Command failed, with exit status 128: git ls-tree -r -z missing -- .treefort/hooks",
            str(ctx.exception),
        )
        self.assertIn("fatal: Not a valid object name missing", str(ctx.exception))

    def test_read_blob__returns_raw_bytes(self):
        payload = b"\x89PNG\r\n\x1a\n\x00\x00binary\xff"
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        mock_process = mock.MagicMock()
        mock_process.stdout = payload
        mock_run.return_value.__enter__.return_value = mock_process

        content = self.cli.read_blob("abc123")

        mock_run.assert_called_once_with(["cat-file", "blob", "abc123"], text=False)
        self.assertEqual(content, payload)

    def test_read_blob__rejects_leading_dash_sha(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        with self.assertRaisesRegex(CommandError, "Invalid object name"):
            self.cli.read_blob("--stdin")

        mock_run.assert_not_called()

    def test_read_blob__translates_called_process_error_with_last_output(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        self.cli.last_output = ["fatal: Not a valid object name missing"]
        mock_run.return_value.__enter__.side_effect = subprocess.CalledProcessError(
            returncode=128,
            cmd=["git", "cat-file", "blob", "missing"],
        )

        with self.assertRaises(CommandError) as ctx:
            self.cli.read_blob("missing")

        self.assertIn(
            "Command failed, with exit status 128: git cat-file blob missing", str(ctx.exception)
        )
        self.assertIn("fatal: Not a valid object name missing", str(ctx.exception))

    def test_fetch(self):
        self.cli.fetch()
        self.mock_stream_exec.assert_called_with(["fetch", "--", "origin"], cwd=None)

        self.cli.fetch(remote="upstream", refspec="master")
        self.mock_stream_exec.assert_called_with(["fetch", "--", "upstream", "master"], cwd=None)

    def test_fetch__rejects_leading_dash_remote(self):
        with self.assertRaisesRegex(CommandError, "Invalid remote"):
            self.cli.fetch(remote="--negotiate-only")

        self.mock_stream_exec.assert_not_called()

    def test_fetch__rejects_leading_dash_refspec(self):
        with self.assertRaisesRegex(CommandError, "Invalid refspec"):
            self.cli.fetch(remote="origin", refspec="--negotiate-only")

        self.mock_stream_exec.assert_not_called()

    def test_ref_exists__verifies_ref(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        mock_run.return_value.__enter__.return_value = mock.MagicMock(stdout="")

        self.assertTrue(self.cli.ref_exists("refs/heads/main"))

        mock_run.assert_called_once_with(
            ["show-ref", "--verify", "--quiet", "--", "refs/heads/main"]
        )

    def test_ref_exists__returns_false_on_missing_ref(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        mock_run.return_value.__enter__.side_effect = subprocess.CalledProcessError(
            returncode=1,
            cmd=["git", "show-ref", "--verify", "--quiet", "--", "refs/heads/missing"],
        )

        self.assertFalse(self.cli.ref_exists("refs/heads/missing"))

    def test_ref_exists__translates_other_nonzero_exits(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        mock_run.return_value.__enter__.side_effect = subprocess.CalledProcessError(
            returncode=128,
            cmd=["git", "show-ref", "--verify", "--quiet", "--", "refs/heads/main"],
        )

        with self.assertRaisesRegex(CommandError, "exit status 128"):
            self.cli.ref_exists("refs/heads/main")

    def test_ref_exists__rejects_leading_dash_ref(self):
        with self.assertRaisesRegex(CommandError, "Invalid ref"):
            self.cli.ref_exists("--output=/tmp/pwned")

    def test_is_ancestor__compares_refs(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        mock_run.return_value.__enter__.return_value = mock.MagicMock(stdout="")

        self.assertTrue(self.cli.is_ancestor("refs/heads/main", "refs/heads/feature"))

        mock_run.assert_called_once_with(
            ["merge-base", "--is-ancestor", "--", "refs/heads/main", "refs/heads/feature"]
        )

    def test_is_ancestor__returns_false_when_not_ancestor(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        mock_run.return_value.__enter__.side_effect = subprocess.CalledProcessError(
            returncode=1,
            cmd=["git", "merge-base", "--is-ancestor", "--", "refs/heads/a", "refs/heads/b"],
        )

        self.assertFalse(self.cli.is_ancestor("refs/heads/a", "refs/heads/b"))

    def test_is_ancestor__translates_other_nonzero_exits(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        mock_run.return_value.__enter__.side_effect = subprocess.CalledProcessError(
            returncode=128,
            cmd=["git", "merge-base", "--is-ancestor", "--", "missing", "refs/heads/b"],
        )

        with self.assertRaisesRegex(CommandError, "exit status 128"):
            self.cli.is_ancestor("missing", "refs/heads/b")

    def test_is_ancestor__rejects_leading_dash_refs(self):
        with self.assertRaisesRegex(CommandError, "Invalid ref"):
            self.cli.is_ancestor("--output=/tmp/pwned", "refs/heads/b")

        with self.assertRaisesRegex(CommandError, "Invalid ref"):
            self.cli.is_ancestor("refs/heads/a", "--output=/tmp/pwned")

    def test_merge_base__returns_stripped_sha(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        mock_run.return_value.__enter__.return_value = mock.MagicMock(stdout="abc123\n")

        self.assertEqual(self.cli.merge_base("origin/main", "feature"), "abc123")

        mock_run.assert_called_once_with(["merge-base", "--", "origin/main", "feature"])

    def test_merge_base__supports_fork_point(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        mock_run.return_value.__enter__.return_value = mock.MagicMock(stdout="abc123\n")

        self.assertEqual(self.cli.merge_base("origin/main", "feature", fork_point=True), "abc123")

        mock_run.assert_called_once_with(
            ["merge-base", "--fork-point", "--", "origin/main", "feature"]
        )

    def test_merge_base__translates_called_process_error_with_last_output(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        self.cli.last_output = ["fatal: Not a valid commit name missing"]
        mock_run.return_value.__enter__.side_effect = subprocess.CalledProcessError(
            returncode=128,
            cmd=["git", "merge-base", "--", "missing", "feature"],
        )

        with self.assertRaises(CommandError) as ctx:
            self.cli.merge_base("missing", "feature")

        self.assertIn(
            "Command failed, with exit status 128: git merge-base -- missing feature",
            str(ctx.exception),
        )
        self.assertIn("fatal: Not a valid commit name missing", str(ctx.exception))

    def test_merge_base__rejects_leading_dash_refs(self):
        with self.assertRaisesRegex(CommandError, "Invalid ref"):
            self.cli.merge_base("--output=/tmp/pwned", "feature")

        with self.assertRaisesRegex(CommandError, "Invalid ref"):
            self.cli.merge_base("origin/main", "--output=/tmp/pwned")

    def test_current_branch_or_head__returns_branch_name(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        mock_run.return_value.__enter__.return_value = mock.MagicMock(stdout="feature\n")

        self.assertEqual(self.cli.current_branch_or_head(), "feature")

        mock_run.assert_called_once_with(["rev-parse", "--abbrev-ref", "HEAD"], cwd=None)

    def test_current_branch_or_head__passes_cwd(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        mock_run.return_value.__enter__.return_value = mock.MagicMock(stdout="feature\n")

        self.cli.current_branch_or_head(Path("/repo/feature"))

        mock_run.assert_called_once_with(
            ["rev-parse", "--abbrev-ref", "HEAD"], cwd=Path("/repo/feature")
        )

    def test_current_branch_or_head__falls_back_to_sha_when_detached(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        mock_run.return_value.__enter__.side_effect = [
            mock.MagicMock(stdout="HEAD\n"),
            mock.MagicMock(stdout="abc123\n"),
        ]

        self.assertEqual(self.cli.current_branch_or_head(), "abc123")

        mock_run.assert_any_call(["rev-parse", "--abbrev-ref", "HEAD"], cwd=None)
        mock_run.assert_any_call(["rev-parse", "HEAD"], cwd=None)

    def test_get_branch_parent__returns_configured_values(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        mock_run.return_value.__enter__.side_effect = [
            mock.MagicMock(stdout="main\n"),
            mock.MagicMock(stdout="abc123\n"),
        ]

        parent = self.cli.get_branch_parent("feature")

        self.assertEqual(BranchParent("main", "abc123"), parent)
        self.assertEqual("main", parent.branch)
        self.assertEqual("abc123", parent.sha)

        mock_run.assert_any_call(["config", "--get", "--", "branch.feature.treefort-parent"])
        mock_run.assert_any_call(["config", "--get", "--", "branch.feature.treefort-parent-sha"])

    def test_get_branch_parent__returns_none_when_unset_or_empty(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        mock_run.return_value.__enter__.side_effect = [
            subprocess.CalledProcessError(
                returncode=1,
                cmd=["git", "config", "--get", "--", "branch.feature.treefort-parent"],
            ),
            mock.MagicMock(stdout="\n"),
        ]

        self.assertEqual(self.cli.get_branch_parent("feature"), (None, None))

    def test_get_branch_parent__translates_other_nonzero_exits(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        mock_run.return_value.__enter__.side_effect = subprocess.CalledProcessError(
            returncode=2,
            cmd=["git", "config", "--get", "--", "branch.feature.treefort-parent"],
        )

        with self.assertRaisesRegex(CommandError, "exit status 2"):
            self.cli.get_branch_parent("feature")

    def test_get_branch_parent__rejects_leading_dash_branch(self):
        with self.assertRaisesRegex(CommandError, "Invalid branch"):
            self.cli.get_branch_parent("--get")

    def test_set_branch_parent__persists_both_keys(self):
        self.cli.set_branch_parent("feature", "main", "abc123")

        self.mock_stream_exec.assert_any_call(
            ["config", "--", "branch.feature.treefort-parent", "main"], cwd=None
        )
        self.mock_stream_exec.assert_any_call(
            ["config", "--", "branch.feature.treefort-parent-sha", "abc123"], cwd=None
        )

    def test_set_branch_parent__rejects_leading_dash_inputs(self):
        with self.assertRaisesRegex(CommandError, "Invalid branch"):
            self.cli.set_branch_parent("--get", "main", "abc123")

        with self.assertRaisesRegex(CommandError, "Invalid branch"):
            self.cli.set_branch_parent("feature", "--get", "abc123")

        with self.assertRaisesRegex(CommandError, "Invalid SHA"):
            self.cli.set_branch_parent("feature", "main", "--get")

        self.mock_stream_exec.assert_not_called()

    def test_fast_forward_branch__returns_up_to_date_when_heads_equal(self):
        self.cli.get_branch_head = mock.MagicMock(return_value="abc123")
        self.cli.is_ancestor = mock.MagicMock(return_value=True)

        status = self.cli.fast_forward_branch("feature", "origin/feature")

        self.assertIs(FastForwardStatus.UP_TO_DATE, status)
        self.cli.is_ancestor.assert_not_called()
        self.mock_stream_exec.assert_not_called()

    def test_fast_forward_branch__returns_diverged_when_not_fast_forward(self):
        self.cli.get_branch_head = mock.MagicMock(side_effect=["abc123", "def456"])
        self.cli.is_ancestor = mock.MagicMock(return_value=False)

        status = self.cli.fast_forward_branch("feature", "origin/feature")

        self.assertIs(FastForwardStatus.DIVERGED, status)
        self.cli.is_ancestor.assert_called_once_with("abc123", "def456")
        self.mock_stream_exec.assert_not_called()

    def test_fast_forward_branch__updates_ref_with_compare_and_swap(self):
        self.cli.get_branch_head = mock.MagicMock(side_effect=["abc123", "def456"])
        self.cli.is_ancestor = mock.MagicMock(return_value=True)

        status = self.cli.fast_forward_branch("feature", "origin/feature")

        self.assertIs(FastForwardStatus.UPDATED, status)
        self.cli.get_branch_head.assert_any_call(f"{LOCAL_BRANCH_REF_PREFIX}feature")
        self.cli.get_branch_head.assert_any_call("origin/feature")
        self.mock_stream_exec.assert_called_once_with(
            ["update-ref", f"{LOCAL_BRANCH_REF_PREFIX}feature", "def456", "abc123"], cwd=None
        )

    def test_fast_forward_branch__rejects_leading_dash_inputs(self):
        with self.assertRaisesRegex(CommandError, "Invalid branch"):
            self.cli.fast_forward_branch("--get", "origin/feature")

        with self.assertRaisesRegex(CommandError, "Invalid ref"):
            self.cli.fast_forward_branch("feature", "--get")

    def test_remote(self):
        self.mock_iter_output.return_value = [
            "origin\thttps://github.com/foo/bar (fetch)",
            "origin\thttps://github.com/foo/bar (push)",
        ]
        remotes = self.cli.remote()
        self.mock_iter_output.assert_called_once_with(["remote", "-v"])
        self.assertEqual(
            remotes,
            [
                GitRemote("origin", "https://github.com/foo/bar", "fetch"),
                GitRemote("origin", "https://github.com/foo/bar", "push"),
            ],
        )

    def test_add_worktree(self):
        self.cli.add_worktree("new-branch", "main")
        self.mock_stream_exec.assert_called_once_with(
            ["worktree", "add", "-b", "new-branch", "--", "new-branch", "main"], cwd=None
        )

    def test_open_worktree(self):
        self.cli.open_worktree("existing-branch")
        self.mock_stream_exec.assert_called_once_with(
            ["worktree", "add", "--", "existing-branch", "existing-branch"], cwd=None
        )

    def test_open_worktree__with_slash_in_name(self):
        self.cli.open_worktree("feature/existing-branch")
        self.mock_stream_exec.assert_called_once_with(
            [
                "worktree",
                "add",
                "--",
                "feature/existing-branch",
                "feature/existing-branch",
            ],
            cwd=None,
        )

    def test_open_worktree__tracks_remote_when_requested(self):
        self.cli.open_worktree("feature", track_remote="origin")
        self.mock_stream_exec.assert_called_once_with(
            ["worktree", "add", "--track", "-b", "feature", "--", "feature", "origin/feature"],
            cwd=None,
        )

    def test_open_worktree__rejects_leading_dash_track_remote(self):
        with self.assertRaisesRegex(CommandError, "Invalid remote"):
            self.cli.open_worktree("feature", track_remote="--porcelain")

        self.mock_stream_exec.assert_not_called()

    def test_open_worktree_validation(self):
        with self.assertRaises(WorktreeNameError):
            self.cli.open_worktree("../outside")
        with self.assertRaises(WorktreeNameError):
            self.cli.open_worktree("/absolute")
        with self.assertRaises(WorktreeNameError):
            self.cli.open_worktree("-injected")
        with self.assertRaises(WorktreeNameError):
            self.cli.open_worktree("-injected", track_remote="origin")

    def test_remove_worktree(self):
        self.cli.remove_worktree("old-tree")
        self.mock_stream_exec.assert_called_with(["worktree", "remove", "--", "old-tree"], cwd=None)

        self.cli.remove_worktree("old-tree", force=True)
        self.mock_stream_exec.assert_called_with(
            ["worktree", "remove", "--force", "--", "old-tree"], cwd=None
        )

    def test_list_worktrees(self):
        self.mock_iter_output.return_value = [
            "worktree /repo",
            "HEAD 0123456789abcdef0123456789abcdef01234567",
            "branch refs/heads/main",
            "",
            "worktree /repo/.git/worktrees/feature",
            "HEAD 89abcdef0123456789abcdef0123456789abcdef",
            "branch refs/heads/feature/existing-branch",
            "",
            "worktree /repo/.git/worktrees/detached",
            "HEAD fedcba9876543210fedcba9876543210fedcba98",
            "detached HEAD",
            "",
            "worktree /bare-clone",
            "HEAD 000102030405060708090a0b0c0d0e0f10111213",
            "bare",
            "",
        ]

        worktrees = self.cli.list_worktrees()

        self.mock_iter_output.assert_called_once_with(["worktree", "list", "--porcelain"])
        self.assertEqual(
            worktrees,
            [
                {"path": "/repo", "branch": "refs/heads/main", "is_bare": False},
                {
                    "path": "/repo/.git/worktrees/feature",
                    "branch": "refs/heads/feature/existing-branch",
                    "is_bare": False,
                },
                {"path": "/repo/.git/worktrees/detached", "branch": None, "is_bare": False},
                {"path": "/bare-clone", "branch": None, "is_bare": True},
            ],
        )

    def test_delete_branch(self):
        self.cli.delete_branch("feature-branch")
        self.mock_stream_exec.assert_called_once_with(
            ["branch", "-d", "--", "feature-branch"], cwd=None
        )

    def test_delete_branch__force(self):
        self.cli.delete_branch("feature-branch", force=True)
        self.mock_stream_exec.assert_called_once_with(
            ["branch", "-D", "--", "feature-branch"], cwd=None
        )

    def test_get_branch_head(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        mock_process = mock.MagicMock()
        mock_process.stdout = "abc123def456\n"
        mock_run.return_value.__enter__.return_value = mock_process

        result = self.cli.get_branch_head("feature-branch")
        mock_run.assert_called_once_with(["rev-parse", "feature-branch"], cwd=None)
        self.assertEqual(result, "abc123def456")

    def test_get_branch_head__rejects_leading_dash_branch(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        with self.assertRaisesRegex(CommandError, "Invalid ref"):
            self.cli.get_branch_head("--help")

        mock_run.assert_not_called()

    def test_get_branch_head__translates_called_process_error_with_last_output(self):
        run_patcher = mock.patch("treefort.git.SubprocessOperator.run")
        mock_run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        self.cli.last_output = ["fatal: ambiguous argument 'missing': unknown revision"]
        mock_run.return_value.__enter__.side_effect = subprocess.CalledProcessError(
            returncode=128,
            cmd=["git", "rev-parse", "missing"],
        )

        with self.assertRaises(CommandError) as ctx:
            self.cli.get_branch_head("missing")

        self.assertIn(
            "Command failed, with exit status 128: git rev-parse missing", str(ctx.exception)
        )
        self.assertIn("fatal: ambiguous argument 'missing': unknown revision", str(ctx.exception))


class ManagedWorktreesTestCase(TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.project_dir = Path(self.tmp_dir.name) / "project"
        self.project_dir.mkdir()
        self.project_dir = self.project_dir.resolve()
        (self.project_dir / "subpath").mkdir()
        (self.project_dir / "existing").mkdir()
        (self.project_dir / "deleted").mkdir()
        (self.project_dir / ".bare").mkdir()

    def test_managed_worktrees__keeps_only_managed_directories(self):
        raw = [
            {
                "path": str(self.project_dir / "existing"),
                "branch": f"{LOCAL_BRANCH_REF_PREFIX}existing",
                "is_bare": False,
            },
            {
                "path": str(self.project_dir / "subpath" / "feature"),
                "branch": f"{LOCAL_BRANCH_REF_PREFIX}feature",
                "is_bare": False,
            },
        ]
        (self.project_dir / "subpath" / "feature").mkdir()

        listed = managed_worktrees(raw, self.project_dir)

        self.assertEqual(
            [
                ManagedWorktree(
                    name="existing",
                    path=self.project_dir / "existing",
                    branch=f"{LOCAL_BRANCH_REF_PREFIX}existing",
                ),
                ManagedWorktree(
                    name="subpath/feature",
                    path=self.project_dir / "subpath" / "feature",
                    branch=f"{LOCAL_BRANCH_REF_PREFIX}feature",
                ),
            ],
            listed,
        )

    def test_managed_worktrees__drops_bare_missing_and_foreign_entries(self):
        foreign_dir = Path(self.tmp_dir.name) / "foreign"
        foreign_dir.mkdir()
        raw = [
            {"path": str(self.project_dir / ".bare"), "branch": None, "is_bare": True},
            {"path": str(self.project_dir / ".bare"), "branch": None, "is_bare": False},
            {
                "path": str(self.project_dir),
                "branch": f"{LOCAL_BRANCH_REF_PREFIX}main",
                "is_bare": False,
            },
            {"path": "", "branch": None, "is_bare": False},
            {"path": None, "branch": None, "is_bare": False},
            {
                "path": str(self.project_dir / "deleted"),
                "branch": f"{LOCAL_BRANCH_REF_PREFIX}deleted",
                "is_bare": False,
            },
            {
                "path": str(foreign_dir),
                "branch": f"{LOCAL_BRANCH_REF_PREFIX}foreign",
                "is_bare": False,
            },
        ]
        (self.project_dir / "deleted").rmdir()

        self.assertEqual([], managed_worktrees(raw, self.project_dir))

    def test_managed_worktrees__resolves_a_symlinked_project_directory(self):
        link_dir = Path(self.tmp_dir.name) / "link"
        link_dir.symlink_to(self.project_dir, target_is_directory=True)
        raw = [
            {
                "path": str(self.project_dir / "existing"),
                "branch": f"{LOCAL_BRANCH_REF_PREFIX}existing",
                "is_bare": False,
            },
        ]

        listed = managed_worktrees(raw, link_dir)

        self.assertEqual(
            [
                ManagedWorktree(
                    name="existing",
                    path=self.project_dir / "existing",
                    branch=f"{LOCAL_BRANCH_REF_PREFIX}existing",
                )
            ],
            listed,
        )


class GitCLIDeleteBranchIfHeadTestCase(TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.repo_dir = Path(self.tmp_dir.name) / "repo"
        self.repo_dir.mkdir()
        self.run_git("init", "--quiet")
        self.run_git("config", "user.name", "Treefort Test")
        self.run_git("config", "user.email", "treefort@example.invalid")
        self.run_git("commit", "--allow-empty", "--quiet", "-m", "initial")
        self.run_git("branch", "feature")

        context = SimpleNamespace(cwd=self.repo_dir)
        self.cli = GitCLI(context, setup_logger("test"))

    def tearDown(self):
        self.tmp_dir.cleanup()

    def run_git(self, *args: str) -> str:
        process = subprocess.run(
            ["git", *args],
            cwd=self.repo_dir,
            check=True,
            capture_output=True,
            text=True,
        )
        return process.stdout.strip()

    def git_succeeds(self, *args: str) -> bool:
        process = subprocess.run(
            ["git", *args],
            cwd=self.repo_dir,
            capture_output=True,
            text=True,
        )
        return process.returncode == 0

    def test_delete_branch_if_head__retains_branch_when_head_changed(self):
        verified_head = self.run_git("rev-parse", "feature")
        self.run_git("commit", "--allow-empty", "--quiet", "-m", "advanced")
        advanced_head = self.run_git("rev-parse", "HEAD")
        self.run_git("branch", "--force", "feature", advanced_head)

        with self.assertRaises(CommandError):
            self.cli.delete_branch_if_head("feature", verified_head)

        self.assertEqual(self.run_git("rev-parse", "feature"), advanced_head)

    def test_delete_branch_if_head__removes_matching_branch_and_branch_config(self):
        expected_head = self.run_git("rev-parse", "feature")
        self.run_git("config", "branch.feature.remote", "origin")

        self.cli.delete_branch_if_head("feature", expected_head)

        self.assertFalse(self.git_succeeds("show-ref", "--verify", "refs/heads/feature"))
        self.assertFalse(self.git_succeeds("config", "--get", "branch.feature.remote"))

        self.run_git("branch", "without-config")
        expected_head = self.run_git("rev-parse", "without-config")

        self.cli.delete_branch_if_head("without-config", expected_head)

        self.assertFalse(self.git_succeeds("show-ref", "--verify", "refs/heads/without-config"))
