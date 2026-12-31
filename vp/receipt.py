"""Present one worker launch consistently for humans and scripts."""

import json
import re
from datetime import datetime

from . import accounts, latency, nomenclature, pricing


def block(title, rows):
    """Align visible fields and keep each value with its label."""
    fields = [(key, value) for key, value in rows if value]
    width = max((len(key) for key, _ in fields), default=0)
    lines = [f"  {key:<{width}}  {value}" for key, value in fields]
    return "\n".join([title, "", *lines]) if lines else title


def recovery_details(title, parts, *, branch="", bucket=""):
    """Group recovery counts while retaining warnings and older worker details."""
    git, viper, notes = [], [], []
    github = ""
    sources = pointers = 0
    for part in parts:
        if match := re.fullmatch(r"(\d+) tracked changes?", part):
            git.append(f"{match[1]} changed")
        elif match := re.fullmatch(r"(\d+) untracked files?", part):
            sources = int(match[1])
            git.append(f"{sources} new")
        elif match := re.fullmatch(r"(\d+) untracked VIPER pointers", part):
            pointers = int(match[1])
        elif match := re.fullmatch(r"(\d+) VIPER pointers?", part):
            unit = "reference" if match[1] == "1" else "references"
            viper.append(f"{match[1]} {unit}")
        elif match := re.fullmatch(r"(\d+) published", part):
            n = match[1]
            unit = "publication" if n == "1" else "publications"
            viper.append(f"{n}/{n} {unit} complete")
        elif re.fullmatch(r"\d+ (retried|to retry|pending)", part):
            viper.append(part)
        elif part.startswith("GitHub "):
            github = part.removeprefix("GitHub ")
            if match := re.fullmatch(r"(\S+) ([0-9a-f]+) pushed", github):
                github = f"{match[1]} · {match[2]} · pushed ✓"
        elif part.startswith("gs://") and not bucket:
            bucket = part
        else:
            notes.append(("Note", part))
    if pointers:
        unit = "pointer" if pointers == 1 else "pointers"
        notes.insert(
            0,
            (
                "Untracked",
                f"{sources + pointers} total · {pointers} VIPER {unit} + {sources} other files",
            ),
        )
    return block(
        title,
        [
            ("Branch", branch),
            ("GitHub", github),
            ("Git", " · ".join(git)),
            ("VIPER", " · ".join(viper)),
            ("Bucket", bucket),
            *notes,
        ],
    )


def save(label, message):
    """Render only at the terminal boundary. SSH and release consume the original."""
    parts = message.split(" · ")
    if parts[0] == "preview":
        return recovery_details(f"Save preview · {label}", parts[1:])
    if parts[0] == "Periodic saves every 5 minutes":
        rows = [("Interval", "Every 5 minutes")]
        for part in parts[1:]:
            if part.startswith("GitHub pending "):
                rows.append(
                    (
                        "GitHub",
                        "Push pending · archive "
                        + part.removeprefix("GitHub pending "),
                    )
                )
            elif part.startswith("notifications "):
                rows.append(("Notifications", part.removeprefix("notifications ")))
            else:
                rows.append(("Last save", part.removeprefix("Save ID: ")))
        return block(f"Autosave · {label}", rows)
    partial = parts[0] == "partial"
    if partial:
        parts = parts[1:]
    if len(parts) >= 3 and parts[0] == "saved":
        action = "Warning: partial save for" if partial else "✓ Saved"
        return recovery_details(f"{action} {label} · {parts[1]}", parts[2:])
    return f"{label}  {message}"


def show_selection(selection, *, indent=7, limit=None):
    """Explain a planned or actual image choice, keeping the receipt concise."""
    prefix = " " * indent
    print(f"{prefix}{selection['match'].capitalize()} · {selection['reason']}")
    changes = selection.get("changes") or []
    for change in changes[:limit]:
        print(f"{prefix}{change}")
    if limit is not None and len(changes) > limit:
        print(f"{prefix}… and {len(changes) - limit} more")


def show_runtime(runtime):
    """Keep full cache keys and quote fields in the machine-readable receipt."""
    region = runtime["region"] or "no eligible region"
    print(f"\nRuntime layers · {region}")
    if not runtime["layers"]:
        print(f"  {runtime['action']} · {runtime['reason']}")
    for name, layer in runtime["layers"].items():
        print(f"  {name:<18} {layer['action']:<12} {layer['reason']}")
        size = layer["expected_bytes"]
        charge = layer["cost_usd"]
        if size or charge is None:
            quote = layer["quote_reason"] if charge is None else f"${charge:.4f}"
            amount = f"{size:,} bytes · " if size is not None else ""
            print(f"    {amount}{quote}")


def saved_work(saved):
    """Show the save ID and any commits made after launch."""
    if saved["head"] != saved["base"]:
        return f"{saved['id']} · HEAD {saved['head'][:12]}"
    return saved["id"]


