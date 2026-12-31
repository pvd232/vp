"""Share project recovery across manual saves, release and Spot preemption."""

import base64
import concurrent.futures
import contextlib
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass, replace
from inspect import signature
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from vp import git_sync, progress, recovery, regional, restore
from vp.cloud import Cloud
from vp.environment import (
    _manifest,
    valid_bucket_name,
    viper_bucket,
    viper_settings,
)
from vp.metadata import read as metadata
from vp.metadata import worker_project_number
from vp.ownership import owner_id
from vp.project import (
    RECOVERY_PERMISSIONS,
    STORAGE,
    check_recovery_bucket,
    verify_bucket,
)


def launch_root():
    """A uv tool upgrade moves the executable, never the worker launch files."""
    worker = Path.home() / "tools/vp"
    return worker if (worker / "launch-project").is_file() else ROOT


def private_project():
    return (launch_root() / "private-project").is_file()


def wait():
    """Wait for a Spot preemption signal with the metadata long-poll API."""
    path = "instance/preempted"
    suffix = ""
    while True:
        try:
            value, tag = metadata(path + suffix)
        except OSError:
            time.sleep(2)
            continue
        if value == "TRUE":
            return
        if tag:
            suffix = f"?wait_for_change=true&last_etag={tag}&timeout_sec=50"
        else:
            time.sleep(2)


def notify(message):
    """Send the same checkpoint outcome to the journal and logged-in terminals."""
    print(message, flush=True)
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(["wall", message], check=False, timeout=2)


def fingerprint(captured, sources):
    """Hash exactly the inputs that can be restored, including index and file mode."""
    (branch, head, staged, working), pointers = captured
    files, skipped = sources

    def digest(data):
        return hashlib.sha256(data).hexdigest()

    state = [
        branch,
        head,
        digest(staged),
        digest(working),
        skipped,
        sorted((name, digest(data)) for name, data in pointers.items()),
        sorted((name, digest(data), mode) for name, (data, mode) in files.items()),
    ]
    return digest(json.dumps(state).encode())


def previous_save(cloud, bucket, scope, vm, signature, *, pending=False):
    """Only skip a matching state while its verified object still exists."""
    marker = launch_root() / ("pending-github" if pending else "last-checkpoint")
    try:
        prior, key, checksum = marker.read_text().splitlines()
    except (OSError, ValueError):
        return None
    if prior != signature or not re.fullmatch(
        re.escape(scope) + r"[0-9]{19}-" + re.escape(vm) + r"-[a-f0-9]{64}\.tar\.gz",
        key,
    ):
        return None
    if time.time_ns() - int(key[len(scope) :][:19]) >= 29 * 86400 * 10**9:
        return None
    item = cloud.call(f"{STORAGE}/{bucket}/o/" + key.replace("/", "%2F"), missing=True)
    if item and item.get("md5Hash") == checksum:
        queued = (item.get("metadata") or {}).get("vp-publish") == "pending"
        if pending and private_project() and not queued:
            return None
        return PendingCheckpoint(
            "unchanged · Save ID: "
            + restore.recovery_id(key)
            + (" · GitHub pending " + restore.recovery_id(key) if queued else ""),
            key,
            signature,
            checksum,
            True,
        )
    return None


@dataclass(frozen=True, slots=True)
class PendingCheckpoint:
    message: str
    key: str
    signature: str
    checksum: str
    complete: bool

    @property
    def ident(self):
        return restore.recovery_id(self.key)


