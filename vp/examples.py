"""Examples for the launch computer and the copy of vp on each worker."""

import argparse
import shutil
from textwrap import fill

from . import nomenclature

# Keep the command separate from the explanation so it can be copied on its own.
EXAMPLES = {
    "": [
        ("init", "Set up this Git checkout"),
        ("doctor", "Check access and project settings"),
        ("cpu --spot --duration 8h", "Start a CPU and print its SSH shortcut"),
        ("gpu --duration 4h --plan", "Check GPU placement before launch"),
        ("gpu --spot --duration 4h", "Start a GPU and print its SSH shortcut"),
        ("status", "Find your workers and remaining time"),
        ("cost gpu --duration 2h", "Check the last two hours of GPU costs"),
        ("save gpu --plan", "Check what a save would include"),
        ("release gpu", "Save work and delete the GPU and disk"),
        ("release cpu", "Save work and delete the CPU and disk"),
        ("restore list", "Find saves for this branch"),
        ("cpu --restore", "Resume the latest compatible save"),
        ("--version", "Show the installed version"),
    ],
    "init": [
        ("init", "Sign in and prepare your project"),
        ("init --owner", "Let workers launch VMs and manage the whole project"),
        ("init --worker", "Remove the worker’s project Owner grant"),
        ("init --owner --plan", "Preview the change without granting access"),
        ("init --plan", "Preview the proposed changes"),
        ("init --gcp research-lab", "Choose a Google Cloud project"),
        ("init --admin --plan", "Preview shared infrastructure"),
        ("init --viper", "Set up VIPER artifact storage"),
        ("init --push", "Check GitHub push access"),
        ("init --batch --json", "Run unattended and return JSON"),
    ],
    "doctor": [
        ("doctor", "Run all read-only checks"),
        (
            "doctor gcp --gcp research-lab",
            "Check a Google Cloud project",
        ),
        ("doctor git --push", "Verify GitHub push access"),
        ("doctor viper", "Check VIPER storage"),
        ("doctor network", "Check IAP and Cloud NAT"),
        ("doctor image", "Check the CPU image"),
        ("doctor --json", "Read all checks as JSON"),
    ],
    "cpu": [
        (
            "cpu . --nat private --handoff hf --plan --run job.py",
            "Preview a private submission with verified publication",
        ),
        ("cpu --scp README.md --ssh --plan", "Preview a minimal CPU upload"),
        ("cpu", "Launch from this checkout or start bare outside Git"),
        ("cpu --bare", "Skip the checkout even inside a repository"),
        ("cpu --bare --ssh --refresh --plan", "Refresh subnet settings and CPU prices"),
        ("cpu --restore", "Resume the latest compatible save on a new CPU"),
        (
            f"cpu . --restore {nomenclature.SAVE_ID} --plan",
            "Preview a specific save from vp restore list",
        ),
        ("cpu --plan", "Preview placement and the CPU image choice"),
        (
            "cpu . --tunnel cpu-tunnel --plan",
            "Check a Secret Manager name before launch",
        ),
        ("cpu --spot --duration 8h", "Launch for up to eight hours"),
        ("cpu --json", "Launch and print the worker receipt as JSON"),
        (
            "cpu --machine e2-standard-8 --spot",
            "Run a Spot VM with eight vCPUs",
        ),
        (
            "cpu --project . --branch main",
            "Launch the committed main branch",
        ),
        ("cpu --bare --image ubuntu --standard", "Start a clean Ubuntu CPU"),
        ("cpu . ubuntu --verbose", "Show installation logs with Ubuntu"),
        (
            "cpu --gcp research-lab --plan",
            "Preview a different Google Cloud project",
        ),
        ("cpu --zone us-west4-a --plan", "Preview one CPU zone"),
        ("cpu --region us-west4 --plan", "Preview CPU placement in us-west4"),
        (
            "cpu --nat existing --plan --json",
            "Check for existing NAT and print the plan as JSON",
        ),
    ],
    "gpu": [
        (
            "gpu . --nat private --handoff hf --plan --run job.py",
            "Preview a private submission with verified publication",
        ),
        ("gpu . --no-handoff --plan", "Preview without the saved regional handoff"),
        ("gpu --scp README.md --ssh --plan", "Preview a minimal GPU upload"),
        ("gpu --plan", "Search worldwide for a four-hour GPU"),
        (
            "gpu --handoff ~/.config/vp/handoff.json --plan",
            "Preview regional VIPER staging and CPU continuation",
        ),
        ("gpu --bare --ssh --refresh --plan", "Refresh subnet settings and GPU prices"),
        ("gpu --bare --ssh --nat private --plan", "Only show zones with Private Google Access"),
        ("gpu --zone us-central1-a --plan", "Preview a GPU in one zone"),
        ("gpu --gpu nvidia-tesla-t4 --count 2 --plan", "Preview two attached GPUs on your configured machine"),
        ("gpu --machine a3-highgpu-1g --region us-central1 --plan", "Preview a Google Cloud GPU machine type"),
        ("gpu --machine n1-highmem-8 --gpu nvidia-tesla-t4 --plan", "Preview an attached accelerator"),
        ("gpu --duration 4h --plan", "Preview GPU placement without launching"),
        ("gpu --spot --duration 4h", "Launch a Spot L4 from this checkout"),
        (
            "gpu . --duration 4h --tunnel gpu-tunnel --plan",
            "Preview a GPU with Desktop Commander",
        ),
        ("gpu --restore --duration 4h", "Resume saved work on a new GPU"),
        ("gpu --duration 1h --json", "Launch and print the GPU receipt as JSON"),
        (
            "gpu --project . --branch main --duration 2h",
            "Launch the committed main branch",
        ),
        (
            "gpu --bare --image cuda --duration 1h",
            "Launch an L4 with the pinned CUDA image",
        ),
        (
            "gpu --duration 1h --nat existing --plan --json",
            "Get a JSON plan requiring existing NAT",
        ),
        ("gpu --duration 2h --region asia-east1", "Limit placement to Taiwan"),
        (
            "gpu --duration 1h --gcp model-lab --plan",
            "Preview a different Google Cloud project",
        ),
        (
            "gpu . --standard --duration 30m --verbose",
            "Show installation logs for a short Standard session",
        ),
        (
            "gpu --flex --wait 10m --duration 4h",
            "Allow one ten-minute capacity wait",
        ),
        ("gpu list asia-east1", "List GPU types and zones in Taiwan"),
        ("gpu list us-central1 --json", "Read GPU identifiers and zones as JSON"),
    ],
    "spot": [
        ("spot gpu", "Compare default GPUs across selected regions"),
        ("spot gpu --machine a3-highgpu-1g", "Check H100 capacity"),
        ("spot gpu --gpu nvidia-tesla-t4 --count 2", "Check attached GPU capacity for your configured machine"),
        ("spot gpu --region us", "Compare L4s across US regions"),
        ("spot cpu --region us-east4 --refresh", "Fetch fresh CPU prices for us-east4"),
        ("spot gpu --region asia-east1 --json", "Get zone details and hourly rates"),
    ],
    "status": [
        ("status", "List VMs, zones and local leases"),
        ("status cpu", "List CPU workers only"),
        (f"status {nomenclature.VM_NAME}", "Look up a specific VM by full name"),
        ("status --json", "Read the worker inventory as JSON"),
    ],
    "time": [
        ("time", "Check remaining runtime on all workers"),
        ("time gpu", "Check the GPU deadline or paused budget"),
        ("time cpu gpu", "Compare both runtime limits"),
        (
            f"time {nomenclature.VM_NAME} --json",
            "Read one worker’s remaining time as JSON",
        ),
    ],
    "cost": [
        ("cost", "Show costs for each current session"),
        ("cost gpu", "Show GPU sessions only"),
        ("cost gpu --duration 30m", "Look back up to 30 minutes"),
        ("cost cpu gpu --duration 2h", "Compare workers over the same window"),
        ("cost --duration 1d", "Look back a day across restarts"),
        (f"cost {nomenclature.VM_NAME}", "Use a full name from vp status"),
        ("cost gpu --duration 2h --json", "Read two hours of GPU costs as JSON"),
    ],
    "scp": [
        ("scp data cpu: --gcp demo-lab --plan", "Preview a project transfer"),
        ("scp cpu:data gpu:", "Transfer directly between workers"),
        ("scp ./data gpu:", "Upload data into the GPU project"),
        ("scp gpu:results/ ./results", "Download GPU results"),
        ("scp ./data cpu:", "Upload data into the CPU project"),
    ],
    "ssh": [
        ("ssh gpu --pair", "Grant mutual shell access to matching workers"),
        ("ssh gpu --peer vp-cpu-1700000000-42",
         "Pair with a specific CPU for transfers"),
        ("ssh gpu --gcp research-lab", "Refresh the GPU shortcut in a chosen project"),
        ("ssh gpu", "Refresh the GPU shortcut"),
        ("ssh cpu", "Repair this computer’s CPU shortcut"),
        (f"ssh gpu {nomenclature.VM_NAME}", "Choose one GPU from vp status"),
    ],
    "save": [
        ("save watch", "Print future periodic saves"),
        ("save hush", "Silence future periodic saves"),
        ("save pending", "List private saves awaiting GitHub publication"),
        ("save pending SAVE_ID", "Retry a verified save from its original checkout"),
        ("save status", "Check the latest autosave"),
        ("save", "Save this worker or all running workers from the launch computer"),
        ("save --plan", "Check what would be saved without uploading"),
        ("save gpu --plan", "Preview a GPU save"),
        ("save gpu", "Save the GPU project and keep it running"),
        ("save cpu gpu", "Save both worker types"),
    ],
    "restore": [
        (
            "restore list --all",
            "Show your active recovery bucket and save IDs from any directory",
        ),
        ("restore list", "Find save IDs for this branch"),
        ("restore --plan", "Check the latest compatible save"),
        ("restore", "Resume work in this checkout"),
        (
            f"restore {nomenclature.SAVE_ID}",
            "Choose a save from vp restore list",
        ),
        ("restore list --json", "Read save IDs and revisions as JSON"),
        (
            "restore --gcp research-lab --plan",
            "Check a save in another project",
        ),
        ("cpu --restore", "Resume on a new CPU and keep this checkout unchanged"),
        (
            f"gpu --restore {nomenclature.SAVE_ID} --duration 4h",
            "Use a specific save on a new GPU",
        ),
    ],
    "stop": [
        ("stop gpu", "Pause the GPU and retain its disks"),
        (f"stop {nomenclature.VM_NAME}", "Choose one VM from vp status"),
    ],
    "start": [
        ("start gpu", "Resume the GPU with its remaining time"),
        (f"start {nomenclature.VM_NAME}", "Restart a specific stopped worker"),
    ],
    "renew": [
        ("renew gpu --duration 6h --plan", "Preview a six-hour total lease"),
        (
            "renew gpu --duration 6h --restart",
            "Stop and restart to apply to a running GPU",
        ),
        ("renew cpu --duration 2h", "Change an already stopped CPU lease"),
        (
            f"renew {nomenclature.VM_NAME} --duration 3h --plan",
            "Target the exact VM name from status",
        ),
    ],
    "release": [
        ("save gpu --plan", "Preview the save before release"),
        ("release gpu", "Save, then delete the GPU and boot disk"),
        (f"release {nomenclature.VM_NAME}", "Release one worker by full name"),
        (
            f"release {nomenclature.VM_NAME} --discard",
            "Delete the VM and discard pending workspace changes",
        ),
    ],
    "tunnel": [
        ("tunnel list", "Show this profile’s default secret name"),
        ("tunnel set cpu-tunnel", "Verify and save a Secret Manager name"),
        ("tunnel clear", "Clear only the local default"),
    ],
    "bucket": [("bucket list", "List your buckets in this project")],
    "bucket list": [
        ("bucket list --json", "List the active and managed buckets as JSON")
    ],
    "bucket inspect": [("bucket inspect --json", "Inspect the active bucket")],
    "bucket create": [
        ("bucket create", "Prepare the active managed bucket"),
        ("bucket create --plan --json", "Preview creation"),
    ],
    "bucket update": [
        ("bucket update", "Repair worker access"),
        ("bucket update --plan --json", "Preview the repair"),
    ],
    "bucket delete": [
        ("bucket delete BUCKET_NAME --plan", "Preview deletion"),
        ("bucket delete BUCKET_NAME --json", "Remove an empty managed bucket"),
    ],
    "image": [
        ("image list", "List managed CPU images"),
        ("image list --json", "Get the inventory as JSON"),
        ("image inspect .", "Explain which image this branch would use"),
        ("image build . --plan", "Preview a build without creating VMs"),
        ("image verify .", "Verify a cache on a temporary native CUDA GPU"),
        ("image prune --plan", "Preview older images eligible for deletion"),
    ],
    "image list": [
        ("image list", "Show image names and verification status"),
        ("image list --json", "Read the full image inventory as JSON"),
    ],
    "image inspect": [
        ("image inspect .", "Check compatibility with this checkout"),
        ("image inspect . --with-tunnel", "Check the Desktop Commander cache"),
        ("image inspect . --branch main", "Compare against committed main"),
        (
            "image inspect . --cuda",
            "Inspect native CUDA and reusable environment cache",
        ),
        ("image inspect . --json", "Read the image choice for this checkout as JSON"),
        (
            f"image inspect {nomenclature.IMAGE_NAME} --json",
            "Get metadata by name from vp image list",
        ),
    ],
    "image build": [
        ("image build . --plan", "Check if a verified build already exists"),
        (
            "image build . --with-tunnel --plan",
            "Preview a CPU image with Desktop Commander",
        ),
        ("image build . --region us-west4", "Build and verify using temporary VMs"),
        ("image build . --branch main", "Refresh the cache for main"),
    ],
    "image verify": [
        ("image verify . --cpu --branch main", "Verify a committed CPU environment"),
        ("image verify . --with-tunnel --verbose", "Verify the tool cache and show setup logs"),
        (
            "image verify . --region us-west4",
            "Run the temporary GPU verifier and remove its disks",
        ),
    ],
    "image delete": [
        (
            f"image delete {nomenclature.IMAGE_NAME} --plan",
            "Preview removal by exact image name",
        ),
        (
            f"image delete {nomenclature.IMAGE_NAME}",
            "Permanently delete the named image",
        ),
    ],
    "image prune": [
        ("image prune --plan", "Preview older verified images"),
        (
            "image prune",
            "Delete older builds, keeping the newest verified image per family",
        ),
    ],
    "nat": [
        ("nat list", "List gateways and private VM counts"),
        ("nat list --json", "Get the gateway inventory as JSON"),
        ("nat inspect asia-east1", "See which VMs keep the gateway alive"),
        ("cpu --plan", "Preview temporary NAT placement"),
        ("nat setup --plan", "Check the cleanup workflow"),
    ],
    "nat list": [
        ("nat list", "Check shared gateways and cleanup"),
        ("nat list --json", "Include private VM names and states"),
    ],
    "nat inspect": [
        ("nat inspect asia-east1", "Check coverage before a Taiwan launch"),
        ("nat inspect us-east4 --json", "Read the gateway and worker details"),
    ],
    "nat setup": [
        ("nat setup --plan", "Check whether automatic cleanup is ready"),
        ("nat setup --plan --json", "Read the workflow and proposed action as JSON"),
        ("nat setup", "Install automatic cleanup once as an administrator"),
    ],
}


