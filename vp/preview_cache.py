"""Short-lived, local forecasts for --plan only. Never authorize a launch."""

import json
import os
import stat
import tempfile
import time
from pathlib import Path

from . import regional, runtime_inputs
from .capacity_advisor import ADVICE_TTL
from .pricing import FRESH_SECONDS, valid_rate

ROOT = Path.home() / ".cache/vp/previews-v1"
_OPTIONS = (
    "kind",
    "duration",
    "model",
    "machine",
    "gpu",
    "count",
    "region",
    "zone",
    "nat",
    "image",
    "flex_wait",
)
_SENSITIVE = ("scp", "run", "restore", "tunnel")


def _request(args, settings, options):
    return [
        settings.project,
        settings.account,
        settings.service_account,
        settings.github_account,
        settings.workflow_region,
        settings.regions,
        options,
        {name: getattr(args, name, None) for name in _OPTIONS},
    ]


def _slot(args, settings, options):
    # The slot only schedules authentication. Reading a result always requires
    # the full identity, including the current commit and private settings.
    return runtime_inputs.fingerprint(_request(args, settings, options))[:2]


def candidate(args, settings, options):
    if ROOT is None or args.refresh:
        return False
    try:
        path = ROOT / _slot(args, settings, options)
        return 0 <= time.time() - path.lstat().st_mtime < ADVICE_TTL
    except (OSError, TypeError, ValueError):
        return False


def _key(args, settings, options, source):
    identity = _request(args, settings, options)
    if source:
        identity.extend([source.name, source.origin, source.branch, source.revision])
    handoff = None
    if getattr(args, "handoff", None):
        handoff = regional._private_json(Path(args.handoff).expanduser().absolute())
        regional._validate_settings(settings, handoff)
    return _slot(args, settings, options), runtime_inputs.fingerprint([identity, handoff]), handoff


def _age(report):
    """A slow lookup must not extend the lifetime of the earliest observation."""
    if any(
        name in report
        for name in (*_SENSITIVE, "handoff", "pricing_error", "preview_age_seconds")
    ):
        return None
    absent = f"{report['machine']} absent from Compute machine inventory"
    if any(
        reason != absent and reason != (
            f"The resource 'projects/{report.get('project')}/regions/{region}/subnetworks/default' was not found"
        )
        for region, reason in report["excluded"].items()
    ):
        return None
    now = time.time()
    if not 0 <= now - report.get("inventory_checked_at", now) < FRESH_SECONDS:
        return None
    ages = []
    for row in report["ranked"]:
        age = now - row["checked_at"]
        if not 0 <= age < ADVICE_TTL or not valid_rate(row.get("compute_usd_per_hour")):
            return None
        if row["source"] not in {
            "standard",
            "capacity advisor",
            "zonal capacity advisor",
        }:
            return None
        if report["model"] != "STANDARD" and row.get("obtainability") is None:
            return None
        ages.append(age)
    return int(max(ages)) if ages else None


def _private(path, kind):
    info = path.lstat()
    return (
        kind(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
    )


def lookup(args, settings, options, source):
    """Return a save key and an optional advisory report. Refresh evicts first."""
    if (
        ROOT is None
        or not args.plan
        or bool(args.project) != bool(source)
        or settings.account == settings.service_account
        or any(getattr(args, name, None) is not None for name in _SENSITIVE)
    ):
        return None, None
    try:
        ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not _private(ROOT, stat.S_ISDIR):
            return None, None
        if args.refresh:
            (ROOT / _slot(args, settings, options)).unlink(missing_ok=True)
            return None, None
        key = _key(args, settings, options, source)
    except (OSError, ValueError, TypeError):
        return None, None
    slot, digest, handoff = key
    # Bound disk use to 256 slots. A collision fails the full digest check.
    path = ROOT / slot
    try:
        if _private(path, stat.S_ISREG):
            entry = json.loads(path.read_bytes())
            report = entry["report"]
            if entry["digest"] == runtime_inputs.fingerprint([digest, report]):
                age = _age(report)
                if age is not None:
                    report["preview_age_seconds"] = age
                    if handoff:
                        report["handoff"] = handoff
                    report.pop("dirty", None)
                    if source and source.dirty:
                        report["dirty"] = True
                    return key, report
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return key, None


def save(key, report):
    """Only complete live results can populate a forecast."""
    if key is None or ROOT is None:
        return
    try:
        slot, digest, handoff = key
        report = report.copy()
        if report.pop("handoff", None) != handoff:
            return
        if _age(report) is None or not _private(ROOT, stat.S_ISDIR):
            return
        entry = {
            "report": report,
            "digest": runtime_inputs.fingerprint([digest, report]),
        }
        data = json.dumps(entry, allow_nan=False)
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            path = Path(directory) / "report"
            path.write_text(data)
            path.chmod(0o600)
            path.replace(ROOT / slot)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
