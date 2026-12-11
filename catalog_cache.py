"""Atomic storage for the last complete read-only Evotor catalogue."""

import json
import os
import sqlite3
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing


class CatalogCacheError(Exception):
    pass


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirects())
_REPLACE_IF_NEWER = """
local current = redis.call('GET', KEYS[1])
if current and string.sub(current, 1, 20) >= string.sub(ARGV[1], 1, 20) then
    return 0
end
redis.call('SET', KEYS[1], ARGV[1])
return 1
"""


class CatalogCache:
    def __init__(self):
        self.url = os.getenv("NEXUS_CATALOG_REDIS_URL", "")
        self.token = os.getenv("NEXUS_CATALOG_REDIS_TOKEN", "")
        self.path = os.getenv(
            "NEXUS_CATALOG_CACHE_PATH",
            os.path.join(tempfile.gettempdir(), "nexus-stock-cache", "catalog-v1.sqlite3"),
        )
        if self.url or self.token:
            try:
                url = urllib.parse.urlsplit(self.url)
                if (
                    url.scheme != "https" or not url.hostname or url.username is not None
                    or url.query or url.fragment or url.path not in {"", "/"} or not self.token
                ):
                    raise ValueError
            except ValueError:
                raise CatalogCacheError("Invalid remote cache configuration") from None

    def _connect(self):
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, mode=0o700, exist_ok=True)
        database = sqlite3.connect(self.path, timeout=1)
        try:
            database.execute(
                "CREATE TABLE IF NOT EXISTS catalog (scope TEXT PRIMARY KEY, record TEXT NOT NULL)"
            )
        except sqlite3.Error:
            database.close()
            raise
        return database

    def _redis(self, command):
        try:
            request = urllib.request.Request(
                self.url.rstrip("/") + "/",
                data=json.dumps(command, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Authorization": "Bearer " + self.token,
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with _opener.open(request, timeout=2) as response:
                body = json.load(response)
            if not isinstance(body, dict) or "result" not in body:
                raise ValueError
            return body["result"]
        except (OSError, ValueError) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            raise CatalogCacheError("Remote catalog cache unavailable") from None

    def load(self, scope):
        try:
            if self.url:
                record = self._redis(["GET", scope])
            else:
                with closing(self._connect()) as db:
                    row = db.execute("SELECT record FROM catalog WHERE scope=?", (scope,)).fetchone()
                    record = row[0] if row else None
            if record is None:
                return None
            return json.loads(record[20:])
        except (OSError, sqlite3.Error, ValueError, TypeError):
            raise CatalogCacheError("Catalog cache read failed") from None

    def save(self, scope, version, snapshot):
        record = f"{version:020d}" + json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
        try:
            if self.url:
                if self._redis(["EVAL", _REPLACE_IF_NEWER, 1, scope, record]) not in (0, 1):
                    raise CatalogCacheError("Remote catalog cache write failed")
            else:
                with closing(self._connect()) as db, db:
                    db.execute(
                        """INSERT INTO catalog (scope, record) VALUES (?, ?)
                        ON CONFLICT(scope) DO UPDATE SET record=excluded.record
                        WHERE substr(excluded.record, 1, 20) > substr(catalog.record, 1, 20)""",
                        (scope, record),
                    )
        except (OSError, sqlite3.Error):
            raise CatalogCacheError("Catalog cache write failed") from None
