"""Canonical names for vp identifiers, arguments, and help text."""

VM_NAME = "VM_NAME"
VM_NAME_LABEL = "VM name"
GCP_INSTANCE_ID = "GCP_INSTANCE_ID"
GCP_INSTANCE_ID_LABEL = "GCP instance ID"
SAVE_ID = "SAVE_ID"
PROJECT_ID = "PROJECT_ID"
IMAGE_NAME = "IMAGE_NAME"
TARGET = "TARGET"

# Canonical metavar for each value-taking option.
OPTION_METAVARS = {
    "--account": "EMAIL",
    "--scp": "PATH",
    "--run": "SCRIPT",
    "--handoff": "JSON",
    "--branch": "BRANCH",
    "--duration": "DURATION",
    "--wait": "WAIT_DURATION",
    "--gcp": PROJECT_ID,
    "--gpu": "ACCELERATOR",
    "--count": "COUNT",
    "--zone": "ZONE",
    "--image": "IMAGE",
    "--instance-id": GCP_INSTANCE_ID,  # internal remote-save transport
    "--machine": "MACHINE",
    "--nat": "NAT_MODE",
    "--profile": "NAME",
    "--project": "PROJECT",
    "--peer": VM_NAME,
    "--region": "REGION",
    "--restore": SAVE_ID,
    "--tunnel": "SECRET_NAME",
}

# The same positional identifier must appear under every supported command.
POSITIONAL_METAVARS = {
    "repo": "REPO",
    "file": "FILE",
    "secret_name": "SECRET_NAME",
    "bucket": "BUCKET_NAME",
    "label": "NAME",
    "project_id": PROJECT_ID,
    "image_arg": "IMAGE",
    "project_arg": "PROJECT",
    "region": "REGION",
    "resource": "RESOURCE",
    "runtime": "RUNTIME",
    "scope": "SCOPE",
    "source": "SOURCE",
    "destination": "DESTINATION",
    "section": "SECTION",
    "selector": SAVE_ID,
    "target": TARGET,
    "targets": TARGET,
}

TARGET_HELP = f"cpu, gpu, or {VM_NAME} (the full VM name from vp status)"
VM_NAME_HELP = "Full VM name shown by vp status"


def argument_metavar(prog, names):
    """Resolve one help metavariable, accounting for contextual positionals."""
    if len(names) != 1:
        return None
    name = names[0]
    if name.startswith("--"):
        return OPTION_METAVARS.get(name)
    if name == "name":
        if prog.endswith("image delete"):
            return IMAGE_NAME
        if prog.endswith(" ssh"):
            return VM_NAME
    if name == "project" and prog.endswith("image inspect"):
        return "PROJECT_OR_IMAGE_NAME"
    if name == "project" and prog.endswith(
        ("image build", "image verify")
    ):
        return "PROJECT"
    return POSITIONAL_METAVARS.get(name)


# Sample values for parsing documented examples.
PLACEHOLDERS = {
    "BUCKET_NAME": "vp-example",
    VM_NAME: "vp-gpu-1700000000-12",
    GCP_INSTANCE_ID: "1234567890",
    SAVE_ID: "70c85efa29ad",
    PROJECT_ID: "example-project",
    IMAGE_NAME: "vp-example-cpu-0123456789abcdef",
    "PROJECT": ".",
    "PROJECT_OR_IMAGE_NAME": ".",
    "BRANCH": "main",
    "SECRET": "research-tunnel",
    "REGION": "us-west4",
    "TARGET": "cpu",
    "SCOPE": "a" * 64,
    "RUNTIME": "b" * 64,
}
