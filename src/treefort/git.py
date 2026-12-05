import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import NamedTuple
from urllib import parse

from treefort.errors import CommandError, WorktreeNameError
from treefort.subprocess import SubprocessOperator

TYPE_RE = re.compile(r"\((.*)\)")
GIT_EXT_RE = re.compile(r"\.git$", re.IGNORECASE)
# Git records checked-out local branches in worktree listings as this ref prefix.
LOCAL_BRANCH_REF_PREFIX = "refs/heads/"
# Tree modes that hold regular file content: 100644 is plain and 100755 is executable.
# Symlinks are recorded as 120000 and subtrees as 040000, so neither carries file content.
TREE_FILE_MODES = ("100644", "100755")


class GitUri:
    """Value object for parsing and matching GitHub repository URIs."""

    __slots__ = ("uri",)

    def __init__(self, uri: str):
        self.uri = uri

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, GitUri):
            return NotImplemented
        return self.uri == other.uri

    def __hash__(self) -> int:
        return hash(self.uri)

    def __repr__(self) -> str:
        return f"GitUri(uri={self.uri!r})"

    @property
    def path(self) -> str:
        if "://" in self.uri:
            raw_path = parse.urlparse(self.uri).path.strip("/")
        elif ":" in self.uri:
            raw_path = self.uri.split(":", 1)[1].strip("/")
        else:
            raw_path = self.uri.strip("/")
        return re.sub(GIT_EXT_RE, "", raw_path)

    @property
    def owner(self) -> str:
        return self.path.split("/", 1)[0]

    @property
    def name(self) -> str:
        parts = self.path.split("/")
        return parts[1] if len(parts) > 1 else ""

    @property
    def is_valid(self) -> bool:
        parts = self.path.split("/")
        return len(parts) == 2 and bool(parts[0]) and bool(parts[1])

    def matches(self, owner: str, name: str) -> bool:
        return (
            self.is_valid
            and self.owner.lower() == owner.lower()
            and self.name.lower() == name.lower()
        )


class GitRemote:
    __slots__ = ("name", "uri", "type")

    def __init__(self, name: str, uri: str, remote_type: str):
        self.name = name
        self.uri = uri
        self.type = remote_type

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, GitRemote):
            return NotImplemented
        return (self.name, self.uri, self.type) == (other.name, other.uri, other.type)

    def __hash__(self) -> int:
        return hash((self.name, self.uri, self.type))

    def __repr__(self) -> str:
        return f"GitRemote(name={self.name!r}, uri={self.uri!r}, type={self.type!r})"

    @property
    def git_uri(self) -> GitUri:
        return GitUri(self.uri)

    @property
    def owner(self) -> str:
        return self.git_uri.owner

    @property
    def repo_name(self) -> str:
        return self.git_uri.name

    def matches(self, owner: str, name: str) -> bool:
        return self.git_uri.matches(owner, name)


@dataclass(frozen=True)
class GitTreeEntry:
    """A single ``git ls-tree`` record describing one path in a Git tree."""

    mode: str
    """The tree mode, such as ``100644``, ``100755``, or ``120000`` for a symlink."""

    obj_type: str
    """The object type, which is ``blob`` for files and symlinks."""

    sha: str
    """The object name of the blob holding the file content."""

    path: str
    """The repository-relative POSIX path of the entry."""

    @property
    def is_executable(self) -> bool:
        return self.mode == "100755"


def _reject_leading_dash(value: str, description: str) -> str:
    """Reject option-shaped values before they reach a Git command line."""
    if value.startswith("-"):
        raise CommandError(f"Invalid {description}: {value}")
    return value


class FastForwardStatus(str, Enum):
    """The outcome of a local fast-forward, as reported by :meth:`GitCLI.fast_forward_branch`."""

    UPDATED = "updated"
    UP_TO_DATE = "up_to_date"
    DIVERGED = "diverged"

    def __str__(self) -> str:
        """Return the status name, so formatting never depends on the Enum mixin."""
        return self.value


class BranchParent(NamedTuple):
    """The recorded stack parent of a branch, each part ``None`` when unset."""

    branch: str | None
    """The parent branch name, such as ``main``."""

    sha: str | None
    """The fork-point commit SHA."""


@dataclass(frozen=True)
class ManagedWorktree:
    """A non-bare worktree checked out inside the project directory."""

    name: str
    """The project-relative POSIX name of the worktree directory."""

    path: Path
    """The resolved worktree directory."""

    branch: str | None
    """The checked-out branch ref, such as ``refs/heads/main``."""


