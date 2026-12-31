"""Resolve live targets, preserve paid runtime across stops and restore the same VM."""

import fcntl
import json
import re
import shlex
import socket
import subprocess
import sys
import time
import uuid

from . import (
    accounts,
    handoff,
    leases,
    metadata,
    network,
    nomenclature,
    progress,
    receipt,
    regional,
)
from .cloud import Cloud, error_message, instances
from .leases import deadline, timestamp
from .ownership import owner_id, owns
from .project import connection, ssh_route
from .ssh_config import PREFIX as WORKLOAD
from .ssh_config import role, sync

ERRORS = (RuntimeError, ValueError, TypeError, OSError, subprocess.SubprocessError)


def inventory(cloud):
    """Discover workers for this project and launch account only."""
    owner = owner_id(cloud)
    progress.stage("Checking VM status")
    rows = instances(
        cloud,
        "vp-owner",
        owner,
        "name,id,zone,status,labels,networkInterfaces(networkIP),creationTimestamp,machineType,guestAccelerators,metadata/items(key,value),"
        "disks(boot,diskSizeGb),lastStartTimestamp,lastStopTimestamp,scheduling,"
        "resourceStatus/scheduling/terminationTimestamp",
    )
    result = []
    for vm in rows:
        labels = vm.get("labels") or {}
        if not owns(vm, owner) or not re.fullmatch(
            r"[0-9a-f]{32}", labels.get("vp-lease", "")
        ):
            continue
        try:
            kind = role(vm["name"])
        except ValueError:
            continue
        if labels.get("workload") != WORKLOAD[kind]:
            continue
        result.append(
            dict(
                vm,
                zone=vm["zone"].rsplit("/", 1)[-1],
                metadata={"items": [{"key": "vp-owner", "value": owner}]},
            )
        )
    return result


def remaining(vm, record):
    """Return remaining seconds, counting only time spent running."""
    if vm["status"] == "RUNNING":
        return max(0, deadline(vm) - int(time.time()))
    if vm["status"] != "TERMINATED":
        return None
    # A failed start may already have shortened maxRunDuration. Never subtract
    # the previous run twice. The saved budget belongs to exactly one boot.
    if (
        vm.get("lastStartTimestamp")
        and record.get("paused_boot") == timestamp(vm["lastStartTimestamp"])
        and "remaining" in record
    ):
        return record["remaining"]
    if vm.get("lastStartTimestamp") and vm.get("lastStopTimestamp"):
        end = deadline(vm)
        if record.get("deadline") and record.get("boot") == timestamp(
            vm["lastStartTimestamp"]
        ):
            end = min(end, record["deadline"])
        return max(0, end - timestamp(vm["lastStopTimestamp"]))
    return None


def clock(seconds):
    """Render an elapsed duration or an unavailable value."""
    if seconds is None:
        return "—"
    return f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}"


def local(cloud, vm):
    """Load only the local lease matching this project, VM and zone."""
    owner = owner_id(cloud)
    path = leases.path_for(vm["name"], owner)
    if not path.is_file():
        return {}
    rec = json.loads(path.read_text())
    if not isinstance(rec, dict):
        raise TypeError("Invalid local lease")
    if (
        rec.get("project") == cloud.project
        and rec.get("owner") == owner
        and owns(vm, owner)
        and rec.get("zone") == vm["zone"]
        and rec.get("name") == vm["name"]
        and rec.get("id") == str(vm["id"])
        and rec.get("disk_id")
        and rec.get("lease")
        and rec["lease"] == vm["labels"].get("vp-lease")
    ):
        return rec
    return {}


def _target(role_name, vm):
    """Identify a worker without consulting local leases or its schedule."""
    state = vm.get("status")
    row = {
        "role": role_name,
        "name": vm["name"],
        "zone": vm["zone"],
        "state": "STOPPED" if state == "TERMINATED" else state,
    }
    if not isinstance(state, str) or not state:
        row.update(state=None, error="Missing VM state.")
    return row


def _worker(target, vm):
    """Expose only the fields shared by status, time and cost."""
    schedule = vm.get("scheduling")
    model = schedule.get("provisioningModel") if isinstance(schedule, dict) else None
    state = vm.get("status")
    row = _target(target, vm)
    row["target"] = row.pop("role")
    row["model"] = model
    if not isinstance(model, str) or not model:
        row["model"] = None
        # A pending request can still be waiting for its first schedule.
        if state in ("RUNNING", "TERMINATED"):
            row["error"] = "Missing provisioning model."
    return row


def _finish(rows, as_json):
    """Report successful rows and identify failures for individual workers."""
    errors = [(label, row["error"]) for label, row in rows if "error" in row]
    if as_json:
        print(json.dumps([row for _, row in rows], allow_nan=False))
    else:
        for label, detail in errors:
            print(f"{label}  {detail}", file=sys.stderr)
    return int(bool(errors))


def time_detail(row):
    """Describe the live or paused runtime using the same values as JSON."""
    state, model, seconds = row["state"], row["model"], row["remaining_seconds"]
    if not state:
        return "state unavailable"
    if state == "PENDING" and model == "FLEX_START":
        return "queued"
    if state == "STOPPED":
        return "stopped" if seconds is None else f"paused, {clock(seconds)} left"
    if state != "RUNNING":
        return state.lower()
    if seconds is None:
        return "time unavailable"
    if not seconds:
        return "limit reached"
    return f"up to {clock(seconds)}" if model == "SPOT" else f"{clock(seconds)} left"


def report_rows(cloud, targets, *, as_json=False):
    """Expand read-only filters in one pass. Keep ownership actions single-VM."""
    rows = inventory(cloud)
    matches = {}
    for vm in sorted(rows, key=lambda v: v["name"]):
        name = vm["name"]
        target = role(name)
        if not targets or target in targets or name in targets:
            matches.setdefault(target, []).append(vm)
    found = set(matches) | {vm["name"] for group in matches.values() for vm in group}
    missing = set(targets) - found
    if missing:
        raise ValueError("No matching VM for " + ", ".join(sorted(missing)))
    if not matches and not as_json:
        print("No allocated VMs.")
    result = []
    for target, machines in matches.items():
        for vm in machines:
            label = vm["name"] if len(machines) > 1 or vm["name"] in targets else target
            result.append((target, label, vm))
    return result


