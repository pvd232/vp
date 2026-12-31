"""Credential-scoped API connections and generation-pinned worker downloads."""

import http.client
import io
import json
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from threading import Lock
from urllib.parse import quote, urlencode
from urllib.request import Request

_STORAGE = "https://storage.googleapis.com"
_TOKEN = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _opener(context=None):
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
        urllib.request.HTTPSHandler(context=context),
    )


class Connections:
    """Keep at most eight idle TLS connections per cache API and identity."""

    hosts = frozenset(
        {
            "storage.googleapis.com",
            "iam.googleapis.com",
            "iamcredentials.googleapis.com",
            "cloudresourcemanager.googleapis.com",
        }
    )

    def __init__(self, context):
        self.context = context
        self.idle = {host: [] for host in self.hosts}
        self.lock = Lock()
        self.proxy = urllib.request.getproxies().get("https")

    def close(self):
        with self.lock:
            for sockets in self.idle.values():
                while sockets:
                    sockets.pop()[1].close()

    def _take(self, host):
        with self.lock:
            sockets = self.idle[host]
            while sockets:
                when, connection = sockets.pop()
                if time.monotonic() - when < 30:
                    return connection
                connection.close()
        return None

    @contextmanager
    def open(self, request, *, direct=False):
        """Lease one socket exclusively. No redirects or replay of writes."""
        host = request.host
        if request.type != "https" or host not in self.hosts:
            raise ValueError("Unexpected cache API endpoint")
        if not direct and self.proxy and not urllib.request.proxy_bypass(host):
            client = urllib.request.build_opener(
                _NoRedirect(), urllib.request.HTTPSHandler(context=self.context)
            )
            with client.open(request, timeout=30) as response:
                yield response
            return

        method = request.get_method()
        connection = self._take(host)
        try:
            while True:
                reused = connection is not None
                if not reused:
                    connection = http.client.HTTPSConnection(
                        host, context=self.context, timeout=30
                    )
                try:
                    connection.request(
                        method,
                        request.selector,
                        request.data,
                        dict(request.header_items()),
                    )
                    response = connection.getresponse()
                    break
                except (OSError, http.client.HTTPException) as exc:
                    connection.close()
                    if reused and method == "GET" and isinstance(exc, ConnectionError):
                        connection = None
                        continue
                    raise urllib.error.URLError(exc) from exc
            if not 200 <= response.status < 300:
                # Closing the socket also closes the response. Preserve the API
                # error body for Cloud.call without trusting an unbounded length.
                with response:
                    body = io.BytesIO(response.read(64 * 1024))
                raise urllib.error.HTTPError(
                    request.full_url,
                    response.status,
                    response.reason,
                    response.headers,
                    body,
                )
            with response:
                yield response
                if not response.isclosed() or response.will_close:
                    return
            with self.lock:
                if len(self.idle[host]) < 8:
                    self.idle[host].append((time.monotonic(), connection))
                    connection = None
        finally:
            if connection is not None:
                connection.close()


def _url(bucket, name):
    return f"{_STORAGE}/storage/v1/b/{bucket}/o/{quote(name, safe='')}"


def download(desc):
    client = _opener()
    metadata = Request(_TOKEN, headers={"Metadata-Flavor": "Google"})
    with client.open(metadata, timeout=5) as response:
        token = json.load(response)["access_token"]
    url = _url(desc["bucket"], desc["object"])
    query = urlencode({"alt": "media", "generation": desc["generation"]})
    request = Request(url + "?" + query, headers={"Authorization": "Bearer " + token})
    response = client.open(request, timeout=300)
    if (
        response.status != 200
        or response.headers.get("x-goog-generation") != desc["generation"]
    ):
        response.close()
        raise ValueError("Unexpected object generation")
    return response