def record_checkpoint(checkpoint, *, pending=False):
    """Publish the marker only if a newer archive hasn't already completed."""
    root = launch_root()
    marker = root / ("pending-github" if pending else "last-checkpoint")
    with (root / "checkpoint.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            _, prior, _ = marker.read_text().splitlines()
        except (FileNotFoundError, ValueError):
            pass
        else:
            # Object names begin with the 19-digit capture time, across branches.
            previous = Path(prior).name.partition("-")[0]
            if (
                previous.isdecimal()
                and len(previous) == 19
                and previous > Path(checkpoint.key).name[:19]
            ):
                return False

        with tempfile.NamedTemporaryFile(dir=root, mode="w", delete=False) as temp:
            temp.write(
                f"{checkpoint.signature}\n{checkpoint.key}\n{checkpoint.checksum}\n"
            )
        try:
            os.replace(temp.name, marker)
        finally:
            Path(temp.name).unlink(missing_ok=True)
    return True


def backup(
    repo,
    revision,
    bucket,
    *,
    dry_run=False,
    captured=None,
    sources=None,
    automatic=False,
    sync=None,
):
    """Verify the attached identity and bucket before creating an immutable archive."""
    cloud = Cloud()
    progress.stage("Checking the recovery bucket")
    project_number = worker_project_number(cloud)
    verify_bucket(bucket, cloud.call(STORAGE + "/" + bucket), project_number)
    owner = owner_id(cloud)
    if (launch_root() / "launch-project").read_text().strip():
        repository, _ = metadata("instance/attributes/vp-repository")
        branch = (launch_root() / "launch-branch").read_text().strip()
    else:
        from vp.worker import credential_free_remote

        branch, origin, revision = recovery.checkpoint_target(repo, "", revision)
        repository = restore.repository_id(
            credential_free_remote(origin), repo.name, branch
        )
    launch_branch, launch_repository = branch, repository
    if automatic or sync and git_sync.github_origin(repo):
        active, origin, revision = recovery.checkpoint_target(repo, branch, revision)
        if active != branch:
            if restore.repository_id(origin, repo.name, branch) != repository:
                raise ValueError("Checkout origin differs from the launch repository")
            branch = active
            repository = restore.repository_id(origin, repo.name, branch)
    private = private_project()
    if (automatic or private) and not dry_run:
        vm, _ = metadata("instance/name")
        captured = captured or (recovery.state(repo), recovery.pointers(repo))
        sources = sources or recovery.new_sources(repo, captured[1])
        signature = fingerprint(captured, sources)
        if captured[0][0] != branch:
            raise ValueError("Branch changed during checkpoint")
        if (
            automatic
            and sources[1] == 0
            and (
                prior := previous_save(
                    cloud,
                    bucket,
                    restore.prefix(owner, repository, revision),
                    vm,
                    signature,
                )
            )
        ):
            return prior.message
        if (
            sync
            and not (private and automatic)
            and sources[1] == 0
            and (
                pending := previous_save(
                    cloud,
                    bucket,
                    restore.prefix(owner, repository, revision),
                    vm,
                    signature,
                    pending=True,
                )
            )
        ):
            # Retry the same commit without uploading a second recovery object.
            sync.target(repo, launch_repository, launch_branch)
            if sync.slug:
                if private:
                    pending = replace(
                        pending, message=f"saved · {pending.ident} · gs://{bucket}"
                    )
                sync.branch, sync.commit = branch, captured[0][1]
                return pending
    with tempfile.TemporaryDirectory(dir=Path.home()) as tmp:
        directory = Path(tmp)
        progress.stage("Collecting Git changes and VIPER pointers")
        archive, info = recovery.snapshot(
            repo, revision, directory, captured=captured, sources=sources
        )
        if info["branch"] != branch:
            raise ValueError("Switch back to the launch branch before saving.")
        counts = restore.counts(info)
        # Git shows new pointers alongside new sources. Keep them separate in
        # the archive and report the combined count only for interactive saves.
        if not automatic and captured and captured[1]:
            with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
                new_pointers = len(recovery.untracked(repo) & captured[1].keys())
                if new_pointers:
                    counts += f" · {new_pointers} untracked VIPER pointers"
        if sync is not None:
            try:
                sync.prepare(
                    repo, archive, info, launch_repository, launch_branch, dry_run
                )
                if private and not sync.slug:
                    origin = git_sync.local_origin(repo)
                    if (
                        restore.repository_id(origin, repo.name, launch_branch)
                        != launch_repository
                    ):
                        raise ValueError(
                            "Checkout origin differs from the launch repository"
                        )
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                sync.error = str(exc)
            if dry_run and sync.slug:
                action = "queue for launcher" if private else "sync"
                counts += f" · GitHub {sync.branch} (would {action})"
        if dry_run:
            if sync and sync.error:
                raise ValueError(sync.error)
            restore.prefix(owner, repository, revision)
            return f"preview · {counts} · gs://{bucket}"
        vm, _ = metadata("instance/name")
        attributes = {}
        if sync and sync.commit:
            attributes["vp-head"] = sync.commit
            if private:
                # The archive replays the tree, but commit-tree also includes
                # the worker identity and timestamp. Preserve the exact object.
                if sync.commit != sync.parent:
                    raw = recovery._git(repo, "cat-file", "commit", sync.commit)
                    attributes["vp-commit"] = base64.urlsafe_b64encode(raw).decode()
                attributes["vp-publish"] = "pending"
        key = restore.object_key(owner, repository, revision, vm, archive)
        target = f"gs://{bucket}/{key}"
        progress.stage("Uploading the recovery archive")
        result = subprocess.run(
            [
                "gcloud",
                "storage",
                "cp",
                "--if-generation-match=0",
                *(
                    [
                        "--custom-metadata="
                        + ",".join(f"{k}={v}" for k, v in attributes.items())
                    ]
                    if attributes
                    else []
                ),
                f"--account={cloud.service_account}",
                f"--project={cloud.project}",
                archive,
                target,
            ],
            capture_output=True,
            timeout=65,
            check=False,
        )
        if result.returncode:
            # Only surface known permission names. gcloud output may contain secrets.
            detail = (result.stderr or b"").decode(errors="replace")
            for permission in RECOVERY_PERMISSIONS:
                if (
                    f"Permission '{permission}' denied" in detail
                    or f"does not have {permission} access" in detail
                ):
                    raise RuntimeError(
                        "Recovery upload denied. Ask an administrator to grant "
                        f"{permission} to {cloud.service_account} on gs://{bucket}."
                    )
            raise RuntimeError(
                f"Upload failed to {target}. Run vp doctor viper on the worker."
            )
        progress.stage("Verifying the uploaded archive")
        obj = cloud.call(f"{STORAGE}/{bucket}/o/" + key.replace("/", "%2F"))
        if (
            obj.get("md5Hash")
            != base64.b64encode(
                hashlib.md5(archive.read_bytes(), usedforsecurity=False).digest()
            ).decode()
        ):
            raise RuntimeError(f"Could not verify {target}")
        if (
            private
            and attributes
            and not attributes.items() <= (obj.get("metadata") or {}).items()
        ):
            raise RuntimeError(f"Could not verify pending GitHub metadata for {target}")
    ident = restore.recovery_id(key)
    result = f"saved · {ident} · {counts} · gs://{bucket}"
    complete = info.get("skipped", 0) == 0
    if automatic:
        complete = (
            complete and sources[1] == 0 and info.get("untracked", 0) == len(sources[0])
        )
    if not complete:
        result = f"partial · {result}"
    if sync and sync.commit and complete:
        try:
            sync.install(repo, captured)
            if automatic or private:
                signature = fingerprint(
                    ((sync.branch, sync.commit, b"", b""), captured[1]), ({}, 0)
                )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            sync.error = str(exc)
    if automatic or (private and sync and sync.commit and complete and not sync.error):
        return PendingCheckpoint(result, key, signature, obj["md5Hash"], complete)
    return result


def recovery_inputs(repo):
    """Guard against concurrent changes and genuinely unsaved separate Git work."""
    linked, stashed, refs = recovery.other_work(repo)
    if linked:
        raise ValueError(
            "Separate worktrees may contain unsaved files. Save their work before release."
        )
    if stashed:
        raise ValueError(
            "Local stashes may contain unsaved work. Preserve them before release."
        )
    if refs:
        # An unmerged branch is not lost if the original GitHub repository
        # already holds its exact tip. Never trust stale origin tracking refs.
        verified = {}
        if (
            not private_project()
            and git_sync.github_origin(repo)
            and (launch_root() / "launch-project").read_text().strip()
        ):
            repository, _ = metadata("instance/attributes/vp-repository")
            branch = (launch_root() / "launch-branch").read_text().strip()
            verified = git_sync.verified_refs(repo, repository, branch)
        missing = [ref for ref, oid in refs.items() if verified.get(ref) != oid]
        if missing:
            names = ", ".join(missing[:5])
            if len(missing) > 5:
                names += f" and {len(missing) - 5} more"
            raise ValueError(
                f"Unsaved work on other branches or tags: {names}. "
                "Push or preserve those exact refs before release."
            )
    pointers = recovery.pointers(repo)
    operations = {
        str(path.relative_to(repo))
        for path in (repo / ".viper/publications").glob("*/operation.json")
    }
    return (
        (recovery.state(repo), pointers),
        operations,
        recovery.new_sources(repo, pointers),
    )


def retry_failed(dry_run):
    """Use the project interpreter and let VIPER manage locks and retry eligibility."""
    from viper.storage import publication_status, retry_publication

    operations = list(Path(".viper/publications").glob("*/operation.json"))
    states = {p: publication_status(p).status for p in operations}
    failed = [p for p, state in states.items() if state == "failed"]
    if dry_run:
        print(
            f"{len(failed)} to retry · {sum(s == 'pending' for s in states.values())} pending"
        )
        return
    for path in failed:
        retry_publication(path)
    # Waiting for pending uploads matters before a destructive release.
    deadline = time.monotonic() + 85
    while True:
        remaining = [
            p for p in operations if publication_status(p).status != "complete"
        ]
        if not remaining:
            print(f"{len(failed)} retried · {len(operations)} published")
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("VIPER publications still incomplete")
        time.sleep(2)


def _check_empty_journals(root, target):
    """A published local workflow can still have failed or hold terminal refs."""
    directory = root / ".viper/publications"
    if directory.is_symlink():
        raise RuntimeError("Invalid VIPER publication directory")
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return
    for entry in entries:
        if entry.is_symlink():
            raise RuntimeError("Unexpected link in VIPER publications")
        if entry.is_file() and entry.name in (
            "save.lock",
            ".worker.lock",
            "worker.log",
        ):
            continue
        path = entry / "operation.json"
        if (
            not re.fullmatch("[a-f0-9]{32}", entry.name)
            or path.resolve(strict=True) != path
            or not path.is_file()
        ):
            raise RuntimeError("Invalid VIPER publication journal")
        # The public job count omits held files and workflow success. Use the
        # pinned runtime's own address and schema validator for these fields.
        from viper._offload import load_operation

        operation = load_operation(path)
        if (
            operation.status != "succeeded"
            or operation.published is not True
            or operation.error is not None
            or operation.store != ".viper/store"
            or operation.targets not in ((), (target,))
            or operation.jobs
            or operation.refs
            or operation.locations
            or operation.terminals
        ):
            raise RuntimeError("VIPER workflow is incomplete or contains work")
        # A crash can leave a job on disk before it enters the operation index.
        for member in entry.iterdir():
            if member.is_symlink() or not (
                member.is_file()
                and member.name in ("operation.json", "operation.lock", "owner.lock")
            ):
                raise RuntimeError("Unexpected files in empty VIPER workflow")


def _empty_workspace(api, target, destination):
    """Check the sealed workspace before admission and after source recovery."""
    root = Path.cwd()
    status = api.workspace_status(root=root)
    status = getattr(status, "result", status)
    if status.root != root or status.destination != destination:
        raise RuntimeError("VIPER workspace identity changed")
    if status.snapshots or status.ontology_records or status.ontology_bindings:
        return False
    counts = (
        status.snapshots,
        status.resident,
        status.unsaved,
        status.active_operations,
        status.pending_operations,
        status.failed_operations,
        status.ontology_records,
        status.ontology_bindings,
        status.ontology_unsaved_records,
        status.ontology_unsaved_bindings,
    )
    if any(type(n) is not int or n != 0 for n in counts):
        raise RuntimeError("VIPER workspace has unresolved work")
    _check_empty_journals(root, target)
    # Validate the exact GCS and HF targets through VIPER without closing an
    # epoch or creating a publication. Never enter this path after a failed save.
    plan = api.save(root=root, plan=True, handoff=True, expected_target=target)
    plan = getattr(plan, "result", plan)
    counts = (
        plan.resident,
        plan.unsaved,
        plan.queued,
        plan.pending_operations,
        plan.ontology_records,
        plan.ontology_bindings,
    )
    if (
        plan.status != "plan"
        or plan.handoff_operation is not None
        or plan.incomplete_operations != ()
        or any(type(n) is not int or n != 0 for n in counts)
    ):
        raise RuntimeError("VIPER did not confirm an empty handoff plan")
    return True


def save_viper(
    dry_run, expected, *, require_complete=False, handoff=False, verify_empty=False
):
    """Delegate to the exact operation behind viper save in the pinned runtime."""
    from viper import api

    save = getattr(api, "save", None)
    if (handoff or verify_empty) and (
        dry_run
        or not callable(save)
        or not {"handoff", "expected_target"} <= signature(save).parameters.keys()
    ):
        raise RuntimeError("VIPER pin cannot perform a regional handoff")
    if not callable(save) or "expected_target" not in signature(save).parameters:
        # Older pins retain their existing journal recovery. State the boundary
        # explicitly: these runtimes cannot save otherwise unqueued objects.
        if require_complete:
            return
        print("Legacy VIPER: journal-only publication (upgrade pin for viper save)")
        return retry_failed(dry_run)
    from viper.cloud import GcsRepository, PublicationTarget, ViperCloudDestination

    bucket, prefix, destination = expected
    owner, workspace = destination.removeprefix("viper://").split("/")
    target = PublicationTarget(
        repository=GcsRepository(bucket=bucket, prefix=prefix),
        destination=ViperCloudDestination(owner=owner, workspace=workspace),
    )
    if handoff or verify_empty:
        if _empty_workspace(api, target, destination):
            print(regional.empty_receipt(bucket))
            return
        if verify_empty:
            raise RuntimeError("VIPER workspace changed during source recovery")
    response = save(
        root=Path.cwd(),
        plan=dry_run,
        timeout_seconds=85,
        expected_target=target,
        **({"handoff": True} if handoff else {}),
    )
    result = getattr(response, "result", response)
    receipt = ""
    if handoff:
        operation = getattr(result, "handoff_operation", None)
        if (
            not isinstance(operation, Path)
            or result.pending_operations
            or not re.fullmatch("[a-f0-9]{32}", operation.parent.name)
            or operation
            != Path.cwd()
            / ".viper/publications"
            / operation.parent.name
            / "operation.json"
            or not operation.is_file()
            or operation.resolve() != operation
        ):
            raise RuntimeError("Missing durable VIPER handoff operation")
        receipt = " · handoff " + operation.parent.name
    expected = "plan" if dry_run else "complete"
    records = getattr(result, "ontology_records", 0)
    bindings = getattr(result, "ontology_bindings", 0)
    if result.status != expected or (
        require_complete
        and (result.unsaved or result.pending_operations or records or bindings)
    ):
        raise RuntimeError("VIPER save incomplete; pause writes and retry")
    print(
        f"VIPER {result.status} · {result.resident} resident · "
        f"{result.queued} queued · {records} records · {bindings} bindings{receipt}"
    )


def publications(
    repo,
    *,
    dry_run=False,
    revision=None,
    bucket=None,
    require_complete=False,
    handoff=False,
    verify_empty=False,
):
    """Save all tracked objects at their launch destination, never an edited target."""
    pinned = viper_settings(_manifest(repo, revision or "HEAD", "viper.toml"))
    configured, prefix, destination = pinned
    managed = bool(configured and destination != "local")
    if (handoff or verify_empty) and (not managed or dry_run or require_complete):
        raise RuntimeError("Invalid regional save request")
    operations = any((repo / ".viper/publications").glob("*/operation.json"))
    if managed:
        path = repo / "viper.toml"
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("VIPER launch configuration is missing")
        working = viper_settings(tomllib.loads(path.read_text()))
        if working != (bucket or configured, prefix, destination):
            raise RuntimeError(
                "VIPER destination differs from the recorded launch target"
            )
    elif not operations:
        return ""
    python = repo / ".venv/bin/python"
    if not python.is_file():
        raise RuntimeError(
            "VIPER workspace found but the project interpreter is missing"
        )
    if managed:
        mode = (
            "--viper-save-verify"
            if require_complete
            else ("--viper-save-plan" if dry_run else "--viper-save")
        )
        if verify_empty:
            mode = "--viper-check-empty"
        elif handoff:
            mode = "--viper-handoff"
    else:
        mode = "--check-publications" if dry_run else "--retry-failed"
    result = subprocess.run(
        [
            python,
            "-IBu",
            __file__,
            mode,
            *((bucket or configured, prefix, destination) if managed else ()),
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=95,
    )
    if result.returncode:
        raise RuntimeError(
            "VIPER save or publication check incomplete. Run viper save in the project."
        )
    return result.stdout.strip()


def staging_bucket():
    """Check the worker launch binding separately from source recovery."""
    marker = launch_root() / "launch-stage"
    if not marker.exists() and not marker.is_symlink():
        if os.environ.get("VP_HANDOFF") or os.environ.get("VIPER_STAGING_BUCKET"):
            raise RuntimeError("Missing regional launch binding")
        return None
    if marker.is_symlink() or not marker.is_file():
        raise RuntimeError("Invalid regional launch binding")
    bucket, repository = marker.read_text().splitlines()
    if (
        not re.fullmatch("vp-stage-[a-f0-9]{32}", bucket)
        or os.environ.get("VIPER_STAGING_BUCKET") != bucket
        or (
            os.environ.get("VP_HANDOFF")
            and os.environ.get("VIPER_HF_REPOSITORY") != repository
        )
    ):
        raise RuntimeError("Regional launch binding changed")
    return bucket


def save_project(
    project, *, dry_run=False, automatic=False, emergency=False, remote=False
):
    """The same project snapshot for manual save, release and preemption."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", project):
        raise ValueError("Invalid launch project")
    repo = Path.home() / "projects" / project
    base = launch_root() / "launch-revision"
    if (
        not (repo / ".git").is_dir()
        or (repo / ".git").is_symlink()
        or repo.resolve() != repo
    ):
        raise RuntimeError("Missing or invalid project checkout or launch revision")
    if (launch_root() / "launch-project").read_text().strip():
        rev = base.read_text().strip()
    else:
        rev = recovery.checkout_head(repo)
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", rev):
        raise ValueError("Invalid launch revision")
    marker = launch_root() / "launch-bucket"
    name = marker.read_text().strip() if marker.is_file() else viper_bucket(repo, rev)
    if name and not valid_bucket_name(name):
        raise ValueError("Invalid launch bucket")
    if not name:
        recovery.check_index(repo)
        head = subprocess.check_output(
            ["git", "--no-replace-objects", "rev-parse", "HEAD"], cwd=repo, text=True
        ).strip()
        changes = subprocess.check_output(
            [
                "git",
                "--no-replace-objects",
                "--no-optional-locks",
                "status",
                "--porcelain",
                "--untracked-files=normal",
                "--ignore-submodules=none",
            ],
            cwd=repo,
        )
        if (
            head == rev
            and not changes
            and not (repo / ".viper").exists()
            and not recovery.has_other_work(repo)
        ):
            return "skipped · clean checkout"
        raise ValueError(
            "The launch commit has no VIPER GCS destination. Copy your work before "
            "running vp release with --discard."
        )
    # A checkpoint preserves the active branch even when stashes block release.
    sync = git_sync.Sync()
    try:
        configured, _, destination = viper_settings(_manifest(repo, rev, "viper.toml"))
        managed = bool(configured and destination != "local")
    except (TypeError, ValueError):
        # The publication worker will report the invalid configuration after
        # source recovery. Never invent a cloud destination.
        managed = False
    stage = staging_bucket()
    handoff = os.environ.get("VP_HANDOFF") == "1"
    # Autosave and Spot rescue run outside the release command's environment.
    marker = launch_root() / "launch-submitted"
    submitted = marker.exists()
    if (
        marker.is_symlink()
        or submitted
        and (
            not stage
            or not private_project()
            or not marker.is_file()
            or marker.read_text().strip() != stage
        )
    ):
        raise RuntimeError("Invalid submitted worker binding")
    if (os.environ.get("VP_SUBMITTED") == "1") != (submitted and handoff):
        raise RuntimeError("Submitted handoff differs from launch")
    if stage and (not managed or (handoff and (automatic or dry_run or not remote))):
        raise RuntimeError("Invalid regional save mode")
    target = stage or name
    initial = recovery.pointers(repo) if emergency and managed else None
    if managed and not automatic:
        # Preserve the manual branch/stash guard before causing any cloud work.
        recovery_inputs(repo)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        uploads = pool.submit(
            publications,
            repo,
            dry_run=dry_run,
            revision=rev,
            bucket=target,
            **({"handoff": True} if handoff else {}),
        )
        if managed and not automatic and not dry_run:
            progress.stage("Saving tracked VIPER objects")
            # Include new publication pointers in this manual archive. An
            # artifact failure must never prevent the source archive itself.
            with contextlib.suppress(
                RuntimeError, OSError, TypeError, ValueError, subprocess.SubprocessError
            ):
                uploads.result()
        with contextlib.ExitStack() as stack:
            if not dry_run:
                lock = stack.enter_context(
                    (launch_root() / "checkpoint.lock").open("a")
                )
                fcntl.flock(lock, fcntl.LOCK_EX)
            before = None if automatic else recovery_inputs(repo)
            outcome = backup(
                repo,
                rev,
                name,
                # A submitted worker keeps recovery in GCS. Never queue a
                # Git push that would require the launcher to fetch its archive.
                sync=None if submitted else sync,
                dry_run=dry_run,
                automatic=automatic,
                captured=before[0] if before else None,
                sources=before[2] if before else None,
            )
        # Never hold the archive lock while waiting for VIPER. A Spot rescue
        # can capture another edit while a periodic publication is stalled.
        checkpoint = outcome if isinstance(outcome, PendingCheckpoint) else None
        saved = checkpoint.message if checkpoint else outcome
        announce = (
            automatic
            and not dry_run
            and (emergency or (launch_root() / "watch-saves").is_file())
        )
        archive = f"Save ID: {checkpoint.ident}" if checkpoint else saved
        if emergency and not dry_run and (sync.commit or not uploads.done()):
            notify(f"{archive} · publication checks pending")
        installed = (
            sync.commit and not sync.error and not saved.startswith("partial · ")
        )
        queued = installed and private_project()
        if queued:
            record_checkpoint(checkpoint, pending=True)
            saved += f" · GitHub pending {checkpoint.ident}"
            if remote:
                saved += f" {sync.slug} {sync.branch} {sync.commit} {checkpoint.key}"
        elif private_project() and not sync.slug and remote and not dry_run:
            saved += " · GCS only"
        elif installed:
            progress.stage("Pushing and verifying the GitHub branch")
            try:
                git_sync.publish(repo, sync.slug, sync.branch, sync.commit)
                saved += f" · GitHub {sync.branch} {sync.commit[:7]} pushed"
            except (
                OSError,
                ValueError,
                RuntimeError,
                subprocess.SubprocessError,
            ) as exc:
                sync.error = str(exc)
        try:
            progress.stage("Checking VIPER publications")
            result = uploads.result()
            if submitted and handoff and result == regional.empty_receipt(target):
                raise RuntimeError("Submitted work has no VIPER handoff operation")
            if handoff and result == regional.empty_receipt(target):
                # Recheck after the recovery archive and Git synchronization.
                # This second probe is read-only even if new work appeared.
                if (
                    publications(repo, revision=rev, bucket=target, verify_empty=True)
                    != result
                ):
                    raise RuntimeError("Missing verified empty workspace receipt")
            elif handoff and not re.search(r" · handoff [0-9a-f]{32}\Z", result):
                raise RuntimeError("Missing regional handoff receipt")
            if initial is not None:
                publications(
                    repo,
                    dry_run=True,
                    revision=rev,
                    bucket=target,
                    require_complete=True,
                )
                if initial != recovery.pointers(repo):
                    raise RuntimeError("Pointers changed during rescue")
                if stage:
                    raise RuntimeError("Spot rescue before regional handoff")
        except (
            RuntimeError,
            OSError,
            TypeError,
            ValueError,
            subprocess.SubprocessError,
        ) as error:
            if automatic:
                print(f"VIPER publication check failed. {error}", file=sys.stderr)
                reason = (
                    "VIPER handoff incomplete"
                    if emergency and stage
                    else "VIPER publication incomplete"
                )
                if announce:
                    notify(f"{archive} · {reason}")
                return f"{saved} · {reason}"
            raise RuntimeError(f"{saved} · {error}") from error

        if sync.error:
            failure = f"{archive} · GitHub sync failed. {sync.error}"
            if automatic:
                if installed and checkpoint:
                    record_checkpoint(checkpoint, pending=True)
                if announce:
                    notify(failure)
                return failure
            raise RuntimeError(failure)
        if installed and not queued:
            # A later verified push of this branch also publishes earlier commits.
            with (launch_root() / "checkpoint.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                marker = launch_root() / "pending-github"
                with contextlib.suppress(OSError, ValueError):
                    _, key, _ = marker.read_text().splitlines()
                    if (
                        restore.repository_id(
                            git_sync.github_origin(repo), repo.name, sync.branch
                        )
                        in key.split("/")
                        and recovery.checkout_head(repo) == sync.commit
                        and recovery._branch(repo) == sync.branch
                    ):
                        marker.unlink()
        if checkpoint and automatic:
            if checkpoint.complete:
                try:
                    if not record_checkpoint(checkpoint):
                        return f"{saved} · superseded by a newer checkpoint"
                except OSError as error:
                    print(f"Checkpoint marker update failed. {error}", file=sys.stderr)
            if announce:
                status = (
                    "Autosave verified" if checkpoint.complete else "Partial autosave"
                )
                github = (
                    f" GitHub {sync.branch} · {sync.commit[:7]} pushed."
                    if sync.commit and checkpoint.complete
                    else ""
                )
                if queued:
                    github = f" GitHub pending {checkpoint.ident}."
                notify(f"{status}. {archive} (current branch only).{github}")
        elif emergency and saved.startswith("unchanged"):
            notify(saved)
    if not dry_run and before is not None:
        after = recovery_inputs(repo)
        if sync.commit and not saved.startswith("partial · "):
            before = (
                ((sync.branch, sync.commit, b"", b""), before[0][1]),
                before[1],
                ({}, 0),
            )
        if after[:2] != before[:2]:
            raise RuntimeError(
                "Project changed during save. Pause edits and uploads, then retry."
            )
        if after[2] != before[2] and not saved.startswith("partial · "):
            saved = f"partial · {saved} · untracked files changed during save"
        if managed and not handoff and not saved.startswith("partial · "):
            # Standalone records created during a Git archive need no operation
            # journal yet. A read-only plan catches these before normal release.
            try:
                publications(
                    repo,
                    dry_run=True,
                    revision=rev,
                    bucket=target,
                    require_complete=True,
                )
            except (
                RuntimeError,
                OSError,
                TypeError,
                ValueError,
                subprocess.SubprocessError,
            ) as error:
                raise RuntimeError(f"{saved} · {error}") from error
    return f"{saved} · {result}" if result else saved


def save_here(*, dry_run=False, instance_id=None, automatic=False, emergency=False):
    """Verify the remote VM and recover only its recorded launch checkout."""
    if instance_id and metadata("instance/id")[0] != instance_id:
        raise RuntimeError("VM identity changed")
    marker = launch_root() / "launch-project"
    if not marker.is_file():
        raise RuntimeError("Missing worker project metadata")
    project = marker.read_text().strip()
    if not project:
        checkouts = list((Path.home() / "projects").glob("*/.git"))
        if (launch_root() / "launch-revision").exists() or len(checkouts) > 1:
            raise RuntimeError(
                "Cannot identify a single project checkout. Preserve your work before release."
            )
        if not checkouts:
            return "skipped · no project"
        if not (launch_root() / "launch-bucket").is_file():
            raise RuntimeError("Found a checkout without a configured launch project")
        project = checkouts[0].parent.name
    return save_project(
        project,
        dry_run=dry_run,
        automatic=automatic,
        emergency=emergency,
        remote=bool(instance_id and not automatic),
    )


def acknowledged(root, key, checksum):
    """A retry from a different launcher cannot remove the local marker."""
    if not private_project():
        return False
    bucket = (root / "launch-bucket").read_text().strip()
    if not valid_bucket_name(bucket) or not re.fullmatch(
        r"vp/recovery/[0-9a-f]{32}/[0-9a-f]{32}/[0-9a-f-]+/[a-z0-9-]+\.tar\.gz", key
    ):
        return False
    obj = Cloud().call(f"{STORAGE}/{bucket}/o/" + key.replace("/", "%2F"), missing=True)
    return bool(
        obj
        and obj.get("md5Hash") == checksum
        and (obj.get("metadata") or {}).get("vp-publish") == "verified"
    )


def confirm_save(instance, ident, *, admitted=False):
    """Recheck the live checkout after the launcher's GitHub round trip."""
    if metadata("instance/id")[0] != instance or not private_project():
        raise RuntimeError("Worker identity changed")
    root = launch_root()
    repo = Path.home() / "projects" / (root / "launch-project").read_text().strip()
    revision = (root / "launch-revision").read_text().strip()
    bucket = (root / "launch-bucket").read_text().strip()
    journals = set((repo / ".viper/publications").glob("*/operation.json"))
    if admitted:
        # The public mount remains read-only. Never reopen the closed epoch.
        plan = ""
    else:
        plan = publications(
            repo,
            dry_run=True,
            revision=revision,
            bucket=staging_bucket() or bucket,
            require_complete=True,
        )
    if re.search(r"\b[1-9][0-9]* (pending|to retry)\b", plan):
        raise RuntimeError("VIPER publications still incomplete")
    with (root / "checkpoint.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        signature, key, _ = (root / "pending-github").read_text().splitlines()
        captured, operations, sources = recovery_inputs(repo)
        if (
            restore.recovery_id(key) != ident
            or {repo / path for path in operations} != journals
            or fingerprint(captured, sources) != signature
        ):
            raise RuntimeError(
                "Project changed during GitHub publication. Retry saving."
            )
        os.replace(root / "pending-github", root / "last-checkpoint")


def rescue(project):
    """Run the optional shutdown hook alongside project recovery on preemption."""
    repo = Path.home() / "projects" / project
    hook = Path.home() / ".config/vp/on-preempt"
    work = []
    checkpoint = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        if hook.is_file() and os.access(hook, os.X_OK):
            work.append(
                pool.submit(
                    subprocess.run,
                    [hook],
                    cwd=repo if repo.is_dir() else Path.home(),
                    check=True,
                    timeout=95,
                )
            )
        checkpoint = pool.submit(save_here, automatic=True, emergency=True)
        work.append(checkpoint)
        for task in concurrent.futures.as_completed(work):
            if error := task.exception():
                if task is checkpoint:
                    notify(
                        "Spot autosave failed. Check vp restore list --all for earlier saves."
                    )
                print("Preemption cleanup failed:", error, file=sys.stderr)
            elif isinstance(task.result(), str):
                if task is checkpoint and task.result().startswith("skipped"):
                    notify(task.result())
                else:
                    print(task.result())


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] in ("--confirm-save", "--confirm-handoff"):
        confirm_save(*sys.argv[2:], admitted=sys.argv[1] == "--confirm-handoff")
        print("verified")
        sys.exit(0)
    if len(sys.argv) == 3 and sys.argv[1] == "--check-bucket":
        try:
            check_recovery_bucket(Cloud(), sys.argv[2], worker=True)
        except (ValueError, RuntimeError) as error:
            sys.exit(str(error))
        sys.exit(0)
    if len(sys.argv) == 5 and sys.argv[1] in (
        "--viper-save",
        "--viper-handoff",
        "--viper-check-empty",
        "--viper-save-plan",
        "--viper-save-verify",
    ):
        sys.exit(
            save_viper(
                sys.argv[1] in ("--viper-save-plan", "--viper-save-verify"),
                sys.argv[2:],
                handoff=sys.argv[1] == "--viper-handoff",
                verify_empty=sys.argv[1] == "--viper-check-empty",
                require_complete=sys.argv[1] == "--viper-save-verify",
            )
        )
    if sys.argv[1:] in (["--retry-failed"], ["--check-publications"]):
        sys.exit(retry_failed(sys.argv[1] == "--check-publications"))
    if len(sys.argv) == 3 and sys.argv[1] == "--checkpoint":
        print(save_here(instance_id=sys.argv[2], automatic=True), flush=True)
        sys.exit(0)
    wait()
    print("Spot preemption notice received")
    # Leave a margin for shutdown and a late metadata response.
    def incomplete(*_):
        os.write(2, b"Spot rescue incomplete: verification or handoff timed out\n")
        os._exit(1)

    signal.signal(signal.SIGALRM, incomplete)
    signal.alarm(105)
    project = sys.argv[1] if len(sys.argv) > 1 else ""
    notify(
        "Spot VM is being reclaimed. "
        + (
            "Saving current branch. Check vp restore list --all after disconnect."
            if project
            else "Checking ~/projects for work to save."
        )
    )
    rescue(project)