def list_targets(cloud, *, as_json=False):
    """Show exact target names even when a role has only one worker."""
    rows = [
        (label, _target(target, vm))
        for target, label, vm in report_rows(cloud, [], as_json=as_json)
    ]
    if rows and not as_json:
        width = max(len(row["name"]) for _, row in rows)
        zone = max(4, max(len(row["zone"]) for _, row in rows))
        print(f"{'NAME':<{width}}  ROLE  {'ZONE':<{zone}}  STATE")
        for _, row in rows:
            print(
                f"{row['name']:<{width}}  {row['role']:<4}  "
                f"{row['zone']:<{zone}}  {row['state'] or '—'}"
            )
    return _finish(rows, as_json)


def _runtime(cloud, targets, *, as_json, show_local):
    rows = []
    for target, label, vm in report_rows(cloud, targets, as_json=as_json):
        row = _worker(target, vm)
        row["remaining_seconds"] = None
        rows.append((label, row))
        if "error" in row:
            continue
        resources = vm.get("resourceStatus", {})
        if not isinstance(resources, dict) or not isinstance(
            resources.get("scheduling", {}), dict
        ):
            row["error"] = "Invalid worker schedule."
            continue
        try:
            rec = local(cloud, vm) if show_local or row["state"] == "STOPPED" else {}
            if show_local:
                row["local"] = bool(rec)
            seconds = remaining(vm, rec)
            if type(seconds) is int and seconds >= 0:
                row["remaining_seconds"] = seconds
        except (KeyError, OSError, TypeError, ValueError):
            row["error"] = "Cannot read the runtime limit or local lease."
        if row["state"] in ("RUNNING", "STOPPED") and row["remaining_seconds"] is None:
            row.setdefault("error", "Time unavailable. Check the launch computer.")
    return rows


def time_left(cloud, targets, *, as_json=False):
    """Print remaining runtime for each selected worker."""
    rows = _runtime(cloud, targets, as_json=as_json, show_local=False)
    if not as_json:
        for label, row in rows:
            model = (row["model"] or "—").replace("_", "-").capitalize()
            print(f"{label}  {model} · {time_detail(row)}")
    return _finish(rows, as_json)


def status(cloud, targets, *, as_json=False):
    """Show current VM state and whether a matching local lease exists."""
    rows = _runtime(cloud, targets, as_json=as_json, show_local=True)
    if rows and not as_json:
        print(
            f"TARGET  STATE        MODEL       TIME LEFT  ZONE                   LOCAL  {nomenclature.VM_NAME}"
        )
        for _, row in rows:
            local_lease = "—" if "local" not in row else "yes" if row["local"] else "no"
            print(
                f"{row['target']:7} {row['state'] or '—':12} {row['model'] or '—':11} {clock(row['remaining_seconds']):10} "
                f"{row['zone']:22} {local_lease:6} {row['name']}"
            )
        if any(row["state"] == "STOPPED" for _, row in rows):
            print("Stopped VMs retain their disks. Release them when finished.")
    return _finish(rows, as_json)


def select(cloud, short, name=None, *, rows=None, missing_ok=False):
    """Select exactly one worker, rejecting ambiguous short names."""
    rows = [
        vm
        for vm in (inventory(cloud) if rows is None else rows)
        if role(vm["name"]) == short and (name is None or vm["name"] == name)
    ]
    if len(rows) > 1:
        if name:
            raise RuntimeError(
                f"Multiple VMs named {name}. Check the zones in vp status."
            )
        raise RuntimeError(
            f"Multiple {short} VMs. Use {nomenclature.VM_NAME} from vp status."
        )
    if not rows and name and not missing_ok:
        raise RuntimeError(f"No matching {short} VM named {name}.")
    return rows[0] if rows else None


def usage(vm, rec, duration, now):
    """Return wall time and billable compute seconds in the trailing window."""
    created = timestamp(vm["creationTimestamp"])
    started = timestamp(vm["lastStartTimestamp"])
    stopped = timestamp(vm["lastStopTimestamp"]) if vm.get("lastStopTimestamp") else 0
    history = rec.get("runs", {})
    if not isinstance(history, dict):
        raise TypeError("Invalid local runtime history")
    runs = {int(k): v for k, v in history.items()}
    # After a second stop the API exposes only the latest boot and stop.
    unknown_history = not rec and vm["status"] == "TERMINATED"
    resumed = unknown_history or any(k < started for k in runs) or 0 < stopped < started
    since = (
        max(created, now - duration) if duration else (started if resumed else created)
    )
    if (unknown_history and since < started) or (
        since < stopped < started and not runs
    ):
        raise ValueError(
            "Prior runtime unavailable. Check cost on the launch computer."
        )
    if vm["status"] == "RUNNING":
        runs[started] = now
    elif stopped >= started:
        runs[started] = stopped
    elif started not in runs:
        raise ValueError("Missing stop time. Check vp status.")
    seconds = 0
    for begin, end in runs.items():
        overlap = max(0, min(now, end) - max(since, begin))
        # Compute Engine applies a one-minute minimum at each start.
        seconds += max(60, overlap) if since <= begin <= now else overlap
    return max(0, now - since), seconds


def _boot_size(vm):
    """A partial Compute response can omit the boot disk or its size."""
    disks = vm.get("disks")
    if isinstance(disks, list):
        for disk in disks:
            if isinstance(disk, dict) and disk.get("boot"):
                size = str(disk.get("diskSizeGb"))
                return int(size) if size.isdecimal() else None
    return None


