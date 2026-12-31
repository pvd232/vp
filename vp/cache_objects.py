"""GCS transport for bounded control records and generation-pinned cache copies."""

import base64
import hashlib
import json
import re
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode

from .cache_transport import Connections, _opener
from .cloud import ApiError
from .environment import CACHE_PREFIX
from .project import STORAGE

_RETENTION = "control/retention.json"
_UPLOAD = "https://storage.googleapis.com/upload/storage/v1/b"
_KEY = "[0-9a-f]{64}"
_TOKEN = "[0-9a-f]{32}"
_MUTABLE = rf"control/{_KEY}\.json|{re.escape(_RETENTION)}"
_COMMITTED = f"committed/{_KEY}/{_TOKEN}"
_RECORD = rf"{_MUTABLE}|(?:control/receipts/{_TOKEN}|{_COMMITTED})\.json"
_PAYLOAD = rf"(?:candidate/{_TOKEN}|{_COMMITTED})\.tar\.(?:zst|gz)"


class Conflict(RuntimeError):
    """A precondition failed. Reconcile against durable state before retrying."""


def _limit(name):
    return 4 * 1024 * 1024 if name == _RETENTION else 64 * 1024


def _validate_bucket(bucket):
    if not isinstance(bucket, str) or not re.fullmatch(
        CACHE_PREFIX + "[0-9a-f]{40}", bucket
    ):
        raise ValueError("Invalid regional cache bucket")


def _validate(bucket, name):
    _validate_bucket(bucket)
    if not isinstance(name, str) or not re.fullmatch(f"{_RECORD}|{_PAYLOAD}", name):
        raise ValueError("Invalid regional cache object")


def _url(bucket, name):
    _validate(bucket, name)
    return f"{STORAGE}/{bucket}/o/{quote(name, safe='')}"


def _positive(value):
    return isinstance(value, str) and bool(re.fullmatch("[1-9][0-9]{0,18}", value))


def _check(info, bucket, name):
    if (
        not isinstance(info, dict)
        or info.get("bucket") != bucket
        or info.get("name") != name
        or not _positive(info.get("generation"))
        or not _positive(info.get("size"))
        or not re.fullmatch("[A-Za-z0-9+/]{5}[AQgw]==", str(info.get("crc32c")))
        or info.get("contentEncoding") not in (None, "identity")
    ):
        raise ValueError(f"Invalid cache metadata for gs://{bucket}/{name}")
    return info


def _check_record(info, data):
    # Simple media uploads carry a provider checksum independent of user metadata.
    digest = hashlib.md5(data, usedforsecurity=False).digest()
    if (
        len(data) != int(info["size"])
        or info.get("md5Hash") != base64.b64encode(digest).decode()
    ):
        raise ValueError("Cache record size or checksum mismatch")


