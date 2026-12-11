import os
import runpy
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, call, patch

import catalog_sync
import evotor_transport


def inline_thread(*, target, args, **kwargs):
    return Mock(start=lambda: target(*args))


APP = Path(__file__).with_name("nexus_stock_app (3).py")
AUTH = {"X-Nexus-Key": "unit-test-admin"}
ENV = {
    "NEXUS_STOCK_ADMIN_KEY": "unit-test-admin", "EVOTOR_TOKEN": "unit-test-placeholder",
    "NEXUS_CATALOG_REDIS_URL": "", "NEXUS_CATALOG_REDIS_TOKEN": "",
    "UPSTASH_REDIS_REST_URL": "", "UPSTASH_REDIS_REST_TOKEN": "",
    "NEXUS_EVOTOR_ATTEMPT_TIMEOUT": "12", "NEXUS_EVOTOR_SYNC_TIMEOUT": "20",
    "NEXUS_EVOTOR_MAX_ATTEMPTS": "2", "NEXUS_EVOTOR_RETRY_BASE_DELAY": "0.25",
    "NEXUS_EVOTOR_RETRY_MAX_DELAY": "2",
}


class EvotorSyncTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(folder) / "cache.sqlite3")
        self.enterContext(patch.dict(os.environ, {**ENV, "NEXUS_CATALOG_CACHE_PATH": self.path}))
        self.module = runpy.run_path(str(APP))
        self.globals = self.module["_get"].__globals__

    def login(self, client):
        with client.session_transaction() as session:
            session["nexus_stock_logged_in"] = True

    def test_exponential_retry_delay_is_capped(self):
        with patch.dict(os.environ, {
            "NEXUS_EVOTOR_MAX_ATTEMPTS": "4", "NEXUS_EVOTOR_ATTEMPT_TIMEOUT": "3",
            "NEXUS_EVOTOR_RETRY_BASE_DELAY": "0.25", "NEXUS_EVOTOR_RETRY_MAX_DELAY": "0.6",
        }), patch.object(self.module["_evotor_opener"], "open", side_effect=TimeoutError) as opener, patch.object(
            self.module["time"], "sleep"
        ) as sleep, self.assertLogs(self.module["app"].logger, "WARNING"):
            with self.assertRaises(self.module["UpstreamError"]):
                self.module["_get"]("/stores")
        self.assertEqual([item.kwargs["timeout"] for item in opener.call_args_list], [3] * 4)
        self.assertEqual(sleep.call_args_list, [call(0.25), call(0.5), call(0.6)])

    def test_config_error_does_not_log_value_or_call_network(self):
        with patch.dict(os.environ, {"NEXUS_EVOTOR_ATTEMPT_TIMEOUT": "invalid-private-input"}), patch.object(
            self.module["_evotor_opener"], "open"
        ) as opener, self.assertLogs(self.module["app"].logger, "WARNING") as logs:
            with self.assertRaises(self.module["UpstreamError"]) as error:
                self.module["_get"]("/stores")
        self.assertEqual(error.exception.kind, "evotor_config_invalid")
        self.assertIn("NEXUS_EVOTOR_ATTEMPT_TIMEOUT", logs.output[0])
        self.assertNotIn("invalid-private-input", logs.output[0])
        opener.assert_not_called()

    def test_dns_and_tcp_stages_are_recorded_at_the_socket(self):
        conn = evotor_transport.EvotorHTTPSConnection("api.example.invalid", timeout=1)
        phase_token = evotor_transport.network_phase.set("open")
        try:
            with patch.object(evotor_transport.socket, "getaddrinfo", side_effect=socket.gaierror):
                with self.assertRaises(socket.gaierror):
                    conn._connect_socket(("api.example.invalid", 443), 1, None)
            self.assertEqual(evotor_transport.network_phase.get(), "dns")
            address = (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 443))
            fake = Mock()
            fake.connect.side_effect = TimeoutError
            with patch.object(evotor_transport.socket, "getaddrinfo", return_value=[address]), patch.object(
                evotor_transport.socket, "socket", return_value=fake
            ):
                with self.assertRaises(TimeoutError):
                    conn._connect_socket(("api.example.invalid", 443), 1, None)
            self.assertEqual(evotor_transport.network_phase.get(), "tcp")
            fake.close.assert_called_once()
        finally:
            evotor_transport.network_phase.reset(phase_token)

    def test_tls_and_http_phase_do_not_log_url_headers_or_error_text(self):
        for phase in ("dns", "tcp", "tls", "http_headers"):
            with self.subTest(phase=phase):
                def failing_open(*args, **kwargs):
                    evotor_transport.network_phase.set(phase)
                    raise urllib.error.URLError(TimeoutError("private-text"))

                with patch.dict(os.environ, {"NEXUS_EVOTOR_MAX_ATTEMPTS": "1"}), patch.object(
                    self.module["_evotor_opener"], "open", side_effect=failing_open
                ), self.assertLogs(self.module["app"].logger, "WARNING") as logs:
                    with self.assertRaises(self.module["UpstreamError"]):
                        self.module["_get"]("/stores/private-store/products", "private-cursor")
                self.assertIn("category=" + phase + "_timeout", logs.output[0])
                self.assertIn("phase=" + phase, logs.output[0])
                for private in ("private-text", "private-store", "private-cursor", "unit-test-placeholder"):
                    self.assertNotIn(private, logs.output[0])
                self.assertEqual(evotor_transport.network_phase.get(), "open")

    def test_database_lock_is_shared_and_released_after_failure(self):
        path = self.path + ".sync-lock"
        connection = catalog_sync.try_acquire(path)
        try:
            self.assertIsNone(catalog_sync.try_acquire(path))
            self.assertEqual(catalog_sync.status(path, "scope"), (True, None))
            catalog_sync.finish(connection, "scope", "evotor_network_error")
        finally:
            connection.close()
        self.assertEqual(catalog_sync.status(path, "scope"), (False, "evotor_network_error"))
        self.assertEqual(catalog_sync.status(path, "different-scope"), (False, None))

    def test_background_refresh_serves_previous_export_and_deduplicates_all_workers(self):
        client = self.module["app"].test_client()
        self.login(client)
        worker = runpy.run_path(str(APP))
        other_client = worker["app"].test_client()
        self.login(other_client)
        started = threading.Event()
        release = threading.Event()
        threads = []
        real_thread = threading.Thread

        def capture_thread(**kwargs):
            thread = real_thread(**kwargs)
            threads.append(thread)
            return thread

        def get_page(path, cursor):
            if path == "/stores":
                return {"items": [{"id": "store"}]}
            started.set()
            if not release.wait(5):
                raise TimeoutError
            return {"items": [{"id": "new", "price": 12.75, "quantity": -0.375}]}

        initial = Mock(side_effect=[
            {"items": [{"id": "store"}]}, {"items": [{"id": "old", "price": 10}]},
        ])
        with patch.dict(self.globals, {"_get": initial}):
            self.assertEqual(client.get("/api/catalog/summary", headers=AUTH).status_code, 200)

        upstream = Mock(side_effect=get_page)
        other_calls = Mock(side_effect=AssertionError("duplicate Evotor refresh"))
        try:
            with patch.dict(self.globals, {"_get": upstream}), patch.dict(
                worker["_get"].__globals__, {"_get": other_calls}
            ), patch.object(threading, "Thread", side_effect=capture_thread):
                queued = client.get("/dashboard?refresh=1")
                self.assertIn("Каталог обновляется", queued.text)
                self.assertTrue(started.wait(5))
                self.assertIn("Каталог обновляется", other_client.get("/dashboard?refresh=1").text)
                during = other_client.get("/api/catalog/summary", headers=AUTH)
                self.assertTrue(during.json["refreshing"])
                self.assertIn(b"old,", other_client.get("/api/catalog/export.csv", headers=AUTH).data)
                self.assertEqual(len(threads), 1)
                other_calls.assert_not_called()
                release.set()
                threads[0].join(5)
                self.assertFalse(threads[0].is_alive())
                result = other_client.get("/api/catalog/export.csv", headers=AUTH)
                self.assertIn(b"new,", result.data)
                self.assertIn(b"-0.375", result.data)
                self.assertEqual(upstream.call_count, 2)
        finally:
            release.set()
            for thread in threads:
                thread.join(5)

    def test_missing_snapshot_while_busy_returns_202_and_export_stays_unavailable(self):
        path = self.path + ".sync-lock"
        lease = catalog_sync.try_acquire(path)
        try:
            client = self.module["app"].test_client()
            self.assertEqual(client.get("/api/catalog/summary", headers=AUTH).status_code, 202)
            self.assertEqual(client.get("/api/catalog/export.csv", headers=AUTH).status_code, 503)
        finally:
            lease.close()

    def test_background_initial_failure_is_visible_without_automatic_retry_loop(self):
        client = self.module["app"].test_client()
        self.login(client)
        failing = Mock(side_effect=self.module["UpstreamError"]("evotor_network_error"))
        with patch.dict(self.globals, {"_get": failing}), patch.object(
            threading, "Thread", side_effect=inline_thread
        ), self.assertLogs(self.module["app"].logger, "WARNING"):
            client.get("/dashboard")
            view = client.get("/dashboard?poll=1")
            self.assertIn("evotor_network_error", view.text)
            self.assertNotIn("Каталог обновляется", view.text)
            client.get("/dashboard")
        failing.assert_called_once()

    def test_render_pricing_entrypoint_serves_background_dashboard(self):
        # Render copies the application file to this import name before Gunicorn starts.
        source = Path(self.path).with_name("nexus_stock_app.py")
        source.write_bytes(APP.read_bytes())
        script = """
import sys
from unittest.mock import Mock, patch
sys.path.insert(0, sys.argv[1])
import nexus_stock_app as original
from nexus_stock_pricing_v07 import app

def inline(*, target, args, **kwargs):
    return Mock(start=lambda: target(*args))

assert app is original.app
client = app.test_client()
with client.session_transaction() as session:
    session['nexus_stock_logged_in'] = True
with patch.object(original, '_get', side_effect=[
    {'items': [{'id': 'store'}]}, {'items': [{'id': 'sample-product'}]},
]), patch.object(original.threading, 'Thread', side_effect=inline):
    assert client.get('/dashboard').status_code == 200
    assert client.get('/dashboard?poll=1').status_code == 200
    result = client.get('/api/catalog/export.csv')
    assert result.status_code == 200 and b'sample-product,' in result.data
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", script, str(source.parent)],
            cwd=APP.parent, capture_output=True, text=True, timeout=12,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
