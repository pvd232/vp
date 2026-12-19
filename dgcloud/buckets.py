"""Private project storage shared by launches, recovery and bucket commands."""

import json
from urllib.parse import urlencode

from . import ownership, project
from .cloud import ApiError
from .environment import valid_bucket_name, viper_bucket


def labels(cloud):
    return {"managed-by": "dgcloud", "owner": ownership.owner_id(cloud)}


def default(cloud):
    return f"dgcloud-{ownership.owner_id(cloud)}"


def select(cloud, configured):
    """Reuse a verified local destination; never provision a foreign name."""
    if configured and configured != default(cloud):
        if not valid_bucket_name(configured):
            raise ValueError("Invalid bucket name")
        try:
            info = cloud.call(f"{project.STORAGE}/{configured}")
        except ApiError as error:
            if error.status not in (403, 404):
                raise
        else:
            owner = project.project_number(cloud)
            if str(info["projectNumber"]) == owner and (
                info.get("labels", {}).get("managed-by") != "dgcloud"
                or _managed(cloud, info)
            ):
                project.verify_bucket(configured, info, owner)
                return configured
    return default(cloud)


def checkout(cloud, repo):
    """Resolve HEAD on every invocation, using the same rules as a new launch."""
    return select(cloud, viper_bucket(repo, "HEAD") if repo else None)


def _managed(cloud, info):
    return labels(cloud).items() <= info.get("labels", {}).items()


def expire_saves(cloud, info):
    """Expire only the selected principal's recovery objects, preserving other rules."""
    prefix = f"allocate/recovery/{ownership.owner_id(cloud)}/"
    rule = {
        "action": {"type": "Delete"},
        "condition": {"age": 30, "matchesPrefix": [prefix]},
    }
    existing = info.get("lifecycle", {}).get("rule", [])
    if rule in existing:
        return info
    url = f"{project.STORAGE}/{info['name']}?ifMetagenerationMatch={int(info['metageneration'])}"
    return cloud.call(url, "PATCH", {"lifecycle": {"rule": [*existing, rule]}})


def ensure(cloud, name, *, create=True):
    """Grant access only on a verified vp bucket, preserving other bindings."""
    if not valid_bucket_name(name):
        raise ValueError("Invalid bucket name")
    url = f"{project.STORAGE}/{name}"
    worker = cloud.account == cloud.service_account
    if create and not worker:
        info = project.bucket(cloud, name, labels=labels(cloud))
    else:
        try:
            info = cloud.call(url)
        except ApiError as error:
            if not worker or error.status not in (403, 404):
                raise
            raise RuntimeError(
                f"Worker cannot verify gs://{name} (HTTP {error.status}). "
                f"Run vp bucket create {name} from the launch account "
                f"in {cloud.project} first."
            ) from error
        project.verify_bucket(name, info, project.project_number(cloud))
    if not _managed(cloud, info):
        raise ValueError(f"gs://{name} is not managed by dgcloud")
    if worker:
        project.check_recovery_bucket(cloud, name, worker=True)
        return info
    member = "serviceAccount:" + cloud.service_account
    policy = cloud.call(url + "/iam?optionsRequestedPolicyVersion=3")
    bindings = policy.setdefault("bindings", [])
    changed = False
    for role in ("roles/storage.legacyBucketReader", "roles/storage.objectUser"):
        binding = next(
            (b for b in bindings if b["role"] == role and not b.get("condition")), None
        )
        if binding is None:
            binding = {"role": role, "members": []}
            bindings.append(binding)
        if member not in binding["members"]:
            binding["members"].append(member)
            changed = True
    if changed:
        if not policy.get("etag"):
            raise ValueError("Missing bucket policy version")
        cloud.call(url + "/iam", "PUT", policy)
        # Updating IAM may advance the bucket's metageneration. Retain the
        # conditional lifecycle write, but bind it to the current metadata.
        info = cloud.call(url)
        project.verify_bucket(name, info, project.project_number(cloud))
        if not _managed(cloud, info):
            raise ValueError(f"gs://{name} is not managed by dgcloud")
    return expire_saves(cloud, info)


def parser(group):
    actions = group.add_subparsers(dest="action", metavar="COMMAND")
    for action, help in (
        ("list", "Show the active bucket and other managed buckets"),
        ("inspect", "Show bucket details"),
        ("create", "Create private storage and enable worker access"),
        ("update", "Repair worker access"),
        ("delete", "Delete an empty managed bucket"),
    ):
        cmd = actions.add_parser(
            action, help=help, description=help, allow_abbrev=False
        )
        if action != "list":
            cmd.add_argument(
                "bucket", nargs=None if action == "delete" else "?", help="Bucket name"
            )
        if action in ("create", "update", "delete"):
            cmd.add_argument(
                "--plan", action="store_true", help="Preview without changes"
            )
        cmd.add_argument("--json", action="store_true", help="Print JSON")


def run(cloud, args):
    action = args.action
    explicit = getattr(args, "bucket", None)
    name = explicit or checkout(cloud, getattr(args, "repository", None))
    fallback = default(cloud)
    if not valid_bucket_name(name):
        raise ValueError("Invalid bucket name")
    url = f"{project.STORAGE}/{name}"
    if action == "list":
        rows = []
        query = {"project": cloud.project}
        while True:
            page = cloud.call(project.STORAGE + "?" + urlencode(query))
            for row in page.get("items", []):
                active = row["name"] == name
                if _managed(cloud, row) or (active and name != fallback):
                    rows.append(dict(row, active=active))
            if not page.get("nextPageToken"):
                break
            query["pageToken"] = page["nextPageToken"]
        rows.sort(key=lambda row: (not row["active"], row["name"]))
        if not rows or not rows[0]["active"]:
            rows.insert(0, {"name": name, "active": True, "listed": False})
        result = rows
        message = "\n".join(
            ("* " if row["active"] else "  ")
            + "gs://"
            + row["name"]
            + (" (not listed in project)" if row.get("listed") is False else "")
            for row in rows
        )
    elif action in ("create", "update"):
        result = (
            {"name": name, "plan": True}
            if args.plan
            else ensure(cloud, name, create=action == "create")
        )
        message = f"Would {action} gs://{name}" if args.plan else f"Ready · gs://{name}"
    else:
        result = cloud.call(url)
        number = project.project_number(cloud)
        if str(result["projectNumber"]) != number or result["name"] != name:
            raise ValueError("Bucket belongs to another project")
        from . import receipt

        message = receipt.block(
            f"gs://{name}",
            [
                ("Project", cloud.project),
                ("Location", result.get("location") or "—"),
                ("Storage class", result.get("storageClass") or "—"),
            ],
        )
        if action == "inspect" and not explicit and name != fallback:
            project.verify_bucket(name, result, number)
        elif not _managed(cloud, result):
            raise ValueError("Bucket belongs to a different user or is unmanaged")
        if action == "delete":
            if cloud.call(url + "/o?maxResults=1&versions=true").get("items"):
                raise ValueError("Bucket contains data")
            if not args.plan:
                cloud.call(
                    url
                    + "?ifMetagenerationMatch="
                    + str(int(result["metageneration"])),
                    "DELETE",
                )
            message = (
                f"Deleted gs://{name}" if not args.plan else f"Would delete gs://{name}"
            )
            result = {"name": name, "deleted": not args.plan}
    print(json.dumps(result) if args.json else message)
