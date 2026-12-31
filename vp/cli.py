#!/usr/bin/env python3
"""Launch one disposable private CPU or GPU, with independent project and image selection."""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import replace
from functools import partial
from itertools import groupby
from pathlib import Path

# A worker runs this file directly from an unpacked runtime.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vp import (
    __version__,
    accounts,
    buckets,
    cache_launch,
    cache_refresh,
    catalog,
    config,
    deploy_keys,
    enrollment,
    gcp_setup,
    git_access,
    iap,
    images,
    latency,
    lifecycle,
    locations,
    network,
    nomenclature,
    onboarding,
    peers,
    pricing,
    progress,
    project,
    receipt,
    regional,
    restore,
    runtime,
    seed,
    source_cache,
    ssh_config,
    submission,
    telemetry,
    transfer,
    worker,
    workload,
)
from vp.capacity_advisor import Request
from vp.cloud import Cloud
from vp.examples import VpParser, help_rows
from vp.leases import IMAGES, admit, path_for, release
from vp.pricing import placement


def cache_id(value):
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise argparse.ArgumentTypeError("Expected 64 lowercase hexadecimal digits")
    return value


def region_name(value):
    """Accept a provider location identifier as one URL path component."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", value):
        raise argparse.ArgumentTypeError("Expected a location identifier")
    return value


def duration(value):
    """Parse a bounded worker lifetime."""
    if not value.endswith(("m", "h", "d")):
        raise argparse.ArgumentTypeError("Use 30m, 4h, 8h or 1d")
    seconds = interval(value)
    if not 600 <= seconds <= 604800:
        raise argparse.ArgumentTypeError("Choose 10m to 7d")
    return seconds


def interval(value):
    """Convert an interval to seconds."""
    match = re.fullmatch(r"([1-9][0-9]{0,9})(s|m|h|d)", value)
    if not match:
        raise argparse.ArgumentTypeError(
            "Use a positive interval such as 30s, 5m, 2h or 1d"
        )
    return int(match[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def update_duration(value):
    """Parse a cumulative lease budget within Compute Engine's 30s–120d cap."""
    seconds = interval(value)
    if not 30 <= seconds <= 120 * 86400:
        raise argparse.ArgumentTypeError("Use a duration from 30s to 120d")
    return seconds


def flex_wait(value):
    """Parse the optional Flex-start queue budget."""
    match = re.fullmatch(r"([0-9]{1,5})(s|m|h)", value)
    if match:
        seconds = int(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]]
        if seconds == 0 or 90 <= seconds <= 7200:
            return seconds
    raise argparse.ArgumentTypeError("Use 0s or a wait between 90s and 2h")


def plan_table(report):
    """Format ranked placements without changing the per-zone JSON report."""
    # Coalesce only adjacent, otherwise identical choices. JSON keeps every zone.
    def group_key(row):
        if "usd_per_hour" not in report:
            return row
        return {k: v for k, v in row.items() if k not in ("zone", "checked_at")}

    data = []
    first = 1
    for _, same in groupby(report["ranked"], group_key):
        rows = list(same)
        row = rows[0]
        last = first + len(rows) - 1
        zones = row["zone"]
        if last > first:
            suffixes = ",".join(item["zone"].rsplit("-", 1)[1] for item in rows)
            zones = row["region"] + "-{" + suffixes + "}"
        spot = row["estimated_spot_seconds"]
        rate = row.get("compute_usd_per_hour")
        total = row.get("cost_usd")
        if "cost_usd" not in row and rate is not None:
            total = rate * report["seconds"] / 3600
        data.append(
            {
                "Rank": str(first) if first == last else f"{first}–{last}",
                "Zones": zones,
                "City": row.get("city", ""),
                "Distance": pricing.distance(row),
                "Latency": latency.label(row),
                "USD/h": f"{rate:.5f}" if rate is not None else "",
                "Cost": f"${total:.5f}" if total is not None else "",
                "Obtainable": f"{row['obtainability']:.0%}"
                if row["obtainability"] is not None
                else "",
                "Forecast": pricing.compact_time(spot) if spot is not None else "",
                "NAT": network.summary(row["network"]),
            }
        )
        first = last + 1
    return pricing.columns(data, left={"Zones", "City", "NAT"})


def show_plan(report, *, github=None):
    """Explain placement and image choices before admission."""
    model = report["model"].replace("_", "-").capitalize()
    rows = [
        ("Project", report["project"]),
        ("Machine", report["machine"]),
        ("Runtime", pricing.compact_time(report["seconds"])),
    ]
    if report.get("accelerator"):
        rows.append(("Accelerator", f"{report['accelerator_count']} × {report['accelerator']}"))
    if "boot_disk_gib" in report:
        rows.append(("Boot disk", f"{report['boot_disk_gib']} GiB"))
    if stage := report.get("handoff"):
        rows.append(
            (
                "Handoff",
                f"{stage['disk_gib']} GiB retained workspace, regional bucket and CPU on release → public HF {stage['repository']}",
            )
        )
        if route := report.get("publisher_network"):
            routes = {
                "cloud-nat": "Cloud NAT · external IP denied by policy",
                "ipv6": "IPv6 · isolated gateway network",
                "external-ipv4": "Ephemeral IPv4 · ingress denied",
            }
            rows.append(("Publisher", routes[route]))
    if inputs := report.get("workload"):
        size = inputs["input_bytes"] / 2**30
        rows.append(("Cold input", f"{size:.3f} GiB from {inputs['location']}"))
        missing = {item for choice in report["ranked"]
                   for item in choice.get("cost_breakdown", {}).get("missing", [])}
        note = "Known costs · see --json for breakdown"
        if missing:
            unknown = {key.split("_")[0] for key in missing}
            note += " · excludes unpriced " + ", ".join(sorted(unknown))
        rows.append(("Cost", note))
    elif report.get("code_project"):
        rows.append(("Cost", "Compute only · no input estimate"))
    if report.get("code_project"):
        rows.extend(
            [
                ("Repository", github or report["code_project"]),
                ("Branch", report["branch"]),
                ("Commit", report.get("revision", "")[:12]),
            ]
        )
    if saved := report.get("restore"):
        rows.append(("Restore", receipt.saved_work(saved)))
    if report.get("bucket"):
        rows.append(("Bucket", f"gs://{report['bucket']}"))
    if report.get("tunnel"):
        rows.append(
            (
                "Tunnel",
                "OpenAI Secure MCP Tunnel · Google Secret Manager version enabled",
            )
        )
    if report.get("flex_wait_seconds"):
        rows.append(("Queue limit", lifecycle.clock(report["flex_wait_seconds"])))
    rows.append(("Image", report["image"].rsplit("/", 1)[-1]))
    print(receipt.block(f"Launch plan · {model}", rows))
    if selection := report.get("image_selection"):
        receipt.show_selection(selection, indent=max(len(key) for key, _ in rows) + 4)
    if report.get("runtime"):
        receipt.show_runtime(report["runtime"])
    if report.get("dirty"):
        print("Local changes excluded · using the selected commit as the base.")
    if report["ranked"]:
        print("\nRanked zones" + locations.heading(report))
    else:
        print("\nNo eligible zones.")

    for line in plan_table(report):
        print(line)
    gateways = {network.summary(row["network"]) for row in report["ranked"]}
    for diagnostic in dict.fromkeys(
        row["source"] for row in report["ranked"]
        if row.get("obtainability") is None and row["source"] not in (
            "standard", "provider admission", "zonal capacity advisor", "capacity advisor"
        )
    ):
        print(diagnostic)
    if gateways:
        print()
        if gateways == {"Private"}:
            print(
                "Private Google Access supplies Google APIs without requiring Cloud NAT."
            )
        elif gateways == {"New"}:
            print(
                "At launch, VP creates temporary Cloud NAT for outbound internet access."
            )
            print("Cleanup runs after the last private VM in the region is released.")
        elif gateways == {"Shared"}:
            print(
                "The VM shares a temporary Cloud NAT gateway for outbound internet access."
            )
        elif gateways == {"Existing"}:
            print(
                "The VM uses an existing Cloud NAT gateway for outbound internet access."
            )
        else:
            if "Private" in gateways:
                print("Private uses Google APIs directly. Other zones use Cloud NAT.")
            else:
                print("Cloud NAT provides outbound internet access for the private VM.")
            if "New" in gateways:
                print(
                    "New means VP creates a temporary gateway in the selected region."
                )
            if "Shared" in gateways:
                print("Shared means the VM joins an existing temporary gateway.")
    if report["excluded"]:
        print("\nExcluded regions")
        for region, reason in report["excluded"].items():
            print(f"  {region:<23} {reason}")


