"""Nexus Stock 0.3: read-only Evotor inventory API and secure dashboard for Render.

Environment:
  EVOTOR_TOKEN: secret bearer token created by Evotor.
  NEXUS_STOCK_ADMIN_KEY: independent random secret for private routes.

The application does not contain any API calls that create, modify, or delete
products, documents, stock quantities, or prices in Evotor.
"""

from nexus_auth import secure_equal
import csv
import errno
import http.client
import json
import socket
import ssl
import threading
import time
import hmac
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
import io
import os
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from contextvars import ContextVar
from catalog_cache import CatalogCache, CatalogCacheError
import catalog_sync
from evotor_transport import EvotorHTTPSHandler, EvotorSettings, attempt_deadline, network_phase
from decimal import Decimal, InvalidOperation
from flask import Flask, Response, jsonify, request, redirect, render_template_string, session, url_for

app = Flask(__name__)
# The session cookie contains only a signed login flag, never an Evotor token.
_session_material = os.getenv("NEXUS_STOCK_ADMIN_KEY") or secrets.token_urlsafe(32)
app.secret_key = hashlib.sha256(("nexus-stock-dashboard-v03:" + _session_material).encode()).digest()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="Strict",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=4),
)

@app.after_request
def secure_headers(response):
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    # Only the whitelisted mobile asset route defines its own strict policy.
    # Keep the default policy on errors, APIs and every other existing route.
    if request.endpoint != "mobile_cloud_asset" or not response.headers.get("Content-Security-Policy"):
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'"
        )
    return response

API_BASE = "https://api.evotor.ru"
ACCEPT = "application/vnd.evotor.v2+json"


class UpstreamError(Exception):
    def __init__(self, kind: str, status: int | None = None):
        super().__init__(kind)
        self.kind = kind
        self.status = status


def _authorize():
    expected = os.getenv("NEXUS_STOCK_ADMIN_KEY", "")
    if not expected:
        return jsonify({"error": "admin_key_not_configured"}), 503
    supplied = request.headers.get("X-Nexus-Key", "")
    if not (secure_equal(supplied, expected) or session.get("nexus_stock_logged_in") is True):
        return jsonify({"error": "unauthorized"}), 401
    if not os.getenv("EVOTOR_TOKEN"):
        return jsonify({"error": "evotor_token_not_configured"}), 503
    return None


class _NoEvotorRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_evotor_opener = urllib.request.build_opener(_NoEvotorRedirects(), EvotorHTTPSHandler())
_catalog_deadline = ContextVar("catalog_deadline", default=None)


def _remaining_catalog_time():
    deadline = _catalog_deadline.get()
    if deadline is None:
        return float("inf")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise UpstreamError("catalog_sync_timeout")
    return remaining

_EVOTOR_RETRY_STATUS = {408, 500, 502, 503, 504}
_EVOTOR_TRANSIENT_ERRNOS = {
    errno.ECONNABORTED, errno.ECONNREFUSED, errno.ECONNRESET,
    errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EPIPE,
}


def _evotor_settings():
    try:
        return EvotorSettings.from_environment()
    except ValueError as exc:
        app.logger.warning("evotor_config invalid_setting=%s", exc.args[0])
        raise UpstreamError("evotor_config_invalid") from None


def _network_failure(exc, phase):
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, socket.gaierror):
        return "dns", reason.errno == socket.EAI_AGAIN
    if isinstance(reason, ssl.SSLError):
        return "tls", isinstance(reason, ssl.SSLEOFError)
    if isinstance(reason, TimeoutError) or getattr(reason, "errno", None) == errno.ETIMEDOUT:
        return phase + "_timeout", True
    if isinstance(reason, (http.client.RemoteDisconnected, http.client.IncompleteRead)):
        return "http_disconnect", True
    if isinstance(reason, http.client.HTTPException):
        return "http_protocol", False
    if isinstance(reason, ConnectionError) or getattr(reason, "errno", None) in _EVOTOR_TRANSIENT_ERRNOS:
        return "tcp", True
    return "network", False


