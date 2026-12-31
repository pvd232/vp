"""Credential-scoped API connections and generation-pinned worker downloads."""

import http.client
import io
import json
import os
import selectors
import socket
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


def _start(family, addr, source):
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setblocking(False)
        if source:
            sock.bind(source)
        try:
            sock.connect(addr)
        except BlockingIOError:
            pass
        return sock
    except BaseException:
        sock.close()
        raise


def _dial(address, timeout, source_address=None):
    """Race TCP addresses before TLS. Only the winner can carry credentials."""
    host, port = address
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    candidates = iter(
        dict.fromkeys((family, addr) for family, _, _, _, addr in answers)
    )
    candidate = next(candidates, None)
    deadline = time.monotonic() + min(timeout, 3.0)
    next_attempt = 0.0
    failure = OSError("No usable address for " + host)
    pending = set()
    with selectors.DefaultSelector() as poll:
        try:
            while pending or candidate:
                now = time.monotonic()
                if now >= deadline:
                    raise TimeoutError("TCP connection timed out for " + host)
                if candidate and (not pending or now >= next_attempt):
                    family, addr = candidate
                    candidate = next(candidates, None)
                    try:
                        sock = _start(family, addr, source_address)
                    except OSError as error:
                        failure = error
                        next_attempt = 0.0
                        continue
                    pending.add(sock)
                    poll.register(sock, selectors.EVENT_WRITE)
                    # Give the preferred address a head start. Avoid a burst
                    # of connections when a whole region has high latency.
                    next_attempt = now + (0.06 if len(pending) == 1 else 0.35)
                wake = min(next_attempt, deadline) if candidate else deadline
                for key, _ in poll.select(max(0, wake - time.monotonic())):
                    sock = key.fileobj
                    poll.unregister(sock)
                    code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if code:
                        failure = OSError(code, os.strerror(code))
                        sock.close()
                        pending.remove(sock)
                        next_attempt = 0.0
                        continue
                    sock.settimeout(timeout)
                    pending.remove(sock)
                    return sock
            raise failure
        finally:
            for sock in pending:
                sock.close()


class Connections:
    """Keep at most sixteen idle TLS connections per cache API and identity."""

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

    def enable_compute(self):
        """Reuse connections for concurrent read-only placement forecasts."""
        host = "compute.googleapis.com"
        self.idle.setdefault(host, [])
        self.hosts = self.hosts | {host}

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

    def _new(self, host):
        connection = http.client.HTTPSConnection(host, context=self.context, timeout=30)
        # Keep HTTPSConnection responsible for TLS, SNI and certificate checks.
        connection._create_connection = _dial
        return connection

    def _return(self, host, connection):
        with self.lock:
            if len(self.idle[host]) < 16:
                self.idle[host].append((time.monotonic(), connection))
                return
        connection.close()

    def prime_storage(self):
        self._prime("storage.googleapis.com")

    def prime_compute(self):
        self._prime("compute.googleapis.com")

    def _prime(self, host):
        """Prepare a TLS connection without sending credentials or HTTP requests."""
        if self.proxy:
            return
        connection = self._new(host)
        try:
            connection.timeout = 1.5
            connection.connect()
            connection.timeout = 30
            connection.sock.settimeout(30)
        except OSError:
            # Only the actual API call decides whether the launch can proceed.
            connection.close()
            return
        self._return(host, connection)

    @contextmanager
    def open(self, request, *, direct=False, timeout=30):
        """Lease one socket exclusively. No redirects or replay of writes."""
        host = request.host
        if request.type != "https" or host not in self.hosts:
            raise ValueError("Unexpected cache API endpoint")
        if not direct and self.proxy and not urllib.request.proxy_bypass(host):
            client = urllib.request.build_opener(
                _NoRedirect(), urllib.request.HTTPSHandler(context=self.context)
            )
            with client.open(request, timeout=timeout) as response:
                yield response
            return

        method = request.get_method()
        connection = self._take(host)
        try:
            while True:
                reused = connection is not None
                if not reused:
                    connection = self._new(host)
                try:
                    # A reused socket may have served a shorter forecast request.
                    connection.timeout = timeout
                    if connection.sock is not None:
                        connection.sock.settimeout(timeout)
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
            self._return(host, connection)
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
