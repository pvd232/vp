"""Recover one Git branch, its index, working changes and VIPER pointers."""

import gzip
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
import zlib
from pathlib import Path

LIMIT = 64 * 1024**2
MANIFESTS = ("pyproject.toml", "uv.lock", ".python-version")
POINTER = re.compile(r"\.viper/pointers/versions/[a-f0-9]{64}\.sha256")
DIGEST = re.compile(rb"[a-f0-9]{64}\n?")
OID = re.compile(r"[a-f0-9]{40}(?:[a-f0-9]{24})?")
DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames")
PATCH = (*DIFF, "--binary", "--no-color", "--src-prefix=a/", "--dst-prefix=b/")
SOURCE_SUFFIX = re.compile(
    r"\.(?:py|pyi|ipynb|lean|sh|bash|zsh|r|jl|rs|c|h|cpp|hpp|cu|go|java|kt|swift|"
    r"js|jsx|ts|tsx|css|html|sql|lua|rb|scala|tex|md|rst|txt|toml|yaml|yml)",
    re.IGNORECASE,
)
PRIVATE_NAME = re.compile(
    r"credential|password|passwd|secret|private|api[_.-]?key|tokens?(?:[./_-]|$)|id_rsa",
    re.IGNORECASE,
)
PRIVATE_DATA = re.compile(
    rb"-----BEGIN [^-]*PRIVATE KEY-----|(?:password|secret|token|api[_-]?key|private_key)[\"']?\s*[:=]\s*[\"']?[^\s\"']+"
    rb"|github_pat_|gh[pousr]_[A-Za-z0-9]{20}|sk-[A-Za-z0-9_-]{20}|AKIA[A-Z0-9]{16}",
    re.IGNORECASE,
)


def _git(repo, *args, data=None, env=None):
    """Take data only from this checkout, without invoking Git hooks."""
    settings = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    settings.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_NO_LAZY_FETCH="1",
    )
    result = subprocess.run(
        [
            "git",
            "--no-replace-objects",
            "--no-optional-locks",
            "-c",
            "core.hooksPath=" + os.devnull,
            "-c",
            "core.fsmonitor=false",
            "-c",
            "transfer.fsckObjects=true",
            *args,
        ],
        cwd=repo,
        env=settings | (env or {}),
        input=data,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if result.returncode:
        raise ValueError(
            f"Recovery failed during git {args[0]}. Check the launch commit, "
            "branch and conflicting files."
        )
    return result.stdout


def _branch(repo):
    return (
        _git(repo, "symbolic-ref", "HEAD").decode().strip().removeprefix("refs/heads/")
    )


def checkpoint_target(repo, launch_branch, revision):
    """Use a known remote base for a switched branch without fetching at shutdown."""
    branch = _branch(repo)
    if branch == launch_branch:
        return branch, "", revision
    origin = (
        _git(repo, "config", "--local", "--default", "", "--get", "remote.origin.url")
        .decode()
        .strip()
    )
    remote = "refs/remotes/origin/" + branch
    if (
        _git(repo, "for-each-ref", "--format=%(refname)", remote)
        .splitlines()
        .count(remote.encode())
    ):
        revision = _git(repo, "merge-base", "HEAD", remote).decode().strip()
    return branch, origin, revision


def other_work(repo):
    """Locate separate worktrees, stashes and branch/tag tips outside HEAD."""
    trees = _git(repo, "worktree", "list", "--porcelain").splitlines()
    linked = sum(line.startswith(b"worktree ") for line in trees) > 1
    stashed = bool(_git(repo, "for-each-ref", "--format=%(refname)", "refs/stash"))
    refs = {}
    for line in (
        _git(
            repo,
            "for-each-ref",
            "--format=%(objectname)%09%(refname)",
            "--no-merged=HEAD",
            "refs/heads",
            "refs/tags",
        )
        .decode()
        .splitlines()
    ):
        oid, ref = line.split("\t", 1)
        refs[ref] = oid
    return linked, stashed, refs


def has_other_work(repo):
    """Detect local work outside the current branch snapshot."""
    linked, stashed, refs = other_work(repo)
    return linked or stashed or bool(refs)


def untracked(repo):
    """Ignore only paths excluded by Git, including private environments."""
    names = _git(repo, "ls-files", "--others", "--exclude-standard", "-z")
    return {os.fsdecode(name) for name in names.split(b"\0") if name}


def _read_source(repo, name, budget):
    """Read an ordinary source file without following links or opening a device."""
    path = Path(name)
    if (
        path.is_absolute()
        or any(part.startswith(".") for part in path.parts)
        or PRIVATE_NAME.search(name)
        or (
            not SOURCE_SUFFIX.fullmatch(path.suffix)
            and path.name not in {"Makefile", "Dockerfile", "README", "LICENSE"}
        )
    ):
        return None
    parent = os.open(repo, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in path.parts[:-1]:
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > budget
        ):
            return None
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
        )
        with os.fdopen(fd, "rb") as src:
            if not os.path.samestat(info, os.fstat(fd)):
                return None
            data = src.read(info.st_size + 1)
    finally:
        os.close(parent)
    if len(data) != info.st_size or b"\0" in data or PRIVATE_DATA.search(data):
        return None
    return data, bool(info.st_mode & stat.S_IXUSR)