for group, rows in {
    "account": [
        ("account add personal", "Sign in and choose a project"),
        ("account list", "List saved accounts or gcloud configurations"),
        ("account current", "Show the account and project"),
        ("account switch personal", "Return to the last project for personal"),
        (
            "account switch lab --account user@example.org",
            "Choose a signed-in email for a shared configuration",
        ),
        (
            "account remove personal",
            "Forget this local sign-in and leave cloud resources intact",
        ),
    ],
    "cache": [
        ("cache list SCOPE", "List runtimes for a configured scope"),
        ("cache promote SCOPE RUNTIME --profile gpu", "Make this runtime current for gpu"),
        ("cache pin SCOPE RUNTIME", "Keep this runtime indefinitely"),
        ("cache unpin SCOPE RUNTIME", "Remove the ordinary pin"),
        ("cache pin SCOPE RUNTIME --recovery", "Protect this runtime for recovery"),
        ("cache unpin SCOPE RUNTIME --recovery", "Remove the recovery pin"),
        ("cache collect SCOPE us-west4", "Preview collection without deleting data"),
        ("cache collect SCOPE us-west4 --apply", "Delete eligible cache data in us-west4"),
    ],
    "handoff": [
        (
            "handoff configure lab/app ~/app.json --gcp lab1 --json",
            "Save the private settings path for this GitHub repository",
        ),
        ("handoff show --gcp lab1 --json", "List defaults for the selected account and project"),
        ("handoff remove lab/app --gcp lab1 --json", "Forget the default and keep the file"),
    ],
    "project": [
        ("project list", "List projects available to this account"),
        ("project current", "Show the active cloud project"),
        ("project switch research-lab", "Remember this project for the active account"),
    ],
}.items():
    EXAMPLES[group] = rows
    for command, note in rows:
        EXAMPLES.setdefault(" ".join(command.split()[:2]), []).append((command, note))

