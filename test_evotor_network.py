import errno
import io
import os
import runpy
import socket
import ssl
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch


MODULE = runpy.run_path(str(Path(__file__).with_name("nexus_stock_app (3).py")))
GET = MODULE["_get"]
OPENER = MODULE["_evotor_opener"]
UPSTREAM_ERROR = MODULE["UpstreamError"]


def http_error(status):
    return urllib.error.HTTPError(
        "https://api.evotor.ru/stores", status, "test", {}, io.BytesIO()
    )


class EvotorNetworkTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"EVOTOR_TOKEN": "test-token"}))
        self.sleep = self.enterContext(patch.object(MODULE["time"], "sleep"))

    def check_retry(self, failure, category):
        response = io.BytesIO(b'{"items":[]}')
        response.status = 200
        with patch.object(OPENER, "open", side_effect=[failure, response]) as opened:
            with self.assertLogs(MODULE["app"].logger, "WARNING") as logs:
                self.assertEqual(GET("/stores", "private-cursor"), {"items": []})
        self.assertEqual(opened.call_count, 2)
        self.sleep.assert_called_once_with(0.25)
        for call in opened.call_args_list:
            self.assertEqual(call.args[0].get_method(), "GET")
            self.assertEqual(call.kwargs["timeout"], 12)
        self.assertIn("category=" + category, logs.output[0])
        self.assertNotIn("test-token", logs.output[0])
        self.assertNotIn("private-cursor", logs.output[0])

    def check_failure(self, failure, category, *, attempts=1, status=None):
        with patch.object(OPENER, "open", side_effect=failure) as opened:
            with self.assertLogs(MODULE["app"].logger, "WARNING") as logs:
                with self.assertRaises(UPSTREAM_ERROR) as raised:
                    GET("/stores")
        self.assertEqual(opened.call_count, attempts)
        self.assertEqual(self.sleep.call_count, attempts - 1)
        self.assertEqual(raised.exception.status, status)
        self.assertEqual(
            raised.exception.kind,
            "evotor_network_error" if status is None else "evotor_http_error",
        )
        self.assertIn("category=" + category, logs.output[-1])
        self.assertIn("retry=False", logs.output[-1])

    def test_open_timeout_retries(self):
        self.check_retry(TimeoutError(), "open_timeout")

    def test_temporary_dns_failure_retries(self):
        self.check_retry(urllib.error.URLError(socket.gaierror(socket.EAI_AGAIN, "temporary DNS error")), "dns")

    def test_tcp_reset_retries(self):
        self.check_retry(ConnectionResetError(errno.ECONNRESET), "tcp")

    def test_http_503_retries(self):
        self.check_retry(http_error(503), "http_status")

    def test_certificate_error_does_not_retry(self):
        self.check_failure(ssl.SSLCertVerificationError(), "tls")

    def test_permanent_dns_failure_does_not_retry(self):
        self.check_failure(socket.gaierror(socket.EAI_NONAME, "name not found"), "dns")

    def test_http_401_does_not_retry(self):
        self.check_failure(http_error(401), "http_status", status=401)

    def test_http_302_does_not_retry(self):
        self.assertIsNone(MODULE["_NoEvotorRedirects"]().redirect_request(
            None, None, 302, "", {}, "https://example.invalid/"
        ))
        self.check_failure(http_error(302), "http_status", status=302)

    def test_timeout_stops_after_two_attempts(self):
        self.check_failure(TimeoutError(), "open_timeout", attempts=2)