def parse_cli(argv):
    """Extract the invocation-wide option before nested parsers handle the command."""
    # The existing account switch command owns --account EMAIL.
    if list(argv[:2]) == ["account", "switch"]:
        return _parse_command(argv)
    common = argparse.ArgumentParser(prog="vp", add_help=False, allow_abbrev=False)
    common.add_argument("--account", metavar="NAME", action="append")
    # Everything following --run belongs to the script, including --account.
    split = next(
        (i for i, word in enumerate(argv) if word.partition("=")[0] == "--run"),
        len(argv),
    )
    if split < len(argv) and argv[split].startswith("--run="):
        argv = [*argv[:split], "--run", argv[split][6:], *argv[split + 1:]]
    options, words = common.parse_known_args(argv[:split])
    words.extend(argv[split:])
    if not options.account:
        return _parse_command(words)
    if len(options.account) != 1 or not re.fullmatch(
        accounts.LABEL, options.account[0]
    ):
        common.error("Supply --account once with a saved profile name")
    if not words:
        common.error("Supply a command with --account NAME")
    cli, args = _parse_command(words)
    if args.kind == "account" and args.action not in ("list", "current"):
        cli.error(
            "A temporary account cannot be combined with a change to saved sign-ins"
        )
    args.profile_override = options.account[0]
    return cli, args