def _storage_size(vm):
    """Count all balanced persistent disks, rejecting incomplete size information."""
    disks = vm.get("disks")
    if not _boot_size(vm) or not isinstance(disks, list):
        return None
    sizes = [str(d.get("diskSizeGb")) if isinstance(d, dict) else "" for d in disks]
    if any(not size.isdecimal() or int(size) <= 0 for size in sizes):
        return None
    return sum(map(int, sizes))


def cost(cloud, targets, duration, *, as_json=False):
    """Print compute and persistent disk charges within the requested window."""
    from .pricing import price_list, rate_model, shape_key, valid_rate

    workers = report_rows(cloud, targets, as_json=as_json)
    now = int(time.time())
    rows, pending = [], []
    for target, label, vm in workers:
        row = _worker(target, vm)
        rows.append((label, row))
        row["cost_usd"] = None
        if "error" in row or row["state"] not in ("RUNNING", "STOPPED"):
            continue
        if not vm.get("creationTimestamp") or not vm.get("lastStartTimestamp"):
            row["error"] = "Missing creation or start time."
            continue
        try:
            elapsed, compute = usage(vm, local(cloud, vm), duration, now)
        except (KeyError, OSError, TypeError, ValueError):
            row["error"] = "Runtime unavailable. Check cost on the launch computer."
            continue
        row.update(elapsed_seconds=elapsed, billable_seconds=compute)
        machine = vm.get("machineType")
        if not isinstance(machine, str) or not machine or machine.endswith("/"):
            row["error"] = "Missing machine type."
            continue
        machine = machine.rsplit("/", 1)[-1]
        region = row["zone"].rsplit("-", 1)[0]
        model = rate_model(row["model"])
        if model not in ("standard", "spot", "flex_start"):
            row["error"] = "Unsupported provisioning model."
            continue
        size = _storage_size(vm)
        if not size:
            row["error"] = "Missing persistent disk size."
            continue
        row["rate_model"] = model
        accelerators = vm.get("guestAccelerators", [])
        if accelerators:
            # Integrated accelerators are already included in the machine total.
            shape = cloud.call(f"/zones/{row['zone']}/machineTypes/{machine}")
            if not shape.get("accelerators"):
                if len(accelerators) != 1:
                    row["error"] = (
                        "No complete pricing for this accelerator configuration."
                    )
                    continue
                gpu = accelerators[0]
                machine = shape_key(
                    machine,
                    gpu["acceleratorType"].rsplit("/", 1)[-1],
                    gpu["acceleratorCount"],
                )
        pending.append((row, (machine, region, model), size))

    if pending:
        progress.stage("Looking up compute and disk prices")
        needed = {key for _, key, _ in pending}
        kinds = {role(row["name"]) for row, _, _ in pending}
        rates = price_list(
            cloud,
            False,
            needed=needed,
            kind=next(iter(kinds)) if len(kinds) == 1 else None,
        )["prices"]
        for row, (machine, region, model), size in pending:
            hourly = rates.get(machine, {}).get(region, {}).get(model)
            monthly = rates.get("pd-balanced", {}).get(region)
            if not valid_rate(hourly) or not valid_rate(monthly):
                row["error"] = f"Incomplete compute or disk prices in {region}."
                continue
            row["cost_usd"] = (
                hourly * row["billable_seconds"]
                + monthly * size * row["elapsed_seconds"] / 730
            ) / 3600

    if not as_json:
        for label, row in rows:
            usd = row["cost_usd"]
            if "error" in row:
                continue
            if usd is None:
                print(f"{label}  {row['state']}  cost unavailable")
            else:
                amount = "<$0.0001" if 0 < usd < 0.0001 else f"~${usd:.4f}"
                print(f"{label}  {clock(row['elapsed_seconds'])}  {amount}")
    return _finish(rows, as_json)


def forward_agent(cloud, vm, *, record=None):
    """Allow the launcher agent only on a known NAT-backed lease."""
    if getattr(getattr(cloud, "settings", None), "ssh_forward_agent", False) is not True:
        return False
    if record is None:
        # Launch passes the admitted lease. Reconnect passes an inventory row.
        record = vm if "network" in vm else local(cloud, vm)
    route = record.get("network") or {}
    return bool(route.get("nat")) and not route.get("private_google_access")


def connect(cloud, vm, *, announce=True, ready=False):
    """Verify an IAP connection and install the local SSH alias."""
    short = role(vm["name"])
    if vm.get("status") not in ("RUNNING", "allocated"):
        raise RuntimeError(
            f"{vm['name']} is {vm['status']}. Use vp start {vm['name']} if stopped."
        )
    # gcloud establishes the instance-specific host key before the alias probe.
    if not ready:
        connection(cloud, vm)
    progress.stage(f"Verifying SSH for {short}")

    # Scope the reconciliation to the same verified launch identity.
    def live():
        return {
            row["name"] for row in inventory(cloud) if row["status"] == "RUNNING"
        } | {vm["name"]}

    alias = sync(
        short,
        vm["name"],
        str(vm["id"]),
        project=cloud.project,
        account=cloud.account,
        zone=vm["zone"],
        forward_agent=forward_agent(cloud, vm),
        live=live,
    )
    if announce:
        print(
            f"Connect to {vm['name']} with\nssh {alias}",
            file=sys.stderr,
        )


def attach_tunnel(cloud, target, resource, *, plan=False, as_json=False, verbose=False):
    """Attach only to an existing worker belonging to the active account and project."""
    from . import gcp_setup, worker

    if plan or cloud.account != cloud.service_account:
        gcp_setup.check_tunnel_secret(cloud, resource)
    name = local_name()
    host = None
    if name:
        if role(name) != target:
            raise ValueError(f"This worker is a {role(name)}, not a {target}.")
        if (
            cloud.account != cloud.service_account
            or metadata.read("instance/name")[0] != name
        ):
            raise ValueError(
                "Expected the current VM and its attached service account."
            )
        owner_id(cloud)  # Verify the attached identity, project and launch owner.
        ident = metadata.read("instance/id")[0]
        if not ident.isascii() or not ident.isdecimal():
            raise ValueError("Invalid worker instance ID.")
        if not plan:
            gcp_setup.ensure_tunnel_access(cloud, resource)
    else:
        vm, host = _remote_tunnel(cloud, target, resource, plan=plan)
        name, ident = vm["name"], vm["id"]
    if plan:
        print(
            json.dumps({"name": name, "tunnel": "planned"})
            if as_json
            else receipt.block(
                "Would attach a tunnel",
                [
                    ("Worker", name),
                    ("Project", cloud.project),
                    ("Account", cloud.account),
                    ("Secret", "Google Secret Manager version enabled"),
                ],
            )
        )
        return
    progress.stage("Connecting the existing worker to OpenAI")
    worker.install_tunnel(ident, resource, host=host, verbose=verbose)
    print(
        json.dumps({"name": name, "tunnel": "ready"})
        if as_json
        else f"Tunnel ready · {name}"
    )


