import csv
import http.client
import io
import json
import os
import runpy
import socket
import ssl
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch
from test_evotor_sync import inline_thread

import catalog_cache
from catalog_cache import CatalogCache, CatalogCacheError

ENV = {
    "NEXUS_CATALOG_REDIS_URL": "", "NEXUS_CATALOG_REDIS_TOKEN": "",
    "UPSTASH_REDIS_REST_URL": "https://redis.example.invalid",
    "UPSTASH_REDIS_REST_TOKEN": "test-redis-credential",
    "NEXUS_STOCK_ADMIN_KEY": "test-admin", "EVOTOR_TOKEN": "test-evotor-token",
}
AUTH = {"X-Nexus-Key": "test-admin"}
EXPORT = "/api/catalog/export.csv"
SUMMARY = "/api/catalog/summary"


class RedisHTTP:
    def __init__(self):
        self.records = {}
        self.faults = {}
        self.commands = []

    def __call__(self, request, *, timeout):
        assert timeout == 2
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == "Bearer " + ENV["UPSTASH_REDIS_REST_TOKEN"]
        command = json.loads(request.data)
        operation = command[0]
        self.commands.append(operation)
        failure = self.faults.get(operation)
        if isinstance(failure, Exception):
            raise failure
        if isinstance(failure, bytes):
            body = failure
        else:
            if operation == "GET":
                result = self.records.get(command[1])
            elif operation == "EVAL":
                scope, proposed = command[-2:]
                current = self.records.get(scope)
                result = int(current is None or proposed[:20] > current[:20])
                if result:
                    self.records[scope] = proposed
            else:
                raise AssertionError("Unexpected Redis command")
            body = json.dumps({"result": result}).encode()
        response = io.BytesIO(body)
        response.status = 200
        return response


class RedisReliabilityTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = Path(folder)
        self.enterContext(patch.dict(os.environ, {**ENV, "NEXUS_CATALOG_CACHE_PATH": str(
            self.directory / "catalog.sqlite3"
        )}))
        self.redis = RedisHTTP()
        self.open = self.enterContext(patch.object(catalog_cache._opener, "open", side_effect=self.redis))

    def test_standard_names_enable_redis_and_mirror_to_sqlite(self):
        cache = CatalogCache()
        cache.save("scope", 1, {"items": [{"id": "1"}]})
        self.assertEqual(cache.load("scope")["items"], [{"id": "1"}])
        self.assertEqual(cache.status(), {"redis": "available", "sqlite": "available", "source": "redis"})
        self.assertEqual(self.redis.commands, ["EVAL", "GET"])
        self.assertTrue(Path(os.environ["NEXUS_CATALOG_CACHE_PATH"]).exists())

    def test_legacy_pair_has_precedence(self):
        with patch.dict(os.environ, {
            "NEXUS_CATALOG_REDIS_URL": "https://legacy.example.invalid/",
            "NEXUS_CATALOG_REDIS_TOKEN": "test-legacy",
        }):
            cache = CatalogCache()
        self.assertEqual(cache.url, "https://legacy.example.invalid")
        self.assertTrue(cache.token == "test-legacy")

    def test_partial_pairs_are_rejected_and_never_mixed(self):
        cases = (
            {"NEXUS_CATALOG_REDIS_URL": "https://legacy.example.invalid"},
            {"UPSTASH_REDIS_REST_TOKEN": ""},
            {"UPSTASH_REDIS_REST_URL": "http://not-https.invalid"},
        )
        for env in cases:
            with self.subTest(fields=list(env)), patch.dict(os.environ, env):
                with self.assertLogs("catalog_cache", "WARNING"), self.assertRaises(CatalogCacheError):
                    CatalogCache()
        self.open.assert_not_called()

    def test_redis_disabled_when_neither_pair_is_present(self):
        with patch.dict(os.environ, {"UPSTASH_REDIS_REST_URL": "", "UPSTASH_REDIS_REST_TOKEN": ""}):
            cache = CatalogCache()
            cache.save("scope", 1, {"items": []})
            self.assertEqual(cache.load("scope"), {"items": []})
            self.assertEqual(cache.status(), {"redis": "disabled", "sqlite": "available", "source": "sqlite"})
        self.open.assert_not_called()

    def test_redis_http_write_error_preserves_local_snapshot(self):
        self.redis.faults["EVAL"] = urllib.error.HTTPError(
            ENV["UPSTASH_REDIS_REST_URL"], 403, "test-private-http-body", {}, None,
        )
        cache = CatalogCache()
        with self.assertLogs("catalog_cache", "WARNING") as output:
            cache.save("scope", 1, {"items": [{"id": "1"}]})
        self.assertIn("operation=write category=authorization http_status=403", output.output[0])
        for secret in (ENV["UPSTASH_REDIS_REST_URL"], ENV["UPSTASH_REDIS_REST_TOKEN"], "test-private-http-body"):
            self.assertNotIn(secret, output.output[0])
        self.assertEqual(cache.load("scope")["items"], [{"id": "1"}])
        self.assertEqual(cache.source, "sqlite")

    def test_read_failures_are_classified_and_use_sqlite(self):
        CatalogCache().save("scope", 1, {"items": [{"id": "1"}]})
        cases = (
            (TimeoutError("test-private-detail"), "timeout"),
            (urllib.error.URLError(TimeoutError("test-private-detail")), "timeout"),
            (urllib.error.URLError("test-private-detail"), "connection"),
            (urllib.error.URLError(socket.gaierror(-2, "test-private-detail")), "dns"),
            (urllib.error.URLError(ssl.SSLError("test-private-detail")), "tls"),
            (http.client.IncompleteRead(b"test-private-detail"), "incomplete_response"),
            (b'{"error":"NOPERM test-private-detail"}', "authorization"),
            (b'{"error":"ERR test-private-detail"}', "redis_command"),
            (b'not-json test-private-detail', "invalid_json"),
            (b'{"other":"test-private-detail"}', "invalid_response"),
            (b'{"result":"test-private-detail"}', "invalid_record"),
        )
        for failure, category in cases:
            with self.subTest(category=category):
                self.redis.faults["GET"] = failure
                cache = CatalogCache()
                with self.assertLogs("catalog_cache", "WARNING") as output:
                    self.assertEqual(cache.load("scope"), {"items": [{"id": "1"}]})
                self.assertIn("operation=read category=" + category, output.output[0])
                self.assertNotIn("test-private-detail", output.output[0])
                self.assertEqual(cache.status()["redis"], "unavailable")

    def test_unexpected_eval_result_is_not_success(self):
        self.redis.faults["EVAL"] = b'{"result":true}'
        cache = CatalogCache()
        with self.assertLogs("catalog_cache", "WARNING") as output:
            cache.save("scope", 1, {"items": []})
        self.assertIn("operation=write category=invalid_response", output.output[0])
        self.assertEqual(cache.load("scope"), {"items": []})

    def test_recovery_uploads_newer_local_snapshot(self):
        CatalogCache().save("scope", 1, {"items": [{"id": "old"}]})
        self.redis.faults["EVAL"] = TimeoutError()
        with self.assertLogs("catalog_cache", "WARNING"):
            CatalogCache().save("scope", 2, {"items": [{"id": "new"}]})
        del self.redis.faults["EVAL"]
        cache = CatalogCache()
        self.assertEqual(cache.load("scope")["items"], [{"id": "new"}])
        self.assertIn('"new"', self.redis.records["scope"])
        self.assertEqual(cache.source, "redis")

    def test_recovery_keeps_newer_remote_and_updates_sqlite(self):
        cache = CatalogCache()
        cache.save("scope", 1, {"items": [{"id": "old"}]})
        with patch.dict(os.environ, {"NEXUS_CATALOG_CACHE_PATH": str(self.directory / "other.sqlite3")}):
            CatalogCache().save("scope", 3, {"items": [{"id": "remote-new"}]})
        self.redis.commands.clear()
        self.assertEqual(CatalogCache().load("scope")["items"], [{"id": "remote-new"}])
        self.assertEqual(self.redis.commands, ["GET"])
        self.redis.faults["GET"] = TimeoutError()
        with self.assertLogs("catalog_cache", "WARNING"):
            self.assertEqual(CatalogCache().load("scope")["items"], [{"id": "remote-new"}])

    def test_sqlite_failure_can_use_redis(self):
        with patch.dict(os.environ, {"NEXUS_CATALOG_CACHE_PATH": str(self.directory)}):
            cache = CatalogCache()
            with self.assertLogs("catalog_cache", "WARNING"):
                cache.save("scope", 1, {"items": []})
                self.assertEqual(cache.load("scope"), {"items": []})
            self.assertEqual(cache.status(), {"redis": "available", "sqlite": "unavailable", "source": "redis"})

    def test_both_backends_unavailable_fail_without_snapshot(self):
        self.redis.faults["GET"] = TimeoutError()
        with patch.dict(os.environ, {"NEXUS_CATALOG_CACHE_PATH": str(self.directory)}):
            with self.assertLogs("catalog_cache", "WARNING"), self.assertRaises(CatalogCacheError):
                CatalogCache().load("scope")

    def app_and_upstream(self):
        path = Path(__file__).with_name("nexus_stock_app (3).py")
        module = runpy.run_path(str(path))
        upstream = Mock()
        self.enterContext(patch.dict(module["_pages"].__globals__, {"_get": upstream}))
        return module, module["app"].test_client(), upstream

    def test_both_networks_fail_after_sync_csv_uses_complete_local_snapshot(self):
        module, client, upstream = self.app_and_upstream()
        product = {
            "id": "1", "name": "Чай", "price": 15.125, "cost_price": 10.25,
            "code": "0003", "article_number": "0007", "quantity": -0.625,
        }
        upstream.side_effect = [{"items": [{"id": "store"}]}, {"items": [product]}]
        original = client.get(SUMMARY, headers=AUTH)
        self.assertEqual(original.status_code, 200)
        self.redis.faults["GET"] = TimeoutError()
        upstream.side_effect = [
            {"items": [{"id": "store"}]},
            {"items": [{"id": "partial"}], "paging": {"next_cursor": "next"}},
            module["UpstreamError"]("evotor_network_error"),
        ]
        with client.session_transaction() as session:
            session["nexus_stock_logged_in"] = True
        with self.assertLogs("catalog_cache", "WARNING"):
            with patch.object(module["threading"], "Thread", side_effect=inline_thread):
                client.get("/dashboard?refresh=1")
            page = client.get("/dashboard?poll=1")
            calls = upstream.call_count
            response = client.get(EXPORT, headers=AUTH)
        self.assertEqual(upstream.call_count, calls)
        self.assertIn("Redis: недоступен", page.text)
        self.assertIn("SQLite: доступен", page.text)
        self.assertIn("Последняя успешная синхронизация", page.text)
        self.assertIn("устаревшие данные", page.text)
        self.assertEqual(response.headers["X-Catalog-Storage"], "sqlite")
        self.assertEqual(response.headers["X-Catalog-Stale"], "true")
        self.assertEqual(response.headers["X-Catalog-Synced-At"], original.json["last_synced_at"])
        rows = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            [rows[0][field] for field in ("name", "price", "cost_price", "code", "article_number", "quantity")],
            ["Чай", "15.125", "10.25", "0003", "0007", "-0.625"],
        )

    def test_redis_down_without_any_snapshot_does_not_send_csv(self):
        _, client, upstream = self.app_and_upstream()
        self.redis.faults["GET"] = TimeoutError()
        with self.assertLogs("catalog_cache", "WARNING"):
            response = client.get(EXPORT, headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("Content-Disposition", response.headers)
        upstream.assert_not_called()

    def test_local_first_sync_during_redis_outage_can_be_reconciled(self):
        _, client, upstream = self.app_and_upstream()
        upstream.side_effect = [
            {"items": [{"id": "store"}]}, {"items": [{"id": "1", "quantity": 0.375}]},
        ]
        self.redis.faults["GET"] = TimeoutError()
        with self.assertLogs("catalog_cache", "WARNING"):
            summary = client.get(SUMMARY, headers=AUTH)
        self.assertEqual(summary.json["storage"]["source"], "sqlite")
        self.assertFalse(self.redis.records)
        del self.redis.faults["GET"]
        saved = client.get(EXPORT, headers=AUTH)
        self.assertEqual(saved.headers["X-Catalog-Storage"], "redis")
        self.assertEqual(len(self.redis.records), 1)
        self.assertIn(b"0.375", saved.data)

    def test_stale_metadata_does_not_overwrite_newer_remote_catalog(self):
        old = {"synced_at": "2026-12-10T00:00:00+00:00", "items": [{"id": "old"}], "error": None}
        new = {"synced_at": "2026-12-11T00:00:00+00:00", "items": [{"id": "new"}], "error": None}
        CatalogCache().save("scope", 1, old)
        with patch.dict(os.environ, {"NEXUS_CATALOG_CACHE_PATH": str(self.directory / "other.sqlite3")}):
            CatalogCache().save("scope", 2, new)
        self.redis.faults["GET"] = TimeoutError()
        cache = CatalogCache()
        with self.assertLogs("catalog_cache", "WARNING"):
            before = cache.load("scope")
        cache.mark_stale("scope", before, "evotor_network_error")
        self.assertEqual(cache.load("scope")["error"], "evotor_network_error")
        del self.redis.faults["GET"]
        self.assertEqual(CatalogCache().load("scope"), new)

    def test_reconcile_reads_winner_if_a_newer_remote_write_wins_the_race(self):
        self.redis.faults["EVAL"] = TimeoutError()
        with self.assertLogs("catalog_cache", "WARNING"):
            CatalogCache().save("scope", 2, {"items": [{"id": "local"}]})
        del self.redis.faults["EVAL"]
        winner = {"items": [{"id": "concurrent-winner"}]}

        def concurrent_writer(request, **kwargs):
            command = json.loads(request.data)
            if command[0] == "EVAL":
                self.redis.records["scope"] = f"{3:020d}" + json.dumps(winner)
            return self.redis(request, **kwargs)

        self.open.side_effect = concurrent_writer
        self.assertEqual(CatalogCache().load("scope"), winner)
        self.assertEqual(self.redis.commands[-3:], ["GET", "EVAL", "GET"])
