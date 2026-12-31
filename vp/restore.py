"""Discover and verify a private project save before applying it locally or at launch."""

import datetime as dt
import hashlib
import json
import re
import subprocess
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from . import buckets, cache_transport, environment, ownership, project, recovery

_ID = r"[0-9a-f]{32}"
_REVISION = r"[0-9a-f]{40}(?:[0-9a-f]{24})?"
_OBJECT = re.compile(
    rf"(?P<base>{_REVISION})/(?P<stamp>[0-9]{{19}})-"
    r"(?P<worker>[a-z][a-z0-9-]{0,62})-(?P<sha>[0-9a-f]{64})\.tar\.gz"
)
_MAX_BYTES = 128 * 1024**2


def repository_id(origin, name, branch):
    """Unify equivalent SSH and HTTPS remotes without exposing repository names."""
    if origin:
        url = urlsplit(re.sub(r"^git@([^:]+):", r"ssh://git@\1/", origin))
        host = (url.hostname or "").lower()
        path = url.path.removesuffix(".git")
        if host == "github.com":
            path = path.lower()
        port = url.port
        if port == {"https": 443, "ssh": 22}.get(url.scheme):
            port = None
        identity = [host, port, path]
    else:
        identity = ["local", name]
    return hashlib.sha256(json.dumps([identity, branch]).encode()).hexdigest()[:32]


def prefix(owner, repository, revision=""):
    """Limit enumeration to one cloud principal and one repository branch."""
    if not all(re.fullmatch(_ID, value) for value in (owner, repository)):
        raise ValueError("Invalid recovery scope")
    if revision and not re.fullmatch(_REVISION, revision):
        raise ValueError("Invalid recovery revision")
    return f"vp/recovery/{owner}/{repository}/" + (revision + "/" if revision else "")


def counts(info):
    """Describe save and restore results in the same units."""
    changes, pointers = info["changes"], info["pointers"]
    text = (
        f"{changes} tracked change{'s' if changes != 1 else ''} · "
        f"{pointers} VIPER pointer{'s' if pointers != 1 else ''}"
    )
    if new := info.get("untracked"):
        text += f" · {new} untracked file{'s' if new != 1 else ''}"
    skipped = info.get("skipped", 0)
    if skipped is None:
        text += " · untracked files unavailable"
    elif skipped:
        text += f" · {skipped} untracked file{'s' if skipped != 1 else ''} skipped"
    return text


def _digest(path):
    with path.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def object_key(owner, repository, revision, vm, archive):
    """Bind the immutable object name to the complete compressed payload."""
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", vm) or not revision:
        raise ValueError("Invalid recovery source")
    if archive.stat().st_size > _MAX_BYTES:
        raise ValueError("Recovery archive exceeds 128 MiB")
    return (
        prefix(owner, repository, revision)
        + f"{time.time_ns()}-{vm}-{_digest(archive)}.tar.gz"
    )


def recovery_id(key):
    """Give each save a stable short ID, including repeat saves of the same bytes."""
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def discover(cloud, source, *, all_revisions=False):
    """Return newest saves first, with the generation needed for an exact read."""
    bucket = buckets.select(cloud, source.bucket) if source else buckets.default(cloud)
    return _rows(cloud, bucket, source, all_revisions)


def _rows(cloud, bucket, source, all_revisions):
    number = project.project_number(cloud)
    url = f"{project.STORAGE}/{bucket}"
    project.verify_bucket(bucket, cloud.call(url), number)
    owner = ownership.owner_id(cloud)
    scope = (
        prefix(owner, repository_id(source.origin, source.name, source.branch))
        if source
        else f"vp/recovery/{owner}/"
    )
    query = {
        "prefix": scope,
        "fields": "nextPageToken,items(name,generation,size,metadata)",
    }
    rows = []
    while True:
        page = cloud.call(f"{url}/o?{urlencode(query)}")
        for item in page.get("items", []):
            key = item["name"]
            if not key.startswith(query["prefix"]):
                continue
            suffix = key[len(scope) :]
            if not source:
                repository, _, suffix = suffix.partition("/")
                if not re.fullmatch(_ID, repository):
                    continue
            match = _OBJECT.fullmatch(suffix)
            if not match:
                continue
            compatible = bool(
                source
                and source.revision
                in (match["base"], (item.get("metadata") or {}).get("vp-head"))
            )
            if not all_revisions and not compatible:
                continue
            stamp = match["stamp"]
            rows.append(
                {
                    "id": recovery_id(key),
                    "base": match["base"],
                    "compatible": compatible,
                    "worker": match["worker"],
                    "saved": dt.datetime.fromtimestamp(
                        int(stamp[:10]), dt.UTC
                    ).isoformat(),
                    "uri": f"gs://{bucket}/{key}",
                    "generation": str(item["generation"]),
                    "size": int(item["size"]),
                    "sha": match["sha"],
                    "stamp": stamp,
                }
            )
        token = page.get("nextPageToken")
        if not token:
            return sorted(rows, key=lambda row: row["stamp"], reverse=True)
        query["pageToken"] = token


