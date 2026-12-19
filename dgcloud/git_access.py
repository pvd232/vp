"""Read checkout and remote diagnostics without changing Git or GitHub settings."""

import os
import re
import shlex
import subprocess
from pathlib import Path

from .worker import PROJECT_NAME, credential_free_remote


def _probe(repo, *args, missing_ok=False):
    """Return trimmed stdout or a safe failure reason, withholding command stderr."""
    env = dict(
        os.environ,
        GIT_TERMINAL_PROMPT="0",
        GH_PROMPT_DISABLED="1",
        GIT_OPTIONAL_LOCKS="0",
        GCM_INTERACTIVE="never",
        GIT_ALLOW_PROTOCOL="https:ssh",
        GIT_NO_LAZY_FETCH="1",
        GIT_ASKPASS="/usr/bin/false",
        SSH_ASKPASS_REQUIRE="never",
        GIT_SSH_COMMAND="ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o UpdateHostKeys=no",
    )
    try:
        result = subprocess.run(
            args,
            check=False,
            cwd=repo,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        return None, f"{args[0]} timed out"
    except FileNotFoundError:
        return None, f"{args[0]} unavailable"
    except OSError:
        return None, f"Cannot run {args[0]}"
    if missing_ok and result.returncode == 1:
        # These read-only Git probes use 1 for an absent key or reference.
        return "", ""
    if result.returncode:
        return None, f"{args[0]} check failed"
    return result.stdout.strip(), ""


def _github_slug(url):
    """Map a single credential-free GitHub remote to its repository API path."""
    match = re.fullmatch(
        r"(?:git@github\.com:|ssh://git@github\.com(?::22)?/|https://github\.com(?::443)?/)"
        r"([a-z0-9-]+/[a-z0-9_.-]+)",
        credential_free_remote(url or ""),
        re.IGNORECASE | re.ASCII,
    )
    if match:
        slug = match[1].removesuffix(".git")
        if slug.split("/")[1] not in {"", ".", ".."}:
            return slug
    return None


def github_project(name):
    """Resolve an exact short name against the active GitHub account before disk."""
    if not re.fullmatch(PROJECT_NAME, name):
        return name
    api = ("gh", "api", "--hostname", "github.com")
    login, reason = _probe(None, *api, "user", "--jq", ".login")
    if not login:
        if reason == "gh unavailable":
            return name
        # A network error must never change the source of a launch.
        configured, _ = _probe(
            None, "gh", "config", "get", "user", "--host", "github.com"
        )
        if reason == "gh check failed" and not configured:
            return name
        raise ValueError(
            f"GitHub lookup failed for {name}. Check gh auth status or use a checkout path."
        )

    owned = f"{login}/{name}".casefold()
    slug, _ = _probe(None, *api, f"repos/{login}/{name}", "--jq", ".full_name")
    if not slug or slug.casefold() != owned:
        repos, reason = _probe(
            None, *api, "--paginate", "user/repos?per_page=100", "--jq", ".[].full_name"
        )
        if reason:
            raise ValueError(
                f"GitHub lookup failed for {name}. Supply a repository URL or checkout path."
            )
        matches = {
            repo.casefold(): repo
            for repo in repos.splitlines()
            if repo.partition("/")[2].casefold() == name.casefold()
        }
        if not matches:
            return name
        if len(matches) > 1 and owned not in matches:
            choices = ", ".join(matches[k] for k in sorted(matches))
            raise ValueError(
                f"Several GitHub repositories match: {choices}. Supply a full repository URL."
            )
        slug = matches.get(owned) or next(iter(matches.values()))
    if not re.fullmatch(r"[A-Za-z0-9-]+/" + PROJECT_NAME, slug):
        raise ValueError("Unexpected GitHub repository name")
    protocol, _ = _probe(
        None, "gh", "config", "get", "git_protocol", "--host", "github.com"
    )
    prefix = "git@github.com:" if protocol == "ssh" else "https://github.com/"
    return f"{prefix}{slug}.git"


def _worker_probe(repo, slug, branch, target, push, add):
    """Check the exact save credential on its authenticated launch checkout."""
    from . import git_sync, lifecycle, metadata, peers

    worker = lifecycle.local_name()
    if not worker:
        return False
    try:
        if repo.resolve() != peers.root():
            return False
        if metadata.read("instance/name")[0] != worker:
            raise ValueError("Worker identity changed")
        launch_repo = metadata.read("instance/attributes/allocate-repository")[0]
        launch_branch = (Path.home() / "tools/dgcloud/launch-branch").read_text().strip()
        if not launch_repo or not launch_branch:
            raise ValueError("Missing launch repository identity")
        sync = git_sync.Sync()
        sync.target(repo, launch_repo, launch_branch)
        if sync.slug != slug:
            raise ValueError("GitHub launch origin differs")
        git_sync._transport(repo, slug, "ls-remote", "--refs", "refs/heads/*")
    except (OSError, ValueError, subprocess.SubprocessError):
        add("read", "error", "Worker save transport could not verify the launch origin",
            "Run vp doctor git on the launch checkout.")
        if push:
            add("push", "error", "Worker push access unverified", "Run vp doctor git --push.")
        return True
    add("read", "ok", "Launch repository readable using the worker save transport")
    add("github", "ok", "Worker save identity verified for the launch repository")
    if push:
        if target != slug or not branch:
            add("push", "error", "Expected the launch origin and a named branch",
                "Check git remote -v and git branch --show-current.")
        else:
            try:
                git_sync._transport(
                    repo, slug, "push", "--dry-run", "--no-follow-tags",
                    "--recurse-submodules=no", "HEAD:refs/heads/" + branch
                )
            except (OSError, ValueError, subprocess.SubprocessError):
                add("push", "error", "Worker dry-run push failed; check branch and save access",
                    "Run vp save --plan and review the launch branch.")
            else:
                add("push", "ok", "Worker dry-run push succeeded for the launch repository")
    return True


def inspect(repo: Path, *, push=False, github_account=None) -> list[dict]:
    """Report local snapshot readiness and optionally require verified GitHub push rights."""
    checks = []

    def add(name, status, detail, fix=""):
        """Append one diagnostic with a suggested command for any issue."""
        checks.append({"name": name, "status": status, "detail": detail, "fix": fix})

    def git(*args, missing_ok=False):
        """Run a read-only Git query in the selected checkout."""
        return _probe(repo, "git", *args, missing_ok=missing_ok)

    inside, reason = git("rev-parse", "--is-inside-work-tree")
    if inside != "true":
        add("repository", "error", reason or "Expected a Git worktree", "git status")
        return checks
    add("repository", "ok", "Git worktree detected")
    missing = []
    for key in ("user.name", "user.email"):
        value, reason = git("config", "--get", key, missing_ok=True)
        if reason:
            break
        if not value:
            missing.append(key)
    if reason:
        add("identity", "warning", reason, f"git config --get {key}")
    elif missing:
        add(
            "identity",
            "warning",
            "Missing Git settings: " + ", ".join(missing),
            "git config --local --edit",
        )
    else:
        add("identity", "ok", "Git name and email configured")

    branch, reason = git("symbolic-ref", "--quiet", "--short", "HEAD", missing_ok=True)
    if branch:
        add("branch", "ok", branch)
    elif reason:
        add("branch", "warning", reason, "git branch --show-current")
    else:
        add(
            "branch",
            "warning",
            "Select a branch with --branch when launching from detached HEAD",
            "git branch --list",
        )
    commit, reason = git(
        "rev-parse", "--verify", "--quiet", "HEAD^{commit}", missing_ok=True
    )
    if commit:
        add("commit", "ok", commit)
    else:
        add(
            "commit",
            "error",
            reason or "No readable HEAD commit",
            "git status" if reason else "git commit",
        )
    shallow, reason = git("rev-parse", "--is-shallow-repository")
    if shallow == "true":
        add(
            "history",
            "error",
            "Worker bundles require a full checkout",
            "git fetch --unshallow",
        )
    elif shallow != "false":
        add(
            "history",
            "warning",
            reason or "Could not verify checkout history",
            "git rev-parse --is-shallow-repository",
        )
    changes, reason = git("status", "--porcelain=v1", "-z", "--untracked-files=normal")
    if changes is None:
        add("worktree", "warning", reason, "git status")
    elif changes:
        add(
            "worktree",
            "warning",
            "Local changes detected. Snapshots include only committed files. "
            "Staged, unstaged and untracked changes stay local.",
            "git status --short",
        )
    else:
        add("worktree", "ok", "Clean worktree")

    remotes, reason = git("remote")
    names = (remotes or "").splitlines()
    if "origin" not in names:
        if remotes is None:
            add("remote", "warning", reason, "git remote")
        else:
            add("remote", "ok", "Local Git bundle. No origin configured.")
        if push and remotes is None:
            add("push", "error", reason, "vp doctor git --push")
        elif push:
            add(
                "push",
                "error",
                "Push verification requires a GitHub origin",
                "git remote add origin git@github.com:OWNER/REPOSITORY.git",
            )
        return checks

    url, reason = git("remote", "get-url", "--", "origin")
    slug = _github_slug(url)
    if credential_free_remote(url or ""):
        add("remote", "ok", f"origin ({slug})" if slug else "origin")
        if slug:
            from . import lifecycle

            if lifecycle.local_name():
                target = (
                    _github_slug(
                        git("remote", "get-url", "--push", "--all", "--", "origin")[0]
                    )
                    if push else None
                )
                if _worker_probe(repo, slug, branch, target, push, add):
                    return checks
        refs, reason = git(
            "-c",
            "credential.interactive=false",
            "-c",
            "credential.helper=",
            "ls-remote",
            "--",
            "origin",
            "HEAD",
        )
        if refs is None:
            add(
                "read",
                "warning",
                f"Remote read failed ({reason}). Local bundles remain available.",
                "git ls-remote -- origin HEAD",
            )
        else:
            add("read", "ok", "Remote readable")
    else:
        add(
            "remote",
            "warning",
            reason
            or "Use an SSH or HTTPS origin without embedded credentials. Local bundles remain available.",
            "vp doctor git"
            if reason
            else "git remote set-url origin REPOSITORY_URL",
        )

    target = None
    if push:
        urls, reason = git("remote", "get-url", "--push", "--all", "--", "origin")
        target = _github_slug(urls)
        if reason:
            add("push", "error", reason, "vp doctor git --push")
        elif not target:
            add(
                "push",
                "error",
                "Verification requires one credential-free GitHub.com push URL for origin",
                "git remote set-url --push origin git@github.com:OWNER/REPOSITORY.git",
            )
    if not (slug or target):
        return checks

    login, reason = _probe(
        repo, "gh", "api", "--hostname", "github.com", "user", "--jq", ".login"
    )
    auth_fix = "gh auth status --hostname github.com"
    verified = bool(login) and (
        not github_account or login.casefold() == github_account.casefold()
    )
    if not login:
        add("github", "warning", reason or "GitHub login unavailable", auth_fix)
    elif not verified:
        auth_fix = "gh auth switch --hostname github.com --user " + shlex.quote(
            github_account
        )
        add(
            "github",
            "warning",
            "Active GitHub account differs from requested account",
            auth_fix,
        )
    else:
        add("github", "ok", "GitHub authentication verified")
    if push and target:
        if not verified:
            add(
                "push",
                "error",
                reason or "GitHub account verification required",
                auth_fix,
            )
        else:
            endpoint = f"repos/{target}"
            allowed, reason = _probe(
                repo,
                "gh",
                "api",
                "--hostname",
                "github.com",
                endpoint,
                "--jq",
                ".permissions.push",
            )
            if allowed == "true":
                add("push", "ok", f"GitHub reports push permission for {target}")
            else:
                add(
                    "push",
                    "error",
                    reason or f"Push permission unconfirmed for {target}",
                    f"gh api --hostname github.com {endpoint} --jq .permissions",
                )
    return checks