def _remote_tunnel(cloud, target, resource, *, plan):
    """Find and reserve a remote worker only when running off the VM."""
    from . import worker

    vm = select(
        cloud,
        target,
        rows=[row for row in inventory(cloud) if row["status"] == "RUNNING"],
    )
    if not vm or vm["status"] != "RUNNING":
        raise ValueError(f"No running {target} worker in {cloud.project}.")
    name = vm["name"]
    scope = f"/zones/{vm['zone']}"
    path = f"{scope}/instances/{name}"
    current = cloud.call(path)
    if (
        not leases.matches_resource(current, name, vm["id"])
        or not owns(current, owner_id(cloud))
        or current["status"] != "RUNNING"
        or [s["email"] for s in current.get("serviceAccounts", [])]
        != [cloud.service_account]
    ):
        raise ValueError(
            "Worker identity changed or the attached service account differs."
        )
    # A projectless SSH checkout may only have access to Google APIs.
    # Verify internet egress before reserving a tunnel label.
    network.egress(cloud, vm["zone"].rsplit("-", 1)[0], "existing")
    label = worker.prepare_tunnel(cloud, resource, vm=current, plan=plan)
    if plan:
        return vm, None
    host = connection(cloud, vm)
    labels = current["labels"]
    if not labels.get("vp-tunnel"):
        op = cloud.call(
            path + "/setLabels",
            "POST",
            {
                "labelFingerprint": current["labelFingerprint"],
                "labels": {**labels, "vp-tunnel": label},
            },
        )
        result = cloud.wait(scope, op)
        if "error" in result:
            raise RuntimeError(error_message(result["error"]))
        worker.check_tunnel(cloud, label, lease=vm)
    return vm, host


def refresh(cloud, short, name):
    """Reconcile a local alias with a worker in the selected project."""
    vm = select(cloud, short, name)
    if vm is None:
        sync(short, project=cloud.project, account=cloud.account)
        print(f"No {short} VM in {cloud.project}.")
    elif vm["status"] == "TERMINATED":
        clear(cloud, short, vm["name"])
        print(f"{vm['name']} is stopped. Restart with vp start {vm['name']}")
    else:
        try:
            connect(cloud, vm)
            from . import peers

            peers.try_pair(cloud, vm["name"])
        except ERRORS:
            print(
                f"Direct connection: {accounts.sdk_prefix()}gcloud compute ssh {vm['name']} --tunnel-through-iap "
                f"--zone={vm['zone']} --account={cloud.account} --project={cloud.project} -- -a",
                file=sys.stderr,
            )
            raise


def clear(cloud, short, name):
    """Remove only the alias owned by the worker whose lifecycle changed."""
    try:
        sync(short, released=name, project=cloud.project, account=cloud.account)
    except ERRORS as error:
        print(f"Check the {short} SSH alias. {error}", file=sys.stderr)


def checked(cloud, record):
    """Verify the leased VM identity, schedule and network before changes."""
    progress.stage("Verifying VM and lease")
    vm, disk = leases.resources(cloud, "/zones/" + record["zone"], record["name"])
    if not vm:
        raise RuntimeError("VM disappeared. Check vp status before retrying.")
    leases.verify(record, vm, disk, project=cloud.project, owner=owner_id(cloud))
    if "handoff" in record:
        if record["handoff"].get("operation"):
            raise RuntimeError("Regional transfer in progress; retry release")
        regional.verify_gpu(cloud, record, vm)
    sched = vm["scheduling"]
    if (
        sched.get("provisioningModel") != record["model"]
        or sched.get("instanceTerminationAction") != "DELETE"
        or not sched.get("maxRunDuration", {}).get("seconds")
        or vm["networkInterfaces"][0].get("accessConfigs")
    ):
        raise RuntimeError(
            "Unexpected VM schedule, workload or network. Check the lease."
        )
    return vm


def change(cloud, record, action, body=None):
    """Submit one lifecycle operation, wait and verify the same lease."""
    scope = "/zones/" + record["zone"]
    url = f"{scope}/instances/{record['name']}/{action}?requestId={uuid.uuid4()}"
    verb = {
        "start": "Starting",
        "stop": "Stopping",
        "setScheduling": "Updating runtime for",
    }[action]
    progress.stage(f"{verb} {role(record['name'])} in {record['zone']}")
    op = cloud.call(url, "POST", body)
    result = cloud.wait(scope, op)
    if result.get("error"):
        raise RuntimeError(
            f"{action} failed for {record['name']}. {error_message(result['error'])}"
        )
    return checked(cloud, record)


def boot_overhead(vm, record):
    """Account for provider lease time before the reported VM boot.

    The provider can start its deadline during instance provisioning. Only
    recognize that interval when the recorded boot, schedule, and cutoff
    establish the same lease. Earlier records without a per-boot budget can
    establish this for their first boot only.
    """
    boot = timestamp(vm["lastStartTimestamp"])
    budget = record.get("boot_budget")
    if budget is None and not record.get("runs"):
        budget = record.get("seconds")
    cutoff = record.get("deadline")
    if (
        record.get("boot") != boot
        or type(budget) is not int
        or type(cutoff) is not int
        or int(vm["scheduling"]["maxRunDuration"]["seconds"]) != budget
        or (vm["status"] == "RUNNING" and deadline(vm) != cutoff)
    ):
        return 0
    origin = cutoff - budget
    if not 0 <= boot - origin < budget:
        return 0
    if vm.get("creationTimestamp") and origin < timestamp(vm["creationTimestamp"]) - 1:
        return 0
    return boot - origin