def _select(cloud, source, selector):
    if selector != "latest" and not re.fullmatch("[0-9a-f]{12}", selector):
        raise ValueError("Choose a save ID from vp restore list.")
    rows = discover(cloud, source)
    if selector != "latest":
        rows = [row for row in rows if row["id"] == selector]
    if not rows:
        raise ValueError(
            f"No matching save for {source.branch} at {source.revision[:12]}. "
            "Run vp restore list to check revisions."
        )
    if len(rows) > 1 and (selector != "latest" or rows[0]["stamp"] == rows[1]["stamp"]):
        raise ValueError(
            "Ambiguous save. Check vp restore list and specify a unique ID."
        )
    return rows[0]


def _download(cloud, row, directory):
    if not (
        0 < row["size"] <= _MAX_BYTES and re.fullmatch(r"[0-9]+", row["generation"])
    ):
        raise ValueError("Invalid recovery object size or generation")
    archive = directory / "recovery.tar.gz"
    result = subprocess.run(
        [
            "gcloud",
            "storage",
            "cp",
            "--quiet",
            f"--project={cloud.project}",
            f"--account={cloud.account}",
            row["uri"] + "#" + row["generation"],
            archive,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=120,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Could not download save {row['id']}. Run vp doctor viper.")
    if archive.stat().st_size != row["size"] or _digest(archive) != row["sha"]:
        raise ValueError(f"Save {row['id']} failed integrity verification")
    return archive


def prepare(cloud, source, selector):
    """Select a save without transferring its contents through the launcher."""
    row = _select(cloud, source, selector)
    bucket, key = row["uri"].removeprefix("gs://").split("/", 1)
    descriptor = {
        "bucket": bucket,
        "object": key,
        "generation": row["generation"],
        "size": row["size"],
        "sha256": row["sha"],
    }
    _validate(descriptor)
    return replace(source, recovery=descriptor), {
        key: row[key] for key in ("id", "base", "uri")
    }


def _validate(desc):
    if (
        not environment.valid_bucket_name(desc["bucket"])
        or not re.fullmatch(
            rf"vp/recovery/{_ID}/{_ID}/" + _OBJECT.pattern, desc["object"]
        )
        or not re.fullmatch("[1-9][0-9]{0,18}", desc["generation"])
        or type(desc["size"]) is not int
        or not 0 < desc["size"] <= _MAX_BYTES
        or not desc["object"].endswith("-" + desc["sha256"] + ".tar.gz")
    ):
        raise ValueError("Invalid recovery descriptor")


def on_worker(desc, revision):
    """Replay user changes only after checking dependencies and VIPER settings."""
    _validate(desc)
    repo = Path.cwd()
    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory) / "recovery.tar.gz"
        with cache_transport.download(desc) as stream, archive.open("xb") as out:
            while block := stream.read(1024 * 1024):
                if out.tell() + len(block) > desc["size"]:
                    raise ValueError("Oversized recovery archive")
                out.write(block)
        if archive.stat().st_size != desc["size"] or _digest(archive) != desc["sha256"]:
            raise ValueError("Recovery archive failed integrity verification")
        info = recovery.apply(
            repo,
            archive,
            revision,
            dry_run=True,
            compare_paths=(*recovery.MANIFESTS, "lean", "viper.toml"),
        )
        if not info["inputs_unchanged"]:
            raise ValueError(
                "Save changes runtime inputs. Use vp restore locally, commit and push "
                "the changed inputs, then launch that revision."
            )
        recovery.apply(repo, archive, revision)


def run(cloud, repo, args):
    """List compatible revisions or restore to a clean local checkout."""
    from . import worker

    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        wide = getattr(args, "all", False)
        source = None if wide else worker.prepare(repo, None, directory)
        if wide or args.list:
            bucket = (
                buckets.checkout(cloud, repo)
                if wide
                else buckets.select(cloud, source.bucket)
            )
            rows = _rows(cloud, bucket, source, True)
            if args.json:
                print(json.dumps(rows))
                return
            print(f"Recovery bucket  gs://{bucket}/vp/recovery/")
            if not rows:
                print(
                    "No saves found."
                    if wide
                    else f"No saves found for {source.name} on {source.branch}."
                )
            else:
                print("Save ID       Saved (UTC)       Base commit    Worker")
                for row in rows:
                    when = row["saved"][:16].replace("T", " ")
                    note = "" if wide or row["compatible"] else " · different commit"
                    print(
                        f"{row['id']}  {when}  {row['base'][:12]}   {row['worker']}{note}"
                    )
            return
        row = _select(cloud, source, args.selector)
        archive = _download(cloud, row, directory)
        fetch = None
        if not args.plan:
            fetch = environment.artifact_command(
                repo, source.revision, urlsplit(row["uri"]).netloc
            )
        info = recovery.apply(repo, archive, source.revision, dry_run=args.plan)
        if fetch:
            environment.fetch_artifacts(repo, fetch)
        if args.json:
            print(
                json.dumps(
                    {"id": row["id"], "uri": row["uri"], "plan": args.plan, **info}
                )
            )
        else:
            from . import receipt

            verb = "Would restore" if args.plan else "✓ Restored"
            print(
                receipt.recovery_details(
                    f"{verb} {row['id']}",
                    counts(info).split(" · "),
                    branch=f"{source.branch} · {info['head'][:12]}",
                    bucket="gs://" + urlsplit(row["uri"]).netloc,
                )
            )
