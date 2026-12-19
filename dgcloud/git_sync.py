"""Publish the verified recovery tree to the worker's original GitHub repository."""

import os
import shlex
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import recovery, restore
from .git_access import _github_slug
from .recovery import _git

# GitHub's published Ed25519 host key. Never learn it from an untrusted connection.
HOST_KEY = "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"


def github_origin(repo):
    """Read the checkout URL without resolving URL rewrites."""
    value = (
        _git(repo, "config", "--local", "--default", "", "--get", "remote.origin.url")
        .decode()
        .strip()
    )
    return value if "github.com" in value.lower() else ""


def _transport(repo, slug, *args):
    """Use worker credentials or a forwarded agent, without persisting credentials."""
    env = {
        "GIT_ALLOW_PROTOCOL": "ssh:https",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/usr/bin/false",
        "GH_PROMPT_DISABLED": "1",
    }
    agent = Path.home() / "tools/dgcloud/save-agent"
    if not os.environ.get("SSH_AUTH_SOCK") and agent.is_socket():
        env["SSH_AUTH_SOCK"] = str(agent)
    with tempfile.NamedTemporaryFile(mode="w") as hosts:
        hosts.write(HOST_KEY + "\n")
        hosts.flush()
        env["GIT_SSH_COMMAND"] = (
            "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=6 "
            "-o UpdateHostKeys=no -o UserKnownHostsFile=" + shlex.quote(hosts.name)
        )
        key = Path.home() / ".ssh/dgcloud-save"
        if key.is_file():
            env["GIT_SSH_COMMAND"] += (
                " -o IdentitiesOnly=yes -o IdentityAgent=none -i "
                + shlex.quote(str(key))
            )
        url = f"git@github.com:{slug}.git"
        options = []
        if (
            not key.is_file()
            and not (env.get("SSH_AUTH_SOCK") or os.environ.get("SSH_AUTH_SOCK"))
            and shutil.which("gh")
        ):
            options = [
                "-c",
                "credential.helper=",
                "-c",
                "credential.helper=!gh auth git-credential",
            ]
            url = f"https://github.com/{slug}.git"
        resolved = _git(repo, *options, "ls-remote", "--get-url", url, env=env)
        if resolved.decode().strip() != url:
            raise ValueError("GitHub URL rewrite refused")
        return _git(repo, *options, *args[:-1], url, args[-1], env=env)


def verified_refs(repo, repository, launch_branch):
    """Read live ref tips from the original GitHub repository, without fetching."""
    sync = Sync()
    sync.target(repo, repository, launch_branch)
    if not sync.slug:
        return {}
    refs = {}
    for line in (
        _transport(repo, sync.slug, "ls-remote", "--refs", "refs/*")
        .decode()
        .splitlines()
    ):
        oid, ref = line.split("\t", 1)
        if not recovery.OID.fullmatch(oid) or ref in refs:
            raise ValueError("Unexpected GitHub ref advertisement")
        if ref.startswith(("refs/heads/", "refs/tags/")):
            refs[ref] = oid
    return refs


def publish(repo, slug, branch, commit):
    """Push one immutable object without force, then verify the exact remote tip."""
    ref = "refs/heads/" + branch
    try:
        _transport(
            repo,
            slug,
            "push",
            "--no-follow-tags",
            "--recurse-submodules=no",
            f"{commit}:{ref}",
        )
        remote = _transport(repo, slug, "ls-remote", "--refs", ref)
    except ValueError as exc:
        raise RuntimeError(
            "GitHub push or verification failed. Check GitHub access and branch divergence."
        ) from exc
    if remote != f"{commit}\t{ref}\n".encode():
        raise RuntimeError(
            "GitHub branch changed during save. Check the remote before retrying."
        )
    _git(repo, "update-ref", "refs/remotes/origin/" + branch, commit)


@dataclass
class Sync:
    """Carry one exact archive tree across the upload and Git publication steps."""

    slug: str = ""
    branch: str = ""
    parent: str = ""
    commit: str = ""
    tree: str = ""
    error: str = ""

    def target(self, repo, repository, launch_branch):
        origin = github_origin(repo)
        self.slug = _github_slug(origin) or ""
        if not self.slug:
            if origin:
                raise ValueError("Use a credential-free GitHub origin")
            return
        if (
            repository
            and restore.repository_id(origin, repo.name, launch_branch) != repository
        ):
            raise ValueError("GitHub origin differs from the launch repository")

    def prepare(self, repo, archive, info, repository, launch_branch, dry_run):
        self.target(repo, repository, launch_branch)
        if not self.slug:
            return
        self.branch, self.parent = info["branch"], info["head"]
        if info.get("skipped", 0) != 0 or dry_run:
            return
        gitdir = repo / ".git"
        if any(
            (gitdir / name).exists()
            for name in (
                "MERGE_HEAD",
                "CHERRY_PICK_HEAD",
                "REVERT_HEAD",
                "rebase-merge",
                "rebase-apply",
                "sequencer",
            )
        ):
            raise ValueError("Finish the current Git operation before syncing")
        # Reuse the exact validated patch, pointer and untracked-file selection.
        _, _, self.tree, _ = recovery._replay(
            repo, archive, info["base"], isolated=False, checkout=False
        )
        changes = recovery._changes(repo, self.parent, self.tree)
        if not changes:
            if _git(repo, "diff", "--cached", "--name-only") or _git(
                repo, "diff", "--name-only"
            ):
                raise ValueError(
                    "Staged and working edits cancel out. Resolve the index before syncing."
                )
            self.commit = self.parent
            return
        for name in changes:
            if recovery.PRIVATE_NAME.search(name) or Path(name).name in {
                ".env",
                ".netrc",
                ".git-credentials",
            }:
                raise ValueError("Potential credential path in Git changes")
        added = _git(repo, *recovery.PATCH, "-U0", self.parent, self.tree, "--")
        if any(
            recovery.PRIVATE_DATA.search(line[1:])
            for line in added.splitlines()
            if line.startswith(b"+")
        ):
            raise ValueError("Potential credential in Git changes")
        self.commit = (
            _git(
                repo,
                "commit-tree",
                self.tree,
                "-p",
                self.parent,
                "-m",
                "Save project work with dgcloud",
            )
            .decode()
            .strip()
        )

    def install(self, repo, captured):
        """Advance only the captured branch and index. Leave working files alone."""
        if self.commit == self.parent:
            return
        lock = repo / ".git/index.lock"
        with lock.open("xb") as stream:
            try:
                if recovery.state(repo) != captured[0]:
                    raise ValueError(
                        "Git changes during save. Retry to include the latest edits."
                    )
                with tempfile.TemporaryDirectory(dir=repo / ".git") as tmp:
                    index = Path(tmp) / "index"
                    _git(
                        repo, "read-tree", self.tree, env={"GIT_INDEX_FILE": str(index)}
                    )
                    stream.write(index.read_bytes())
                    stream.flush()
                _git(
                    repo,
                    "update-ref",
                    "-m",
                    "vp save",
                    "refs/heads/" + self.branch,
                    self.commit,
                    self.parent,
                )
                os.replace(lock, repo / ".git/index")
            except BaseException:
                lock.unlink(missing_ok=True)
                raise