def _parse_command(argv):
    """Parse actions and expand help before loading any configured accounts."""
    cli = VpParser(
        prog="vp",
        usage="%(prog)s COMMAND [ARGS] [OPTIONS]",
        description="Launch and manage CPU and GPU workers on Google Cloud.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
        add_help=False,
    )
    cli.add_argument("-h", "--help", action="help", help=argparse.SUPPRESS)
    cli.add_argument("--version", action="version", version=f"vp {__version__}")
    sub = cli.add_subparsers(
        prog=cli.prog,
        dest="kind",
        required=True,
        metavar="COMMAND",
        help=argparse.SUPPRESS,
    )
    summaries = {}

    def command(name, *, help, description=None):
        summaries[name] = help
        return sub.add_parser(
            name, help=help, description=description or help, allow_abbrev=False
        )

    def resource_actions(name, description):
        return command(name, help=description).add_subparsers(
            dest="action", required=True, metavar="COMMAND"
        )

    def json_output(parser):
        parser.add_argument("--json", action="store_true", help="Print JSON")

    cache = resource_actions("cache", "Manage regional runtime retention")
    for action, description in (
        ("list", "Show runtimes and their references"),
        ("promote", "Make a validated runtime current for a profile"),
        ("pin", "Protect a runtime from collection"),
        ("unpin", "Remove a runtime pin"),
        ("collect", "Preview eligible deletions in one region"),
    ):
        p = cache.add_parser(
            action, help=description, description=description + ". Prints JSON.",
            allow_abbrev=False,
        )
        p.set_defaults(runtime=None, profile=None, recovery=False, region=None, apply=False)
        p.add_argument("scope", type=cache_id, help="Configured scope ID (64 hex digits)")
        if action in ("promote", "pin", "unpin"):
            p.add_argument("runtime", type=cache_id, help="Runtime ID from vp cache list")
        if action == "promote":
            p.add_argument("--profile", required=True, help="Environment profile name")
        if action in ("pin", "unpin"):
            p.add_argument("--recovery", action="store_true", help="Change the recovery pin")
        if action == "collect":
            p.add_argument("region", type=region_name, help="Cache region, e.g. us-west4")
            p.add_argument("--apply", action="store_true", help="Delete eligible cache data")

    handoff = resource_actions("handoff", "Manage regional GPU handoff defaults")
    for action, description in (
        ("configure", "Use a private JSON file for a GitHub repository"),
        ("show", "List saved defaults for this account and project"),
        ("remove", "Forget a default without deleting its JSON file"),
    ):
        p = handoff.add_parser(action, help=description, allow_abbrev=False)
        if action != "show":
            p.add_argument("repo", help="GitHub OWNER/REPO or repository URL")
        if action == "configure":
            p.add_argument("file", type=Path, help="Private handoff JSON outside Git")
        p.add_argument("--gcp", dest="gcp_project", help="Use this Google Cloud project")
        json_output(p)

    tunnel = resource_actions("tunnel", "List, set or clear configured tunnel names")
    tunnel.add_parser("list", help="List configured tunnel names")
    tunnel.add_parser("clear", help="Remove the local default and keep the cloud secret")
    tunnel.add_parser("set", help="Verify and save the default").add_argument(
        "secret_name", help="Google Secret Manager secret name"
    )

    access = resource_actions("access", "Inspect or change worker access")
    for name in ("list", "owner", "worker"):
        p = access.add_parser(name, help={
            "list": "Show the direct worker Owner grant",
            "owner": "Grant Owner to the worker service account",
            "worker": "Remove the direct Owner grant",
        }[name])
        p.set_defaults(access=None if name == "list" else name, bare=True, plan=False)
        if name != "list":
            p.add_argument("--plan", action="store_true", help="Preview the permission change")
        p.add_argument("--gcp", dest="gcp_project", help="Use this cloud project")
        json_output(p)

    targets = resource_actions("target", "Discover VP worker names for lifecycle commands")
    json_output(targets.add_parser("list", help="List all allocated VP targets"))

    for kind, description in (
        ("account", "Manage Google sign-ins"),
        ("project", "Choose a cloud project"),
    ):
        group = command(kind, help=description)
        actions = group.add_subparsers(dest="action", required=True, metavar="COMMAND")
        actions.add_parser("current", help="Show the current selection")
        actions.add_parser("list", help="List available choices")
        switch = actions.add_parser("switch", help="Change the active " + kind)
        if kind == "account":
            switch.add_argument("label")
            switch.add_argument(
                "--account",
                help="Use a signed-in email for this shared gcloud configuration in VP only",
            )
            actions.add_parser("add", help="Sign in and choose a project").add_argument(
                "label", nargs="?"
            )
            actions.add_parser("remove", help="Forget a local sign-in").add_argument(
                "label"
            )
        else:
            switch.add_argument("project_id", nargs="?")

    for name, description in (
        ("init", "Sign in, choose a project and prepare it for workers"),
        ("doctor", "Check configuration and access without making changes"),
    ):
        p = command(name, help=description)
        p.add_argument("--gcp", dest="gcp_project", help="Use this Google Cloud project")
        p.add_argument(
            "--json", action="store_true", help="Print checks and actions as JSON"
        )
        p.add_argument(
            "--push",
            action="store_true",
            help="Check GitHub write access without pushing",
        )
        if name == "doctor":
            p.add_argument(
                "section",
                nargs="?",
                choices=("gcp", "git", "network", "viper", "image"),
                help="Check just one area",
            )
        else:
            p.add_argument(
                "--plan",
                action="store_true",
                help="Show required setup without making changes",
            )
            access = p.add_mutually_exclusive_group()
            access.add_argument(
                "--owner",
                dest="access",
                action="store_const",
                const="owner",
                help="Give every VM using this worker account full control of the project, including spending and deleting resources",
            )
            access.add_argument(
                "--worker",
                dest="access",
                action="store_const",
                const="worker",
                help="Remove the worker account’s direct project Owner grant and keep its other permissions",
            )
            p.add_argument(
                "--admin",
                action="store_true",
                help="Prepare shared project infrastructure with administrator privileges",
            )
            p.add_argument(
                "--viper",
                action="store_true",
                help="Initialize private VIPER storage for this checkout",
            )
            p.add_argument(
                "--batch", dest="non_interactive",
                action="store_true",
                help="Use available settings and skip prompts",
            )
    buckets.parser(command("bucket", help="Manage project storage"))
    images.parser(
        command("image", help="Manage verified CPU images"), region_name=region_name
    )
    nat = command("nat", help="Inspect worker gateways and automatic cleanup")
    actions = nat.add_subparsers(dest="action", metavar="COMMAND", required=True)
    for action, help_text in (
        ("list", "List gateways covering worker subnets"),
        ("inspect", "Check one region and its private VMs"),
        ("setup", "Deploy the cleanup workflow once"),
    ):
        parser = actions.add_parser(
            action, help=help_text, description=help_text, allow_abbrev=False
        )
        if action == "inspect":
            parser.add_argument(
                "region",
                type=region_name,
                metavar="REGION",
                help="For example, asia-east1",
            )
        if action == "setup":
            parser.add_argument(
                "--plan",
                action="store_true",
                help="Check the workflow without deployment",
            )
        parser.add_argument("--json", action="store_true", help="Print JSON")

    for kind in ("cpu", "gpu"):
        p = command(
            kind,
            help="Launch a CPU worker"
            if kind == "cpu"
            else "Launch a GPU worker",
        )
        p.add_argument(
            "project_arg",
            metavar="PROJECT",
            nargs="?",
            help="Project name (GitHub first), path or URL. Use . for the current checkout.",
        )
        p.add_argument(
            "image_arg", metavar="IMAGE", nargs="?", help="Optional boot image"
        )
        p.add_argument(
            "--project", help="Project name (GitHub first), checkout path or remote URL"
        )
        p.add_argument(
            "--image",
            help="auto builds a missing CPU cache with billable resources. Use ubuntu to skip or select a verified project image"
            if kind == "cpu"
            else "auto, cuda or a named Google CUDA image",
        )
        p.add_argument(
            "--scp",
            metavar="PATH",
            help="Upload only this data, skip VIPER hydration and configured inputs, then connect over SSH",
        )
        p.add_argument(
            "--run", nargs=argparse.REMAINDER, metavar="SCRIPT",
            help="Run a project Python script with literal arguments, seal and publish. Put last.",
        )
        if kind == "cpu":
            p.add_argument("--handoff", type=Path, metavar="JSON", help="Publisher settings for --run")
        if kind == "gpu":
            handoff_options = p.add_mutually_exclusive_group()
            handoff_options.add_argument(
                "--no-handoff", action="store_true",
                help="Skip the saved regional handoff for this launch",
            )
            handoff_options.add_argument(
                "--handoff",
                type=Path,
                metavar="JSON",
                help="Override the saved regional VIPER handoff with a private JSON file",
            )
        p.add_argument("--branch", help="Committed branch of the selected project")
        tunnel_options = p.add_mutually_exclusive_group()
        tunnel_options.add_argument(
            "--ssh", dest="no_tunnel",
            action="store_true",
            help="Skip the configured tunnel for this launch",
        )
        tunnel_options.add_argument(
            "--tunnel",
            metavar="SECRET_NAME",
            nargs="?",
            const=True,
            help="Use the configured tunnel, or specify a Secret Manager secret; launches when a project is supplied",
        )
        source = p.add_mutually_exclusive_group()
        source.add_argument(
            "--bare",
            action="store_true",
            help="Skip repository inference and launch without a checkout",
        )
        source.add_argument(
            "--restore",
            nargs="?",
            const="latest",
            metavar=nomenclature.SAVE_ID,
            help="Resume the latest compatible save or a specific ID on the worker",
        )
        p.add_argument(
            "--json",
            action="store_true",
            help="Print the plan or worker receipt as JSON",
        )
        p.add_argument(
            "--gcp", dest="gcp_project",
            help="Override the active Google Cloud project",
        )
        p.add_argument(
            "--verbose",
            action="store_true",
            help="Show worker installation logs on stderr",
        )
        p.add_argument(
            "--nat",
            choices=("auto", "private", "ephemeral", "existing"),
            help="Bare and verified offline project SSH workers use Private Google Access when available (auto). Use private to require it, ephemeral for managed internet access or existing to require a gateway.",
        )
        p.add_argument(
            "--refresh",
            action="store_true",
            help="Refresh cached subnet settings and compute prices",
        )
        location = p.add_mutually_exclusive_group()
        location.add_argument(
            "--zone", type=region_name, metavar="ZONE", help="Exact Google Cloud zone"
        )
        location.add_argument(
            "--region",
            type=region_name,
            metavar="REGION",
            help="One region or us. Defaults to US regions ranked by price and SSH latency."
            if kind == "cpu"
            else "One region or us. Defaults to worldwide GPU search.",
        )
        p.add_argument(
            "--duration",
            type=duration,
            help="Runtime limit, e.g. 4h. CPU and GPU default to 4h. Spot requires at least 1h.",
        )
        modes = p.add_mutually_exclusive_group()
        for flag, model, explanation in [
            (
                "spot",
                "SPOT",
                "Use interruptible Spot capacity (default)",
            ),
            (
                "standard",
                "STANDARD",
                "Use standard capacity",
            ),
            ("flex", "FLEX_START", "Request Flex-start scheduling"),
        ]:
            if kind == "cpu" and flag == "flex":
                explanation = argparse.SUPPRESS
            modes.add_argument(
                "--" + flag,
                action="store_const",
                const=model,
                dest="model",
                help=explanation,
            )

        p.add_argument(
            "--plan",
            action="store_true",
            help="Preview placement, hourly rates and known costs for the requested runtime, SSH latency, image and networking without creating resources",
        )
        p.add_argument("--machine", type=region_name, help="Google Cloud machine type")
        if kind == "gpu":
            p.add_argument("--gpu", type=region_name, help="Google Cloud accelerator type for an attached GPU")
            p.add_argument("--count", type=int, help="Attached GPU count (default 1)")
            p.add_argument(
                "--wait", dest="flex_wait",
                type=flex_wait,
                help="After confirmed stockouts, queue once for up to 90s–2h (default 0s)",
            )
    for resource, label in (
        ("gpu", "GPU types and zones"), ("cpu", "CPU machine types and zones"),
        ("region", "cloud regions"), ("zone", "zones in one region"),
    ):
        if resource in ("cpu", "gpu"):
            p = sub.choices[resource].operation("list", "List " + label)
        else:
            p = resource_actions(resource, "Discover " + label).add_parser("list", help="List " + label)
        p.set_defaults(kind="catalog", resource=resource, region=None)
        if resource != "region":
            p.add_argument("region", type=region_name, help="Google Cloud region")
        json_output(p)
    p = command(
        "spot",
        help="Compare Spot prices and live capacity without allocating",
    )
    p.add_argument(
        "resource", choices=("cpu", "gpu"), metavar="RESOURCE", help="cpu or gpu"
    )
    p.add_argument(
        "--region",
        type=region_name,
        help="One region or us. Defaults to US for CPU and worldwide for GPU",
    )
    p.add_argument("--machine", type=region_name, help="Google Cloud machine type")
    p.add_argument("--gpu", type=region_name, help="Google Cloud attached accelerator type")
    p.add_argument("--count", type=int, help="Attached GPU count (default 1)")
    p.add_argument(
        "--refresh", action="store_true", help="Bypass the one-hour public price cache"
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Print zone details and hourly USD rates as JSON",
    )
    for action, description in (
        ("save", "Commit eligible work, push to GitHub, check VIPER and save recovery"),
        ("status", "Show VM state and remaining runtime"),
        ("time", "Show time left on each VM"),
        ("cost", "Estimate compute and boot disk cost in USD"),
    ):
        p = command(
            action,
            help=description,
            description=(
                "Compute and boot disk costs in USD for VMs that still exist. "
                "Use the launch computer for windows spanning restarts. "
                "Network and separate storage charges are excluded."
                if action == "cost"
                else description
            ),
        )
        p.add_argument(
            "targets",
            nargs="*",
            metavar="TARGET",
            help=(
                f"{nomenclature.TARGET_HELP} (default: this VM, or all running VMs on a launch computer)"
                if action == "save"
                else f"{nomenclature.TARGET_HELP} (default: all VP VMs)"
            ),
        )
        if action == "save":
            p.set_defaults(save_mode=None)
            pending = p.operation("pending", "List or publish private GitHub saves from this checkout")
            pending.set_defaults(save_mode="pending", plan=False, targets=[], instance_id=None)
            pending.add_argument("selector", nargs="?", metavar="SAVE_ID")
            for mode, note in (
                ("hush", "Silence periodic save messages"),
                ("status", "Show notifications and latest save ID"),
                ("watch", "Print periodic save IDs on worker terminals"),
            ):
                child = p.operation(mode, note)
                child.set_defaults(save_mode=mode, plan=False)
                child.add_argument("targets", nargs="*", help=nomenclature.TARGET_HELP)
                child.add_argument("--instance-id", help=argparse.SUPPRESS)
            p.add_argument("--plan", action="store_true", help="Preview changes without uploading")
            p.add_argument("--instance-id", help=argparse.SUPPRESS)
        else:
            p.add_argument(
                "--json", action="store_true", help="Print one JSON array of workers"
            )
        if action == "cost":
            p.add_argument(
                "--duration",
                type=interval,
                help="Look back from now, capped at VM creation. Use s, m, h or d (default: current session)",
            )
    p = command(
        "renew",
        help="Renew a worker's cumulative lease runtime",
        description=(
            "Change the total runtime budget across all boots of one worker. "
            "Google Cloud updates scheduling on stopped VMs. Use --restart to "
            "stop, update, and restart a running VM. Spot restarts depend on capacity. "
            "Run on the launch computer."
        ),
    )
    p.add_argument("target", help=nomenclature.TARGET_HELP)
    p.add_argument(
        "--duration",
        type=update_duration,
        required=True,
        help="Total running-time budget, 30s–120d, starting at the current remaining time",
    )
    p.add_argument(
        "--plan",
        action="store_true",
        help="Preview the proposed lease schedule",
    )
    p.add_argument(
        "--restart",
        action="store_true",
        help="Explicitly allow stopping a running VM, then restart it after updating",
    )
    p = command(
        "restore",
        help="List recovery saves or restore a save",
        description=(
            "Restore Git changes and fetch published VIPER snapshots into the project cache. "
            "Use vp cpu --restore or vp gpu --restore --duration 4h to resume on a new worker."
        ),
    )
    p.add_argument(
        "selector",
        nargs="?",
        help="Save ID from vp restore list (default: latest compatible save)",
    )
    p.set_defaults(list=False, all=False)
    p.add_argument("--plan", action="store_true", help="Check the save without changing this checkout")
    listing = p.operation("list", "List saves for the current branch")
    listing.set_defaults(list=True, selector=None, plan=False)
    listing.add_argument("--all", action="store_true", help="Include all branches, even outside a checkout")
    for parser in (p, listing):
        parser.add_argument("--gcp", dest="gcp_project", help="Use this Google Cloud project")
        json_output(parser)
    p = command(
        "scp",
        help="Copy files over SSH between your computer and workers or directly between workers",
    )
    p.add_argument("source")
    p.add_argument("destination")
    p.add_argument(
        "--plan", action="store_true", help="Show the resolved worker without copying"
    )
    p.add_argument("--gcp", dest="gcp_project")
    p = command(
        "ssh",
        help="Set up or repair an SSH alias",
        description="On a worker, open a shell on its paired peer. On a computer, refresh the SSH alias for your terminal or IDE.",
    )
    p.add_argument(
        "target",
        choices=tuple(lifecycle.WORKLOAD),
        metavar="TARGET",
        help="cpu or gpu",
    )
    p.add_argument("name", nargs="?", help=nomenclature.VM_NAME_HELP)
    p.add_argument(
        "--pair", dest="pair_shell",
        action="store_true",
        help="Allow mutual shell access for current and future matching workers in this account, project and checkout",
    )
    p.add_argument("--peer", help="Pair with a specific running opposite-role VM")
    p.add_argument("--gcp", dest="gcp_project", help="Use this Google Cloud project")
    for action, help_text in (
        ("stop", "Stop a VM and keep its disks and remaining runtime"),
        ("start", "Restart a stopped VM and restore its connections"),
        ("release", "Save the project, then delete the VM and boot disk"),
    ):
        p = command(
            action,
            help=help_text,
            description=help_text + ". Run on the launch computer.",
        )
        if action == "release":
            p.add_argument(
                "--discard", dest="no_save",
                action="store_true",
                help="Delete even if the project has not been saved",
            )
        p.add_argument("target", help=nomenclature.TARGET_HELP)
    sections = [
        ("Setup", ("init", "account", "project", "access", "tunnel", "handoff", "doctor")),
        ("Launch", ("cpu", "gpu", "region", "zone", "spot")),
        ("Monitor", ("target", "status", "time", "cost")),
        (
            "Manage",
            ("ssh", "scp", "save", "restore", "stop", "start", "renew", "release"),
        ),
        ("Infrastructure", ("image", "bucket", "cache", "nat")),
    ]
    lines = []
    for heading, names in sections:
        lines.append(heading)
        lines.extend(help_rows([(name, summaries[name]) for name in names], column=18))
        lines.append("")
    lines.append("Help")
    lines.extend(
        help_rows(
            [
                ("vp help COMMAND", "Show options and examples"),
                ("vp help cost", "Explore cost windows and targets"),
                ("vp help image inspect", "Get help for a nested command"),
            ]
        )
    )
    cli.epilog = "\n".join(lines)

    # Expand help before parsing required arguments or starting cloud work.
    if not argv or argv == ["help"]:
        argv = ["--help"]
    elif (
        argv[0] == "help"
        or argv[1:2] == ["help"]
        or (argv[-1] == "help" and all(not word.startswith("-") for word in argv[:-1]))
    ):
        words = [a for a in argv if a != "help"]
        parent = sub.choices.get(words[0]) if words else None
        nested = parent and (words[1:2] and words[1] in parent.operations or any(
            isinstance(a, argparse._SubParsersAction) for a in parent._actions
        ))
        argv = [*words[:2 if nested else 1], "--help"]
    if argv[0] not in sub.choices and not argv[0].startswith("-"):
        cli.error(f"Unknown command {argv[0]!r}. Run 'vp help' to list commands.")
    args = cli.parse_args(argv)
    if args.kind in ("cpu", "gpu") and args.project_arg == "list":
        cli.error("Place list before options. Use --project list for a project named list.")
    if args.kind == "restore" and args.selector == "list":
        cli.error("Use vp restore list before options")
    if args.kind == "save" and set(args.targets).intersection(sub.choices["save"].operations):
        cli.error("Place the save operation before targets and options")
    return cli, args


