"""GCS transport for bounded control records and generation-pinned cache copies."""

import base64
import hashlib
import json
import re
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode

from .cloud import ApiError
from .environment import CACHE_PREFIX
from .project import STORAGE
from .source_cache import _opener

_LIMIT = 64 * 1024
_UPLOAD = "https://storage.googleapis.com/upload/storage/v1/b"
_KEY = "[0-9a-f]{64}"
_TOKEN = "[0-9a-f]{32}"
_CONTROL = rf"control/{_KEY}\.json"
_COMMITTED = f"committed/{_KEY}/{_TOKEN}"
_RECORD = rf"{_CONTROL}|{_COMMITTED}\.json"
_PAYLOAD = rf"(?:candidate/{_TOKEN}|{_COMMITTED})\.tar\.zst"


class Conflict(RuntimeError):
    """A precondition failed. Reconcile against durable state before retrying."""


def _validate(bucket, name):
    if not re.fullmatch(CACHE_PREFIX + "[0-9a-f]{40}", bucket) or not re.fullmatch(
        f"{_RECORD}|{_PAYLOAD}", name
    ):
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
                if exc.code != 412 or not name.startswith("control/"):
                    raise ApiError(exc.code, exc.reason) from exc
                if attempt == 2:
                    raise Conflict(f"Cache record changed: {name}") from exc

    def _read_record(self, bucket, name):
        info = self.stat(bucket, name)
        if info is None:
            return None, "0"
        if int(info["size"]) > _LIMIT:
            raise ValueError("Oversized cache record")
        generation = info["generation"]
        url = _url(bucket, name) + f"?alt=media&ifGenerationMatch={generation}"
        request = urllib.request.Request(
            url, headers={"Authorization": "Bearer " + self.cloud.token}
        )
        with _opener(self.cloud.context).open(request, timeout=30) as response:
            data = response.read(_LIMIT + 1)
        _check_record(info, data)
        value = json.loads(data)
        # Both records use the same JSON writer. Reject duplicate fields and
        # non-finite lease timestamps, even in an otherwise intact object.
        if (
            not isinstance(value, dict)
            or json.dumps(value, allow_nan=False).encode() != data
        ):
            raise ValueError("Invalid cache record encoding")
        return value, generation

    def write(self, bucket, name, value, generation):
        """Create an immutable manifest or compare and swap a control record."""
        _validate(bucket, name)
        if not re.fullmatch(_RECORD, name) or (
            generation != "0"
            and (not _positive(generation) or not re.fullmatch(_CONTROL, name))
        ):
            raise ValueError("Invalid cache record write or generation")
        data = json.dumps(value, allow_nan=False).encode()
        if not isinstance(value, dict) or len(data) > _LIMIT:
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
            or not re.fullmatch(_COMMITTED + r"\.tar\.zst", name)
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