def save_stop(rec, vm):
    """Record a completed boot and preserve the remaining runtime for retries."""
    budget = remaining(vm, rec)
    if budget is None:
        budget = max(0, deadline(vm) - int(time.time()))
    boot = timestamp(vm["lastStartTimestamp"])
    end = (
        timestamp(vm["lastStopTimestamp"])
        if vm.get("lastStopTimestamp")
        else int(time.time())
    )
    runs = rec.setdefault("runs", {})
    if str(boot) not in runs:
        overhead = boot_overhead(vm, rec)
        if overhead:
            rec.setdefault("boot_overheads", {})[str(boot)] = overhead
        runs[str(boot)] = end
    rec.update(
        status="stopped",
        remaining=budget,
        paused_boot=boot,
        deadline=None,
    )
    # A restart remounts the workspace writable. Persist this before any start RPC.
    rec.get("handoff", {}).pop("empty_save", None)
    leases.save(rec)
    return budget


def runtime_schedule(current, budget):
    """Preserve the provider's lifecycle and termination policy when rebudgeting."""
    scheduling = {
        k: current[k]
        for k in (
            "provisioningModel",
            "instanceTerminationAction",
            "onHostMaintenance",
            "automaticRestart",
            "preemptionNoticeDuration",
        )
        if k in current
    }
    scheduling["maxRunDuration"] = {"seconds": str(budget)}
    return scheduling


def consumed_runtime(vm, record, *, now=None):
    """Sum provider-budget consumption across completed and current boots."""
    now = int(time.time()) if now is None else now
    runs = record.get("runs", {})
    if not isinstance(runs, dict):
        raise TypeError("Invalid recorded VM runtime history.")
    overheads = record.get("boot_overheads", {})
    if (
        not isinstance(overheads, dict)
        or not overheads.keys() <= runs.keys()
        or any(type(value) is not int or value < 0 for value in overheads.values())
    ):
        raise RuntimeError("Invalid recorded VM provisioning history.")
    total = 0
    for boot, stopped in runs.items():
        if not str(boot).isdecimal() or type(stopped) is not int or stopped < int(boot):
            raise RuntimeError("Invalid recorded VM runtime history.")
        total += stopped - int(boot) + overheads.get(boot, 0)
    if vm.get("lastStartTimestamp"):
        boot = timestamp(vm["lastStartTimestamp"])
        if str(boot) not in runs:
            if vm["status"] == "RUNNING":
                end = now
            elif vm["status"] == "TERMINATED" and vm.get("lastStopTimestamp"):
                end = timestamp(vm["lastStopTimestamp"])
            else:
                raise RuntimeError("Cannot establish current VM runtime.")
            if not boot <= end <= now:
                raise RuntimeError("Invalid current VM runtime.")
            total += end - boot + boot_overhead(vm, record)
    return total


def check_restart(record):
    """Only resume project disks admitted by the regional runtime installer."""
    if not record.get("code_project"):
        return
    runtime_id = record.get("runtime_id")
    if (
        not isinstance(runtime_id, str)
        or not re.fullmatch(r"[0-9a-f]{64}", runtime_id)
        or (record.get("network") or {}).get("private_google_access") is not True
    ):
        raise RuntimeError(
            "Cannot restart a project worker without verified regional runtime "
            "admission. Preserve its work and launch a new worker."
        )


def update_runtime(cloud, target, seconds, *, plan=False, restart=False):
    """Rebudget one lease; require explicit permission to interrupt a live VM."""
    if type(seconds) is not int or not 30 <= seconds <= 120 * 86400:
        raise ValueError("Choose a total runtime from 30s to 120d.")
    if target in WORKLOAD:
        vm = select(cloud, target)
        if not vm:
            raise RuntimeError(f"No {target} VM found. Check vp status.")
    else:
        vm = select(cloud, role(target), target)
        if not vm:
            raise RuntimeError("No VM found. Check vp status.")
    name = vm["name"]
    path = leases.path_for(name, owner_id(cloud))
    if not path.is_file():
        raise RuntimeError(
            f"No local lease for {name}. Use the account, project and computer that launched it."
        )
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = local(cloud, vm)
        if not record:
            raise RuntimeError("No matching local lease. Check the VM identity.")
        vm = checked(cloud, record)
        if vm["status"] not in ("RUNNING", "TERMINATED"):
            raise RuntimeError(f"{name} is {vm['status']}. Check vp status.")
        old_remaining = remaining(vm, record)
        if type(old_remaining) is not int:
            raise RuntimeError("Cannot verify remaining time from the VM and lease.")
        used = consumed_runtime(vm, record)
        if type(record.get("seconds")) is not int or record["seconds"] < used:
            raise RuntimeError("Unverifiable original VM runtime budget.")
        # Provider time is authoritative; tolerate only seconds of timestamp skew.
        if abs(record["seconds"] - used - old_remaining) > 30:
            raise RuntimeError(
                "VM runtime differs from the lease. Reconcile before updating."
            )
        if seconds < old_remaining:
            raise ValueError(
                f"New total duration {clock(seconds)} is below the current "
                f"remaining-time floor {clock(old_remaining)}."
            )
        new_remaining = seconds - used
        if new_remaining < 30:
            raise ValueError(
                "New duration leaves less than the provider's 30s minimum."
            )
        if seconds == record["seconds"]:
            print(f"{name} already has total runtime {clock(seconds)}.")
            return
        if plan:
            print(
                f"{name}: total {clock(record['seconds'])} -> {clock(seconds)}; "
                f"remaining {clock(old_remaining)} -> {clock(new_remaining)}. "
                + (
                    "Requires VM stop and restart."
                    if vm["status"] == "RUNNING"
                    else "VM stays stopped."
                )
            )
            return
        was_running = vm["status"] == "RUNNING"
        if was_running:
            if not restart:
                raise RuntimeError(
                    f"{name} is running. Updating requires stopping running processes and "
                    "restarting the VM; Spot capacity might be lost. Preview with "
                    f"vp renew {name} --duration {seconds}s --plan "
                    "and explicitly use --restart to proceed."
                )
            check_restart(record)
            # Stop with the existing verified operation, preserving the disk.
            stop(cloud, record, vm)
            vm = checked(cloud, record)
            used = consumed_runtime(vm, record)
            new_remaining = seconds - used
            if new_remaining < 30:
                raise RuntimeError("The stop exhausted the requested runtime budget.")
        else:
            # Reconcile a provider-stopped boot before changing its schedule.
            # Record the boot and paused_boot before start() applies the revised budget.
            save_stop(record, vm)
        prior = vm["scheduling"]
        old_schedule = int(prior["maxRunDuration"]["seconds"])
        if new_remaining != old_schedule:
            vm = change(
                cloud, record, "setScheduling", runtime_schedule(prior, new_remaining)
            )
        if (
            vm["status"] != "TERMINATED"
            or int(vm["scheduling"]["maxRunDuration"]["seconds"]) != new_remaining
        ):
            raise RuntimeError("Cannot confirm updated provider runtime.")
        record.update(
            seconds=seconds,
            remaining=new_remaining,
            status="stopped",
            deadline=None,
        )
        leases.save(record)
        print(
            f"{name}: lease total {clock(seconds)}, {clock(new_remaining)} remaining."
        )
        if was_running and restart:
            start(cloud, record, vm)


