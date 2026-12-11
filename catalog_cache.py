"""Versioned storage for complete, read-only Evotor catalogue snapshots."""

import http.client
import json
import logging
import os
import socket
import sqlite3
import ssl
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing


logger = logging.getLogger(__name__)


class CatalogCacheError(Exception):
    pass


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirects())
_REDIS_TIMEOUT = 2
_REDIS_ENV_PAIRS = (
    ("NEXUS_CATALOG_REDIS_URL", "NEXUS_CATALOG_REDIS_TOKEN"),
    ("UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN"),
)
_REPLACE_IF_NEWER = """
local current = redis.call('GET', KEYS[1])
if current and string.sub(current, 1, 20) >= string.sub(ARGV[1], 1, 20) then
    return 0
end
redis.call('SET', KEYS[1], ARGV[1])
return 1
"""


def _connection_category(error):
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, socket.gaierror):
        return "dns"
    if isinstance(error, ssl.SSLError):
        return "tls"
    return "connection"


def _redis_config():
    for url_name, token_name in _REDIS_ENV_PAIRS:
        url, token = os.getenv(url_name, ""), os.getenv(token_name, "")
        if not (url or token):
            continue
        try:
            endpoint = urllib.parse.urlsplit(url)
            if (
                endpoint.scheme != "https" or not endpoint.hostname
                or endpoint.username is not None or endpoint.query or endpoint.fragment
                or endpoint.path not in {"", "/"} or not token
                or any(not (32 < ord(char) < 127) for char in token)
                or any(ord(char) <= 32 for char in url)
            ):
                raise ValueError
            _ = endpoint.port  # Validate optional explicit port.
        except ValueError:
            logger.warning("catalog_cache backend=redis operation=config category=invalid_config")
            raise CatalogCacheError("Invalid remote cache configuration") from None
        return url.rstrip("/"), token
    return "", ""


def _decode_record(record):
    if not isinstance(record, str) or len(record) <= 20 or not (
        record[:20].isascii() and record[:20].isdecimal()
    ):
        raise ValueError
    snapshot = json.loads(record[20:])
    if not isinstance(snapshot, dict):
        raise ValueError
    return snapshot


