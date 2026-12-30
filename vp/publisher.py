"""Publish a private worker's immutable recovery from an internet-connected launcher."""

import base64
import os
import re
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import quote, urlencode

from . import buckets, git_sync, onboarding, ownership, project, recovery, restore
from .git_access import _github_slug
from .recovery import _git


def _launcher(cloud):
    if (
        cloud.account == cloud.service_account
        or (Path.home() / "tools/vp/private-project").exists()
    ):
        raise RuntimeError("Run vp save pending on the launch computer")


def _github(repo, slug, *args):
    """Authenticate even the first read. Never consult SSH, netrc or Git helpers."""
    config = os.environ.get("GH_CONFIG_DIR") or Path.home() / ".config/gh"
    auth = subprocess.run(
        ["gh", "auth", "token", "--hostname", "github.com"],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(Path.home()),
            "GH_CONFIG_DIR": str(config),
            "GH_PROMPT_DISABLED": "1",
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=15,
        check=False,
    )
    token = auth.stdout.strip()
    if auth.returncode or not token:
        raise RuntimeError("Sign in to GitHub with gh in the launcher profile")
    basic = base64.b64encode(b"x-access-token:" + token).decode()
    env = {
        "HOME": str(repo),
        "SSH_AUTH_SOCK": "",
        "GIT_ALLOW_PROTOCOL": "https",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/usr/bin/false",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
        "GIT_CONFIG_VALUE_0": "Authorization: Basic " + basic,
    }
    return _git(
        repo,
        "-c",
        "credential.helper=",
        "-c",
        "http.followRedirects=false",
        *args[:-1],
        f"https://github.com/{slug}.git",
        args[-1],
        env=env,
    )


def _scope(cloud, bucket, slug, branch):
    _launcher(cloud)
    if not buckets.valid_bucket_name(bucket):
        raise ValueError("Invalid recovery bucket")
    url = f"{project.STORAGE}/{bucket}"
    project.verify_bucket(bucket, cloud.call(url), project.project_number(cloud))
    repository = restore.repository_id(f"git@github.com:{slug}.git", "", branch)
    return url, restore.prefix(ownership.owner_id(cloud), repository)


def _pending(cloud, url, scope):
    """Enumerate only this principal and branch, including expired workers."""
    query = {"prefix": scope, "fields": "nextPageToken,items(name,metadata)"}
    while True:
        page = cloud.call(f"{url}/o?{urlencode(query)}")
        for item in page.get("items", []):
            key = item["name"]
            if (
                key.startswith(scope)
                and restore._OBJECT.fullmatch(key[len(scope) :])
                and (item.get("metadata") or {}).get("vp-publish") == "pending"
            ):
                yield key
        if not (token := page.get("nextPageToken")):
            return
        query["pageToken"] = token


def _local_base(repo, checkout, slug, base):
    """Reuse the matching launcher history, including a local-only launch commit."""
    if not checkout or _github_slug(git_sync.github_origin(checkout)) != slug:
        return False
    try:
        _git(checkout, "merge-base", "--is-ancestor", base, "HEAD")
    except ValueError:
        return False
    objects = _git(
        checkout, "rev-parse", "--path-format=absolute", "--git-path", "objects"
    )
    if len(objects.splitlines()) != 1:
        return False
    (repo / ".git/objects/info").mkdir(exist_ok=True)
    (repo / ".git/objects/info/alternates").write_bytes(objects)
    return True


def _reconstruct(repo, archive, slug, branch, base, commit, raw, checkout):
    """Never check out worker files or execute Git with worker configuration."""
    _git(repo, "init", "-q", "--template=")
    ref = "refs/heads/" + branch
    _git(repo, "check-ref-format", ref)
    _git(repo, "symbolic-ref", "HEAD", ref)
    if not _local_base(repo, checkout, slug, base):
        _github(repo, slug, "fetch", "--no-tags", "--no-recurse-submodules", base)
    _git(repo, "update-ref", ref, base)
    info, staged, tree, _ = recovery._replay(
        repo, archive, base, isolated=False, checkout=False
    )
    if info["base"] != base or info.get("skipped", 0) != 0:
        raise ValueError("Incomplete or mismatched recovery")
    if not git_sync.publishable_changes(repo, info["head"], tree):
        if raw or staged != tree or info["head"] != commit:
            raise ValueError("Saved GitHub head differs from recovery")
        return
    data = base64.b64decode(raw, altchars=b"-_", validate=True)
    oid = (
        _git(repo, "hash-object", "-w", "-t", "commit", "--stdin", data=data)
        .decode()
        .strip()
    )
    parents = _git(repo, "rev-list", "-1", "--parents", oid).decode().split()
    actual = _git(repo, "rev-parse", oid + "^{tree}").decode().strip()
    if oid != commit or parents != [commit, info["head"]] or actual != tree:
        raise ValueError("Saved GitHub commit differs from verified recovery")