def main():
    """Start the command with private files and one elapsed clock."""
    os.umask(0o077)
    cli, args = parse_cli(sys.argv[1:])
    if args.kind in ("cpu", "gpu", "spot"):
        telemetry.refresh()
    # The launcher and every setup subprocess must find the same SDK.
    sdk = str(Path.home() / "google-cloud-sdk/bin")
    path = os.environ.get("PATH", os.defpath)
    if sdk not in path.split(os.pathsep) and Path(sdk).is_dir():
        os.environ["PATH"] = os.pathsep.join((path, sdk))
    if (
        args.kind == "init"
        and not (args.plan or args.non_interactive or args.json)
        and sys.stdin.isatty()
        and not lifecycle.local_name()
    ):
        override = getattr(args, "profile_override", None)
        state = accounts.choices(override) if override else accounts.read()
        if not state["active"]:
            if state["accounts"]:
                accounts.run("account", "list")
                accounts.run("account", "switch", input("Account name: ").strip())
            else:
                # An existing Google CLI login already works for all project
                # operations. Register a private sign-in only when needed.
                existing = None
                if not accounts.selection().exists():
                    existing = config.resolve(gcp_project=args.gcp_project)
                if existing and existing.account and existing.project:
                    args.existing = existing
                else:
                    accounts.run("account", "add", project=args.gcp_project)
        args.admin = True

    if args.kind in ("account", "project"):
        return accounts.run(
            args.kind,
            args.action,
            getattr(args, "label", None),
            getattr(args, "project_id", None),
            **({"email": args.account} if getattr(args, "account", None) else {}),
            **(
                {"override": args.profile_override}
                if hasattr(args, "profile_override")
                else {}
            ),
        )
    if args.kind == "handoff" or (args.kind == "save" and args.save_mode):
        return dispatch(cli, args)
    with progress.reporting("Checking Google Cloud access"):
        return dispatch(cli, args)