class CatalogCache:
    def __init__(self):
        self.url, self.token = _redis_config()
        self.path = os.getenv(
            "NEXUS_CATALOG_CACHE_PATH",
            os.path.join(tempfile.gettempdir(), "nexus-stock-cache", "catalog-v1.sqlite3"),
        )
        self.redis_status = "unchecked" if self.url else "disabled"
        self.sqlite_status = "unchecked"
        self.source = None
        self._refresh_failure = None

    def status(self):
        return {"redis": self.redis_status, "sqlite": self.sqlite_status, "source": self.source}

    def _connect(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), mode=0o700, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=1)
        try:
            db.execute(
                "CREATE TABLE IF NOT EXISTS catalog (scope TEXT PRIMARY KEY, record TEXT NOT NULL)"
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS catalog_refresh_failure (
                    scope TEXT PRIMARY KEY, synced_at TEXT NOT NULL, error TEXT NOT NULL
                )"""
            )
        except sqlite3.Error:
            db.close()
            raise
        return db

    def _sqlite(self, scope, record=None):
        operation = "read" if record is None else "write"
        try:
            with closing(self._connect()) as db, db:
                if record is None:
                    row = db.execute("SELECT record FROM catalog WHERE scope=?", (scope,)).fetchone()
                    result = row[0] if row else None
                    if result is not None:
                        _decode_record(result)
                else:
                    db.execute(
                        """INSERT INTO catalog (scope, record) VALUES (?, ?)
                        ON CONFLICT(scope) DO UPDATE SET record=excluded.record
                        WHERE substr(excluded.record, 1, 20) > substr(catalog.record, 1, 20)""",
                        (scope, record),
                    )
                    result = None
        except (OSError, sqlite3.Error, ValueError):
            self.sqlite_status = "unavailable"
            logger.warning("catalog_cache backend=sqlite operation=%s category=storage_error", operation)
            raise CatalogCacheError("Local catalog cache unavailable") from None
        self.sqlite_status = "available"
        return result

    def _redis_failure(self, operation, category, status=None):
        self.redis_status = "unavailable"
        logger.warning(
            "catalog_cache backend=redis operation=%s category=%s http_status=%s",
            operation, category, status,
        )
        raise CatalogCacheError("Remote catalog cache unavailable") from None

    def _redis(self, command):
        operation = "read" if command[0] == "GET" else "write"
        status = None
        try:
            request = urllib.request.Request(
                self.url + "/",
                data=json.dumps(command, ensure_ascii=False).encode("utf-8"),
                headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
                method="POST",
            )
            with _opener.open(request, timeout=_REDIS_TIMEOUT) as response:
                status = response.status
                body = json.load(response)
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.close()
            self._redis_failure(operation, "authorization" if status in {401, 403} else "http_error", status)
        except urllib.error.URLError as exc:
            self._redis_failure(operation, _connection_category(exc.reason), status)
        except TimeoutError:
            self._redis_failure(operation, "timeout", status)
        except http.client.IncompleteRead:
            self._redis_failure(operation, "incomplete_response", status)
        except http.client.RemoteDisconnected:
            self._redis_failure(operation, "connection", status)
        except http.client.HTTPException:
            self._redis_failure(operation, "http_protocol", status)
        except OSError as exc:
            self._redis_failure(operation, _connection_category(exc), status)
        except ValueError:
            self._redis_failure(operation, "invalid_json", status)

        if isinstance(body, dict) and "error" in body:
            parts = str(body["error"]).upper().split()
            denied = any(part in {"NOPERM", "NOAUTH", "WRONGPASS", "READONLY"} for part in parts[:2])
            self._redis_failure(operation, "authorization" if denied else "redis_command", status)
        if not isinstance(body, dict) or "result" not in body:
            self._redis_failure(operation, "invalid_response", status)
        return body["result"]

    def _remote_record(self, scope):
        record = self._redis(["GET", scope])
        if record is not None:
            try:
                _decode_record(record)
            except ValueError:
                self._redis_failure("read", "invalid_record")
        self.redis_status = "available"
        return record

    def _write_remote(self, scope, record):
        result = self._redis(["EVAL", _REPLACE_IF_NEWER, 1, scope, record])
        if type(result) is not int or result not in (0, 1):
            self._redis_failure("write", "invalid_response")
        self.redis_status = "available"
        return result == 1

    @staticmethod
    def _newer(left, right):
        if left is None:
            return False
        return right is None or left[:20] > right[:20]

    def mark_stale(self, scope, snapshot, error):
        # Refresh errors are metadata. Never bump the version of the old data.
        synced_at = snapshot["synced_at"]
        self._refresh_failure = (scope, synced_at, error)
        try:
            with closing(self._connect()) as db, db:
                db.execute(
                    """INSERT INTO catalog_refresh_failure (scope, synced_at, error) VALUES (?, ?, ?)
                    ON CONFLICT(scope) DO UPDATE SET synced_at=excluded.synced_at, error=excluded.error
                    WHERE excluded.synced_at >= catalog_refresh_failure.synced_at""",
                    (scope, synced_at, error),
                )
        except (OSError, sqlite3.Error):
            self.sqlite_status = "unavailable"
            logger.warning("catalog_cache backend=sqlite operation=mark_stale category=storage_error")

    def _snapshot(self, scope, record):
        snapshot = _decode_record(record)
        synced_at = snapshot.get("synced_at")
        if synced_at is None:
            return snapshot
        if self._refresh_failure and self._refresh_failure[:2] == (scope, synced_at):
            return {**snapshot, "error": self._refresh_failure[2]}
        if self.sqlite_status == "available":
            try:
                with closing(self._connect()) as db:
                    row = db.execute(
                        "SELECT error FROM catalog_refresh_failure WHERE scope=? AND synced_at=?",
                        (scope, synced_at),
                    ).fetchone()
                if row:
                    return {**snapshot, "error": row[0]}
            except (OSError, sqlite3.Error):
                self.sqlite_status = "unavailable"
                logger.warning("catalog_cache backend=sqlite operation=read_stale category=storage_error")
        return snapshot

    def load(self, scope):
        self.source = None
        try:
            local = self._sqlite(scope)
        except CatalogCacheError:
            local = None

        if self.url and self.redis_status != "unavailable":
            try:
                remote = self._remote_record(scope)
                if self._newer(local, remote):
                    if self._write_remote(scope, local):
                        remote = local
                    else:
                        # A concurrent writer won. Read its committed version.
                        remote = self._remote_record(scope)
                if remote is not None and not self._newer(local, remote):
                    self.source = "redis"
                    if self._newer(remote, local):
                        try:
                            self._sqlite(scope, remote)
                        except CatalogCacheError:
                            pass
                    return self._snapshot(scope, remote)
            except CatalogCacheError:
                # Retry Redis on the next request, not on every operation of this one.
                self.redis_status = "unavailable"

        if local is not None:
            self.source = "sqlite"
            return self._snapshot(scope, local)
        if self.sqlite_status == "unavailable" and self.redis_status != "available":
            raise CatalogCacheError("No catalog cache backend available")
        return None

    def save(self, scope, version, snapshot):
        record = f"{version:020d}" + json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
        local_saved = remote_saved = False
        try:
            self._sqlite(scope, record)
            local_saved = True
        except CatalogCacheError:
            pass
        if self.url and self.redis_status != "unavailable":
            try:
                self._write_remote(scope, record)
                remote_saved = True
            except CatalogCacheError:
                self.redis_status = "unavailable"
        if not (local_saved or remote_saved):
            raise CatalogCacheError("Catalog snapshot could not be stored")
