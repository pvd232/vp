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


def _md5(data):
    digest = hashlib.md5(data, usedforsecurity=False).digest()
    return base64.b64encode(digest).decode()


def _check_record(info, data):
    # Simple media uploads carry a provider checksum independent of user metadata.
    if len(data) != int(info["size"]) or info.get("md5Hash") != _md5(data):
        raise ValueError("Cache record size or checksum mismatch")


def _crc_byte(crc):
    # Castagnoli polynomial, reflected for least-significant-bit first.
    for _ in range(8):
        crc = (crc >> 1) ^ (0x82F63B78 if crc & 1 else 0)
    return crc


_CRC32C = tuple(_crc_byte(i) for i in range(256))


def _crc32c(data):
    crc = 0xFFFFFFFF
    for byte in data:
        crc = (crc >> 8) ^ _CRC32C[(crc ^ byte) & 255]
    return base64.b64encode((crc ^ 0xFFFFFFFF).to_bytes(4, "big")).decode()


def _decode_record(data, generation):
    value = json.loads(data)
    # All records use the same JSON writer. Reject duplicate fields and
    # non-finite lease timestamps, even in an otherwise intact object.
    if (
        not isinstance(value, dict)
        or json.dumps(value, allow_nan=False).encode() != data
    ):
        raise ValueError("Invalid cache record encoding")
    return value, generation


def _verified_json(response, limit, expected):
    headers = response.headers
    generation = headers.get("x-goog-generation")
    if (
        response.status != 200
        or not _positive(generation)
        or headers.get_all("x-goog-generation") != [generation]
        or (expected is not None and generation != expected)
        or headers.get_all("Content-Encoding", ["identity"]) != ["identity"]
    ):
        raise ValueError("Invalid cache record generation or encoding")
    data = response.read(limit + 1)
    if len(data) > limit or headers.get_all("Content-Length") != [str(len(data))]:
        raise ValueError("Invalid cache record size")
    hashes = [
        item.strip()
        for line in headers.get_all("x-goog-hash", [])
        for item in line.split(",")
    ]
    if sorted(hashes) != ["crc32c=" + _crc32c(data), "md5=" + _md5(data)]:
        raise ValueError("Invalid cache record checksum")
    return _decode_record(data, generation)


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
        """Read mutable state and its CAS generation from the same response."""
        if not re.fullmatch(_RECORD, name):
            raise ValueError("Only cache records may be downloaded")
        if re.fullmatch(_MUTABLE, name):
            return self._verified_record(bucket, name, None)

        # An immutable object disappearing after discovery is never a cache miss.
        info = self.stat(bucket, name)
        if info is None:
            return None, "0"
        limit = _limit(name)
        if int(info["size"]) > limit:
            raise ValueError("Oversized cache record")
        try:
            with self._media(bucket, name, info["generation"]) as response:
                data = response.read(limit + 1)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise ApiError(exc.code, exc.reason) from exc
        _check_record(info, data)
        return _decode_record(data, info["generation"])

    def read_pinned(self, bucket, name, generation):
        """Read committed JSON with the directory's generation as a precondition."""
        if not re.fullmatch(_COMMITTED + r"[.]json", name) or not _positive(generation):
            raise ValueError("Expected a generation-pinned committed manifest")
        return self._verified_record(bucket, name, generation)

    def _verified_record(self, bucket, name, expected):
        for attempt in range(2):
            try:
                with self._media(bucket, name, expected) as response:
                    return _verified_json(response, _limit(name), expected)
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code == 404 and expected is None:
                    return None, "0"
                if exc.code == 401 and not attempt:
                    self.cloud.refresh()
                    continue
                raise ApiError(exc.code, exc.reason) from exc

    def _media(self, bucket, name, generation):
        url = _url(bucket, name) + "?alt=media"
        if generation is not None:
            url += f"&ifGenerationMatch={generation}"
        request = urllib.request.Request(
            url, headers={"Authorization": "Bearer " + self.cloud.token}
        )
        connections = getattr(self.cloud, "connections", None)
        if isinstance(connections, Connections):
            transport = connections.open(request, direct=True)
        else:
            transport = _opener(self.cloud.context).open(request, timeout=30)
        return transport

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