def _already_published(repo, slug, branch, commit):
    """Prove containment on this exact branch before retiring an older save."""
    ref = "refs/heads/" + branch
    remote = _github(repo, slug, "ls-remote", "--refs", ref)
    if not remote:
        return False
    tip = remote.partition(b"\t")[0].decode("ascii")
    if not recovery.OID.fullmatch(tip) or remote != f"{tip}\t{ref}\n".encode():
        raise RuntimeError("GitHub branch changed during save")
    if tip == commit:
        return True
    try:
        # The ordinary fast-forward needs no additional history.
        _git(repo, "merge-base", "--is-ancestor", tip, commit)
    except ValueError:
        _github(repo, slug, "fetch", "--no-tags", "--no-recurse-submodules", ref)
        if _git(repo, "rev-parse", "FETCH_HEAD").strip() != tip.encode():
            raise RuntimeError("GitHub branch changed during save")
        try:
            _git(repo, "merge-base", "--is-ancestor", commit, tip)
        except ValueError as exc:
            raise RuntimeError(
                "Cannot verify saved commit on divergent GitHub branch"
            ) from exc
        if _github(repo, slug, "ls-remote", "--refs", ref) != remote:
            raise RuntimeError("GitHub branch changed during save")
        return True
    return False


def _publish(
    cloud,
    bucket,
    url,
    scope,
    key,
    slug,
    branch,
    checkout,
    *,
    worker=None,
    expected=None,
):
    match = restore._OBJECT.fullmatch(key.removeprefix(scope))
    if not key.startswith(scope) or not match or worker and match["worker"] != worker:
        raise ValueError("Wrong worker or recovery scope")
    endpoint = f"{url}/o/{quote(key, safe='')}"
    item = cloud.call(endpoint)
    meta = item.get("metadata") or {}
    commit = meta.get("vp-head", "")
    generation = str(item.get("generation", ""))
    version = str(item.get("metageneration", ""))
    if (
        item.get("name") != key
        or meta.get("vp-publish") != "pending"
        or not recovery.OID.fullmatch(commit)
        or expected
        and expected != commit
        or not re.fullmatch("[0-9]+", version)
    ):
        raise ValueError("Missing or mismatched pending GitHub save")
    row = {
        "id": restore.recovery_id(key),
        "uri": f"gs://{bucket}/{key}",
        "generation": generation,
        "size": int(item.get("size", 0)),
        "sha": match["sha"],
    }
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        archive = restore._download(cloud, row, directory)
        repo = directory / "verified"
        repo.mkdir()
        _reconstruct(
            repo,
            archive,
            slug,
            branch,
            match["base"],
            commit,
            meta.get("vp-commit", ""),
            checkout,
        )
        included = _already_published(repo, slug, branch, commit)
        if not included:
            git_sync.publish(repo, slug, branch, commit, transport=_github)
    # Only acknowledge the exact object and metadata version just verified.
    ack = cloud.call(
        f"{endpoint}?ifGenerationMatch={generation}&ifMetagenerationMatch={version}",
        "PATCH",
        {"metadata": {"vp-publish": "verified"}},
    )
    if (
        ack.get("name") != key
        or str(ack.get("generation")) != generation
        or (ack.get("metadata") or {}).get("vp-publish") != "verified"
    ):
        raise RuntimeError("Could not verify GitHub acknowledgement in GCS")
    outcome = "already published" if included else "pushed"
    return f"GitHub {branch} {commit[:7]} {outcome}"


def finish(cloud, record, message):
    """Bind the SSH receipt to the launch lease before using launcher credentials."""
    parts = message.split(" · ")
    pending = [part for part in parts if part.startswith("GitHub pending ")]
    if len(pending) != 1:
        raise ValueError("Expected one pending GitHub save")
    ident, slug, branch, commit, key = (
        pending[0].removeprefix("GitHub pending ").split()
    )
    origin = f"git@github.com:{slug}.git"
    if (
        _github_slug(origin) != slug
        or not record.get("branch")
        or restore.repository_id(origin, "", record["branch"])
        != record.get("repository_id")
        or (
            branch == record["branch"]
            and key.split("/")[-2:-1] != [record.get("revision")]
        )
        or restore.recovery_id(key) != ident
        or parts[:2] != ["saved", ident]
    ):
        raise ValueError("GitHub save differs from the launch repository or Save ID")
    (bucket,) = [part[5:] for part in parts if part.startswith("gs://")]
    url, scope = _scope(cloud, bucket, slug, branch)
    parts[parts.index(pending[0])] = _publish(
        cloud,
        bucket,
        url,
        scope,
        key,
        slug,
        branch,
        onboarding.repository(),
        worker=record["name"],
        expected=commit,
    )
    return " · ".join(parts)


def run(cloud, repo, selector=None):
    """List or explicitly retry a private save without needing the worker or lease."""
    _launcher(cloud)
    if not repo or not (slug := _github_slug(git_sync.github_origin(repo))):
        raise ValueError("Run vp save pending in the original GitHub checkout")
    branch = recovery._branch(repo)
    bucket = buckets.checkout(cloud, repo)
    url, scope = _scope(cloud, bucket, slug, branch)
    keys = sorted(
        _pending(cloud, url, scope), key=lambda key: Path(key).name, reverse=True
    )
    if selector is None:
        if not keys:
            print(f"No pending GitHub saves for {branch}")
        for key in keys:
            worker = restore._OBJECT.fullmatch(key[len(scope) :])["worker"]
            print(f"{restore.recovery_id(key)}  {branch}  {worker}  GitHub pending")
        return
    matches = [key for key in keys if restore.recovery_id(key) == selector]
    if len(matches) != 1:
        raise ValueError("Choose a unique Save ID from vp save pending")
    print(_publish(cloud, bucket, url, scope, matches[0], slug, branch, repo))