def stop(cloud, rec, vm):
    """Pause a worker and clear its matching alias while retaining the disk."""
    name = rec["name"]
    if vm["status"] == "RUNNING":
        vm = change(cloud, rec, "stop")
    if vm["status"] != "TERMINATED":
        raise RuntimeError(f"{name} is {vm['status']}. Check vp status.")
    budget = save_stop(rec, vm)
    clear(cloud, role(name), name)
    print(f"Stopped {name}. {clock(budget)} left. Disk charges continue until release.")


def start(cloud, rec, vm):
    """Resume a worker within its saved runtime budget and refresh SSH."""
    name = rec["name"]
    region = rec["zone"].rsplit("-", 1)[0]
    if vm["status"] == "TERMINATED":
        check_restart(rec)
        # Persist the previous run before shortening maxRunDuration so retries
        # after a capacity failure never deduct the same run twice.
        budget = save_stop(rec, vm)
        if budget < 30:
            raise RuntimeError(
                "No usable runtime remains. Save the disk contents before releasing."
            )
        prior = vm["scheduling"]
        if budget > int(prior["maxRunDuration"]["seconds"]):
            raise RuntimeError("Lease duration changed. Check the VM schedule.")
        if budget != int(prior["maxRunDuration"]["seconds"]):
            vm = change(cloud, rec, "setScheduling", runtime_schedule(prior, budget))
        if (
            vm["status"] != "TERMINATED"
            or int(vm["scheduling"]["maxRunDuration"]["seconds"]) != budget
        ):
            raise RuntimeError(
                "Could not confirm the remaining runtime. Check vp status."
            )
        policy = rec.get("nat", "ephemeral")
        if (rec.get("network") or {}).get("private_google_access"):
            # Auto placement already provisioned this disk as a private worker.
            policy = "private"
        rec["network"] = network.ensure(cloud, region, policy)
        # Provisioning egress may take minutes. Recheck the target before starting it.
        checked(cloud, rec)
        vm = change(cloud, rec, "start")
    if vm["status"] != "RUNNING":
        raise RuntimeError(f"{name} is {vm['status']}. Check vp status.")
    new_deadline = deadline(vm)
    boot = timestamp(vm["lastStartTimestamp"])
    if boot != rec.get("boot"):
        # The provider may already have restarted the VM without a local stop.
        rec.get("handoff", {}).pop("empty_save", None)
    rec.update(
        status="allocated",
        boot=boot,
        boot_budget=int(vm["scheduling"]["maxRunDuration"]["seconds"]),
        deadline=new_deadline,
    )
    rec.pop("remaining", None)
    rec.pop("paused_boot", None)
    leases.save(rec)
    print(f"{name} running. {clock(remaining(vm, rec))} left.", flush=True)
    try:
        connect(cloud, dict(vm, zone=rec["zone"]))
    except ERRORS as exc:
        raise RuntimeError(
            f"{name} is running. Retry setup with vp start {name}. {exc}"
        ) from exc


def local_name():
    """Return the full VM name of this host when running on a vp worker."""
    name = socket.gethostname().split(".")[0]
    try:
        role(name)
    except ValueError:
        return None
    return name


