"""Resolve vp settings locally at command dispatch.

Use [gcp], [network], [github], [environment], [cpu] and [gpu] tables in
~/.config/vp/config.toml or the selected repository's vp.toml.
Settings merge field by field. Set [ssh] and [tunnel] in the user file. A worker keeps its own Google identity.
"""

import hashlib
import json
import os
import re
import subprocess
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    """Resolved values. Empty project and account allow offline diagnostics."""

    project: str = ""
    account: str = ""
    service_account: str = ""
    workflow_region: str = "us-east4"
    regions: tuple[str, ...] = ()
    nat: str = "ephemeral"
    image: str = "auto"
    cpu: dict = field(default_factory=dict)
    gpu: dict = field(default_factory=dict)
    github_account: str | None = None
    ssh_forward_agent: bool = False
    tunnel_project: str | None = None
    tunnel_secret: str | None = None
    machine_tunnels: dict = field(default_factory=dict)
    tunnel_version: str = "latest"
    # Retain the result of the same discovery pass when init considers saving it.
    label: str = field(default="", repr=False, compare=False)
    profile: Path | None = field(default=None, repr=False, compare=False)
    project_override: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self):
        for key, pattern in _RULES.items():
            value = getattr(self, key)
            if key in ("project", "account", "service_account") and value == "":
                continue
            if (
                key in ("github_account", "tunnel_project", "tunnel_secret")
                and value is None
            ):
                continue
            _validate(key, value, pattern)
        if not isinstance(self.ssh_forward_agent, bool):
            raise TypeError("Expected a boolean for ssh.forward_agent")
        if not isinstance(self.regions, tuple):
            raise TypeError("Expected a tuple of regions")
        for region in self.regions:
            _validate("regions", region, _REGION)
        _options("cpu", self.cpu)
        _options("gpu", self.gpu)
        if self.service_account and not self.service_account.endswith(
            f"@{self.project}.iam.gserviceaccount.com"
        ):
            raise ValueError("gcp.service_account must belong to the selected project")
        if self.project and self.service_account == "":
            object.__setattr__(
                self,
                "service_account",
                f"vp-worker@{self.project}.iam.gserviceaccount.com",
            )

    def _tunnel_path(self):
        """Scope local defaults to the profile, principal and active project."""
        if not self.account or not self.project:
            raise ValueError("Select a Google account and project first.")
        key = json.dumps([self.label, self.account.lower(), self.project]).encode()
        return Path.home() / ".config/vp/tunnels" / hashlib.sha256(key).hexdigest()

    def save_tunnel(self, name):
        path = self._tunnel_path()
        if name is None:
            path.unlink(missing_ok=True)
            return
        self.tunnel_resource(name)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, delete=False
        ) as out:
            out.write(name)
        Path(out.name).replace(path)

    def tunnel_default(self):
        if self.account and self.project:
            try:
                return self.tunnel_resource(self._tunnel_path().read_text().strip())
            except FileNotFoundError:
                pass
        if self.tunnel_secret:
            project = self.tunnel_project or self.project
            _validate("tunnel.project", project, _RULES["project"])
            return f"projects/{project}/secrets/{self.tunnel_secret}/versions/{self.tunnel_version}"
        return None

    def machine_tunnel_candidates(self, kind, secret):
        """Return the ordered project-local choices; an explicit name pins one."""
        if secret is None or secret is True:
            if names := self.machine_tunnels.get(kind):
                return tuple(self.tunnel_resource(name) for name in tunnel_names(names))
            if secret is True and self.machine_tunnels:
                raise ValueError(
                    f"No {kind.upper()} tunnel is configured for {self.label or self.account} "
                    f"in {self.project}. Launch without a tunnel using --ssh, "
                    f"or pass --tunnel SECRET_NAME for an existing {kind.upper()} tunnel. "
                    "CPU and GPU workers require separate tunnel credentials."
                )
        resource = self.tunnel_resource(secret)
        return (resource,) if resource else ()

    def machine_tunnel(self, kind, secret):
        """Resolve an attach request; a pool requires an explicit existing-worker choice."""
        candidates = self.machine_tunnel_candidates(kind, secret)
        if len(candidates) > 1:
            raise ValueError(
                "Choose --tunnel SECRET_NAME when attaching an existing worker "
                "with multiple configured tunnels."
            )
        return candidates[0] if candidates else None

    def tunnel_resource(self, secret):
        """Resolve a launch request to a Secret Manager version name."""
        if secret is None:
            return None
        if secret is True:
            resource = self.tunnel_default()
            if resource:
                return resource
            raise ValueError(
                f"No tunnel default for {self.label or self.account} in {self.project}. "
                "Run vp tunnel set SECRET_NAME or pass --tunnel SECRET_NAME. "
                "Use the Google Secret Manager name. The OpenAI tunnel ID belongs inside the secret."
            )
        if isinstance(secret, str) and (
            secret.startswith("sk-") or re.fullmatch(r"tunnel_[0-9a-fA-F]{32}", secret)
        ):
            raise ValueError(
                "--tunnel expects a Google Secret Manager name. Store the OpenAI tunnel ID "
                "and API key inside the secret. Run vp tunnel list to see the default."
            )
        _validate("tunnel.secret", secret, _RULES["tunnel_secret"])
        _validate("tunnel.project", self.project, _RULES["project"])
        return f"projects/{self.project}/secrets/{secret}/versions/latest"


