"""Inspect and manage private CPU cache images."""

import json

from . import project
from .cloud import error_message


def parser(group):
    """Register CPU image lifecycle commands under the vp CLI."""
    actions = group.add_subparsers(dest="action", required=True, metavar="COMMAND")

    def command(name, help, **kwargs):
        return actions.add_parser(
            name, help=help, description=help, allow_abbrev=False, **kwargs
        )

    listing = command("list", "List managed CPU images")
    inspect = command("inspect", "Inspect a managed CPU image by name")
    inspect.add_argument("name", help="Exact managed CPU image name")
    for sub in (listing, inspect):
        sub.add_argument("--json", action="store_true", help="Print JSON")
    prune = command(
        "prune",
        "Delete older verified CPU images",
    )
    delete = command("delete", "Delete a managed CPU image by exact name")
    delete.add_argument("name", help="Exact managed CPU image name")
    for sub in (prune, delete):
        sub.add_argument(
            "--plan", action="store_true", help="Preview without deleting images"
        )


def eligible(image):
    """Only current verified images count toward retention."""
    return bool(project.matches(image) and image["labels"].get("verified") == "yes")


def removals(images, name=None):
    """Retain the newest verified image per family and cache variant during pruning."""
    if name is not None:
        for image in images:
            if (
                project.managed(image)
                and image["name"] == name
                and image["status"] == "READY"
            ):
                return [image]
        raise ValueError(f"Expected a ready, managed CPU image: {name}")
    keep = {}
    targets = []
    for image in images:
        if not eligible(image):
            continue
        variant = (image["family"], image["labels"].get("tunnel") == "yes")
        if keep.setdefault(variant, image["id"]) != image["id"]:
            targets.append(image)
    return targets


def run(cloud, args):
    """Dispatch one operation and recheck the identity of each deletion target."""
    images = project.inventory(cloud)
    if args.action in ("delete", "prune"):
        name = getattr(args, "name", None)
        targets = removals(images, name)
        if not targets:
            print("No older verified images.")
        for item in targets:
            if args.plan:
                print(f"Would delete {item['name']}")
                continue
            current = removals(project.inventory(cloud), name)
            if item not in current:
                raise RuntimeError("Image inventory changed. Preview again.")
            op = cloud.call("/global/images/" + item["name"], "DELETE")
            result = cloud.wait("/global", op)
            if "error" in result:
                raise RuntimeError(error_message(result["error"]))
            print(f"Deleted {item['name']}")
    elif args.action == "inspect":
        image = next((i for i in images if i["name"] == args.name), None)
        if not image:
            raise ValueError(f"Unknown managed image: {args.name}")
        if args.json:
            print(json.dumps(image))
        else:
            for key in (
                "name",
                "family",
                "status",
                "creationTimestamp",
                "diskSizeGb",
                "architecture",
                "id",
            ):
                print(f"{key:<20} {image.get(key, '—')}")
            for key, value in sorted(image["labels"].items()):
                print(f"{key:<20} {value}")
    elif args.json:
        print(json.dumps(images))
    elif images:
        width = max(len(i["name"]) for i in images)
        print(f"{'IMAGE':<{width}}  CREATED      GB  STATUS")
        for i in images:
            status = (
                "verified"
                if eligible(i)
                else "deprecated"
                if i.get("deprecated")
                else "unverified"
                if i["status"] == "READY"
                else i["status"].lower()
            )
            print(
                f"{i['name']:<{width}}  {i['creationTimestamp'][:10]}  {i.get('diskSizeGb', '—'):>3}  {status}"
            )
    else:
        print("No managed images.")