def _get(path, cursor=None):
    params = urllib.parse.urlencode({"cursor": cursor}) if cursor else ""
    url = API_BASE + path + ("?" + params if params else "")
    req = urllib.request.Request(url, method="GET", headers={
        "Authorization": "Bearer " + os.environ["EVOTOR_TOKEN"],
        "Accept": ACCEPT,
        "User-Agent": "NexusStock-ReadOnly/0.3",
    })
    operation = "stores" if path == "/stores" else "products"
    settings = _evotor_settings()
    for attempt in range(1, settings.max_attempts + 1):
        timeout = min(settings.attempt_timeout, _remaining_catalog_time())
        started = time.monotonic()
        # Opening covers DNS, TCP, TLS and waiting for HTTP response headers.
        phase = "open"
        status = None
        deadline_token = attempt_deadline.set(started + timeout)
        phase_token = network_phase.set(phase)
        try:
            with _evotor_opener.open(req, timeout=timeout) as response:
                network_phase.set("read")
                status = response.status
                result = json.load(response)
                if time.monotonic() >= started + timeout:
                    raise TimeoutError
            if not isinstance(result, dict) or not isinstance(result.get("items"), list):
                raise ValueError
            _remaining_catalog_time()
            return result
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.close()
            category, retryable = "http_status", status in _EVOTOR_RETRY_STATUS
            error = UpstreamError("evotor_http_error", status)
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            category, retryable = _network_failure(exc, network_phase.get())
            error = UpstreamError("evotor_network_error")
        except ValueError:
            category, retryable = "invalid_response", False
            error = UpstreamError("unexpected_evotor_response")

        finally:
            phase = network_phase.get()
            network_phase.reset(phase_token)
            attempt_deadline.reset(deadline_token)

        budget = _catalog_deadline.get()
        delay = settings.delay(attempt)
        remaining = budget - time.monotonic() if budget is not None else float("inf")
        retry = retryable and attempt < settings.max_attempts and remaining > delay + 0.5
        # Log only fixed labels, counters, status codes, and elapsed time.
        app.logger.warning(
            "evotor_get operation=%s category=%s phase=%s status=%s attempt=%d retry=%s elapsed_ms=%d timeout_ms=%d delay_ms=%d",
            operation, category, phase, status, attempt, retry,
            int((time.monotonic() - started) * 1000), int(timeout * 1000), int(delay * 1000) if retry else 0,
        )
        if not retry:
            raise error from None
        time.sleep(delay)


def _pages(path, start_cursor=None, max_pages=100):
    cursor = start_cursor
    seen = set()
    for _ in range(max_pages):
        if cursor:
            if cursor in seen:
                raise UpstreamError("repeated_pagination_cursor")
            seen.add(cursor)
        page = _get(path, cursor)
        yield page
        paging = page.get("paging")
        if paging is not None and not isinstance(paging, dict):
            raise UpstreamError("invalid_upstream_data")
        cursor = (paging or {}).get("next_cursor")
        if cursor is not None and not isinstance(cursor, str):
            raise UpstreamError("invalid_upstream_data")
        if not cursor:
            return
    if cursor:
        raise UpstreamError("page_limit_reached")


def _store_id():
    shops = []
    for page in _pages("/stores", max_pages=20):
        shops.extend(page["items"])
    if len(shops) != 1:
        # Deliberately avoid auto-selecting when more than one store exists.
        raise UpstreamError("expected_exactly_one_store")
    store_id = shops[0].get("id")
    if not store_id:
        raise UpstreamError("store_id_missing")
    return urllib.parse.quote(str(store_id), safe="")


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _safe_text(value):
    text = "" if value is None else str(value)
    # Neutralize formula injection in exported spreadsheet CSV text fields.
    if text.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def _response(body, code=200):
    response = jsonify(body)
    response.status_code = code
    response.headers["Cache-Control"] = "no-store"
    return response


def _safe_run(fn):
    denied = _authorize()
    if denied is not None:
        return denied
    try:
        return _response(fn())
    except UpstreamError as exc:
        return _response({"error": exc.kind, "upstream_status": exc.status}, 502)
    except (KeyError, TypeError, ValueError):
        return _response({"error": "invalid_upstream_data"}, 502)


