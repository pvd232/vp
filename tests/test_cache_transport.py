"""Offline connection reuse, credential isolation and replay boundaries."""

import io
import unittest
from http.client import RemoteDisconnected
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

from vp.cache_transport import Connections

URL = "https://storage.googleapis.com/storage/v1/b/example"


def reply(status=200):
    response = MagicMock(status=status, will_close=False)
    response.isclosed.return_value = True
    response.read.return_value = b"response"
    return response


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