def tunnel_names(value):
    """Validate one secret or a nonempty ordered pool of distinct secrets."""
    names = (value,) if isinstance(value, str) else value
    if not isinstance(names, (tuple, list)) or not names:
        raise ValueError("Expected a tunnel secret name or a nonempty list of names")
    for name in names:
        _validate("tunnel", name, _RULES["tunnel_secret"])
    if len(set(names)) != len(names):
        raise ValueError("Choose a separate tunnel for each worker slot")
    return tuple(names)


class ContextError(ValueError):
    """gcloud could not establish whether an account or project is configured."""

    fix = "Run vp init, then retry."


def _context():
    """Read the active local gcloud core settings without prompting."""
    try:
        output = subprocess.check_output(
            ["gcloud", "config", "list", "--format=json"],
            env={**os.environ, "CLOUDSDK_CORE_DISABLE_PROMPTS": "1"},
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=30,
        )
        data = json.loads(output)
    except FileNotFoundError:
        # Offline diagnostics handle a missing SDK separately.
        return {}
    except subprocess.TimeoutExpired as exc:
        raise ContextError(
            f"gcloud config list timed out after {exc.timeout}s."
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ContextError("gcloud config list failed.") from exc
    except ValueError as exc:
        raise ContextError("gcloud config list returned invalid JSON.") from exc
    core = data.get("core", {}) if isinstance(data, dict) else None
    if not isinstance(core, dict):
        raise ContextError("gcloud config list returned an invalid configuration.")
    return core


_NAME = r"[a-z][a-z0-9-]{0,61}[a-z0-9]|[a-z]"
_REGION = r"[a-zA-Z0-9_-]+"
_PROJECT = r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
_RULES = {
    "project": _PROJECT,
    "tunnel_project": _PROJECT,
    "tunnel_secret": r"[a-zA-Z0-9_-]{1,255}",
    "tunnel_version": r"[1-9][0-9]{0,18}|[A-Za-z][A-Za-z0-9_-]{0,62}",
    "account": r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+",
    "service_account": r"[a-z0-9-]+@(?:[a-z0-9-]+\.)+gserviceaccount\.com",
    "github_account": r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?",
    "workflow_region": _REGION,
    "nat": r"ephemeral|existing",
    "image": _NAME,
}


def _validate(key, value, pattern):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f"Invalid {key}")


def _options(kind, values):
    if not isinstance(values, dict):
        raise TypeError(f"Expected a [{kind}] table")
    for key, value in values.items():
        name = f"{kind}.{key}"
        if key == "spot":
            if not isinstance(value, bool):
                raise ValueError(f"Expected a boolean for {name}")
        elif key == "duration":
            _validate(name, value, r"[1-9][0-9]{0,9}[mhd]")
            seconds = int(value[:-1]) * {"m": 60, "h": 3600, "d": 86400}[value[-1]]
            if not 600 <= seconds <= 604800:
                raise ValueError(f"Choose 10m to 7d for {name}")
        elif key == "accelerator" and kind == "gpu":
            _validate(name, value, r"[a-zA-Z0-9_-]+")
        elif key == "count" and kind == "gpu":
            if type(value) is not int:
                raise ValueError(f"Expected an integer for {name}")
        elif key == "machine":
            _validate(name, value, _NAME)
        else:
            raise ValueError(f"Unknown setting {name}")


_SECTIONS = {
    "gcp": ("project", "account", "service_account", "workflow_region", "regions"),
    "network": ("nat",),
    "github": ("account",),
    "ssh": ("forward_agent",),
    "tunnel": ("project", "secret", "version"),
    "environment": ("image",),
}
_IDENTITY = ("project", "account", "service_account")