def dispatch(cli, args):
    """Resolve one project and account for the entire command."""
    override = getattr(args, "profile_override", None)
    resolve = (
        partial(config.resolve, account_label=override) if override else config.resolve
    )
    if args.kind == "handoff":
        return regional.manage(resolve(gcp_project=args.gcp_project), args)
    launching = args.kind in ("cpu", "gpu")
    if launching:
        if args.project_arg and args.project or args.image_arg and args.image:
            cli.error("Specify the project and image once each")
        args.project = args.project or args.project_arg
        args.image = args.image or args.image_arg
        if args.run is not None:
            submission.validate(args.run)
            if not args.handoff or not args.project or args.nat != "private":
                cli.error("--run requires a project, --nat private and explicit --handoff")
        elif args.kind == "cpu" and args.handoff:
            cli.error("CPU --handoff requires --run")
        if getattr(args, "handoff", None) and (
            args.bare or args.scp or args.restore is not None
        ):
            cli.error(
                "--handoff requires a fresh project without --bare, --scp or --restore"
            )
        if args.bare and (args.project or args.branch):
            cli.error("--bare excludes a project and branch")
        if args.kind == "cpu" and args.model == "FLEX_START":
            cli.error("Use --standard or --spot for a CPU.")
        if getattr(args, "flex_wait", None) is not None and args.model != "FLEX_START":
            cli.error("--wait requires --flex")
        if args.model == "SPOT" and args.duration is not None and args.duration < 3600:
            cli.error("Spot leases require a duration of at least 1h")
    if args.kind == "save":
        if args.instance_id and args.targets:
            cli.error("Cannot combine a local instance ID with remote targets")
        if args.save_mode != "pending" and (args.instance_id or (not args.targets and lifecycle.local_name())):
            if override:
                cli.error(
                    "Local saves use the attached VM identity. Specify a remote save target with --account."
                )
            return lifecycle.save(
                args.targets,
                dry_run=args.plan,
                instance_id=args.instance_id,
                **({"mode": args.save_mode} if args.save_mode else {}),
            )
    if (
        args.kind in ("start", "stop", "renew", "release")
        and args.target not in lifecycle.WORKLOAD
        and not re.fullmatch(
            r"vp-(?:gpu|cpu)-[0-9]+-[0-9]+", args.target
        )
    ):
        cli.error(f"Use {nomenclature.TARGET_HELP}")
    if (
        launching
        and args.tunnel is not None
        and not (args.project or args.bare or args.restore)
    ):
        if (
            args.duration
            or args.scp
            or args.branch
            or args.image
            or args.model
            or args.region
            or args.nat
            or args.refresh
            or getattr(args, "handoff", None)
            or getattr(args, "no_handoff", False)
            or getattr(args, "machine", None)
        ):
            cli.error(
                "Specify a project or --bare to launch with a tunnel. Omit launch options to attach."
            )
        # Resolve the active identity before checkout detection or launch defaults.
        settings = resolve(gcp_project=args.gcp_project)
        resource = settings.machine_tunnel(args.kind, args.tunnel)
        with accounts.credentials(settings, temporary=bool(override)):
            return lifecycle.attach_tunnel(
                Cloud(settings),
                args.kind,
                resource,
                plan=args.plan,
                as_json=args.json,
                verbose=args.verbose,
            )
    project = getattr(args, "project", None)
    if (
        args.kind == "image"
        and args.action == "inspect"
        and images.is_image_name(project)
    ):
        project = None
    if project and (launching or args.kind == "image"):
        args.project = project = git_access.github_project(project)
    repo = None
    if args.kind != "cache" and not getattr(args, "bare", False):
        repo = onboarding.repository(project)
    if args.kind == "restore":
        if repo is None and not args.all:
            cli.error("Run vp restore inside a Git checkout")
        if args.selector is None:
            args.selector = "latest"
    if launching and args.restore is not None and not (project or repo):
        cli.error("--restore requires a Git checkout or an explicit --project")
    if args.kind == "doctor" and args.push and args.section not in (None, "git"):
        cli.error("Use vp doctor git --push to check GitHub write access")
    try:
        settings = resolve(
            gcp_project=getattr(args, "gcp_project", None),
            repository=repo,
            discover=bool(override) or getattr(args, "section", None) != "git",
        )
    except (ValueError, TypeError, OSError) as error:
        if args.kind in ("init", "doctor") or isinstance(error, config.ContextError):
            return onboarding.configuration_error(error, getattr(args, "json", False))
        raise ValueError(str(error)) from error
    if (
        args.kind == "gpu"
        and (project or repo)
        and not args.bare
        and not args.scp
        and args.restore is None
        and not args.handoff
        and not args.no_handoff
        and regional.defaults_root().exists()
    ):
        # A checkout cannot select a different launcher's saved defaults.
        args.handoff_identity = (
            resolve(gcp_project=args.gcp_project) if repo else settings
        )
    # Confirm the very same target used by setup. Never accept a different
    # recipient supplied by the checkout or a concurrent account switch.
    existing = getattr(args, "existing", None)
    if existing or (
        repo is not None
        and (
            (args.kind == "init" and args.access)
            or getattr(args, "handoff", None)
            or (
                launching
                and not args.no_tunnel
                and (args.tunnel or settings.machine_tunnels.get(args.kind))
                and not args.plan
            )
        )
    ):
        trusted = (
            existing
            or getattr(args, "handoff_identity", None)
            or resolve(gcp_project=args.gcp_project)
        )
        if (trusted.project, trusted.account, trusted.service_account) != (
            settings.project,
            settings.account,
            settings.service_account,
        ):
            return onboarding.configuration_error(
                config.ContextError(
                    "Choose the worker and project outside this checkout before changing access."
                ),
                args.json,
            )
    if existing:
        actions = {
            "owner": "Grant all VMs using this worker full project access, including spending and deleting resources?",
            "worker": "Remove the worker’s direct project Owner grant?",
            None: "Prepare this project for VMs?",
        }
        with progress.pause():
            print(
                f"Account   {settings.account}\nProject   {settings.project}\nWorker    {settings.service_account}"
            )
            if input(actions[args.access] + " [y/N] ").strip().lower() not in (
                "y",
                "yes",
            ):
                print("Cancelled. No changes made.")
                return 0
    with accounts.credentials(settings, temporary=bool(override)):
        return _run_configured(cli, args, settings, repo, launching)