def _regional_lake(repo):
    """Recognize only the project cache link installed by a verified launch."""
    link = repo / "lean/.lake"
    home = Path.home()
    target = home / ".vp/current/lean/project-lake/source/lean/.lake"
    if not link.is_symlink() or link.readlink() != target or not target.is_dir():
        return False
    try:
        ready = json.loads((home / ".vp/runtime-ready.json").read_text())
    except (OSError, ValueError):
        return False
    return (
        isinstance(ready, dict)
        and ready.get("verified") is True
        and isinstance(ready.get("layers"), dict)
        and "lean/project-lake" in ready["layers"]
    )


def new_sources(repo, hashes):
    """Keep untracked source separate from the user's index and VIPER state."""
    files = {}
    budget = LIMIT
    try:
        names = untracked(repo) - hashes.keys()
        # A link-safe ignore rule also hides a replaced or broken link. Check
        # the reserved path independently, even when Git reports a clean tree.
        lake = repo / "lean/.lake"
        if (lake.is_symlink() or (lake.exists() and not lake.is_dir())) and not _git(
            repo, "ls-files", "--", "lean/.lake"
        ):
            names.add("lean/.lake")
    except (OSError, ValueError, subprocess.SubprocessError):
        return files, None
    skipped = 0
    for name in sorted(names):
        if name == "lean/.lake" and _regional_lake(repo):
            continue
        if re.fullmatch(r"\.viper/publications/[^/]+/operation\.json", name):
            continue
        try:
            item = _read_source(repo, name, budget)
        except (OSError, ValueError):
            item = None
        if item is None:
            skipped += 1
        else:
            files[name] = item
            budget -= len(item[0])
    return files, skipped


def _new_patch(files, head):
    """Encode additions against an empty temporary repository, never the live index."""
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        algorithm = "sha1" if len(head) == 40 else "sha256"
        _git(root, "init", "--quiet", "--template=", "--object-format=" + algorithm)
        for name, (data, executable) in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as out:
                out.write(data)
            path.chmod(0o700 if executable else 0o600)
        _git(root, "add", "--force", "--all")
        return _git(root, *PATCH, "--cached", "--")


def _changes(repo, base, *tree, env=None):
    """Reject changes that could redirect an install outside the checkout."""
    raw = _git(repo, *DIFF, "--raw", "-z", base, *tree, "--", env=env)
    rows = raw.split(b"\0")
    changed = {}
    for info, path in zip(rows[::2], rows[1::2], strict=False):
        old, new, *_ = info.split()
        if new not in (b"000000", b"100644", b"100755"):
            raise ValueError(
                "Recovery requires regular files. Check symlinks and submodules."
            )
        changed[os.fsdecode(path)] = old == b":000000"
    if any(str(parent) in changed for path in changed for parent in Path(path).parents):
        raise ValueError(
            "Save file-to-directory replacements separately before recovery"
        )
    return changed


def check_index(repo):
    """Git may hide edited paths from both status and diff."""
    if _git(
        repo, *DIFF, "--name-only", "--diff-filter=A", "--ita-invisible-in-index", "--"
    ):
        raise ValueError("Stage intent-to-add files with git add before recovery")
    for row in _git(repo, "ls-files", "--stage", "-v", "-z").split(b"\0"):
        if row and not row.startswith(b"H "):
            raise ValueError(
                "Resolve conflicts and clear hidden index flags before recovery"
            )
        if row.startswith(b"H 160000 "):
            raise ValueError(
                "Save submodule changes separately before releasing this worker"
            )