def _read(path, *, user=False):
    """Read the supported TOML sections into the fields used by Settings."""
    try:
        with path.open("rb") as stream:
            tables = tomllib.load(stream)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    values = {}
    for section, table in tables.items():
        if (
            user
            and section not in (*_SECTIONS, "cpu", "gpu")
            and isinstance(table, dict)
        ):
            # Profile and project names share the same scope as the managed SSH aliases.
            for project, machines in table.items():
                _validate("project", project, _PROJECT)
                if not isinstance(machines, dict) or set(machines) - {
                    "cpu",
                    "gpu",
                    "account",
                }:
                    raise ValueError(f"Invalid tunnel map in {path}")
                if "account" in machines:
                    _validate("account", machines["account"], _RULES["account"])
                mapping = {}
                for kind in ("cpu", "gpu"):
                    if kind in machines:
                        entry = machines[kind]
                        if not isinstance(entry, dict) or set(entry) != {"tunnel"}:
                            raise ValueError(
                                f"Expected {section}.{project}.{kind}.tunnel"
                            )
                        names = tunnel_names(entry["tunnel"])
                        mapping[kind] = names if len(names) > 1 else names[0]
                names = [name for value in mapping.values() for name in tunnel_names(value)]
                if not names or len(set(names)) != len(names):
                    raise ValueError("Choose a separate tunnel for each worker slot")
                values.setdefault("_machines", {})[section, project] = (
                    machines.get("account"),
                    mapping,
                )
            continue
        if section not in (*_SECTIONS, "cpu", "gpu") or not isinstance(table, dict):
            raise ValueError(
                f"Expected a supported settings table for {section} in {path}"
            )
        if section in ("ssh", "tunnel") and not user:
            raise ValueError(f"Set [{section}] in ~/.config/vp/config.toml")
        if section in ("cpu", "gpu"):
            _options(section, table)
            values[section] = table
            continue
        for name, value in table.items():
            if name not in _SECTIONS[section]:
                raise ValueError(f"Unknown setting {section}.{name} in {path}")
            key = (
                f"{section}_{name}" if section in ("github", "tunnel", "ssh") else name
            )
            if key == "ssh_forward_agent":
                values[key] = value
                continue
            if key == "regions":
                if not isinstance(value, list) or not value:
                    raise ValueError("Expected a nonempty gcp.regions list")
                for region in value:
                    _validate("gcp.regions", region, _REGION)
                value = tuple(value)
            else:
                _validate(f"{section}.{name}", value, _RULES[key])
            values[key] = value
    return values


def resolve(
    *, gcp_project=None, repository=None, discover=True, account_label=None
) -> Settings:
    """Resolve CLI, repository, user and gcloud settings in descending priority."""
    values = _read(Path.home() / ".config/vp/config.toml", user=True)
    from . import accounts

    identity = accounts.resolve(account_label) if discover else None
    if identity:
        if gcp_project and gcp_project != identity["project"]:
            raise ContextError("Use vp project switch to select another project.")
        if values.get("tunnel_project") != identity["project"]:
            for key in ("tunnel_project", "tunnel_secret", "tunnel_version"):
                values.pop(key, None)
        for key in _IDENTITY:
            values.pop(key, None)
        values.update(identity)
    worker = values.get("service_account")
    if repository is not None:
        local = _read(Path(repository) / "vp.toml")
        if identity and any(
            k in local and local[k] != identity[k] for k in ("account", "project")
        ):
            raise ContextError(
                "Checkout targets a different account or project. Check vp account current."
            )
        if worker and values.get("account") == worker:
            # A checkout can carry the launch operator's identity. Nested
            # workers must continue using the identity assigned by the VM.
            for key in _IDENTITY:
                local.pop(key, None)
        for kind in ("cpu", "gpu"):
            values.setdefault(kind, {}).update(local.pop(kind, {}))
        values.update(local)
    if gcp_project is not None:
        _validate("gcp_project", gcp_project, _RULES["project"])
    if discover and (
        "account" not in values or not (gcp_project or values.get("project"))
    ):
        core = _context()
        for key in ("project", "account"):
            if key not in values and core.get(key) not in (None, "", "(unset)"):
                values[key] = core[key]
    if gcp_project is not None:
        values["project_override"] = gcp_project != values.get("project")
        values["project"] = gcp_project
    profiles = values.pop("_machines", {})
    label = values.get("label")
    if not label and values.get("account") == values.get("service_account"):
        label = "worker"
    principal, tunnels = profiles.get((label, values.get("project")), (None, {}))
    if principal and principal.lower() != values.get("account", "").lower():
        raise ContextError("The tunnel account differs from the selected profile")
    settings = Settings(**values, machine_tunnels=tunnels)
    for value in tunnels.values():
        for name in tunnel_names(value):
            settings.tunnel_resource(name)
    return settings


def render_for_worker(settings: Settings) -> str:
    """Pass only project-local worker authentication and network routing to a VM."""
    if not settings.project or not settings.service_account:
        raise ValueError("Configure the worker project and service account")
    gcp = {
        "project": settings.project,
        "account": settings.service_account,
        "service_account": settings.service_account,
        "workflow_region": settings.workflow_region,
    }
    if settings.regions:
        gcp["regions"] = settings.regions
    lines = ["[gcp]", *(f"{key} = {json.dumps(value)}" for key, value in gcp.items())]
    for kind, secret in settings.machine_tunnels.items():
        lines.extend(
            [
                "",
                f"[worker.{settings.project}.{kind}]",
                f"tunnel = {json.dumps(secret)}",
            ]
        )
    return "\n".join([*lines, "", "[network]", f"nat = {json.dumps(settings.nat)}"])