def save_one(cloud, vm, *, dry_run=False, mode=None, record=None, handoff=False):
    """Contact an exact running instance while preserving the user's SSH aliases."""
    from .preempt import save_here

    name = vm["name"]
    short = role(name)
    progress.stage(
        f"Previewing {short} recovery" if dry_run else f"Saving {short} project"
    )
    if vm["status"] != "RUNNING":
        raise RuntimeError(f"{name} is {vm['status']}. Save requires a running VM.")
    ident = str(vm["id"])
    if not ident.isdigit():
        raise ValueError("Expected a numeric VM ID")
    if name == local_name():
        if handoff:
            raise RuntimeError("Release a regional GPU from its original launcher")
        if mode:
            return save_notifications(mode, ident)
        return save_here(dry_run=dry_run, instance_id=ident)
    ssh, flags = ssh_route(cloud, vm)
    if record is None and not mode and not dry_run:
        record = local(cloud, vm)
    private = ((record or {}).get("network") or {}).get("private_google_access")
    submitted = (record or {}).get("handoff", {}).get("submitted") is True
    if (
        record
        and not mode
        and not dry_run
        and forward_agent(cloud, vm, record=record)
    ):
        flags = ["-A" if flag == "-a" else flag for flag in flags]
    if mode is not None and mode not in ("watch", "hush", "status"):
        raise ValueError("Unknown save action")
    action = f" {mode}" if mode else ""
    prefix = ""
    if handoff:
        stage = record["handoff"]
        prefix = (
            shlex.join(
                [
                    "env",
                    "VP_HANDOFF=1",
                    "VIPER_STAGING_BUCKET=" + stage["bucket"],
                    "VIPER_HF_REPOSITORY=" + stage["repository"],
                ]
            )
            + ' bash "$HOME/tools/vp/vp/scripts/regional.sh" seal '
        )
        if submitted:
            # Set this inside the seal's private mount namespace, after sudo.
            prefix += "/usr/bin/env VP_SUBMITTED=1 "
    command = (
        f'test "$(hostname -s)" = {name} && '
        f'exec {prefix}/usr/bin/python3 -IB "$HOME/tools/vp/vp/cli.py" save{action} --instance-id {ident}'
        + (" --plan" if dry_run else "")
    )
    result = subprocess.run(
        [*ssh, "--verbosity=error", "--command=" + command, *flags],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if result.returncode:
        error = result.stderr.strip().splitlines()
        raise RuntimeError(
            error[-1][:500] if error else f"Unable to save {name} via IAP"
        )
    message = result.stdout.strip()
    if mode and message.startswith("Periodic saves"):
        return message
    if message not in (
        "skipped · no project",
        "skipped · clean checkout",
    ) and not message.startswith(
        "preview · " if dry_run else ("saved · ", "partial · saved · ")
    ):
        raise RuntimeError(f"Unexpected save response from {name}")
    if not mode and not dry_run and message.startswith("saved · "):
        if " · GitHub pending " in message:
            if submitted:
                raise RuntimeError("Submitted recovery cannot use the launcher for GitHub")
            from . import publisher

            save_id = message.split(" · ")[1]
            if not private or not re.fullmatch("[a-f0-9]{12}", save_id):
                raise RuntimeError("GitHub pending. Retry from the original launcher.")
            try:
                message = publisher.finish(cloud, record, message)
            except ERRORS as exc:
                raise RuntimeError(
                    f"GitHub pending {save_id}. Retry with vp save pending {save_id}. {exc}"
                ) from exc
            command = (
                f'test "$(hostname -s)" = {name} && '
                f'exec /usr/bin/python3 -IB "$HOME/tools/vp/vp/preempt.py" --confirm-{"handoff" if handoff else "save"} {ident} {save_id}'
            )
            check = subprocess.run(
                [*ssh, "--verbosity=error", "--command=" + command, *flags],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if check.returncode or check.stdout.strip() != "verified":
                raise RuntimeError(
                    f"Save {save_id} published but worker state could not be confirmed. Retry saving."
                )
        elif private and " · GCS only" not in message:
            raise RuntimeError("Missing private save publication receipt")
    return message


def save_notifications(mode, instance_id=None):
    """Apply a persistent preference to this worker without taking a snapshot."""
    from .preempt import acknowledged, launch_root
    from .restore import recovery_id

    if instance_id and metadata.read("instance/id")[0] != instance_id:
        raise RuntimeError("VM identity changed")
    root = launch_root()
    if not (root / "launch-bucket").is_file():
        raise RuntimeError("No scheduled saves configured for this worker")
    marker = root / "watch-saves"
    if mode == "watch":
        marker.touch()
    elif mode == "hush":
        marker.unlink(missing_ok=True)
    setting = "on" if marker.is_file() else "off"
    message = f"Periodic saves every 5 minutes · notifications {setting}"
    if mode == "status":
        try:
            _, pending, checksum = (root / "pending-github").read_text().splitlines()
        except (FileNotFoundError, ValueError):
            pending = None
        if pending and not acknowledged(root, pending, checksum):
            message += f" · GitHub pending {recovery_id(pending)}"
        try:
            _, key, _ = (root / "last-checkpoint").read_text().splitlines()
        except (FileNotFoundError, ValueError):
            return message + " · no verified autosave yet"
        message += f" · Save ID: {recovery_id(key)}"
    return message


def save(targets, *, dry_run=False, instance_id=None, cloud=None, mode=None):
    """Save local work directly or route remote saves through the selected client."""
    from .preempt import save_here

    here = local_name()
    if mode and not targets and here:
        message = save_notifications(mode, instance_id)
        print(message if instance_id else receipt.save(role(here), message))
        return
    if instance_id:
        if not here or not instance_id.isdigit():
            raise ValueError("A remote save requires a vp VM and its numeric ID")
        print(save_here(dry_run=dry_run, instance_id=instance_id))
        return
    if not targets and here:
        print(receipt.save(role(here), save_here(dry_run=dry_run)))
        return
    if cloud is None:
        cloud = Cloud()
    rows = report_rows(cloud, targets)
    failed = False
    for _, label, vm in rows:
        if not targets and vm["status"] != "RUNNING":
            print(f"{label}  skipped · {vm['status'].lower()}")
            continue
        try:
            result = (
                save_one(cloud, vm, mode=mode)
                if mode
                else save_one(cloud, vm, dry_run=dry_run)
            )
            print(receipt.save(label, result), flush=True)
        except ERRORS as error:
            print(f"{label}  {error}", file=sys.stderr, flush=True)
            failed = True
    if failed:
        raise SystemExit(1)


def save_before_release(cloud, record, name):
    """Return True only when reconciling an already absent regional GPU."""
    owner = owner_id(cloud)
    leases.check_lease(record, name, project=cloud.project, owner=owner)
    vm, disk = leases.resources(cloud, "/zones/" + record["zone"], name)
    stage = record.get("handoff")
    submitted = stage and stage.get("submitted") is True
    if submitted and "empty_save" in stage:
        raise RuntimeError("An empty save cannot release a submitted worker")
    if stage and stage.get("operation"):
        if submitted and not handoff.admitted(stage):
            raise RuntimeError("Missing submitted recovery ID")
        if not stage.get("detached"):
            regional.check_isolation(cloud, stage)
        return False  # Resume only the already admitted infrastructure transfer.
    if not vm:
        # The GPU DELETE can succeed before its response or final lease write.
        if (
            stage
            and record["status"] in ("allocated", "released")
            and isinstance(stage.get("empty_save"), str)
            and re.fullmatch("[0-9a-f]{12}", stage["empty_save"])
        ):
            return True
        if stage:
            raise RuntimeError(
                "GPU expired without confirmed handoff; workspace retained"
            )
        return False  # An expired VM can still have a lease to reconcile.
    leases.verify(record, vm, disk, project=cloud.project, owner=owner)
    if stage and "empty_save" in stage:
        # A live GPU may have new work. Invalidate the receipt before any retry can fail.
        del stage["empty_save"]
        leases.save(record)
    try:
        if stage:
            regional.check_isolation(cloud, stage)
            regional.verify_gpu(cloud, record, vm)
            regional.verify_bucket(cloud, record)
        result = save_one(
            cloud,
            dict(vm, zone=record["zone"]),
            record=record,
            **({"handoff": True} if stage else {}),
        )
        if " · GitHub pending " in result:
            raise RuntimeError(result)
        if result.startswith("partial · "):
            raise RuntimeError(
                f"{receipt.save(role(name), result)}\nPreserve the remaining files or ignore disposable files before release."
            )
        if result == "skipped · no project" and record.get("code_project"):
            raise RuntimeError("The worker did not find the expected launch project")
        if stage:
            admitted = re.search(r" · handoff ([a-f0-9]{32})\Z", result)
            if submitted:
                saved = re.fullmatch(
                    r"saved · ([0-9a-f]{12}) · .+ · gs://[a-z0-9_-]{3,63} · GCS only · "
                    r"VIPER complete · .+ · handoff ([0-9a-f]{32})",
                    result,
                )
                if not saved:
                    raise RuntimeError("Missing submitted recovery or VIPER handoff receipt")
                stage.update(save_id=saved[1], operation=saved[2])
                if not handoff.admitted(stage):
                    raise RuntimeError("Invalid submitted handoff")
            elif result.startswith("saved · ") and admitted:
                stage["operation"] = admitted[1]
            elif (
                re.fullmatch(r"saved · [0-9a-f]{12} · .+", result)
                and re.search(r" · gs://[a-z0-9][a-z0-9_-]{1,61}[a-z0-9] · ", result)
                and " · handoff " not in result
                and result.endswith(" · " + regional.empty_receipt(stage["bucket"]))
            ):
                regional.verify_bucket(cloud, record, empty=True)
                stage["empty_save"] = result.split(" · ")[1]
            else:
                raise RuntimeError("Missing durable Viper handoff receipt")
            leases.save(record)
        print(receipt.save(role(name), result), flush=True)
    except ERRORS as error:
        raise RuntimeError(
            f"Warning: release cancelled. {error}\n"
            f"To delete without saving, run vp release {name} --discard"
        ) from error
    return False


def check_children(name, rows):
    """Keep the parent alive while it holds leases for nested workers."""
    children = sorted(v["name"] for v in rows if v["labels"].get("vp-parent") == name)
    if children:
        raise RuntimeError(
            f"Release these workers from {name} first: " + ", ".join(children)
        )


def manage(cloud, action, target, *, no_save=False):
    """Serialize stop, start and release against a verified local lease."""
    if action not in ("stop", "start", "release"):
        raise ValueError("Choose stop, start or release.")
    rows = inventory(cloud) if action == "release" else None
    if target in WORKLOAD:
        vm = select(cloud, target, rows=rows)
        if not vm:
            raise RuntimeError(f"No {target} VM found. Check vp status.")
        name = vm["name"]
    else:
        name = target
        short = role(name)
        # An expired worker may still have a local lease to reconcile.
        vm = select(cloud, short, name, rows=rows, missing_ok=action == "release")
    if rows is not None:
        check_children(name, rows)
    path = leases.path_for(name, owner_id(cloud))
    if not path.is_file():
        raise RuntimeError(
            f"No local lease for {name}. Use the account, project and computer that launched it."
        )
    with path.with_suffix(".lock").open("a") as lock:
        progress.stage(f"Waiting for the {role(name)} lease lock")
        fcntl.flock(lock, fcntl.LOCK_EX)
        progress.stage(f"Checking the {role(name)} lease")
        record = local(cloud, vm) if vm else None
        if vm and not record:
            raise RuntimeError(
                "No matching local lease. Check the VM identity and launch computer."
            )
        if action == "release":
            reconcile_only = False
            if not no_save:
                record = record or json.loads(path.read_text())
                reconcile_only = save_before_release(cloud, record, name)
            # A worker can launch a child while the parent is saving or waiting for the lock.
            check_children(name, inventory(cloud))
            stage = None if no_save else record.get("handoff")
            if stage and not stage.get("empty_save"):
                if stage.get("submitted") and stage.get("cpu_exit") == 1:
                    # Explicit retry reuses the original disk and VIPER operation.
                    stage["retry"] = uuid.uuid4().hex
                    del stage["cpu_exit"]
                    leases.save(record)
                regional.transfer(cloud, record)
            if reconcile_only:
                released = leases.release(cloud, name, require_absent=True)
            else:
                released = leases.release(cloud, name)
            if stage and stage.get("empty_save"):
                print(
                    f"No CPU requested. Retained disk {stage['disk']} in {record['zone']} "
                    f"and gs://{stage['bucket']} for recovery.",
                    flush=True,
                )
            elif stage:
                regional.supervise(cloud, record)
            clear(cloud, role(name), name)
            print(f"Released {name} and its boot disk.", flush=True)
            gateway = released.get("network") or {}
            if gateway.get("nat"):
                print(network.after_release(cloud, released["region"], gateway))
        else:
            current = checked(cloud, record)
            if action == "stop":
                stop(cloud, record, current)
            else:
                start(cloud, record, current)
