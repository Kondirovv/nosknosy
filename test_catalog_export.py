import codecs
import csv
import io
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch
from test_evotor_sync import inline_thread

MODULE = runpy.run_path(str(Path(__file__).with_name("nexus_stock_app (3).py")))
APP = MODULE["app"]
EXPORT = "/api/catalog/export.csv"
AUTH = {"X-Nexus-Key": "test-admin"}
PRODUCTS = "/stores/sample/products"


class CatalogExportTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "NEXUS_CATALOG_CACHE_PATH": str(Path(directory) / "catalog.sqlite3"),
            "NEXUS_CATALOG_REDIS_URL": "", "NEXUS_CATALOG_REDIS_TOKEN": "",
            "UPSTASH_REDIS_REST_URL": "", "UPSTASH_REDIS_REST_TOKEN": "",
            "NEXUS_STOCK_ADMIN_KEY": "test-admin", "EVOTOR_TOKEN": "test-placeholder",
        }))
        self.client = APP.test_client()
        self.get = Mock()
        self.enterContext(patch.dict(MODULE["_pages"].__globals__, {"_get": self.get}))

    def catalog(self, *pages):
        responses = [{"items": [{"id": "sample"}]}]
        for index, items in enumerate(pages, 1):
            cursor = str(index) if index < len(pages) else None
            responses.append({"items": items, "paging": {"next_cursor": cursor}})
        self.get.side_effect = responses

    def test_exports_all_1131_rows_and_preserves_fields(self):
        first = {
            "id": "0", "name": 'Кофе, "Тёмный"\n250 г', "code": "00042",
            "article_number": "0007", "price": 125.75, "cost_price": 75.125,
            "quantity": "-2.375",
        }
        products = [first] + [
            {"id": str(index), "name": "Товар", "quantity": 0.125}
            for index in range(1, 1131)
        ]
        pages = [products[:500], products[500:1000], products[1000:]]
        self.catalog(*pages)
        summary = self.client.get("/api/catalog/summary", headers=AUTH)
        self.assertEqual(summary.json["total_products"], 1131)
        response = self.client.get(EXPORT, query_string={
            "expected_count": summary.json["total_products"],
        }, headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data.startswith(codecs.BOM_UTF8))
        self.assertEqual(response.headers["X-Catalog-Row-Count"], "1131")
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertIn("attachment", response.headers["Content-Disposition"])
        rows = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"), newline="")))
        self.assertEqual(len(rows), 1131)
        self.assertEqual([row["id"] for row in rows], list(map(str, range(1131))))
        for key in ("name", "code", "article_number", "price", "cost_price", "quantity"):
            self.assertEqual(rows[0][key], str(first[key]))
        self.assertEqual(rows[-1]["quantity"], "0.125")
        self.assertEqual(self.get.call_args_list, [
            call("/stores", None), call(PRODUCTS, None), call(PRODUCTS, "1"), call(PRODUCTS, "2"),
        ])

    def test_upstream_failure_on_first_or_later_page_sends_no_attachment(self):
        for earlier_pages in ([], [{"items": [{"id": "1"}], "paging": {"next_cursor": "2"}}]):
            with self.subTest(earlier_pages=len(earlier_pages)):
                self.get.side_effect = [
                    {"items": [{"id": "sample"}]}, *earlier_pages,
                    MODULE["UpstreamError"]("evotor_network_error"),
                ]
                failed = self.client.get("/api/catalog/summary", headers=AUTH)
                self.assertEqual(failed.status_code, 502)
                self.assertEqual(failed.json["error"], "evotor_network_error")
                response = self.client.get(EXPORT, headers=AUTH)
                self.assertEqual(response.status_code, 503)
                self.assertNotIn("Content-Disposition", response.headers)

    def test_repeated_cursor_sends_no_attachment(self):
        page = {"items": [{"id": "1"}], "paging": {"next_cursor": "same"}}
        second_page = {"items": [{"id": "2"}], "paging": {"next_cursor": "same"}}
        self.get.side_effect = [{"items": [{"id": "sample"}]}, page, second_page]
        failed = self.client.get("/api/catalog/summary", headers=AUTH)
        self.assertEqual(failed.status_code, 502)
        self.assertEqual(failed.json["error"], "repeated_pagination_cursor")
        response = self.client.get(EXPORT, headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("Content-Disposition", response.headers)

    def test_count_mismatch_sends_no_attachment(self):
        self.catalog([{"id": "1"}])
        self.client.get("/api/catalog/summary", headers=AUTH)
        response = self.client.get(EXPORT + "?expected_count=1131", headers=AUTH)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["actual_count"], 1)
        self.assertEqual(response.json["expected_count"], 1131)
        self.assertNotIn("Content-Disposition", response.headers)

    def test_authorization_precedes_upstream_access(self):
        response = self.client.get(EXPORT)
        self.assertEqual(response.status_code, 401)
        self.get.assert_not_called()

    def test_dashboard_session_passes_expected_count_to_export(self):
        with self.client.session_transaction() as session:
            session["nexus_stock_logged_in"] = True
        self.catalog([{"id": "1", "name": "Товар"}])
        with patch.object(MODULE["threading"], "Thread", side_effect=inline_thread):
            self.client.get("/dashboard")
        dashboard = self.client.get("/dashboard?poll=1")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(EXPORT + "?expected_count=1", dashboard.text)
        self.get.reset_mock()
        self.assertEqual(self.client.get(EXPORT + "?expected_count=1").status_code, 200)
        self.get.assert_not_called()

    def test_empty_catalog_can_be_exported(self):
        self.catalog([])
        self.client.get("/api/catalog/summary", headers=AUTH)
        response = self.client.get(EXPORT + "?expected_count=0", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Catalog-Row-Count"], "0")
        self.assertEqual(list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig")))), [])

    def test_invalid_count_is_rejected_before_upstream_access(self):
        response = self.client.get(EXPORT + "?expected_count=-1", headers=AUTH)
        self.assertEqual(response.status_code, 400)
        self.get.assert_not_called()