@app.get("/")
@app.get("/health")
def health():
    ready = bool(os.getenv("EVOTOR_TOKEN") and os.getenv("NEXUS_STOCK_ADMIN_KEY"))
    return _response({
        "service": "nexus-stock-readonly",
        "version": "0.3",
        "status": "ready" if ready else "needs_configuration",
        "writes_enabled": False,
    })


@app.get("/api/stores")
def stores():
    def read():
        budget = _catalog_deadline.set(time.monotonic() + _evotor_settings().sync_timeout)
        try:
            shops = []
            for page in _pages("/stores", max_pages=20):
                shops.extend({"id": s.get("id"), "name": s.get("name")} for s in page["items"])
            return {"stores": shops}
        finally:
            _catalog_deadline.reset(budget)
    return _safe_run(read)


def _catalog_scope():
    admin = os.environ["NEXUS_STOCK_ADMIN_KEY"].encode()
    token = os.environ["EVOTOR_TOKEN"].encode()
    digest = hmac.new(admin, API_BASE.encode() + b"\0" + token, "sha256").hexdigest()
    return "nexus-stock:catalog:v1:" + digest


def _refresh_catalog(cache, scope):
    version = time.time_ns() * 2
    store = None
    budget = _catalog_deadline.set(time.monotonic() + _evotor_settings().sync_timeout)
    try:
        store = _store_id()
        latest = cache.load(scope)
        if latest and latest["store"] != store:
            # Immediately stop serving a snapshot from a previously resolved store.
            cache.save(scope, version, {"store": store, "synced_at": None, "error": None})
        items = []
        seen_ids = set()
        pages = 0
        for page in _pages("/stores/" + store + "/products"):
            pages += 1
            for item in page["items"]:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
                    raise UpstreamError("invalid_upstream_data")
                if item["id"] in seen_ids:
                    raise UpstreamError("duplicate_product_id")
                seen_ids.add(item["id"])
                items.append(item)
        _remaining_catalog_time()
    except (UpstreamError, KeyError, ValueError, TypeError) as exc:
        if not isinstance(exc, UpstreamError):
            exc = UpstreamError("invalid_upstream_data")
        latest = cache.load(scope)
        ambiguous = (
            exc.kind in {"expected_exactly_one_store", "store_id_missing"}
            or exc.status in {401, 403}
        )
        if ambiguous:
            cache.save(scope, version + 1, {"store": None, "synced_at": None, "error": exc.kind})
        elif _has_catalog(latest) and (store is None or latest["store"] == store):
            cache.mark_stale(scope, latest, exc.kind)
            return cache.load(scope)
        raise exc from None
    finally:
        _catalog_deadline.reset(budget)

    snapshot = {
        "store": store, "synced_at": datetime.now(timezone.utc).isoformat(),
        "items": items, "pages": pages, "error": None,
    }
    cache.save(scope, version + 1, snapshot)
    return cache.load(scope)


def _has_catalog(snapshot):
    return snapshot is not None and snapshot["synced_at"] is not None