def _run_configured(cli, args, settings, repo, launching):
    if args.kind == "tunnel":
        if args.action == "clear":
            settings.save_tunnel(None)
        elif args.action == "set":
            resource = settings.tunnel_resource(args.secret_name)
            gcp_setup.check_tunnel_secret(Cloud(settings), resource)
            settings.save_tunnel(args.secret_name)
        rows = [
            ("Account", settings.label or settings.account),
            ("Project", settings.project),
        ]
        if settings.machine_tunnels:
            rows.extend(
                (
                    kind.upper(),
                    ", ".join(config.tunnel_names(settings.machine_tunnels[kind]))
                    if kind in settings.machine_tunnels else "Not configured",
                )
                for kind in ("cpu", "gpu")
            )
        else:
            rows.append(
                (
                    "Default",
                    settings.tunnel_default()
                    or "No default. Run vp tunnel set SECRET_NAME.",
                )
            )
        print(receipt.block("Tunnel · Google Secret Manager", rows))
        return
    if args.kind == "access":
        return onboarding.change_access(args, settings)
    if args.kind in ("init", "doctor"):
        return onboarding.run(args, settings, repo)
    if launching:
        if not args.project and repo:
            args.project = str(repo)
        if args.branch and not args.project:
            cli.error("--branch requires a project")
        tunnels = (
            () if args.no_tunnel
            else settings.machine_tunnel_candidates(args.kind, args.tunnel)
        )
        args.tunnel = tunnels[0] if tunnels else None
        options = getattr(settings, args.kind)
        if args.duration is None:
            limit = options.get("duration", "4h")
            try:
                args.duration = duration(limit)
            except argparse.ArgumentTypeError as exc:
                cli.error(str(exc))
        args.model = args.model or ("SPOT" if options.get("spot", True) else "STANDARD")
        if args.model == "SPOT" and args.duration < 3600:
            cli.error("Spot leases require a duration of at least 1h")
        if args.tunnel and args.nat == "private":
            cli.error("Tunnels require internet access. Use --ssh with --nat private.")
        if args.nat is None:
            args.nat = "existing" if settings.nat == "existing" else "auto"
        if args.tunnel and args.nat == "auto":
            args.automatic_tunnel_nat = True
            args.nat = "ephemeral"
        args.image = args.image or settings.image
        args.machine = getattr(args, "machine", None) or options.get("machine")
        if args.kind == "gpu":
            args.gpu = getattr(args, "gpu", None) or options.get("accelerator")
            count = getattr(args, "count", None)
            args.count = count if count is not None else options.get("count", 1)
            if count is not None and not args.gpu:
                cli.error("--count requires --gpu")
    try:
        cloud = Cloud(settings)
    except subprocess.TimeoutExpired as error:
        return onboarding.configuration_error(error, getattr(args, "json", False))
    if launching:
        if len(tunnels) > 1:
            args.tunnel = worker.available_tunnel(cloud, tunnels)
        with tempfile.TemporaryDirectory() as directory:
            return launch(args, cloud, Path(directory))
    if args.kind == "cache":
        from vp import cache_retention

        report = cache_retention.run(
            cache_launch.profile(cloud, args.scope),
            args.action,
            runtime=args.runtime,
            profile=args.profile,
            recovery=args.recovery,
            region=args.region,
            apply=args.apply,
        )
        print(json.dumps(report, indent=2, sort_keys=True))
        return
    if args.kind == "bucket":
        args.repository = repo
        return buckets.run(cloud, args)
    if args.kind == "image":
        return images.run(cloud, args)
    if args.kind == "restore":
        return restore.run(cloud, repo, args)
    if args.kind == "save":
        if args.save_mode == "pending":
            from vp import publisher
            return publisher.run(cloud, repo, args.selector)
        return lifecycle.save(
            args.targets,
            dry_run=args.plan,
            cloud=cloud,
            **({"mode": args.save_mode} if args.save_mode else {}),
        )
    if args.kind in ("status", "time", "cost"):
        options = {"as_json": True} if args.json else {}
        if args.kind == "cost":
            return lifecycle.cost(cloud, args.targets, args.duration, **options)
        report = lifecycle.status if args.kind == "status" else lifecycle.time_left
        return report(cloud, args.targets, **options)
    if args.kind == "scp":
        return transfer.existing(cloud, args.source, args.destination, args.plan)
    if args.kind == "ssh":
        if lifecycle.local_name():
            if args.pair_shell or args.peer:
                raise ValueError("Configure pairing from the launch computer")
            return peers.login(cloud, args.target, args.name)
        if args.pair_shell or args.peer:
            vm = lifecycle.select(cloud, args.target, args.name)
            if not vm:
                raise ValueError("No matching worker")
            return peers.pair(
                cloud, vm["name"], enable_shell=args.pair_shell,
                **({"peer_name": args.peer} if args.peer else {}),
            )
        return lifecycle.refresh(cloud, args.target, args.name)
    if args.kind == "renew":
        return lifecycle.update_runtime(
            cloud, args.target, args.duration, plan=args.plan, restart=args.restart
        )
    if args.kind in ("start", "stop", "release"):
        return lifecycle.manage(
            cloud, args.kind, args.target, no_save=getattr(args, "no_save", False)
        )
    if args.kind == "catalog":
        return catalog.show(cloud, args.resource, args.region, as_json=args.json)
    if args.kind == "target":
        return lifecycle.list_targets(cloud, as_json=args.json)
    if args.kind == "spot":
        from vp.pricing import compare, table

        report = compare(cloud, args.resource, args.region, args.refresh, machine_type=args.machine, accelerator=args.gpu, accelerator_count=args.count)
        report = locations.annotate(report, worker=bool(lifecycle.local_name()))
        print(json.dumps(report, indent=2) if args.json else table(report))
        if args.json and "pricing_error" in report:
            print(report["pricing_error"], file=sys.stderr)
        return
    if args.kind == "nat":
        if args.action != "setup":
            return network.show(cloud, getattr(args, "region", None), args.json)
        if args.plan:
            action = "Ready" if network.ready(cloud) else "Would configure"
        else:
            action = "Configured" if network.setup(cloud) else "Ready"
        print(
            json.dumps({"workflow": cloud.workflow, "action": action})
            if args.json
            else f"{action} · {cloud.workflow}"
        )


def environment_cache_request(req, selection):
    """Account for the private seed clone before placement/admission."""
    if selection and selection.get("cache_image"):
        return replace(
            req,
            cache_image=selection["cache_image"],
            cache_image_id=selection["cache_image_id"],
            cache_disk_gib=selection["cache_disk_gib"],
        )
    return req


def project_network(req, source, selection, *, regional=False):
    """Regional workers still need a verified image for the offline system tools."""
    if not source or req.nat not in ("auto", "private"):
        return req
    if regional:
        # GPU workers boot native CUDA and get the tools from a separate disk.
        tools, identity = (
            ("cache_image", "cache_image_id") if req.kind == "gpu" else ("link", "image_id")
        )
        if (
            not selection
            or selection.get("match") not in ("exact", "compatible")
            or selection.get("cache_capable") is not True
            or not selection.get(tools)
            or not isinstance(selection.get(identity), str)
            or not re.fullmatch("[0-9]+", selection[identity])
        ):
            raise ValueError("Regional runtimes require a verified image with offline tools")
        return replace(req, nat="private")
    if (selection and selection["match"] == "exact"
            and seed.MARKER in source.manifests
            and (selection.get("cache_image") if req.kind == "gpu" else selection.get("link"))):
        return req
    if req.nat == "private":
        raise ValueError("--nat private requires a verified exact project image. Build the image first.")
    return replace(req, nat="ephemeral")