def managed_worktrees(raw_worktrees: list[dict], project_dir: Path) -> list[ManagedWorktree]:
    """Filter a ``git worktree list`` listing down to the managed worktrees.

    Prunable entries whose directory was deleted are dropped, so callers never switch
    into a missing directory.

    :param raw_worktrees: The listing from :meth:`GitCLI.list_worktrees`
    :param project_dir: The project directory, resolved here so symlinked paths still match
    :return: The managed worktrees, in the order Git listed them
    """
    resolved_project_dir = project_dir.resolve()
    bare_dir = resolved_project_dir / ".bare"
    listed = []
    for entry in raw_worktrees:
        if entry.get("is_bare"):
            continue
        raw_path = entry.get("path")
        if not raw_path:
            continue
        path = Path(raw_path).resolve()
        if path == resolved_project_dir or path == bare_dir:
            continue
        if not path.is_dir() or not path.is_relative_to(resolved_project_dir):
            continue
        listed.append(
            ManagedWorktree(
                name=path.relative_to(resolved_project_dir).as_posix(),
                path=path,
                branch=entry.get("branch"),
            )
        )
    return listed


def _parse_tree_entries(output: str) -> list[GitTreeEntry]:
    """Parse NUL-delimited ``git ls-tree`` records into tree entries.

    :param output: The raw ``git ls-tree -r -z`` output
    :return: The parsed entries, in the order Git emitted them
    """
    entries = []
    for record in output.split("\x00"):
        if not record:
            continue
        metadata, separator, path = record.partition("\t")
        fields = metadata.split(" ")
        if not separator or len(fields) != 3:
            raise CommandError(f"Unexpected git ls-tree record: {record!r}")
        mode, obj_type, sha = fields
        entries.append(GitTreeEntry(mode, obj_type, sha, path))
    return entries