def checkout_head(repo):
    return _git(repo, "rev-parse", "HEAD").decode().strip()


def state(repo):
    """Read the named branch, pinned head and both layers of tracked edits."""
    branch = _branch(repo)
    head = checkout_head(repo)
    check_index(repo)
    staged = _git(repo, *PATCH, "--cached", head, "--")
    working = _git(repo, *PATCH, "--")
    if len(staged) + len(working) > LIMIT:
        raise ValueError("Recovery changes exceed 64 MiB")
    return branch, head, staged, working


def pointers(repo):
    """Read only regular VIPER hash files under the project root."""
    result = {}
    for path in (repo / ".viper/pointers/versions").glob("*.sha256"):
        name = path.relative_to(repo).as_posix()
        if (
            POINTER.fullmatch(name)
            and path.resolve() == path
            and path.is_file()
            and path.stat().st_size <= 65
            and DIGEST.fullmatch(data := path.read_bytes())
        ):
            result[name] = data
    return result


def _digests(files):
    return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}


def snapshot(
    repo: Path, revision: str, directory: Path, *, captured=None, sources=None
) -> tuple[Path, dict]:
    """Save commits since launch and tracked edits without changing the index."""
    if not OID.fullmatch(revision):
        raise ValueError("Invalid launch revision")
    (branch, head, staged, working), hashes = captured or (state(repo), pointers(repo))
    new, skipped = sources if sources is not None else new_sources(repo, hashes)
    entries = hashes.copy()
    changed = len(_changes(repo, revision))
    files = {}
    for name in MANIFESTS:
        path = repo / name
        if _git(repo, "ls-files", "--", name):
            if path.is_symlink():
                raise ValueError(f"Expected a regular file for {name}")
            if path.is_file():
                files[name] = path.read_bytes()
    metadata = {
        "format": 1,
        "branch": branch,
        "base": revision,
        "head": head,
        "changes": changed,
        "pointers": len(entries),
        "manifests": _digests(files),
    }
    if staged:
        entries["staged.patch"] = staged
    if head != revision:
        _git(repo, "merge-base", "--is-ancestor", revision, head)
        bundle = directory / "commits.bundle"
        _git(repo, "bundle", "create", bundle.resolve(), "^" + revision, "HEAD")
        if (
            _git(repo, "bundle", "list-heads", bundle.resolve())
            != f"{head} HEAD\n".encode()
        ):
            raise ValueError(
                "Git history changed during save. Retry when editing has paused."
            )
        if bundle.stat().st_size > LIMIT:
            raise ValueError("Recovery commits exceed 64 MiB")
        entries[bundle.name] = bundle.read_bytes()
    if new:
        try:
            patch = _new_patch(new, head)
            manifests = files | {
                name: new[name][0] for name in MANIFESTS if name in new
            }
            return _archive(
                repo,
                directory,
                dict(
                    metadata,
                    untracked=len(new),
                    skipped=skipped,
                    manifests=_digests(manifests),
                ),
                entries,
                working + patch,
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            # Size, path conflicts or unsupported additions must never cost the
            # worker its independently recoverable tracked edits.
            if skipped is not None:
                skipped += len(new)
    return _archive(repo, directory, dict(metadata, skipped=skipped), entries, working)


def _archive(repo, directory, metadata, entries, working):
    archive = directory / "recovery.tar.gz"
    entries["revision.json"] = json.dumps(metadata).encode()
    entries["tracked.patch"] = working
    with tarfile.open(archive, "w:gz", compresslevel=1) as out:
        for name, data in sorted(entries.items()):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            out.addfile(member, io.BytesIO(data))
        if out.offset + tarfile.RECORDSIZE > LIMIT:
            raise ValueError("Recovery archive exceeds 64 MiB")
    # A save can be the last copy of this worker. Replay its actual archive first.
    _replay(repo, archive, metadata["base"], isolated=True, checkout=False)
    return archive, metadata


def _read(archive):
    """Bound expanded size and whitelist ordinary members. Never extract paths."""
    entries = {}
    allowed = {"revision.json", "commits.bundle", "staged.patch", "tracked.patch"}
    try:
        with gzip.open(archive, "rb") as stream:
            data = stream.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("Recovery archive exceeds 64 MiB")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as src:
            for item in src:
                name = item.name
                if (
                    not item.isfile()
                    or item.sparse is not None
                    or name in entries
                    or item.size < 0
                    or item.size > LIMIT
                    or name not in allowed
                    and not POINTER.fullmatch(name)
                ):
                    raise ValueError("Unexpected recovery archive member")
                file = src.extractfile(item)
                if file is None:
                    raise ValueError("Missing recovery file")
                value = file.read()
                if name not in allowed and not DIGEST.fullmatch(value):
                    raise ValueError("Invalid VIPER pointer")
                entries[name] = value
        meta = json.loads(entries.pop("revision.json"))
    except (
        EOFError,
        OSError,
        zlib.error,
        tarfile.TarError,
        KeyError,
        RecursionError,
    ) as exc:
        raise ValueError("Invalid recovery archive") from exc
    if (
        not isinstance(meta, dict)
        or meta.get("format") != 1
        or not isinstance(meta.get("base"), str)
        or not OID.fullmatch(meta["base"])
        or not isinstance(meta.get("head"), str)
        or not OID.fullmatch(meta["head"])
        or "tracked.patch" not in entries
        or ("commits.bundle" in entries) != (meta.get("base") != meta["head"])
        or meta.get("pointers") != len(entries.keys() - allowed)
        or not isinstance(meta.get("changes"), int)
        or meta["changes"] < 0
    ):
        raise ValueError("Invalid recovery metadata")
    return meta, entries


def _trees(repo, tmp, env, meta, entries):
    """Build and validate both trees in a private index before touching any files."""
    head = meta["head"]
    if "commits.bundle" in entries:
        bundle = tmp / "commits.bundle"
        bundle.write_bytes(entries.pop(bundle.name))
        if (
            _git(repo, "bundle", "unbundle", bundle, env=env)
            != f"{head} HEAD\n".encode()
        ):
            raise ValueError("Unexpected recovery commit")
        _git(repo, "merge-base", "--is-ancestor", meta["base"], head, env=env)
    _git(repo, "read-tree", head, env=env)
    trees = []
    for name in ("staged.patch", "tracked.patch"):
        if patch := entries.pop(name, None):
            _git(repo, "apply", "--cached", "--whitespace=nowarn", data=patch, env=env)
        trees.append(_git(repo, "write-tree", env=env).decode().strip())
    files = {}
    for row in _git(repo, "ls-files", "--stage", "-z", env=env).split(b"\0"):
        if not row:
            continue
        info, raw = row.split(b"\t", 1)
        mode, oid, _ = info.decode().split()
        path = os.fsdecode(raw)
        if path in MANIFESTS:
            if not mode.startswith("100"):
                raise ValueError(f"Expected a regular file for {path}")
            files[path] = _git(repo, "cat-file", "blob", oid, env=env)
        if path in entries:
            data = entries.pop(path)
            algo = "sha1" if len(oid) == 40 else "sha256"
            expected = hashlib.new(
                algo, f"blob {len(data)}\0".encode() + data, usedforsecurity=False
            )
            if not mode.startswith("100") or expected.hexdigest() != oid:
                raise ValueError("Conflicting tracked VIPER pointer")
    if _digests(files) != meta.get("manifests"):
        raise ValueError("Recovery environment differs from its saved manifests")
    for name, data in entries.items():
        # New VIPER pointers belong in the working tree, never in the staged tree.
        oid = (
            _git(repo, "hash-object", "-w", "--stdin", data=data, env=env)
            .decode()
            .strip()
        )
        _git(repo, "update-index", "--add", "--cacheinfo", "100644", oid, name, env=env)
    if entries:
        trees[-1] = _git(repo, "write-tree", env=env).decode().strip()
    return *trees, files


def _check_case(repo, tree, env):
    """A case-insensitive checkout must represent every file and directory."""
    if (
        _git(repo, "config", "--bool", "--default=false", "core.ignorecase").strip()
        == b"true"
    ):
        names = _git(repo, "ls-tree", "-rtz", "--name-only", tree, env=env).split(b"\0")
        folded = {
            unicodedata.normalize("NFD", os.fsdecode(name)).casefold() for name in names
        }
        if len(names) != len(folded):
            raise ValueError(
                "Conflicting path names. Restore on a case-sensitive filesystem."
            )


def _replay(repo, archive, revision, *, isolated, checkout, compare_paths=()):
    """Share archive checks across save, preview, local restore and fresh workers."""
    meta, entries = _read(archive)
    if not OID.fullmatch(revision) or _branch(repo) != meta.get("branch"):
        raise ValueError("Recovery requires the original launch branch and commit")
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory).resolve()
        env = {}
        if isolated:
            objects = tmp / "objects"
            objects.mkdir()
            original = _git(
                repo, "rev-parse", "--path-format=absolute", "--git-path", "objects"
            )
            env["GIT_OBJECT_DIRECTORY"] = str(objects)
            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = os.fsdecode(original.strip())
        staged, working, files = _trees(
            repo, tmp, env | {"GIT_INDEX_FILE": str(tmp / "index")}, meta, entries
        )
        if revision != meta["base"]:
            # A fresh GitHub clone can already contain the published tree.
            # Validate the actual commit and tree independently of GCS metadata.
            parents = (
                _git(repo, "rev-list", "-1", "--parents", revision).decode().split()
            )
            if (revision != meta["head"] and parents != [revision, meta["head"]]) or (
                _git(repo, "rev-parse", revision + "^{tree}").decode().strip()
                != working
            ):
                raise ValueError(
                    "Recovery requires the original launch branch and commit"
                )
            meta["head"] = revision
            staged = working
        if compare_paths:
            # Compare Git entries while recovered commits and trees are still
            # available in the isolated object store. Never trust archive flags.
            entries = {
                _git(repo, "ls-tree", "-z", tree, "--", *compare_paths, env=env)
                for tree in {revision, meta["head"], staged, working}
            }
            meta["inputs_unchanged"] = len(entries) == 1
        changes = _changes(repo, revision, working, env=env)
        if checkout:
            _check_case(repo, working, env)
            # Git can replace ignored paths, including a symlink in a parent directory.
            for name, added in changes.items():
                path = repo / name
                if added and (os.path.lexists(path) or path.resolve() != path):
                    raise ValueError("A restored file would overwrite a local path")
                for parent in Path(name).parents:
                    if os.path.lexists(repo / parent) and not (repo / parent).is_dir():
                        raise ValueError("A restored file would overwrite its parent")
            _git(repo, "read-tree", "-n", "-m", "-u", revision, working, env=env)
    return meta, staged, working, files