def launch(args, cloud, directory):
    """Share one pipeline from source selection through SSH for every worker."""
    handoff = (
        regional.load(cloud, args.handoff) if getattr(args, "handoff", None) else None
    )
    upload = getattr(args, "scp", None)
    upload_source = None
    if upload:
        if not args.project:
            raise ValueError("--scp requires a project checkout")
        upload_source = transfer.launch_source(cloud, upload)
    if cloud.account == cloud.service_account and not args.plan:
        iap.verify(cloud)
    if args.tunnel and (args.plan or cloud.account != cloud.service_account):
        gcp_setup.check_tunnel_secret(cloud, args.tunnel)
    req = Request(
        args.kind,
        args.model,
        args.duration,
        args.region,
        flex_wait=getattr(args, "flex_wait", None) or 0,
        nat=args.nat,
        machine_type=args.machine,
        accelerator=getattr(args, "gpu", None),
        accelerator_count=getattr(args, "count", 1),
        zone=getattr(args, "zone", None),
        data_region=upload_source["zone"].rsplit("-", 1)[0] if upload_source else None,
        prefer_ready_network=True,
        refresh=getattr(args, "refresh", False),
    )

    def inputs():
        source = (
            worker.prepare(args.project, args.branch, directory)
            if args.project
            else None
        )
        saved = None
        if source and args.restore is not None:
            source, saved = restore.prepare(cloud, source, directory, args.restore)
        image, revision, selection = worker.select_image(
            cloud, args.kind, args.image, source, with_tunnel=bool(args.tunnel)
        )
        return source, image, revision, selection, saved

    # Select the workspace and size its disk before checking regional quotas.
    progress.stage(
        "Checking project and image" if args.project else "Checking the VM image"
    )
    source, image, revision, selection, saved = inputs()
    cache = None
    delivery = None
    if (source and not saved and not upload and args.image == "auto"
            and (req.nat in ("auto","private") or getattr(args, "automatic_tunnel_nat", False))):
        cache = cache_launch.configured(cloud, source)
        if cache and args.tunnel:
            raise ValueError("Regional workers use IAP. Use --ssh and the MCP gateway.")
        if cache and cloud.account == cloud.service_account:
            raise ValueError("Regional cache preparation requires the approved launcher")
    trusted = getattr(args, "handoff_identity", None)
    if source and trusted and (path := regional.default_file(trusted, source.origin)):
        if (trusted.project, trusted.account, trusted.service_account) != (
            cloud.project, cloud.account, cloud.service_account
        ):
            raise ValueError("Checkout changes the selected handoff identity")
        handoff = regional.load(cloud, path)
        if not args.plan:
            print(
                f"Release publishes registered VIPER snapshots to public Hugging Face "
                f"dataset {handoff['repository']}. Use --no-handoff to skip.",
                file=sys.stderr,
            )
    if handoff:
        regional.check_project(source)
        if args.plan:
            regional.check_isolation(cloud, handoff)
    if source:
        name = (
            saved["uri"].split("/")[2]
            if saved and "uri" in saved
            else buckets.select(cloud, source.bucket)
        )
        source = replace(source, bucket=name)

    def package(selected, private=False):
        if selected and private:
            descriptor = source_cache.stage(cloud, selected, selected.bucket)
            selected = replace(selected, cached_source=descriptor)
        elif selected:
            selected = replace(selected, fetch_url=worker.fetch_url(selected))
        return selected, worker.package(directory, selected)

    if source and cloud.account == cloud.service_account:
        if req.nat == "private":
            raise ValueError("Private project saves require an internet-connected launch computer")
        if req.nat == "auto":
            req = replace(req, nat="ephemeral")
    submitted = getattr(args, "run", None) is not None
    if submitted and not cache:
        raise ValueError("--run requires a configured regional runtime")
    route = "ipv6" if submitted else regional.publisher_network(cloud) if handoff else None
    if source and not upload and not saved:
        estimate = workload.resolve(source, handoff)
        if estimate and route == "cloud-nat":
            estimate = replace(estimate, publisher_nat=True)
        req = replace(req, workload=estimate)
    requested = req
    req = project_network(requested, source, selection, regional=cache is not None)
    if (not args.plan and source and seed.MARKER in source.manifests
            and selection and selection["match"] == "build" and requested.nat == "auto"):
        # Validate frozen inputs before paying for the builder.
        runtime.plan(cloud, requested, source, selection)

    # Overlap ref verification and any fallback packaging with placement.
    # Both must succeed before we admit a billable worker.
    with ThreadPoolExecutor(max_workers=1) as packaging:
        packaged = None
        if not args.plan and (not source or req.nat in ("ephemeral", "existing")):
            packaged = packaging.submit(package, source)
        req = worker.size_workspace_disk(cloud, req, source, minimal=bool(upload))
        req = environment_cache_request(req, selection)
        report = placement(cloud, req)
        if source and not args.plan and report["ranked"] and name == buckets.default(cloud):
            buckets.ensure(cloud, name)
        label = None
        if args.tunnel and not args.plan and report["ranked"]:
            label = worker.prepare_tunnel(cloud, args.tunnel)
        if (
            selection
            and selection["match"] == "build"
            and report["ranked"]
            and not args.plan
        ):
            region = report["ranked"][0]["region"]
            if seed.MARKER in source.manifests:
                # A separate offline builder may need the same frozen bundle.
                packaged.result()
            with redirect_stdout(sys.stderr):
                print(selection["reason"], flush=True)
                project.build(
                    cloud,
                    selection["project"],
                    source.manifests,
                    source.revision,
                    region,
                    with_tunnel=bool(args.tunnel),
                    nat=req.nat,
                    verbose=args.verbose,
                    **({"source": source} if seed.MARKER in source.manifests else {}),
                )
            image, revision, selection = worker.select_image(
                cloud,
                args.kind,
                "auto" if args.kind == "gpu" else selection["expected"],
                source,
                with_tunnel=bool(args.tunnel),
            )
            if (
                not selection
                or selection["match"] != "exact"
                or not (image or selection.get("cache_image"))
            ):
                raise RuntimeError(
                    "Check the verified environment image or use the native base image."
                )
            req = project_network(replace(req, nat=requested.nat), source, selection)
            req = environment_cache_request(req, selection)
            # Building and testing a cache can outlast the original placement forecast.
            report = placement(cloud, req)
        req = replace(req, image=image)
        report["image"] = (
            selection["image"]
            if selection and selection["match"] == "build"
            else image or IMAGES[args.kind]
        )
        details = {"boot_disk_gib": req.disk}
        if req.workload:
            details["workload"] = vars(req.workload)
        if handoff:
            report["handoff"] = handoff
            report["publisher_network"] = route
            if submitted:
                report["submitted"] = True
        if req.cache_image:
            details.update(cache_image=req.cache_image, cache_disk_gib=req.cache_disk_gib)
        if upload:
            details["scp"] = str(upload)
            details["hydrate"] = False
        if saved:
            details["restore"] = saved
        if source:
            details.update(
                bucket=source.bucket,
                code_project=source.name,
                branch=source.branch,
                revision=source.revision,
            )
            if getattr(source, "dirty", False):
                details["dirty"] = True
                if not args.plan:
                    print(
                        "Local changes excluded · using the selected commit as the base.",
                        file=sys.stderr,
                    )
        if not selection:
            if args.image and args.image != "auto":
                selection = {
                    "match": "explicit",
                    "reason": "Selected with the image argument.",
                }
            else:
                selection = {
                    "match": "default",
                    "reason": "Default GPU image."
                    if args.kind == "gpu"
                    else "No project selected.",
                }
        details["image_selection"] = selection
        if source and not saved and not upload:
            identity = runtime.plan(cloud, req, source, selection)
            region = report["ranked"][0].get("region") if report["ranked"] else None
            if identity.get("image"):
                req = replace(req, image=identity["image"])
                report["image"] = req.image
            details["runtime"] = runtime.for_region(identity, region, source, req.workload)
            if cache:
                delivery = cache_launch.Launch(cache, source, req, selection, identity)
                if args.plan and report["ranked"]:
                    delivery.preview(report["ranked"][0]["zone"], details["runtime"])
        if args.model == "SPOT":
            from vp.leases import NOTICE_SECONDS

            details["preemption_notice_seconds"] = NOTICE_SECONDS
        if args.tunnel:
            report["tunnel"] = "planned"
        report.update(details)
        if "pricing_error" in report and not (args.plan and args.json):
            status = "incomplete" if req.workload or any(
                "compute_usd_per_hour" in row for row in report["ranked"]
            ) else "unavailable"
            print(
                f"{args.kind.upper()} prices {status}. {report['pricing_error']}",
                file=sys.stderr,
            )
        if args.plan:
            report = locations.annotate(report, worker=bool(lifecycle.local_name()))
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                slug = git_access._github_slug(args.project) if args.project else None
                show_plan(report, github=slug)
                if upload:
                    print(
                        f"Upload {upload} → ~/projects/{source.name}/ · skip VIPER hydration and project inputs"
                    )
            if not report["ranked"]:
                raise SystemExit(1)
            return
        for diagnostic in dict.fromkeys(
            x["source"] for x in report["ranked"]
            if x.get("obtainability") is None and x["source"] not in ("standard", "provider admission", "zonal capacity advisor", "capacity advisor")
        ):
            print(diagnostic, file=sys.stderr)
        if source:
            report["repository_id"] = restore.repository_id(
                source.origin, source.name, source.branch
            )
        if not source:
            details["bucket"] = buckets.default(cloud)
            buckets.ensure(cloud, details["bucket"])
        if label:
            report["tunnel_label"] = label
        private = bool(source and report["ranked"] and
                       report["ranked"][0].get("network", {}).get("private_google_access"))
        if delivery:
            selected = source
        elif packaged is None or private:
            selected, archive = package(source, private)
        else:
            selected, archive = packaged.result()
        inherited = None
        if (source and not private and git_access._github_slug(source.origin)
                and cloud.account == cloud.service_account):
            inherited = deploy_keys.nested_identity(cloud, source)
            report["save_key"] = inherited.fingerprint
    match = selection["match"]
    if match not in ("exact", "compatible"):
        match = "fallback"
    suffix = (
        f" --account {args.profile_override}"
        if hasattr(args, "profile_override")
        else ""
    )
    with ExitStack() as readers, project.multiplex() as control_path:
        if delivery:
            readers.enter_context(cache.registry.reading())
        admission = {"prepare": delivery.prepare} if delivery else {}
        with setup_lease(cloud, req, report, **admission) as lease:
            name, zone = lease["name"], lease["zone"]
            # A stockout or a live subnet recheck can change the transport.
            actual = bool(source and lease.get("network", {}).get("private_google_access"))
            if delivery:
                selected = replace(source, runtime=delivery.admitted(lease))
                archive = worker.package(directory, selected)
            elif actual != private:
                selected, archive = package(source, actual)
            source = selected
            direct = accounts.sdk_prefix() + (
                f"gcloud compute ssh {name} --tunnel-through-iap --project={cloud.project} "
                f"--zone={zone} --account={cloud.account}"
            )
            if lease.get("network", {}).get("private_google_access"):
                direct += " -- -a"
            if not args.json:
                print(
                    f"Lease {path_for(name, lease['owner'])}\nRetire early with vp release {name}{suffix}",
                    file=sys.stderr,
                )
            if label:
                worker.check_tunnel(cloud, label, lease=lease)
            host = lifecycle.connection(cloud, lease, control_path=control_path)
            if inherited:
                deploy_keys.inherit(host, lease, inherited)

            def authorize_checkout():
                deploy_keys.reap(cloud, lease)
                deploy_keys.provision(host, lease, source.origin)

            # Only a private fetch depends on the grant. Public and bundled
            # installs still overlap authorization, with the same lease rollback.
            with ThreadPoolExecutor(max_workers=1) as access:
                grant = (
                    access.submit(authorize_checkout)
                    if not actual and not inherited and source and git_access._github_slug(source.origin)
                    else None
                )
                if grant and source.fetch_url and source.fetch_url.startswith("git@"):
                    grant.result()
                    grant = None
                messages = worker.install(
                    host,
                    archive,
                    source,
                    cloud=cloud,
                    seed=bool(req.cache_image)
                    or args.kind == "cpu"
                    and bool(revision or image and "/projects/" + cloud.project + "/" in image),
                    match=match,
                    verbose=args.verbose,
                    tunnel=args.tunnel,
                    bare_bucket=details["bucket"] if not source else None,
                    **({"minimal": True} if upload else {}),
                )
                if grant:
                    grant.result()
            if args.tunnel:
                details["tunnel"] = "ready"
            if messages:
                details["setup"] = messages
            if "runtime" in details:
                details["runtime"] = runtime.for_region(
                    identity, zone.rsplit("-", 1)[0], source, req.workload
                )
                if delivery:
                    delivery.finish(host, details["runtime"])
                    # The verified lease now protects its layers. A failed
                    # handoff must still roll back before success is emitted.
                    readers.close()
            if not submitted:
                receipt.emit(args.kind, {**lease, **details}, direct, as_json=args.json)
        if submitted:
            submission.execute(host, source.name, args.run)
            with redirect_stdout(sys.stderr):
                lifecycle.manage(cloud, "release", name)
            result = submission.wait(path_for(name, lease["owner"]), lease["lease"])
            print(json.dumps(dict(name=name, runtime=details["runtime"], **result), indent=2))
            return
        if not args.tunnel:
            enrollment.try_enroll(cloud, host, args)
    ssh_config.schedule_rtt(cloud, lease)
    short = args.kind
    try:
        lifecycle.connect(cloud, lease, ready=True, announce=not args.json)
    except lifecycle.ERRORS as error:
        print(
            f"{args.kind.upper()} allocated. SSH alias unchanged. {error}\n"
            f"Use the printed connect command or retry with vp ssh {short} {name}{suffix}",
            file=sys.stderr,
        )

    if source:
        peers.try_pair(cloud, name)
    if (
        source
        and not upload
        and args.restore is None
        and args.image == "auto"
        and not delivery
        and selection.get("match") == "compatible"
        and selection.get("cache_capable")
        and seed.MARKER in source.manifests
        and cloud.account != cloud.service_account
    ):
        cache_refresh.schedule(
            cloud,
            source,
            selection,
            lease["zone"].rsplit("-", 1)[0],
            with_tunnel=bool(args.tunnel),
            nat=req.nat,
        )
    if upload:
        return transfer.deliver(
            cloud, lease, upload, upload_source, shell=not args.json
        )


