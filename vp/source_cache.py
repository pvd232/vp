"""Stage offline Git bundles and verify them before checkout on an isolated VM."""

import base64
import hashlib
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlencode

_STORAGE = "https://storage.googleapis.com"
_TOKEN = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
_BLOCK = 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _opener(context=None):
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
        urllib.request.HTTPSHandler(context=context),
    )


def _url(bucket, name):
    return f"{_STORAGE}/storage/v1/b/{bucket}/o/{quote(name, safe='')}"


def _validate(desc):
    if (
        not isinstance(desc, dict)
        or desc.keys() != {"bucket", "object", "generation", "size", "sha256"}
        or not all(isinstance(desc[k], str) for k in desc if k != "size")
        or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,61}[a-z0-9]", desc["bucket"])
        or not re.fullmatch(r"[1-9][0-9]{0,18}", desc["generation"])
        or type(desc["size"]) is not int
        or not 0 < desc["size"] <= 5 * 1024**4
        or not re.fullmatch("[a-f0-9]{64}", desc["sha256"])
        or not re.fullmatch(
            r"vp/source/v1/[a-f0-9]{32}/[a-f0-9]{64}/" + desc["sha256"] + r"\.bundle",
            desc["object"],
        )
    ):
        raise ValueError("Invalid source cache descriptor")


def _upload(cloud, bucket, name, bundle, size, md5):
    query = urlencode({"name": name, "uploadType": "media", "ifGenerationMatch": 0})
    url = f"{_STORAGE}/upload/storage/v1/b/{bucket}/o?{query}"
    with bundle.open("rb") as data:
        request = urllib.request.Request(
            url,
            data=data,
            headers={
                "Authorization": "Bearer " + cloud.token,
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size),
                "Content-MD5": md5,
            },
        )
        with _opener(cloud.context).open(request, timeout=300) as response:
            return json.load(response)


def stage(cloud, source, bucket):
    """Pin a create-only object. Only the local bundle can establish its SHA-256."""
    from . import ownership, project, worker
    from .cloud import ApiError

    project.check_recovery_bucket(cloud, bucket)
    owner = ownership.owner_id(cloud)
    # The frozen clone records the checkout path for local, originless projects.
    origin = source.origin or worker._config(
        source.bundle.parent / "source", "remote.origin.url"
    )
    identity = json.dumps([origin, source.name, source.branch, source.revision])
    repo = hashlib.sha256(identity.encode()).hexdigest()
    prefix = f"vp/source/v1/{owner}/{repo}/"
    # Only trust a digest previously computed by this launcher. A GCS metadata
    # field cannot attest to source bytes supplied by another principal.
    hint = Path.home() / ".cache/vp/source-v1" / owner / bucket / repo
    if not source.bundle.exists():
        try:
            cached = json.loads(hint.read_bytes())
            _validate(cached)
            if cached["bucket"] == bucket and cached["object"].startswith(prefix):
                current = cloud.call(_url(bucket, cached["object"]), missing=True)
                if current and current.get("generation") == cached["generation"]:
                    return cached
        except (OSError, ValueError, TypeError, RecursionError):
            pass
    bundle = worker.ensure_source_bundle(source)
    sha = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    with bundle.open("rb") as data:
        while block := data.read(_BLOCK):
            sha.update(block)
            md5.update(block)
        size = data.tell()
    checksum = base64.b64encode(md5.digest()).decode()
    name = f"{prefix}{sha.hexdigest()}.bundle"
    url = _url(bucket, name)
    try:
        info = cloud.call(url, missing=True)
        if info is None:
            try:
                info = _upload(cloud, bucket, name, bundle, size, checksum)
            except urllib.error.HTTPError as error:
                error.close()
                if error.code == 412:
                    # A concurrent launcher won. Validate its generation like any hit.
                    info = cloud.call(url)
                elif error.code == 403:
                    raise RuntimeError(
                        f"{cloud.account} needs storage.objects.create on gs://{bucket}"
                    ) from None
                else:
                    raise
    except ApiError as error:
        if error.status == 403:
            raise RuntimeError(
                f"{cloud.account} needs storage.objects.get on gs://{bucket}"
            ) from error
        raise
    # GCS's system checksum detects stale/corrupt objects early. Never accept
    # custom metadata as a trust anchor, even for objects created by VP.
    if (
        not isinstance(info, dict)
        or info.get("bucket") != bucket
        or info.get("name") != name
        or info.get("size") != str(size)
        or info.get("md5Hash") != checksum
        or info.get("contentEncoding")
    ):
        raise ValueError("Source cache object does not match the local bundle")
    desc = {
        "bucket": bucket,
        "object": name,
        "generation": info.get("generation"),
        "size": size,
        "sha256": sha.hexdigest(),
    }
    _validate(desc)
    try:
        hint.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=hint.parent) as tmp:
            path = Path(tmp) / "descriptor"
            path.write_text(json.dumps(desc))
            os.replace(path, hint)
    except OSError:
        pass
    return desc


def download(desc, destination):
    """Use only the attached identity and publish a complete, verified bundle."""
    _validate(desc)
    client = _opener()
    request = urllib.request.Request(_TOKEN, headers={"Metadata-Flavor": "Google"})
    with client.open(request, timeout=5) as response:
        token = json.load(response)["access_token"]
    query = urlencode({"alt": "media", "generation": desc["generation"]})
    request = urllib.request.Request(
        _url(desc["bucket"], desc["object"]) + "?" + query,
        headers={"Authorization": "Bearer " + token},
    )
    try:
        response = client.open(request, timeout=300)
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 403:
            raise RuntimeError(
                f"Worker needs storage.objects.get on gs://{desc['bucket']}"
            ) from None
        raise
    digest = hashlib.sha256()
    with response, tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        if (
            response.status != 200
            or response.headers.get("x-goog-generation") != desc["generation"]
        ):
            raise ValueError("Unexpected source cache generation")
        path = Path(directory) / "source.bundle"
        with path.open("xb") as output:
            os.fchmod(output.fileno(), 0o600)
            while block := response.read(_BLOCK):
                if output.tell() + len(block) > desc["size"]:
                    raise ValueError("Oversized source bundle")
                digest.update(block)
                output.write(block)
            if output.tell() != desc["size"] or digest.hexdigest() != desc["sha256"]:
                raise ValueError("Source bundle failed SHA-256 or size verification")
        os.replace(path, destination)


if __name__ == "__main__":
    try:
        descriptor, target = map(Path, sys.argv[1:])
        download(json.loads(descriptor.read_bytes()), target)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        sys.exit(f"Source cache: {error}")