class GitCLI(SubprocessOperator):
    command_name = "git"

    def _format_command_error(self, return_status: int, command: list[str]) -> str:
        return (
            f"Command failed, with exit status {return_status}: "
            f"{self.command_name} {' '.join(command)}{self._format_output_tail()}"
        )

    def stream_exec(self, command: list[str], cwd: str | Path | None = None) -> int:
        return_status = super().stream_exec(command, cwd=cwd)
        if return_status != 0:
            raise CommandError(self._format_command_error(return_status, command))
        return return_status

    def clone(self, src: str, destination_dir: str):
        self.stream_exec(["clone", "--bare", src, destination_dir])

    def config(self, config_option: str, config_value: str):
        self.stream_exec(["config", config_option, config_value])

    def ls_tree(self, branch_name: str, file_path: str) -> Iterator[str]:
        yield from self.iter_output(["ls-tree", "-r", branch_name, "--", file_path])

    def cat_file(self, branch_name: str, file_path: str) -> Iterator[str]:
        yield from self.iter_output(["cat-file", "-p", f"{branch_name}:{file_path}"])

    def ls_tree_entries(self, ref: str, path_prefix: str) -> list[GitTreeEntry]:
        """List the tree entries under a path in a Git ref.

        :param ref: The ref whose tree to read, such as ``origin/main``
        :param path_prefix: The repository-relative path to list
        :return: The entries recorded in the tree, in Git's order
        """
        if ref.startswith("-"):
            raise CommandError(f"Invalid ref: {ref}")

        command = ["ls-tree", "-r", "-z", ref, "--", path_prefix]
        try:
            with self.run(command) as process:
                return _parse_tree_entries(process.stdout)
        except subprocess.CalledProcessError as e:
            raise CommandError(self._format_command_error(e.returncode, command)) from e

    def read_blob(self, sha: str) -> bytes:
        """Read the raw content of a blob object.

        :param sha: The object name of the blob to read
        :return: The undecoded blob content, so binary files survive intact
        """
        if sha.startswith("-"):
            raise CommandError(f"Invalid object name: {sha}")

        command = ["cat-file", "blob", sha]
        try:
            with self.run(command, text=False) as process:
                return process.stdout
        except subprocess.CalledProcessError as e:
            raise CommandError(self._format_command_error(e.returncode, command)) from e

    def fetch(self, remote: str = "origin", refspec: str | None = None):
        _reject_leading_dash(remote, "remote")
        if refspec is not None:
            _reject_leading_dash(refspec, "refspec")
        args = ["fetch", "--", remote]
        if refspec is not None:
            args.append(refspec)
        self.stream_exec(args)

    def ref_exists(self, ref: str) -> bool:
        """Check whether a ref exists in the repository.

        :param ref: The ref to verify, such as ``refs/heads/main``
        :return: Whether the ref resolves
        """
        _reject_leading_dash(ref, "ref")
        command = ["show-ref", "--verify", "--quiet", "--", ref]
        try:
            with self.run(command):
                return True
        except subprocess.CalledProcessError as e:
            if e.returncode == 1:
                return False
            raise CommandError(self._format_command_error(e.returncode, command)) from e

    def is_ancestor(self, ancestor_ref: str, descendant_ref: str) -> bool:
        """Check whether one commit is an ancestor of another.

        :param ancestor_ref: The ancestor ref, such as ``refs/heads/main``
        :param descendant_ref: The descendant ref, such as ``refs/heads/feature``
        :return: Whether ``ancestor_ref`` is reachable from ``descendant_ref``
        """
        _reject_leading_dash(ancestor_ref, "ref")
        _reject_leading_dash(descendant_ref, "ref")
        command = ["merge-base", "--is-ancestor", "--", ancestor_ref, descendant_ref]
        try:
            with self.run(command):
                return True
        except subprocess.CalledProcessError as e:
            if e.returncode == 1:
                return False
            raise CommandError(self._format_command_error(e.returncode, command)) from e

    def merge_base(self, ref1: str, ref2: str, fork_point: bool = False) -> str:
        """Find the best common ancestor of two commits.

        :param ref1: The first ref, such as ``origin/main``
        :param ref2: The second ref, such as ``feature``
        :param fork_point: Account for reflog rewinding with ``--fork-point``
        :return: The common ancestor commit SHA
        """
        _reject_leading_dash(ref1, "ref")
        _reject_leading_dash(ref2, "ref")
        command = ["merge-base"]
        if fork_point:
            command.append("--fork-point")
        command.extend(["--", ref1, ref2])
        try:
            with self.run(command) as process:
                return process.stdout.strip()
        except subprocess.CalledProcessError as e:
            raise CommandError(self._format_command_error(e.returncode, command)) from e

    def current_branch_or_head(self, cwd: Path | None = None) -> str:
        """Return the checked-out branch name, or the HEAD commit SHA when detached.

        :param cwd: The directory to inspect, defaulting to the context directory
        :return: The branch name, or the commit SHA when HEAD is detached
        """
        branch = self._rev_parse(["--abbrev-ref", "HEAD"], cwd=cwd)
        if branch != "HEAD":
            return branch
        return self._rev_parse(["HEAD"], cwd=cwd)

    def remote(self) -> list[GitRemote]:
        remotes = []
        for line in self.iter_output(["remote", "-v"]):
            name, uri_ref = line.split("\t")
            uri, remote_type = uri_ref.split(" ", 1)
            remotes.append(GitRemote(name, uri, re.sub(TYPE_RE, r"\1", remote_type)))
        return remotes

    def add_worktree(self, name: str, base_ref: str):
        """Create a new worktree branch off base_ref"""
        # Use -- to separate flags from positional arguments to prevent argument injection
        self.stream_exec(["worktree", "add", "-b", name, "--", name, base_ref])

    def open_worktree(self, name: str, track_remote: str | None = None):
        """Create a new worktree from an existing branch

        When ``track_remote`` is set, the branch only exists on the remote, so it is
        created locally with ``--track`` from ``<track_remote>/<name>``.
        """
        if ".." in name or name.startswith("/") or name.startswith("-"):
            raise WorktreeNameError("Worktree name cannot contain '..' or start with '/' or '-'")
        if track_remote is not None:
            _reject_leading_dash(track_remote, "remote")
        # `git worktree add <path>` creates a new branch from HEAD. To use an
        # existing branch, the command is `git worktree add <path> <branch>`.
        # We pass `name` for both to check out the existing branch in a path with the same name.
        if track_remote is None:
            self.stream_exec(["worktree", "add", "--", name, name])
        else:
            self.stream_exec(
                ["worktree", "add", "--track", "-b", name, "--", name, f"{track_remote}/{name}"]
            )

    def remove_worktree(self, name: str, force: bool = False):
        args = ["worktree", "remove"]
        if force:
            args.append("--force")
        args.extend(["--", name])
        self.stream_exec(args)

    def list_worktrees(self) -> list[dict]:
        """List all worktrees and their associated branches"""
        worktrees = []
        current_worktree = None
        for line in self.iter_output(["worktree", "list", "--porcelain"]):
            if line.startswith("worktree "):
                current_worktree = {"path": line[9:], "branch": None, "is_bare": False}
                worktrees.append(current_worktree)
            elif line.startswith("branch ") and current_worktree:
                current_worktree["branch"] = line[7:]
            elif line == "bare" and current_worktree:
                current_worktree["is_bare"] = True
        return worktrees

    def delete_branch(self, name: str, force: bool = False):
        """Delete a local branch"""
        args = ["branch", "-d" if not force else "-D", "--", name]
        self.stream_exec(args)

    def delete_branch_if_head(self, name: str, expected_head: str):
        """Delete a local branch only if it still points to the expected commit."""
        self.stream_exec(["update-ref", "-d", f"{LOCAL_BRANCH_REF_PREFIX}{name}", expected_head])
        self._remove_branch_config(name)

    def _remove_branch_config(self, name: str):
        config_pattern = rf"^branch\.{re.escape(name)}\."
        try:
            with self.run(["config", "--get-regexp", config_pattern]):
                pass
        except subprocess.CalledProcessError as e:
            if e.returncode == 1:
                return
            raise CommandError(
                self._format_command_error(e.returncode, ["config", "--get-regexp", config_pattern])
            ) from e

        self.stream_exec(["config", "--remove-section", f"branch.{name}"])

    def get_branch_parent(self, branch: str) -> BranchParent:
        """Read the recorded stack parent and fork-point SHA for a branch.

        :param branch: The branch whose parent metadata to read
        :return: The parent branch name and parent commit SHA, each ``None`` when unset
        """
        _reject_leading_dash(branch, "branch")
        parent = self._get_config_value(f"branch.{branch}.treefort-parent")
        sha = self._get_config_value(f"branch.{branch}.treefort-parent-sha")
        return BranchParent(parent, sha)

    def set_branch_parent(self, branch: str, parent_branch: str, parent_sha: str):
        """Record the stack parent branch and fork-point SHA for a branch.

        :param branch: The branch to record the parent metadata on
        :param parent_branch: The parent branch name
        :param parent_sha: The fork-point commit SHA
        """
        _reject_leading_dash(branch, "branch")
        _reject_leading_dash(parent_branch, "branch")
        _reject_leading_dash(parent_sha, "SHA")
        self.stream_exec(["config", "--", f"branch.{branch}.treefort-parent", parent_branch])
        self.stream_exec(["config", "--", f"branch.{branch}.treefort-parent-sha", parent_sha])

    def _get_config_value(self, key: str) -> str | None:
        """Read a single Git config value, treating an unset key as ``None``."""
        command = ["config", "--get", "--", key]
        try:
            with self.run(command) as process:
                return process.stdout.strip() or None
        except subprocess.CalledProcessError as e:
            if e.returncode == 1:
                return None
            raise CommandError(self._format_command_error(e.returncode, command)) from e

    def fast_forward_branch(self, branch: str, target_ref: str) -> FastForwardStatus:
        """Fast-forward a local branch to a target ref without a network fetch.

        The update passes the previously read SHA to ``update-ref``, so a commit that moved
        the branch between the read and the write fails the update instead of losing commits.

        :param branch: The local branch to fast-forward
        :param target_ref: The ref to advance the branch to, such as ``FETCH_HEAD``
        :return: ``UPDATED`` when the branch moved, ``UP_TO_DATE`` when it already matched,
            ``DIVERGED`` when the target is not a descendant of the branch head
        """
        _reject_leading_dash(branch, "branch")
        _reject_leading_dash(target_ref, "ref")
        old_sha = self.get_branch_head(f"{LOCAL_BRANCH_REF_PREFIX}{branch}")
        target_sha = self.get_branch_head(target_ref)
        if old_sha == target_sha:
            return FastForwardStatus.UP_TO_DATE
        if not self.is_ancestor(old_sha, target_sha):
            return FastForwardStatus.DIVERGED
        self.stream_exec(["update-ref", f"{LOCAL_BRANCH_REF_PREFIX}{branch}", target_sha, old_sha])
        return FastForwardStatus.UPDATED

    def _rev_parse(self, args: list[str], cwd: Path | None = None) -> str:
        """Run ``git rev-parse`` and return its stripped output."""
        command = ["rev-parse", *args]
        try:
            with self.run(command, cwd=cwd) as process:
                return process.stdout.strip()
        except subprocess.CalledProcessError as e:
            raise CommandError(self._format_command_error(e.returncode, command)) from e

    def get_branch_head(self, branch_name: str) -> str:
        """Get the HEAD commit SHA of a given branch"""
        _reject_leading_dash(branch_name, "ref")
        return self._rev_parse([branch_name])