def _analyze_catalog(snapshot):
    """Compute the existing audit from a complete catalogue snapshot."""
    count = missing_cost = zero_cost = negative_stock = 0
    zero_sale_price = below_cost = both = missing_code = missing_name = 0
    unknown_quantity = 0
    issue_examples = []
    negative_examples = []
    zero_cost_examples = []
    names = Counter()
    for item in snapshot["items"]:
        count += 1
        name = str(item.get("name") or "").strip()
        if not name:
            missing_name += 1
        if not str(item.get("code") or "").strip():
            missing_code += 1
        if name:
            names[name.casefold()] += 1
        price = _number(item.get("price"))
        cost = _number(item.get("cost_price"))
        qty = _number(item.get("quantity"))
        reasons = []
        if cost is None:
            missing_cost += 1
        elif cost == 0:
            zero_cost += 1
            reasons.append("zero_cost_price")
        if qty is None:
            unknown_quantity += 1
        elif qty < 0:
            negative_stock += 1
            reasons.append("negative_stock")
            negative_examples.append({
                "name": name[:160], "code": item.get("code"),
                "quantity": str(qty),
                "measure_name": str(item.get("measure_name") or "")[:40],
            })
        if price is not None and price <= 0:
            zero_sale_price += 1
            reasons.append("nonpositive_sale_price")
        if price is not None and cost is not None and price > 0 and cost > price:
            below_cost += 1
            reasons.append("sale_price_below_purchase_price")
        if cost == 0 and qty is not None and qty < 0:
            both += 1
        if cost == 0 and len(zero_cost_examples) < 25:
            zero_cost_examples.append({"name": name[:160], "code": item.get("code")})
        if reasons and len(issue_examples) < 30:
            issue_examples.append({
                "name": name[:120], "code": item.get("code"),
                "issues": reasons,
            })
    negative_examples.sort(key=lambda x: Decimal(x["quantity"]))
    return {
        "store_count": 1, "total_products": count, "pages_loaded": snapshot["pages"],
        "last_synced_at": snapshot["synced_at"], "stale": bool(snapshot["error"]),
        "zero_cost_price_count": zero_cost,
        "missing_cost_price_count": missing_cost,
        "negative_stock_count": negative_stock,
        "nonpositive_sale_price_count": zero_sale_price,
        "extra_items_with_same_name": sum(n - 1 for n in names.values() if n > 1),
        "negative_and_zero_cost_count": both,
        "below_cost_price_count": below_cost,
        "missing_code_count": missing_code,
        "missing_name_count": missing_name,
        "unknown_quantity_count": unknown_quantity,
        "negative_examples": negative_examples[:30],
        "zero_cost_examples": zero_cost_examples,
        "issue_examples": issue_examples,
        "warning": "Repeated names are not proof of duplicate products. Check units before adjustments.",
        "mode": "read_only",
    }


def _sync_lock_path(cache):
    return cache.path + ".sync-lock"


def _run_catalog_sync(connection, cache, scope):
    error = None
    try:
        snapshot = _refresh_catalog(cache, scope)
        if not _has_catalog(snapshot):
            raise UpstreamError("catalog_snapshot_unavailable")
        error = snapshot["error"]
        return snapshot
    except UpstreamError as exc:
        error = exc.kind
        raise
    except CatalogCacheError:
        error = "catalog_cache_unavailable"
        raise UpstreamError(error) from None
    except Exception:
        error = "catalog_sync_failed"
        app.logger.error("catalog_sync category=unexpected_failure")
        raise UpstreamError(error) from None
    finally:
        try:
            catalog_sync.finish(connection, scope, error)
        except catalog_sync.SyncStateError:
            app.logger.warning("catalog_sync category=status_write_failed")


def _background_catalog_sync(connection, cache, scope):
    try:
        _run_catalog_sync(connection, cache, scope)
    except UpstreamError as exc:
        app.logger.warning("catalog_sync category=%s status=%s", exc.kind, exc.status)


def _start_catalog_sync(cache, scope):
    connection = catalog_sync.try_acquire(_sync_lock_path(cache))
    if connection is None:
        return
    try:
        threading.Thread(
            target=_background_catalog_sync, args=(connection, CatalogCache(), scope),
            name="nexus-catalog-sync", daemon=True,
        ).start()
    except (RuntimeError, CatalogCacheError):
        catalog_sync.finish(connection, scope, "catalog_sync_start_failed")
        raise catalog_sync.SyncStateError("catalog_sync_start_failed") from None


@app.get("/api/catalog/summary")
def catalog_summary():
    """Preserve synchronous refresh for API clients when no sync is in progress."""
    denied = _authorize()
    if denied is not None:
        return denied
    try:
        cache = CatalogCache()
        scope = _catalog_scope()
        connection = catalog_sync.try_acquire(_sync_lock_path(cache))
        if connection is None:
            snapshot = cache.load(scope)
            if not _has_catalog(snapshot):
                return _response({"refreshing": True}, 202)
            return _response({**_analyze_catalog(snapshot), "storage": cache.status(), "refreshing": True})
        snapshot = _run_catalog_sync(connection, cache, scope)
        return _response({**_analyze_catalog(snapshot), "storage": cache.status(), "refreshing": False})
    except UpstreamError as exc:
        return _response({"error": exc.kind, "upstream_status": exc.status}, 502)
    except (CatalogCacheError, catalog_sync.SyncStateError):
        return _response({"error": "catalog_cache_unavailable"}, 503)


