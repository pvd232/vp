"""dgcloud's local account selection. Google handles browser login and token storage."""

import configparser
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from . import config

invocation_label = ContextVar("dgcloud_invocation_label", default="")
LABEL = r"[a-z0-9][a-z0-9_-]{0,62}"


def root():
    return Path.home() / ".config/dgcloud/accounts"


def selection():
    private = root() / "selection.json"
    shared = root() / "shared.json"
    return private if private.exists() or not shared.exists() else shared


def read():
    try:
        return json.loads(selection().read_text())
    except FileNotFoundError:
        return {"active": None, "accounts": {}}


def shared_profiles():
    """Discover SDK labels without reading or copying credential material."""
    folder = Path(os.environ.get("CLOUDSDK_CONFIG") or Path.home() / ".config/gcloud")
    entries = {}
    for path in sorted((folder / "configurations").glob("config_*")):
        label = path.name.removeprefix("config_")
        if not re.fullmatch(LABEL, label):
            continue
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(path)
            core = parser["core"]
            email, project = core["account"], core["project"]
            config._validate("account", email, config._RULES["account"])
            config._validate("project", project, config._PROJECT)
        except (KeyError, ValueError, configparser.Error):
            continue
        entries[label] = {"email": email, "project": project, "shared": True}
    active = os.environ.get("CLOUDSDK_ACTIVE_CONFIG_NAME")
    if not active:
        try:
            active = (folder / "active_config").read_text().strip()
        except FileNotFoundError:
            active = "default"
    return {"accounts": entries, "active": active if active in entries else None}


def choices(override=None):
    return _view(read() if selection().exists() else shared_profiles(), override)


def _view(state, override):
    if override is None:
        return state
    if override not in state["accounts"]:
        raise config.ContextError(
            f"Unknown account {override!r}. Run vp account list."
        )
    # A view of this invocation only. Never persist its active field.
    return dict(state, active=override)


def selected(state):
    name = state["active"]
    if not name:
        raise config.ContextError(
            "Choose an account with vp account switch or run vp init."
        )
    return state["accounts"][name]


def directory(record):
    key = record["directory"]
    if not re.fullmatch(r"login-[a-z0-9_]+", key):
        raise config.ContextError("Invalid vp account directory.")
    return root() / key


def adc(folder, project):
    config._validate("project", project, config._PROJECT)
    return folder / f"adc-{project}.json"


def environment(folder, email=None, project=None):
    # Never let inherited SDK overrides redirect a login or an API request.
    values = {
        k: None
        for k in os.environ
        if k.startswith(("CLOUDSDK_AUTH_", "CLOUDSDK_BILLING_"))
    }
    values.update(
        CLOUDSDK_CONFIG=str(folder),
        # Let the SDK create its default on first write. Forcing a name
        # makes gcloud require the configuration to exist before login.
        CLOUDSDK_ACTIVE_CONFIG_NAME=None,
        CLOUDSDK_CORE_ACCOUNT=email,
        CLOUDSDK_CORE_PROJECT=project,
        GOOGLE_CLOUD_PROJECT=project,
        GOOGLE_CLOUD_QUOTA_PROJECT=project,
        GOOGLE_APPLICATION_CREDENTIALS=str(adc(folder, project)) if project else None,
    )
    return values


@contextmanager
def credentials(settings, *, temporary=False):
    """Keep this invocation pinned even if another terminal switches accounts."""
    if not isinstance(settings, config.Settings) or not (
        settings.profile or settings.label
    ):
        yield
        return
    if settings.profile is None:
        changes = {
            "CLOUDSDK_ACTIVE_CONFIG_NAME": settings.label,
            "CLOUDSDK_CORE_ACCOUNT": settings.account,
            "CLOUDSDK_CORE_PROJECT": settings.project,
            "GOOGLE_CLOUD_PROJECT": settings.project,
        }
    else:
        changes = environment(settings.profile, settings.account, settings.project)
    changes["DGCLOUD_ACCOUNT_LABEL"] = settings.label
    previous = {key: os.environ.get(key) for key in changes}
    token = invocation_label.set(settings.label if temporary else "")
    try:
        for key, value in changes.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        invocation_label.reset(token)
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def sdk(folder, *args, interactive=False):
    env = {**os.environ, **environment(folder)}
    try:
        return subprocess.run(
            ["gcloud", *args],
            check=True,
            text=True,
            env={k: v for k, v in env.items() if v is not None},
            stdin=None if interactive else subprocess.DEVNULL,
            stdout=None if interactive else subprocess.PIPE,
            stderr=None if interactive else subprocess.PIPE,
            timeout=None if interactive else 60,
        ).stdout
    except FileNotFoundError:
        raise ValueError(
            "Install the Google Cloud CLI and retry vp init."
        ) from None


