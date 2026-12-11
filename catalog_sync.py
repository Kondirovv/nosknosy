"""Nonblocking, crash-released synchronization lock for a single Render instance."""

import os
import sqlite3


class SyncStateError(Exception):
    pass


def _connect(path, timeout=0):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    return sqlite3.connect(path, timeout=timeout, check_same_thread=False)


def try_acquire(path):
    connection = None
    try:
        connection = _connect(path)
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sync_status (scope TEXT PRIMARY KEY, error TEXT)"
        )
        return connection
    except (OSError, sqlite3.Error) as exc:
        if connection:
            connection.close()
        if getattr(exc, "sqlite_errorcode", None) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            return None
        raise SyncStateError("catalog_sync_state_unavailable") from None


def finish(connection, scope, error):
    try:
        connection.execute(
            "INSERT INTO sync_status VALUES (?, ?) "
            "ON CONFLICT(scope) DO UPDATE SET error=excluded.error",
            (scope, error),
        )
        connection.commit()
    except sqlite3.Error:
        raise SyncStateError("catalog_sync_state_unavailable") from None
    finally:
        connection.close()


def status(path, scope):
    probe = try_acquire(path)
    if probe is None:
        return True, None
    try:
        row = probe.execute("SELECT error FROM sync_status WHERE scope=?", (scope,)).fetchone()
        return False, row[0] if row else None
    except sqlite3.Error:
        raise SyncStateError("catalog_sync_state_unavailable") from None
    finally:
        probe.close()