@app.get("/api/catalog/export.csv")
def catalog_export():
    """Build a verified CSV before sending an attachment to the client."""
    denied = _authorize()
    if denied is not None:
        return denied

    expected = request.args.get("expected_count")
    if expected is not None:
        if len(expected) > 10 or not expected.isascii() or not expected.isdecimal():
            return _response({"error": "invalid_expected_count"}, 400)
        expected = int(expected)

    text_columns = ("id", "name", "code", "article_number", "type", "measure_name")
    number_columns = ("price", "cost_price", "quantity")
    try:
        cache = CatalogCache()
        snapshot = cache.load(_catalog_scope())
    except CatalogCacheError:
        return _response({"error": "catalog_cache_unavailable"}, 503)
    if not _has_catalog(snapshot):
        return _response({"error": "catalog_snapshot_unavailable"}, 503)

    count = len(snapshot["items"])
    if count == 0 and snapshot["error"]:
        return _response({"error": "catalog_snapshot_unavailable"}, 503)
    requested_snapshot = request.args.get("snapshot")
    if (expected is not None and count != expected) or (
        requested_snapshot is not None and requested_snapshot != snapshot["synced_at"]
    ):
        return _response({
            "error": "catalog_count_mismatch",
            "expected_count": expected,
            "actual_count": count,
            "message": "Каталог изменился. Обновите панель и повторите выгрузку.",
        }, 409)

    with io.StringIO(newline="") as output:
        writer = csv.writer(output)
        writer.writerow(text_columns + number_columns)
        for item in snapshot["items"]:
            writer.writerow(
                [_safe_text(item.get(key)) for key in text_columns]
                + [item.get(key) for key in number_columns]
            )
        csv_bytes = output.getvalue().encode("utf-8-sig")

    response = Response(csv_bytes, content_type="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = 'attachment; filename="nexus_stock_evotor.csv"'
    response.headers["X-Catalog-Row-Count"] = str(count)
    response.headers["X-Catalog-Synced-At"] = snapshot["synced_at"]
    response.headers["X-Catalog-Stale"] = str(bool(snapshot["error"])).lower()
    response.headers["X-Catalog-Redis"] = cache.redis_status
    response.headers["X-Catalog-SQLite"] = cache.sqlite_status
    response.headers["X-Catalog-Storage"] = cache.source
    return response


# The dashboard uses the existing secret; no password or Evotor token is written to logs.
_DASHBOARD_TEMPLATE = '''<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
{% if refreshing %}<meta http-equiv="refresh" content="5;url={{ url_for('dashboard', poll=1) }}">{% endif %}
<title>{{ title }} | Nexus Stock</title><style>
:root{color-scheme:light;--ink:#142034;--muted:#62708a;--paper:#f5f6fb;--line:#e4e8f0;--violet:#7345e3;--orange:#ff8d33}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:15px/1.55 system-ui,-apple-system,"Segoe UI",Arial,sans-serif}
a{color:inherit;text-decoration:none}button,.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:42px;background:var(--violet);border:0;border-radius:11px;padding:10px 16px;color:white;font:600 14px system-ui;cursor:pointer}
.btn.alt{color:var(--ink);border:1px solid var(--line);background:white}.btn:focus-visible,button:focus-visible,a:focus-visible,input:focus-visible{outline:3px solid var(--orange);outline-offset:3px}
header{background:#111c32;color:white;padding:20px max(20px,calc((100vw - 1180px)/2));display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap}
.brand{font-size:22px;font-weight:800;letter-spacing:-.5px}.brand b{color:#ff9a45}.eyebrow{font-size:11px;letter-spacing:2px;text-transform:uppercase;color:#b3bbce}
.shell{max-width:1180px;margin:0 auto;padding:32px 20px 70px}.top{display:flex;align-items:end;justify-content:space-between;gap:16px;flex-wrap:wrap;margin-bottom:25px}
h1{font-size:clamp(25px,4vw,38px);line-height:1.16;margin:5px 0}h2{font-size:19px;margin:0 0 12px}p{margin:6px 0;color:var(--muted)}.actions{display:flex;gap:10px;flex-wrap:wrap}
.status{display:inline-block;color:#287a58;background:#e3f8ec;border:1px solid #c0ebd2;border-radius:30px;padding:5px 11px;font-size:12px;font-weight:700}
.cards{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px}.card,.panel{border:1px solid var(--line);background:white;box-shadow:0 6px 25px rgba(24,36,68,.035);border-radius:16px;padding:22px}
.num{font-size:38px;font-weight:800;letter-spacing:-1.5px;line-height:1.25}.bad{color:#d44050}.warn{color:#c27418}.label{font-size:13px;color:var(--muted)}.sub{font-size:12px;color:#8893a6}
.grid2{display:grid;grid-template-columns:1.4fr 1fr;gap:16px;margin-top:18px}.bar{background:#eef0f6;border-radius:30px;height:13px;overflow:hidden;margin:4px 0 15px}.fill{height:100%;background:linear-gradient(90deg,#ff9a45,#ef615f)}.fill.violet{background:linear-gradient(90deg,#ab8eff,#7345e3)}
.metric{display:flex;justify-content:space-between;font-size:13px;color:#48536b;gap:8px}.note{font-size:13px;line-height:1.5;color:#65708b}
.tablebox{overflow:auto;border:1px solid var(--line);border-radius:12px}table{border-collapse:collapse;width:100%;min-width:440px;font-size:13px}th{text-align:left;background:#f5f6fb;color:#66718a;font-weight:650}th,td{padding:11px 14px;border-bottom:1px solid var(--line)}tr:last-child td{border-bottom:0}td:first-child{max-width:420px;overflow-wrap:anywhere}td:nth-child(2){white-space:nowrap}td:last-child{text-align:right;font-variant-numeric:tabular-nums}
.small{font-size:12px;color:#8992a5}.foot{font-size:13px;color:#7c879a;margin-top:26px}.login{max-width:450px;margin:9vh auto}.login .panel{padding:32px}.login label{display:block;margin-top:18px;margin-bottom:6px;font-weight:600}.login input{width:100%;min-height:47px;border:1px solid #cbd2df;border-radius:10px;padding:10px 12px;font:16px system-ui}.login button{width:100%;margin-top:16px}.error{background:#fff1f0;color:#a92926;border:1px solid #ffd1c9;border-radius:10px;padding:10px 12px;margin-top:16px}
@media(max-width:850px){.cards{grid-template-columns:repeat(2,minmax(0,1fr))}.grid2{grid-template-columns:1fr}}
@media(max-width:510px){.shell{padding:22px 12px 45px}.cards{gap:10px}.card,.panel{padding:15px}.num{font-size:29px}header{padding:17px}.actions{width:100%}.actions .btn{flex:1}.label{font-size:12px}}
</style></head>
<body>
<header><div><div class="eyebrow">Нос к носу · учёт товаров</div><div class="brand">NEXUS <b>STOCK</b></div></div><div class="status">● Только чтение · Эвотор</div></header>
{% if login %}
<main class="shell login"><div class="panel"><h1>Вход в Nexus Stock</h1><p>Введите административный ключ из Render. Он передаётся только по HTTPS и не сохраняется в браузерном хранилище.</p>
{% if error %}<div role="alert" class="error">{{ error }}</div>{% endif %}
<form method="post" action="{{ url_for('dashboard_login') }}"><label for="pass">Административный ключ</label><input type="password" id="pass" name="key" autocomplete="off" required autofocus><button type="submit">Войти в панель</button></form>
<p class="small">Ключ: Render → nexus-stock-evotor → Environment → NEXUS_STOCK_ADMIN_KEY</p></div></main>
{% else %}
<main class="shell">
<div class="top"><div><div class="eyebrow">Складская аналитика</div><h1>Обзор каталога</h1><p>{% if data %}Последняя успешная синхронизация · {{ synced_at }} МСК · {{ data.pages_loaded }} стр.{% else %}Нет успешно синхронизированного каталога{% endif %}</p></div>
<div class="actions"><a class="btn alt" href="{{ url_for('dashboard', refresh=1) }}">↻ Обновить</a>{% if data and (data.total_products or not data.stale) %}<a class="btn" href="{{ url_for('catalog_export', expected_count=data.total_products, snapshot=data.last_synced_at) }}">↓ Скачать CSV</a>{% endif %}<form method="post" action="{{ url_for('dashboard_logout') }}"><button class="btn alt" type="submit">Выйти</button></form></div></div>
{% if refreshing %}<p role="status">Каталог обновляется. Последний полный снимок доступен, если он уже получен.</p>{% endif %}
{% if storage %}
<p class="small">Redis: {{ storage_labels[storage.redis] }} · SQLite: {{ storage_labels[storage.sqlite] }}{% if storage.source %} · Снимок: {{ 'Redis' if storage.source == 'redis' else 'SQLite' }}{% endif %}</p>
{% if storage.redis == 'unavailable' or storage.sqlite == 'unavailable' %}
<div role="status" class="error">Одно из хранилищ каталога недоступно. Используется доступная копия, если она есть.</div>
{% endif %}
{% endif %}
{% if error %}<div role="alert" class="error">{{ error }}</div>{% endif %}
{% if data %}
<section class="cards" aria-label="Ключевые показатели">
<div class="card"><div class="label">Всего товаров</div><div class="num">{{ data.total_products }}</div><div class="sub">{{ data.pages_loaded }} страницы API</div></div>
<div class="card"><div class="label">Отрицательные остатки</div><div class="num bad">{{ data.negative_stock_count }}</div><div class="sub">Учётные остатки ниже нуля</div></div>
<div class="card"><div class="label">Нулевая закупка</div><div class="num warn">{{ data.zero_cost_price_count }}</div><div class="sub">Цена закупки = 0</div></div>
<div class="card"><div class="label">Обе проблемы</div><div class="num">{{ data.negative_and_zero_cost_count }}</div><div class="sub">Требуют сверки первыми</div></div>
</section>
<div class="grid2"><section class="panel"><h2>Качество учёта</h2>
{% set total = data.total_products if data.total_products else 1 %}
<div class="metric"><span>Отрицательные остатки</span><strong>{{ data.negative_stock_count }} / {{ data.total_products }}</strong></div><div class="bar"><div class="fill" style="width:{{ (100 * data.negative_stock_count / total) | round(1) }}%"></div></div>
<div class="metric"><span>Нулевая закупочная цена</span><strong>{{ data.zero_cost_price_count }} / {{ data.total_products }}</strong></div><div class="bar"><div class="fill violet" style="width:{{ (100 * data.zero_cost_price_count / total) | round(1) }}%"></div></div>
<p class="note">Показатели могут пересекаться. Отрицательный учётный остаток не доказывает фактическую недостачу. Перед исправлениями нужно сверить единицы измерения, приходные накладные и продажи.</p></section>
<section class="panel"><h2>Другие проверки</h2>
<div class="metric"><span>Дополнительные строки с одинаковым названием</span><strong>{{ data.extra_items_with_same_name }}</strong></div><hr style="border:0;border-top:1px solid var(--line);margin:13px 0">
<div class="metric"><span>Продажная цена ниже закупочной</span><strong>{{ data.below_cost_price_count }}</strong></div><hr style="border:0;border-top:1px solid var(--line);margin:13px 0">
<div class="metric"><span>Товары без кода</span><strong>{{ data.missing_code_count }}</strong></div><hr style="border:0;border-top:1px solid var(--line);margin:13px 0">
<div class="metric"><span>Нулевая / отрицательная цена продажи</span><strong>{{ data.nonpositive_sale_price_count }}</strong></div><hr style="border:0;border-top:1px solid var(--line);margin:13px 0">
<div class="metric"><span>Закупочная цена отсутствует</span><strong>{{ data.missing_cost_price_count }}</strong></div>
</section></div>
<div class="grid2">
<section class="panel"><h2>Наибольшие отрицательные остатки</h2><p class="note">Первые {{ data.negative_examples|length }} позиций, отсортированы по значению остатка. Сравнивай товары только с одинаковыми единицами измерения.</p>
<div class="tablebox"><table><thead><tr><th>Товар</th><th>Код</th><th>Остаток</th></tr></thead><tbody>
{% for item in data.negative_examples %}<tr><td>{{ item.name or 'Без названия' }}</td><td>{{ item.code or '—' }}</td><td class="bad">{{ item.quantity }} {{ item.measure_name }}</td></tr>{% else %}<tr><td colspan="3">Отрицательных остатков нет</td></tr>{% endfor %}
</tbody></table></div></section>
<section class="panel"><h2>Примеры нулевой закупки</h2><p class="note">Первые {{ data.zero_cost_examples|length }} позиций, для которых стоимость закупки в API равна нулю.</p>
<div class="tablebox"><table><thead><tr><th>Товар</th><th>Код</th><th>Статус</th></tr></thead><tbody>
{% for item in data.zero_cost_examples %}<tr><td>{{ item.name or 'Без названия' }}</td><td>{{ item.code or '—' }}</td><td class="warn">0 ₽</td></tr>{% else %}<tr><td colspan="3">Нет таких товаров</td></tr>{% endfor %}
</tbody></table></div></section></div>
{% endif %}
<div class="foot">Nexus Stock 0.3 · Доступ только на чтение · Каталог Эвотора доступен только для чтения · CSV формируется из последней синхронизации</div>
</main>{% endif %}
</body></html>'''


def _is_logged_in():
    return session.get("nexus_stock_logged_in") is True


@app.route("/login", methods=["GET", "POST"])
def dashboard_login():
    if request.method == "GET" and _is_logged_in():
        return redirect(url_for("dashboard"))
    error = None
    if request.method == "POST":
        expected = os.getenv("NEXUS_STOCK_ADMIN_KEY", "")
        supplied = request.form.get("key", "")
        if expected and secure_equal(supplied, expected):
            session.clear()
            session["nexus_stock_logged_in"] = True
            session.permanent = True
            return redirect(url_for("dashboard"))
        error = "Неверный ключ. Проверьте NEXUS_STOCK_ADMIN_KEY в Render."
    return render_template_string(_DASHBOARD_TEMPLATE, title="Вход", login=True, error=error)


@app.post("/logout")
def dashboard_logout():
    session.clear()
    return redirect(url_for("dashboard_login"))


@app.get("/dashboard")
def dashboard():
    if not _is_logged_in():
        return redirect(url_for("dashboard_login"))
    denied = _authorize()
    if denied is not None:
        return denied
    snapshot = None
    error = None
    cache = None
    refreshing = False
    try:
        cache = CatalogCache()
        scope = _catalog_scope()
        refreshing, failure = catalog_sync.status(_sync_lock_path(cache), scope)
        snapshot = cache.load(scope)
        if not refreshing and (
            request.args.get("refresh") == "1"
            or (not _has_catalog(snapshot) and not failure and request.args.get("poll") != "1")
        ):
            _start_catalog_sync(cache, scope)
            refreshing = True
        if _has_catalog(snapshot) and snapshot["error"]:
            error = "Не удалось обновить каталог. Показаны устаревшие данные. Код: " + snapshot["error"]
        elif failure and not refreshing:
            error = "Не удалось обновить каталог. Код: " + failure
    except (CatalogCacheError, catalog_sync.SyncStateError):
        error = "Хранилище каталога или состояние синхронизации временно недоступно."

    audit = synced_at = None
    if _has_catalog(snapshot):
        audit = _analyze_catalog(snapshot)
        synced_at = datetime.fromisoformat(snapshot["synced_at"]).astimezone(
            timezone(timedelta(hours=3))
        ).strftime("%d.%m.%Y %H:%M:%S")
    return render_template_string(
        _DASHBOARD_TEMPLATE,
        title="Склад", login=False, data=audit, synced_at=synced_at, error=error, refreshing=refreshing,
        storage=cache.status() if cache else {"redis": "configuration_error", "sqlite": "unchecked", "source": None},
        storage_labels={
            "available": "доступен", "unavailable": "недоступен", "disabled": "отключён",
            "unchecked": "не проверен", "configuration_error": "ошибка конфигурации",
        },
    )


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
