"""Offline connection reuse, credential isolation and replay boundaries."""

import errno
import io
import selectors
import socket
import unittest
from http.client import RemoteDisconnected
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

from vp.cache_transport import Connections, _dial

URL = "https://storage.googleapis.com/storage/v1/b/example"


def reply(status=200):
    response = MagicMock(status=status, will_close=False)
    response.isclosed.return_value = True
    response.read.return_value = b"response"
    return response


class DialTest(unittest.TestCase):
    address = ("storage.googleapis.com", 443)

    def setUp(self):
        self.elapsed = 0
        clock = self.enterContext(patch("vp.cache_transport.time"))
        clock.monotonic.side_effect = lambda: self.elapsed
        self.first, self.second = MagicMock(), MagicMock()
        for sock in (self.first, self.second):
            sock.connect.side_effect = BlockingIOError
            sock.getsockopt.return_value = 0
        answers = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
            for ip in ("192.0.2.1", "192.0.2.2")
        ]
        self.enterContext(patch("socket.getaddrinfo", return_value=answers))
        self.enterContext(patch("socket.socket", side_effect=[self.first, self.second]))
        selector = self.enterContext(patch("selectors.DefaultSelector"))
        self.poll = selector.return_value.__enter__.return_value
        self.poll.select.side_effect = self.wait

    def wait(self, timeout):
        """A stalled address consumes the requested wait without real sleeps."""
        self.elapsed += timeout
        if self.elapsed > 30:
            self.fail("Dial exceeded its deadline")
        return []

    def writable(self, sock):
        self.poll.register.assert_any_call(sock, selectors.EVENT_WRITE)
        return [(SimpleNamespace(fileobj=sock), selectors.EVENT_WRITE)]

    def test_blackholed_address_never_receives_the_post(self):
        def select(timeout):
            if self.second.connect.called:
                return self.writable(self.second)
            return self.wait(timeout)

        self.poll.select.side_effect = select
        context = MagicMock()
        tls = context.wrap_socket.return_value
        tls.makefile.return_value = io.BytesIO(b"HTTP/1.1 204 No Content\r\n\r\n")
        pool = Connections(context)
        self.addCleanup(pool.close)
        with pool.open(Request(URL, method="POST"), direct=True) as response:
            self.assertEqual(response.status, 204)
        self.assertGreater(self.elapsed, 0)
        self.assertLess(self.elapsed, 0.5)
        self.first.connect.assert_called_once_with(("192.0.2.1", 443))
        self.second.connect.assert_called_once_with(("192.0.2.2", 443))
        self.first.close.assert_called_once()
        self.first.sendall.assert_not_called()
        self.second.settimeout.assert_called_once_with(30)
        context.wrap_socket.assert_called_once_with(
            self.second, server_hostname=self.address[0]
        )
        tls.sendall.assert_called_once()
        self.assertIn(b"POST /storage/v1/b/example ", tls.sendall.call_args.args[0])

    def test_writable_socket_with_error_is_rejected(self):
        self.first.getsockopt.return_value = errno.ECONNREFUSED
        self.poll.select.side_effect = lambda _: self.writable(
            self.second if self.second.connect.called else self.first
        )
        self.assertIs(_dial(self.address, 30), self.second)
        self.first.getsockopt.assert_called_once_with(
            socket.SOL_SOCKET, socket.SO_ERROR
        )
        self.first.close.assert_called_once()

    def test_immediate_failure_advances_without_waiting(self):
        self.first.connect.side_effect = OSError(errno.ENETUNREACH, "unreachable")
        self.poll.select.side_effect = lambda _: self.writable(self.second)
        self.assertIs(_dial(self.address, 30), self.second)
        self.first.close.assert_called_once()
        self.poll.select.assert_called_once()

    def test_unreachable_addresses_share_one_deadline(self):
        with self.assertRaises(TimeoutError):
            _dial(self.address, 1)
        self.assertAlmostEqual(self.elapsed, 1)
        self.first.close.assert_called_once()
        self.second.close.assert_called_once()


class TransportTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("urllib.request.getproxies", return_value={}))
        self.connect = self.enterContext(patch("http.client.HTTPSConnection"))
        self.pool = Connections(None)
        self.addCleanup(self.pool.close)
        self.connection = self.connect.return_value
        self.connection.getresponse.side_effect = lambda: reply()

    def read(self, url=URL, method="GET", token="one"):
        request = Request(url, method=method, headers={"Authorization": token})
        with self.pool.open(request) as response:
            return response.read()

    def test_compute_pool_is_opt_in_for_forecasts(self):
        url = "https://compute.googleapis.com/compute/v1/projects/example/regions"
        with self.assertRaises(ValueError):
            self.read(url)
        self.pool.enable_compute()
        with self.pool.open(Request(url), timeout=0.5) as response:
            response.read()
        self.assertEqual(self.connection.timeout, 0.5)
        self.read(url)
        self.assertEqual(self.connection.timeout, 30)
        self.connection.sock.settimeout.assert_called_with(30)
        self.connect.assert_called_once()
        self.assertNotIn("compute.googleapis.com", Connections.hosts)

    def test_compute_preconnect_sends_nothing_and_preserves_the_full_read_timeout(self):
        self.pool.enable_compute()
        self.pool.prime_compute()
        self.connection.connect.assert_called_once()
        self.connection.request.assert_not_called()
        self.read("https://compute.googleapis.com/compute/beta/projects/p/regions/r/advice/capacity", "POST")
        self.connect.assert_called_once()
        self.assertEqual(self.connection.timeout, 30)

    def test_preconnect_sends_nothing_and_only_serves_its_own_pool(self):
        self.pool.prime_storage()
        self.connection.connect.assert_called_once()
        self.connection.request.assert_not_called()
        self.connection.sock.settimeout.assert_called_once_with(30)
        self.read()
        self.assertEqual(self.connect.call_count, 1)
        self.assertEqual(self.connection.request.call_count, 1)

    def test_preconnect_failure_never_replaces_the_real_request(self):
        self.connection.connect.side_effect = TimeoutError
        self.pool.prime_storage()
        self.connection.close.assert_called_once()
        self.read()
        self.assertEqual(self.connect.call_count, 2)
        self.connection.request.assert_called_once()

    def test_reuse_is_exclusive_and_never_reuses_credentials(self):
        self.read()
        self.read(token="two")
        self.assertEqual(self.connect.call_count, 1)
        self.assertEqual(
            self.connection.request.call_args.args[3]["Authorization"], "two"
        )
        with self.pool.open(Request(URL)) as outstanding:
            self.read()
            self.assertEqual(self.connect.call_count, 2)
            outstanding.read()
        self.read("https://iam.googleapis.com/v1/roles/viewer")
        self.assertEqual(self.connect.call_count, 3)

    def test_partial_reads_and_server_close_discard_socket(self):
        partial = reply()
        partial.isclosed.return_value = False
        closing = reply()
        closing.will_close = True
        self.connection.getresponse.side_effect = [partial, closing, reply()]
        for _ in range(3):
            self.read()
        self.assertEqual(self.connect.call_count, 3)

    def test_stale_socket_retries_reads_but_never_writes(self):
        self.connection.getresponse.side_effect = [
            reply(),
            RemoteDisconnected(),
            reply(),
            RemoteDisconnected(),
        ]
        self.read()
        self.read()
        with self.assertRaises(URLError):
            self.read(method="POST")
        self.assertEqual(self.connection.request.call_count, 4)

    def test_no_redirect_and_error_body_survives_connection_close(self):
        self.connection.getresponse.side_effect = [reply(302)]
        with self.assertRaises(HTTPError) as raised:
            self.read()
        with raised.exception as error:
            self.assertEqual(error.read(), b"response")
        self.assertEqual(self.connection.request.call_count, 1)
        with self.assertRaises(ValueError):
            self.read("https://invalid.example")

    def test_configured_proxy_does_not_change_direct_record_reads(self):
        self.pool.proxy = "https://proxy.example"
        with (
            patch("urllib.request.proxy_bypass", return_value=False),
            patch("urllib.request.build_opener") as opener,
        ):
            opener.return_value.open.return_value = io.BytesIO(b"proxied")
            self.assertEqual(self.read(), b"proxied")
            self.connect.assert_not_called()
            with self.pool.open(Request(URL), direct=True) as response:
                self.assertEqual(response.read(), b"response")
            self.connect.assert_called_once()