def emit(kind, lease, direct, *, as_json=False):
    """Emit a single receipt after setup, before opening any interactive session."""
    from . import lifecycle

    if as_json:
        print(json.dumps({**lease, "connect": direct}, indent=2), flush=True)
        return

    def when(epoch):
        return (
            datetime.fromtimestamp(epoch).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        )

    def field(key, value):
        print(f"  {key:<15} {value}")

    def show_network(net):
        field("Subnet", net["subnet"])
        if net.get("private_google_access"):
            field("Google APIs", "Private Google Access")
            return
        field("Router", net.get("router", "—"))
        field("Router ID", net.get("id", "—"))
        field("Cloud NAT", net.get("nat", "create temporary gateway"))
        if net.get("managed"):
            field("Cleanup", "automatic after the last private VM")
            field("Execution", net["execution"])
        elif not net["create"]:
            field("Cleanup", "external")

    print(f"\n{kind.upper()} worker")
    field(nomenclature.VM_NAME_LABEL, lease["name"])
    field("GCP project", lease["project"])
    field("Zone", lease["zone"])
    field("Machine", lease["machine"])
    for accelerator in lease.get("accelerators", []):
        field("Accelerator", f"{accelerator['count']} × {accelerator['type']}")
    field("Model", lease["model"].replace("_", "-").capitalize())
    field("Status", lease["status"])
    field("Runtime limit", lifecycle.clock(lease["seconds"]))
    field("Deadline", when(lease["deadline"]))
    field("Image", lease["image"])
    if selection := lease.get("image_selection"):
        show_selection(selection, indent=18, limit=5)
    if lease.get("code_project"):
        field("Project", lease["code_project"])
        field("Branch", lease["branch"])
        if lease.get("revision"):
            field(
                "Launch commit" if lease.get("restore") else "Commit", lease["revision"]
            )
        if saved := lease.get("restore"):
            field("Restored", saved_work(saved))
    if stage := lease.get("handoff"):
        field("Public dataset", f"https://huggingface.co/datasets/{stage['repository']}")
        field("On release", "Publish registered VIPER snapshots through a regional CPU")
    if upload := lease.get("scp"):
        field("Data", f"{upload} · automatic downloads skipped")
    if key := lease.get("github_deploy_key"):
        field("GitHub", f"{key['repository']} · unattended pushes enabled")
    elif repo := lease.get("github_parent_repository"):
        field("GitHub", f"{repo} · parent deploy key · unattended pushes enabled")
    if lease.get("tunnel") == "ready":
        field("Tunnel", "Desktop Commander · ready")
    if lease.get("preemption_notice_seconds"):
        field("Spot notice", f"{lease['preemption_notice_seconds']}s")
    if lease.get("build_source"):
        field("Build source", lease["build_source"])
    field(nomenclature.GCP_INSTANCE_ID_LABEL, lease["id"])
    if "boot_disk_gib" in lease:
        field("Boot disk", f"{lease['boot_disk_gib']} GiB")
    field("Boot disk ID", lease["disk_id"])
    if lease.get("cache_image"):
        field("Cache image", lease["cache_image"])
        field("Cache disk", f"{lease['cache_disk_gib']} GiB · {lease['cache_disk_id']}")
    field("Lease ID", lease["lease"])

    if lease.get("runtime"):
        show_runtime(lease["runtime"])
    if lease.get("setup"):
        print("\nSetup")
        for message in lease["setup"]:
            label, _, value = message.partition(" · ")
            if label == "VIPER bucket":
                field(label, value)
            elif label == "Environment ready" and " · " in value:
                packages, python = value.split(" · ", 1)
                field("Environment", f"{python} · {packages}")
            elif label in ("Automatic saves", "VIPER") and value:
                field(label, value)
            elif label == "Libraries":
                # Keep a distribution and its version on the same line.
                line = ""
                for item in value.split(" · "):
                    if line and len(line) + 3 + len(item) > 70:
                        field(label, line)
                        label, line = "", ""
                    line = f"{line} · {item}" if line else item
                field(label, line)
            else:
                print(f"  {message}")

    for number, attempt in enumerate(lease["attempts"], 1):
        place = attempt["placement"]
        print(f"\nPlacement {number} · {attempt['status']}")
        field("Location", f"{place['region']} · {place['zone']}")
        if price := pricing.hourly_label(place, lease["model"]):
            field("Compute", price)
        if timing := latency.label(place):
            field("SSH round trip", timing)
        field("Source", place["source"])
        field("Checked", when(place["checked_at"]))
        if place.get("obtainability") is not None:
            field("Obtainable", f"{place['obtainability']:.0%}")
        if place.get("estimated_spot_seconds") is not None:
            field(
                "Spot forecast", pricing.compact_time(place["estimated_spot_seconds"])
            )
        field("Queue limit", lifecycle.clock(attempt["queue_seconds"]))
        field("Request ID", attempt["request_id"])
        field("Operation", attempt["operation"])
        for error in attempt.get("error", {}).get("errors", []):
            field(
                "Error", f"{error.get('code', '')} {error.get('message', '')}".strip()
            )
        if attempt["network"] != lease["network"]:
            show_network(attempt["network"])

    print("\nNetwork")
    show_network(lease["network"])
    print("\nManagement")
    label = accounts.invocation_label.get()
    suffix = f" --account {label}" if label else ""
    field("Status", f"vp status {lease['name']}{suffix}")
    field("Save preview", f"vp save {lease['name']} --plan{suffix}")
    field("Release", f"vp release {lease['name']}{suffix}")
    print(f"\nDirect SSH\n{direct}\n", flush=True)