def sign_in(folder):
    """Offer known emails as browser hints. Never reuse another SDK's tokens."""
    known = []
    if (
        Path(os.environ.get("CLOUDSDK_CONFIG") or Path.home() / ".config/gcloud")
        / "credentials.db"
    ).is_file():
        try:
            output = subprocess.check_output(
                ["gcloud", "auth", "list", "--format=value(account)", "--quiet"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
            known = [
                item
                for item in output.splitlines()
                if re.fullmatch(config._RULES["account"], item)
                and not item.endswith(".gserviceaccount.com")
            ]
        except (OSError, subprocess.SubprocessError):
            pass
    hint = []
    if known:
        for i, email in enumerate(known, 1):
            print(f"{i}. {email}")
        answer = input("Account number, or Enter for another Google account: ").strip()
        if answer:
            if not answer.isdigit() or not 1 <= int(answer) <= len(known):
                raise ValueError("Choose a listed account number.")
            hint.append(known[int(answer) - 1])
    try:
        sdk(folder, "auth", "login", *hint, "--update-adc", "--brief", interactive=True)
    except subprocess.CalledProcessError:
        raise ValueError(
            "Google sign-in failed. Your previous selection is unchanged."
        ) from None
    email = sdk(
        folder, "auth", "list", "--filter=status:ACTIVE", "--format=value(account)"
    ).strip()
    config._validate("signed-in account", email, config._RULES["account"])
    if hint and email != hint[0]:
        raise ValueError("Google returned a different account. Retry sign-in.")
    return email


def sdk_prefix():
    """Preserve the selected login in connection commands run after the CLI exits."""
    if invocation_label.get() and os.environ.get("CLOUDSDK_ACTIVE_CONFIG_NAME"):
        return (
            shlex.join(["env", "CLOUDSDK_ACTIVE_CONFIG_NAME=" + invocation_label.get()])
            + " "
        )
    sdk = os.environ.get("CLOUDSDK_CONFIG")
    if (
        not sdk
        or Path(sdk).parent != root()
        or not os.environ.get("DGCLOUD_ACCOUNT_LABEL")
    ):
        return ""
    return (
        shlex.join(
            ["env", "CLOUDSDK_CONFIG=" + sdk, "CLOUDSDK_ACTIVE_CONFIG_NAME=default"]
        )
        + " "
    )


def ssh_name(short):
    """Separate simultaneous workers, including those using legacy cpu/gpu aliases."""
    if not sdk_prefix():
        return short
    label = os.environ["DGCLOUD_ACCOUNT_LABEL"]
    config._validate("account name", label, LABEL)
    project = os.environ["CLOUDSDK_CORE_PROJECT"]
    config._validate("project", project, config._PROJECT)
    return f"{short}-{label}-{project}"


def projects(folder):
    return sdk(
        folder, "projects", "list", "--format=value(projectId)", "--quiet"
    ).splitlines()


def choose(folder, project, email):
    if not project:
        try:
            choices = projects(folder)
        except subprocess.CalledProcessError:
            choices = []  # Some organizations restrict listing but allow direct access.
        if len(choices) == 1:
            project = choices[0]
        else:
            for i, value in enumerate(choices, 1):
                print(f"{i}. {value}")
            project = input("Project ID or number from the list: ").strip()
            if project.isdigit() and 1 <= int(project) <= len(choices):
                project = choices[int(project) - 1]
    target = adc(folder, project)
    # Validate quota access in staging. A failed switch leaves the old ADC intact.
    source = "application_default_credentials.json"
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        staged = Path(temp) / source
        shutil.copyfile(folder / source, staged)
        staged.chmod(0o600)
        try:
            sdk(
                temp,
                "auth",
                "application-default",
                "set-quota-project",
                project,
                "--quiet",
            )
        except subprocess.CalledProcessError:
            raise ValueError(
                f"Google could not authorize {project}. Check the project ID and account or ask its owner to run vp init."
            ) from None
        verify(folder, staged, project, email)
        staged.replace(target)
    return project


def verify(folder, path, project, email):
    data = json.loads(path.read_text())
    # Google can leave account blank. Check the credential material against
    # the private login before using a project copy, without logging secrets.
    original = json.loads((folder / "application_default_credentials.json").read_text())
    if any(
        not data.get(k) or data.get(k) != original.get(k)
        for k in ("refresh_token", "client_id")
    ):
        raise config.ContextError("The project credentials do not match this sign-in.")
    if data.get("quota_project_id") != project or (
        data.get("account") and data["account"] != email
    ):
        raise config.ContextError(
            "Credential mismatch. Run vp account add to sign in again."
        )


def resolve(account_label=None):
    state = choices(account_label) if account_label else read()
    if not state["accounts"] and not selection().exists():
        return None
    record = selected(state)
    if record.get("shared"):
        label = state["active"]
        config._validate("account name", label, LABEL)
        return {
            "account": record["email"],
            "project": record["project"],
            "label": label,
        }
    folder = directory(record)
    project = record["project"]
    path = adc(folder, project)
    if not path.is_file():
        raise config.ContextError(
            "Missing credentials. Run vp account add to sign in again."
        )
    verify(folder, path, project, record["email"])
    return {
        "profile": folder,
        "label": state["active"],
        "project": project,
        "account": record["email"],
    }


def show(state, name):
    row = state["accounts"][name]
    print("*" if name == state["active"] else " ", name, row["email"], row["project"])


def run(kind, action, name=None, project=None, *, email=None, override=None):
    from . import lifecycle, metadata

    if lifecycle.local_name():
        if override or action not in ("list", "current"):
            raise config.ContextError(
                "This worker uses its attached Google service account and project. "
                "Manage sign-ins from the launch computer."
            )
        project_id = metadata.read("project/project-id")[0]
        principal = metadata.read("instance/service-accounts/default/email")[0]
        config._validate("project", project_id, config._PROJECT)
        config._validate("account", principal, config._RULES["account"])
        if kind == "project":
            print(project_id)
        else:
            print("* worker", principal, project_id)
        return
    if action in ("list", "current"):
        state = choices(override)
        if kind == "project":
            row = selected(state)
            if action == "list" and row.get("shared"):
                print(
                    subprocess.check_output(
                        [
                            "gcloud",
                            "projects",
                            "list",
                            "--configuration=" + state["active"],
                            "--account=" + row["email"],
                            "--format=value(projectId)",
                            "--quiet",
                        ],
                        text=True,
                    ).strip()
                )
                return
            print(
                row["project"]
                if action == "current"
                else "\n".join(projects(directory(row)))
            )
        elif not state["active"] and (action == "current" or not state["accounts"]):
            print("No vp account selected. Run vp init.")
        else:
            for label in sorted(state["accounts"]):
                if action == "list" or label == state["active"]:
                    show(state, label)
        return

    base = root()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (base / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = choices() if action == "switch" else read()
        entries = state["accounts"]
        old = None
        if action == "add":
            name = name or input("Account name [personal]: ").strip() or "personal"
            config._validate("account name", name, LABEL)
            if name in entries:
                raise ValueError(
                    f"Already registered. Run vp account switch {name}."
                )
            folder = Path(tempfile.mkdtemp(prefix="login-", dir=base))
            try:
                email = sign_in(folder)
                project = choose(folder, project, email)
                entries[name] = {
                    "email": email,
                    "directory": folder.name,
                    "project": project,
                }
            except BaseException:
                shutil.rmtree(folder)
                raise
            state["active"] = name
        elif kind == "project":
            target_profile = _view(state, override)
            row = selected(target_profile)
            if row.get("shared"):
                if not project:
                    project = input("Project ID: ").strip()
                config._validate("project", project, config._PROJECT)
                found = subprocess.check_output(
                    [
                        "gcloud",
                        "projects",
                        "describe",
                        project,
                        "--configuration=" + target_profile["active"],
                        "--account=" + row["email"],
                        "--format=value(projectId)",
                        "--quiet",
                    ],
                    text=True,
                    timeout=30,
                ).strip()
                if found != project:
                    raise ValueError("Google could not verify that project.")
                row["project"] = project
            else:
                row["project"] = choose(directory(row), project, row["email"])
        elif name not in entries:
            raise ValueError("Unknown account. Run vp account list.")
        elif action == "remove":
            removed = entries.pop(name)
            if not removed.get("shared"):
                old = directory(removed)
            if name == state["active"]:
                state["active"] = None
        else:
            row = entries[name]
            if email is not None:
                if not row.get("shared"):
                    raise ValueError(
                        "--account only applies to shared gcloud configurations."
                    )
                config._validate("account", email, config._RULES["account"])
                row["email"] = email
            if row.get("shared"):
                known = subprocess.check_output(
                    ["gcloud", "auth", "list", "--format=value(account)", "--quiet"],
                    text=True,
                    timeout=15,
                ).splitlines()
                if row["email"] not in known:
                    raise ValueError("Sign in with gcloud for " + row["email"])
            else:
                choose(directory(row), row["project"], row["email"])
            state["active"] = name
        with tempfile.NamedTemporaryFile(mode="w", dir=base, delete=False) as stream:
            json.dump(state, stream)
        target = selection()
        if action == "add":
            target = base / "selection.json"
        elif not target.exists():
            target = base / "shared.json"
        Path(stream.name).replace(target)
        from . import ssh_config

        if not override or override == state["active"]:
            ssh_config.select_routes(state)
        if action == "remove":
            if old:
                shutil.rmtree(old)
            print(f"Removed {name} from dgcloud on this computer.")
        else:
            show(state, override or state["active"])