@contextmanager
def setup_lease(cloud, req, report, *, prepare=None):
    """Own rollback from admission through the launch receipt."""
    lease = None
    previous = {}
    cancelled = None
    finished = False

    def check_cancel():
        if cancelled is not None:
            raise SystemExit(128 + cancelled)

    def cancel(signum, frame):
        nonlocal cancelled
        if cancelled is None and not finished:
            cancelled = signum
            # Let an outstanding create resolve before releasing its exact VM.
            if lease is not None:
                check_cancel()

    try:
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            previous[sig] = signal.signal(sig, cancel)
        try:
            options = {"prepare": prepare} if prepare else {}
            lease = admit(cloud, req, report, check_cancel=check_cancel, **options)
            check_cancel()
            yield lease
        finally:
            # Close cancellation inside the protected block. A signal arriving
            # here still reaches rollback, and later signals cannot interrupt it.
            finished = True
    except BaseException:
        if lease is None:
            raise
        release(cloud, lease["name"])
        if stage := lease.get("handoff"):
            print(
                f"Setup failed. Retained disk {stage['disk']} in {lease['zone']} "
                f"and gs://{stage['bucket']} for recovery.",
                file=sys.stderr,
            )
        raise
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def entrypoint():
    """Run the same command from the installed launcher or worker."""
    try:
        result = main()
        if isinstance(result, int) and result:
            sys.exit(result)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        if "--json" in sys.argv[1:]:
            print(json.dumps({"error": str(error)}))
            sys.exit(1)
        sys.exit(str(error))


if __name__ == "__main__":
    entrypoint()