class Objects:
    """Use the caller's selected identity. Only control records may be replaced."""

    def __init__(self, cloud):
        self.cloud = cloud

    def inventory(self, bucket, prefix):
        """List live cache objects for offline collection, rejecting partial results."""
        _validate_bucket(bucket)
        if prefix not in ("committed/", "candidate/"):
            raise ValueError("Invalid cache inventory prefix")
        params = {"prefix": prefix}
        result = {}
        tokens = set()
        while True:
            page = self.cloud.call(f"{STORAGE}/{bucket}/o?" + urlencode(params))
            # GCS may omit items on an empty page. Require its type in that case.
            if (
                not isinstance(page, dict)
                or page.keys() - {"kind", "items", "nextPageToken"}
                or page.get("kind", "storage#objects") != "storage#objects"
                or ("items" not in page and "kind" not in page)
                or not isinstance(page.get("items", []), list)
            ):
                raise ValueError("Invalid cache inventory page")
            for info in page.get("items", []):
                name = info.get("name") if isinstance(info, dict) else None
                _validate(bucket, name)
                if not name.startswith(prefix) or name in result:
                    raise ValueError("Unexpected or duplicate cache object")
                result[name] = _check(info, bucket, name)
            if "nextPageToken" not in page:
                return result
            token = page["nextPageToken"]
            if not isinstance(token, str) or not token.strip() or token in tokens:
                raise ValueError("Invalid cache inventory continuation")
            tokens.add(token)
            params["pageToken"] = token

    def delete(self, bucket, name, generation):
        """Delete only a committed object whose live generation still matches."""
        url = _url(bucket, name)
        if not name.startswith("committed/") or not _positive(generation):
            raise ValueError("Invalid committed object deletion or generation")
        try:
            response = self.cloud.call(
                url + "?ifGenerationMatch=" + generation, "DELETE"
            )
        except ApiError as exc:
            if exc.status == 404:
                return False
            if exc.status == 412:
                raise Conflict(f"Cache object changed: {name}") from exc
            raise
        if response is not None:
            raise ValueError("Unexpected cache deletion response")
        return True

    def stat(self, bucket, name):
        try:
            info = self.cloud.call(_url(bucket, name))
        except ApiError as exc:
            if exc.status == 404:
                return None
            raise
        return _check(info, bucket, name)

    def read(self, bucket, name):
        """Fetch small JSON only. A disappearing generation is never a cache miss."""
        if not re.fullmatch(_RECORD, name):
            raise ValueError("Only cache records may be downloaded")
        for attempt in range(3):
            try:
                return self._read_record(bucket, name)
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code != 412 or not re.fullmatch(_MUTABLE, name):
                    raise ApiError(exc.code, exc.reason) from exc
                if attempt == 2:
                    raise Conflict(f"Cache record changed: {name}") from exc

    def _read_record(self, bucket, name):
        info = self.stat(bucket, name)
        if info is None:
            return None, "0"
        limit = _limit(name)
        if int(info["size"]) > limit:
            raise ValueError("Oversized cache record")
        generation = info["generation"]
        url = _url(bucket, name) + f"?alt=media&ifGenerationMatch={generation}"
        request = urllib.request.Request(
            url, headers={"Authorization": "Bearer " + self.cloud.token}
        )
        connections = getattr(self.cloud, "connections", None)
        if isinstance(connections, Connections):
            transport = connections.open(request, direct=True)
        else:
            transport = _opener(self.cloud.context).open(request, timeout=30)
        with transport as response:
            data = response.read(limit + 1)
        _check_record(info, data)
        value = json.loads(data)
        # All records use the same JSON writer. Reject duplicate fields and
        # non-finite lease timestamps, even in an otherwise intact object.
        if (
            not isinstance(value, dict)
            or json.dumps(value, allow_nan=False).encode() != data
        ):
            raise ValueError("Invalid cache record encoding")
        return value, generation

    def write(self, bucket, name, value, generation):
        """Create a manifest or receipt once, or compare and swap mutable state."""
        _validate(bucket, name)
        if not re.fullmatch(_RECORD, name) or (
            generation != "0"
            and (not _positive(generation) or not re.fullmatch(_MUTABLE, name))
        ):
            raise ValueError("Invalid cache record write or generation")
        data = json.dumps(value, allow_nan=False).encode()
        if not isinstance(value, dict) or len(data) > _limit(name):
            raise ValueError("Expected a small cache record object")
        query = urlencode(
            {"uploadType": "media", "name": name, "ifGenerationMatch": generation}
        )
        try:
            info = self.cloud.call(f"{_UPLOAD}/{bucket}/o?{query}", "POST", value)
        except ApiError as exc:
            if exc.status == 412:
                raise Conflict(f"Cache record changed: {name}") from exc
            raise
        _check_record(_check(info, bucket, name), data)
        return info["generation"]

    def copy(self, source_bucket, source_name, generation, bucket, name):
        """Rewrite in GCS. Never stream a payload through the launcher."""
        if (
            not _positive(generation)
            or not re.fullmatch(_PAYLOAD, source_name)
            or source_name.rsplit(".", 1)[-1] != name.rsplit(".", 1)[-1]
            or not re.fullmatch(_COMMITTED + r"\.tar\.(?:zst|gz)", name)
        ):
            raise ValueError("Invalid cache copy or generation")
        source = _url(source_bucket, source_name)
        destination = _url(bucket, name)
        info = self.cloud.call(source + "?generation=" + generation)
        _check(info, source_bucket, source_name)
        if info["generation"] != generation:
            raise ValueError("Cache source generation mismatch")
        url = source + "/rewriteTo/b" + destination.removeprefix(STORAGE)
        options = {
            "sourceGeneration": generation,
            "ifSourceGenerationMatch": generation,
            "ifGenerationMatch": "0",
        }
        tokens = set()
        while True:
            try:
                result = self.cloud.call(url + "?" + urlencode(options), "POST")
            except ApiError as exc:
                if exc.status != 412:
                    raise
                current = self.stat(bucket, name)
                if current is not None:
                    _check_copy(info, current)
                raise Conflict(f"Cache copy precondition failed: {name}") from exc
            if result.get("objectSize") != info["size"]:
                raise ValueError("Cache rewrite size mismatch")
            if result.get("done") is True:
                copied = _check(result.get("resource"), bucket, name)
                _check_copy(info, copied)
                if result.get("totalBytesRewritten") != info["size"]:
                    raise ValueError("Incomplete cache rewrite")
                return copied
            token = result.get("rewriteToken")
            if (
                result.get("done") is not False
                or not isinstance(token, str)
                or not token
                or token in tokens
            ):
                raise ValueError("Invalid cache rewrite continuation")
            tokens.add(token)
            options["rewriteToken"] = token


def _check_copy(source, destination):
    if any(source[key] != destination[key] for key in ("size", "crc32c")):
        raise ValueError("Cache copy size or checksum mismatch")