def _install(repo, base, head, staged, working):
    # Merge the working tree once, then restore the separately saved Git index.
    _git(repo, "read-tree", "-m", "-u", base, working)
    try:
        _git(repo, "read-tree", staged)
        _git(repo, "update-ref", "HEAD", head, base)
    except (OSError, ValueError, subprocess.SubprocessError):
        _git(repo, "read-tree", working)
        _git(repo, "update-index", "-q", "--refresh")
        _git(repo, "read-tree", "-m", "-u", working, base)
        raise


def apply(
    repo: Path,
    archive: Path,
    revision: str,
    *,
    dry_run=False,
    manifests=None,
    compare_paths=(),
) -> dict:
    """Check a recovery against the exact launch branch, then fast-forward it."""
    repo = repo.resolve()
    if _git(repo, "rev-parse", "HEAD").decode().strip() != revision:
        raise ValueError("Recovery requires the original launch branch and commit")
    bare = _git(repo, "rev-parse", "--is-bare-repository").strip() == b"true"
    if bare and not dry_run:
        raise ValueError("Restore requires a working checkout")
    config = _git(repo, "config", "--local", "--includes", "--name-only", "--list")
    if any(key.startswith(b"filter.") for key in config.splitlines()):
        raise ValueError("Restore in a clean checkout without local Git filters")
    if not bare:
        check_index(repo)
        if _git(
            repo,
            "status",
            "--porcelain",
            "--untracked-files=normal",
            "--ignore-submodules=none",
        ):
            raise ValueError("Commit or stash your changes before restoring")
    meta, staged, working, files = _replay(
        repo,
        archive,
        revision,
        isolated=dry_run,
        checkout=not bare,
        compare_paths=compare_paths,
    )
    if manifests is not None:
        manifests.update(files)
    if not dry_run:
        _install(repo, revision, meta["head"], staged, working)
    return meta


if __name__ == "__main__":
    try:
        apply(Path.cwd(), Path(sys.argv[1]), sys.argv[2])
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        sys.exit(f"Restore failed. {error}")
