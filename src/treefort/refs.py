"""Ref input parsing shared by the `create` and `checkout` commands."""

import re
from functools import cached_property

from treefort.errors import BranchInputError, RemoteNotFoundError, RemoteUsageError
from treefort.git import GitUri
from treefort.runtime import Runtime

URL_RE = re.compile(r"^https://github\.com/[a-z0-9-]+/[\w.-]+/pull/\d+$", re.IGNORECASE)
BRANCH_RE = re.compile(r"^(?!-)[\w./-]+$", re.IGNORECASE)


class CheckoutInput:
    """Branch or pull request input abstraction"""

    def __init__(self, runtime: Runtime, branch_or_pr: str, remote_name: str | None = None):
        self.runtime = runtime
        self.branch_or_pr = str(branch_or_pr)
        self.remote_name = remote_name

    def validate(self):
        if (
            not self.branch_or_pr.isdigit()
            and not URL_RE.match(self.branch_or_pr)
            and not BRANCH_RE.match(self.branch_or_pr)
        ):
            raise BranchInputError(
                "Couldn't parse input. Must be branch name, PR number or PR URL."
            )

        if self.remote_name is not None and (
            self.branch_or_pr.isdigit() or URL_RE.match(self.branch_or_pr)
        ):
            raise RemoteUsageError("Remote name isn't allowed with PR number or PR URL.")

    @cached_property
    def owner(self) -> str:
        """The Github owner of the repository"""
        config = self.runtime.context.get_config()
        config_url_prefix = f"{config.url.rstrip('/').lower()}/"
        if self.branch_or_pr.isdigit() or self.branch_or_pr.lower().startswith(config_url_prefix):
            return config.owner
        elif URL_RE.match(self.branch_or_pr):
            return GitUri(self.branch_or_pr).owner
        elif not self.remote_name:
            return config.owner

        remote = self.runtime.get_remote(name=self.remote_name)
        if not remote:
            raise RemoteNotFoundError("Couldn't find matching remote for --remote input")

        return remote.owner

    @cached_property
    def remote(self) -> str:
        """The local name of the remote to use"""
        if self.remote_name:
            return self.remote_name
        remote = self.runtime.get_remote(owner_name=self.owner)
        if not remote:
            raise RemoteNotFoundError("Couldn't find matching remote for PR")
        return remote.name

    @cached_property
    def pr_number(self) -> str | None:
        """The PR number, if applicable"""
        if self.branch_or_pr.isdigit():
            return self.branch_or_pr

        if URL_RE.match(self.branch_or_pr):
            _, pr_number = self.branch_or_pr.rsplit("/", 1)
            return pr_number

        return None

    @cached_property
    def pr_info(self) -> dict | None:
        """The PR status payload, or ``None`` when the input is not a PR"""
        if not self.pr_number:
            return None
        config = self.runtime.context.get_config()
        return self.runtime.gh.pr_status(self.pr_number, owner_repo=f"{self.owner}/{config.name}")

    @cached_property
    def worktree_name(self) -> str:
        """The name of the worktree to create"""
        if self.pr_number:
            return self.pr_info["headRefName"]

        return self.branch_or_pr
