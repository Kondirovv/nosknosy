import csv
import io
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from test_evotor_sync import inline_thread

from catalog_cache import CatalogCache

APP_PATH = str(Path(__file__).with_name("nexus_stock_app (3).py"))
AUTH = {"X-Nexus-Key": "test-admin"}
EXPORT = "/api/catalog/export.csv"


class CatalogCacheTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "NEXUS_CATALOG_CACHE_PATH": str(Path(folder) / "cache.sqlite3"),
            "NEXUS_CATALOG_REDIS_URL": "", "NEXUS_CATALOG_REDIS_TOKEN": "",
            "UPSTASH_REDIS_REST_URL": "", "UPSTASH_REDIS_REST_TOKEN": "",
            "NEXUS_STOCK_ADMIN_KEY": "test-admin", "EVOTOR_TOKEN": "test-token",
        }))
        self.module = runpy.run_path(APP_PATH)
        self.client = self.module["app"].test_client()
        self.upstream = Mock()
        self.enterContext(patch.dict(self.module["_pages"].__globals__, {"_get": self.upstream}))

    def set_pages(self, *pages, store="store"):
        self.upstream.side_effect = [
            {"items": [{"id": store}]},
            *({"items": items, "paging": {"next_cursor": str(i + 1) if i + 1 < len(pages) else None}}
              for i, items in enumerate(pages)),
        ]

    def sync(self):
        return self.client.get("/api/catalog/summary", headers=AUTH)

    def export(self):
        return self.client.get(EXPORT, headers=AUTH)

    def dashboard(self, refresh=False):
        with self.client.session_transaction() as session:
            session["nexus_stock_logged_in"] = True
        if refresh:
            with patch.object(self.module["threading"], "Thread", side_effect=inline_thread):
                self.client.get("/dashboard?refresh=1")
        return self.client.get("/dashboard?poll=1")

    def test_export_without_snapshot_does_not_contact_evotor(self):
        response = self.export()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("Content-Disposition", response.headers)
        self.upstream.assert_not_called()

    def test_refresh_replaces_snapshot_and_updates_export(self):
        self.set_pages([{"id": "1", "price": 10, "quantity": 1}])
        self.assertEqual(self.sync().json["total_products"], 1)
        self.set_pages([{
            "id": "1", "name": "Чай", "code": "0004", "article_number": "00007",
            "price": 12.75, "cost_price": 8.125, "quantity": -1.375,
        }], [{"id": "2", "name": "Кофе", "quantity": 0.625}])
        panel = self.dashboard(refresh=True)
        self.assertIn("Последняя успешная синхронизация", panel.text)
        self.assertIn("expected_count=2", panel.text)
        self.upstream.reset_mock()
        rows = list(csv.DictReader(io.StringIO(self.export().data.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            [rows[0][k] for k in ("name", "code", "article_number", "price", "cost_price", "quantity")],
            ["Чай", "0004", "00007", "12.75", "8.125", "-1.375"],
        )
        self.assertEqual(rows[1]["quantity"], "0.625")
        self.dashboard()
        self.upstream.assert_not_called()

    def test_failed_later_page_preserves_previous_complete_snapshot(self):
        self.set_pages([{"id": "old", "name": "Старый"}])
        original = self.sync().json
        self.upstream.side_effect = [
            {"items": [{"id": "store"}]},
            {"items": [{"id": "partial"}], "paging": {"next_cursor": "next"}},
            self.module["UpstreamError"]("evotor_network_error"),
        ]
        panel = self.dashboard(refresh=True)
        self.assertIn("Показаны устаревшие данные", panel.text)
        self.assertIn("Показаны устаревшие данные", self.dashboard().text)
        response = self.export()
        self.assertEqual(response.headers["X-Catalog-Stale"], "true")
        self.assertEqual(response.headers["X-Catalog-Synced-At"], original["last_synced_at"])
        self.assertIn(b"old,", response.data)
        self.assertNotIn(b"partial", response.data)

    def test_changed_store_cannot_use_previous_store_snapshot(self):
        self.set_pages([{"id": "old"}], store="old-store")
        self.assertEqual(self.sync().status_code, 200)
        self.upstream.side_effect = [
            {"items": [{"id": "new-store"}]}, self.module["UpstreamError"]("evotor_network_error"),
        ]
        self.assertEqual(self.sync().status_code, 502)
        self.assertEqual(self.export().status_code, 503)

    def test_different_token_or_admin_cannot_load_old_snapshot(self):
        self.set_pages([{"id": "1"}])
        self.sync()
        with patch.dict(os.environ, {"EVOTOR_TOKEN": "another-token"}):
            self.assertEqual(self.export().status_code, 503)
        with patch.dict(os.environ, {"NEXUS_STOCK_ADMIN_KEY": "other-admin"}):
            self.assertEqual(self.client.get(EXPORT, headers={"X-Nexus-Key": "other-admin"}).status_code, 503)

    def test_second_application_instance_reads_existing_snapshot(self):
        self.set_pages([{"id": "old"}])
        self.sync()
        second = runpy.run_path(APP_PATH)
        getter = Mock(side_effect=AssertionError("export must not call Evotor"))
        with patch.dict(second["_pages"].__globals__, {"_get": getter}):
            response = second["app"].test_client().get(EXPORT, headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"old,", response.data)
        getter.assert_not_called()

    def test_older_writer_cannot_replace_newer_snapshot(self):
        CatalogCache().save("scope", 20, {"store": "new"})
        CatalogCache().save("scope", 10, {"store": "old"})
        self.assertEqual(CatalogCache().load("scope"), {"store": "new"})

    def test_remote_backend_round_trip_with_local_mirror(self):
        commands = {}
        with patch.dict(os.environ, {
            "NEXUS_CATALOG_REDIS_URL": "https://cache.example.invalid",
            "NEXUS_CATALOG_REDIS_TOKEN": "test-cache-token",
        }):
            def redis(_, command):
                if command[0] == "GET":
                    return commands.get(command[1])
                self.assertEqual(command[0], "EVAL")
                commands[command[-2]] = command[-1]
                return 1

            with patch.object(CatalogCache, "_redis", redis):
                CatalogCache().save("scope", 10, {"store": "example", "items": [{"id": "1"}]})
                self.assertEqual(CatalogCache().load("scope")["items"], [{"id": "1"}])
        self.assertTrue(Path(os.environ["NEXUS_CATALOG_CACHE_PATH"]).exists())

    def test_deadline_clips_timeout_and_prevents_retry(self):
        globals_ = self.module["_get"].__globals__
        deadline = globals_["_catalog_deadline"]
        opener = globals_["_evotor_opener"]
        marker = deadline.set(100.4)
        try:
            with patch.object(globals_["time"], "monotonic", return_value=100):
                with patch.object(opener, "open", side_effect=TimeoutError) as opened:
                    with self.assertLogs(self.module["app"].logger, "WARNING"):
                        with self.assertRaises(self.module["UpstreamError"]):
                            self.module["_get"]("/stores")
            opened.assert_called_once()
            self.assertAlmostEqual(opened.call_args.kwargs["timeout"], 0.4)
        finally:
            deadline.reset(marker)

    def test_same_count_new_snapshot_cannot_be_downloaded_from_old_link(self):
        self.set_pages([{"id": "old"}])
        old = self.sync().json["last_synced_at"]
        self.set_pages([{"id": "new"}])
        self.sync()
        response = self.client.get(EXPORT, query_string={"expected_count": 1, "snapshot": old}, headers=AUTH)
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("Content-Disposition", response.headers)

    def test_duplicate_id_on_later_page_does_not_replace_catalog(self):
        self.set_pages([{"id": "complete"}])
        self.sync()
        self.set_pages([{"id": "repeat"}], [{"id": "repeat"}])
        result = self.sync()
        self.assertTrue(result.json["stale"])
        self.assertIn(b"complete,", self.export().data)

    def test_expired_catalog_budget_does_not_publish_finished_pages(self):
        self.set_pages([{"id": "last-good"}])
        self.sync()
        self.set_pages([{"id": "too-late"}])
        with patch.dict(self.module["_refresh_catalog"].__globals__, {
            "_remaining_catalog_time": Mock(side_effect=self.module["UpstreamError"]("catalog_sync_timeout")),
        }):
            result = self.sync()
        self.assertTrue(result.json["stale"])
        self.assertIn(b"last-good,", self.export().data)

    def test_stale_empty_snapshot_is_not_downloaded(self):
        self.set_pages([])
        self.assertEqual(self.sync().json["total_products"], 0)
        self.upstream.side_effect = [self.module["UpstreamError"]("evotor_network_error")]
        page = self.dashboard(refresh=True)
        self.assertIn("evotor_network_error", page.text)
        self.assertNotIn(EXPORT, page.text)
        response = self.export()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("Content-Disposition", response.headers)
