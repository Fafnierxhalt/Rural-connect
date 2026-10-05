"""Connection between the Flask website and the Node payments & logistics API.

Both services share rural_connect.db. The website calls the API for payment and
logistics work (shipments, status changes) and falls back to doing that work
itself when the API is not running, so the site never stops working.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.request

NODE_API_URL = os.environ.get("NODE_API_URL", "http://127.0.0.1:4000").rstrip("/")
STATUS_MAX_AGE = 3.0  # seconds a health check result is reused

# Where outside clients (curl, a mobile app) reach the API. On Render only the website's port is
# public, so the website forwards /logistics-api/* to the API (see app.py).
_RENDER_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
PUBLIC_API_URL = os.environ.get("PUBLIC_API_URL") or (f"{_RENDER_URL}/logistics-api" if _RENDER_URL else NODE_API_URL)

# Talk to the local API directly, even if the machine has an HTTP proxy configured.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_lock = threading.Lock()
_cache = {"at": 0.0, "status": None}


class Unavailable(Exception):
    """The API is offline, unreachable, or not attached to the shared database."""


def _request(method, path, payload=None, timeout=3.0, client="web"):
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(NODE_API_URL + path, data=body, method=method)
    req.add_header("Accept", "application/json")
    req.add_header("X-RuralConnect-Client", client)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _opener.open(req, timeout=timeout) as res:
            return res.status, json.loads(res.read() or b"{}")
    except urllib.error.HTTPError as err:
        if err.code >= 500:
            raise Unavailable(f"API error {err.code}") from err
        try:
            data = json.loads(err.read() or b"{}")
        except ValueError:
            data = {}
        return err.code, data
    except (urllib.error.URLError, OSError, ValueError) as err:
        raise Unavailable(str(err)) from err


def status(db_path, fresh=False):
    """Health of the API, cached for a few seconds. Never raises."""
    now = time.monotonic()
    with _lock:
        cached = _cache["status"]
        if cached and not fresh and now - _cache["at"] < STATUS_MAX_AGE:
            return cached

    started = time.perf_counter()
    try:
        code, body = _request("GET", "/api/health", timeout=0.8)
        api_db = (body.get("database") or {}).get("path")
        result = {
            "online": code == 200,
            "latency_ms": round((time.perf_counter() - started) * 1000),
            "shared_db": bool(api_db) and os.path.realpath(api_db) == os.path.realpath(db_path),
            "api_db": api_db,
            "version": body.get("version"),
            "uptime_s": body.get("uptimeSeconds"),
        }
    except Unavailable:
        result = {"online": False, "latency_ms": None, "shared_db": None, "api_db": None,
                  "version": None, "uptime_s": None}

    result["url"] = NODE_API_URL
    result["connected"] = bool(result["online"] and result["shared_db"])
    result["checked_at"] = time.strftime("%H:%M:%S")
    with _lock:
        _cache.update(at=time.monotonic(), status=result)
    return result


def forward(method, path, body, headers):
    """Pass an outside client's request straight through to the API. Returns (status, headers, body)."""
    req = urllib.request.Request(NODE_API_URL + path, data=body or None, method=method, headers=headers)
    try:
        with _opener.open(req, timeout=10) as res:
            return res.status, res.headers, res.read()
    except urllib.error.HTTPError as err:
        return err.code, err.headers, err.read()
    except (urllib.error.URLError, OSError) as err:
        raise Unavailable(str(err)) from err


def call(method, path, payload=None, *, db_path, client="web"):
    """Run one request against the API on behalf of `client`.

    Returns (status_code, json_body). Raises Unavailable when the API cannot be
    used, so the caller can fall back to handling the request locally.
    """
    if not status(db_path)["connected"]:
        raise Unavailable("API offline or using a different database")
    try:
        return _request(method, path, payload, client=client)
    except Unavailable:
        status(db_path, fresh=True)
        raise