EXAMPLES["cpu"].append(("cpu list asia-east1 --json", "List CPU machine types by zone"))
EXAMPLES["region"] = [("region list --json", "List cloud regions")]
EXAMPLES["zone"] = [("zone list asia-east1 --json", "List zones in Taiwan")]
EXAMPLES["target"] = [("target list", "Show all worker names"), ("target list --json", "Read worker names as JSON")]
EXAMPLES["access"] = [
    ("access list --gcp research-lab --json", "Check the direct Owner grant"),
    ("access worker --gcp research-lab --plan --json", "Preview removing Owner"),
    ("access owner --gcp research-lab --plan --json", "Preview granting Owner"),
]
EXAMPLES["restore"].append(("restore list --all --json --gcp research-lab", "Read recovery history"))
for topic in ("gpu", "cpu", "region", "zone", "target", "access", "restore", "tunnel", "save"):
    for command, note in EXAMPLES[topic]:
        words = command.split()
        if words[0] == topic and words[1:2] and words[1] in {
            "list", "owner", "worker", "clear", "set", "watch", "hush", "status", "pending"
        }:
            EXAMPLES.setdefault(" ".join(words[:2]), []).append((command, note))



class VpParser(argparse.ArgumentParser):
    """Require canonical metavariables on every parser and nested command."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        self.operations = {}
        super().__init__(*args, **kwargs)

    def operation(self, name, description):
        """Reserve a leading verb on a command that also accepts a default operand."""
        child = VpParser(prog=f"{self.prog} {name}", description=description)
        self.operations[name] = child
        return child

    def parse_known_args(self, args=None, namespace=None):
        if args and args[0] in self.operations:
            return self.operations[args[0]].parse_args(args[1:], namespace), []
        return super().parse_known_args(args, namespace)

    def add_argument(self, *names, **kwargs):
        expected = nomenclature.argument_metavar(self.prog, names)
        if expected is not None:
            actual = kwargs.pop("metavar", expected)
            if actual != expected:
                raise ValueError(
                    f"{self.prog} {names!r}: metavar {actual!r} must be {expected!r}"
                )
            kwargs["metavar"] = expected
        return super().add_argument(*names, **kwargs)

    """Argparse also uses this class for nested commands."""

    def format_help(self):
        """Keep commands copyable even when explanations need to wrap."""
        page = super().format_help()
        topic = self.prog.partition(" ")[2]
        if topic not in ("account add", "account remove", "account switch"):
            page += "\n  --account NAME  Use this profile once.\n"
        rows = EXAMPLES.get(topic, ())
        if not rows:
            return page
        commands = [("vp " + cmd, note) for cmd, note in rows]
        return page + "\nExamples\n" + "\n".join(help_rows(commands)) + "\n"


def help_rows(rows, *, column=0):
    """Align descriptions or put them below the command in narrow terminals."""
    width = max(32, shutil.get_terminal_size().columns - 2)
    column = column or max(len(cmd) for cmd, _ in rows) + 4
    for command, note in rows:
        prefix = "  " + command
        if width - column < 28:
            yield prefix
            prefix = "      "
        else:
            prefix = prefix.ljust(column)
        yield fill(
            note, width, initial_indent=prefix, subsequent_indent=" " * len(prefix)
        )
