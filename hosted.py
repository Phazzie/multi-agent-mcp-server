"""
Public deployment of Trio Hub (e.g. on a Hugging Face Space), protected by a secret key.

The key is never stored here: only its SHA-256 fingerprint, read from the
TRIO_TOKEN_SHA256 env var or the token.sha256 file. Clients send the key in
any one of these ways:
  - URL path:      https://HOST/k/<KEY>/mcp     (works in every client, incl. claude.ai connectors)
  - query string:  https://HOST/mcp?key=<KEY>
  - header:        Authorization: Bearer <KEY>

Keys (see docs/studio-brain/CONTRACTS.md, seam 1):
  - the master key (TRIO_TOKEN_SHA256 / token.sha256) may act as any agent name;
  - app keys, listed in TRIO_APP_KEYS as "name=sha256hex,name2=sha256hex", act as
    that one name only, so one app can't post as another.

Routes: /health, /k/<KEY>/mcp (MCP), /k/<KEY>/brief (newest daily brief, plain text),
        POST /k/<KEY>/checkin (one check-in as JSON, for scripts and agent runners).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
from urllib.parse import parse_qs

HERE = Path(__file__).resolve().parent
if "TRIO_DB" not in os.environ:
    if os.environ.get("VERCEL"):
        os.environ["TRIO_DB"] = "/tmp/hub.db"  # only writable dir on Vercel; set DATABASE_URL for real storage
    elif os.access("/data", os.W_OK):
        os.environ["TRIO_DB"] = "/data/hub.db"
    else:
        os.environ["TRIO_DB"] = str(HERE / "hub.db")

from server import CALLER, PG, CheckinError, ToolError, latest_brief, mcp, record_checkin  # noqa: E402  (TRIO_DB must be set first)

_hash_file = HERE / "token.sha256"
TOKEN_SHA256 = (os.environ.get("TRIO_TOKEN_SHA256") or (_hash_file.read_text() if _hash_file.exists() else "")).strip().lower()
if not TOKEN_SHA256:
    raise SystemExit("Set TRIO_TOKEN_SHA256 (or token.sha256) to the sha256 hex digest of your secret key.")


def _parse_app_keys(raw: str) -> dict[str, str]:
    """'muse=abc..,cursor=def..' -> {sha256hex: name}. Bad entries stop startup loudly."""
    out: dict[str, str] = {}
    for part in filter(None, (p.strip() for p in raw.split(","))):
        name, sep, digest = part.partition("=")
        name, digest = name.strip().lower(), digest.strip().lower()
        if not sep or not name or len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise SystemExit(f"TRIO_APP_KEYS entry is not name=sha256hex: {part[:20]}...")
        if not all(ch in "abcdefghijklmnopqrstuvwxyz0123456789-" for ch in name):
            raise SystemExit(f"TRIO_APP_KEYS name must be a-z, 0-9 or '-': {name[:20]}")
        if digest in out:
            raise SystemExit(f"TRIO_APP_KEYS gives {out[digest]} and {name} the same key; each app needs its own.")
        if digest == TOKEN_SHA256:
            raise SystemExit(f"TRIO_APP_KEYS gives {name} the master key; app keys must differ from it.")
        out[digest] = name
    return out


APP_KEYS = _parse_app_keys(os.environ.get("TRIO_APP_KEYS", ""))



async def inner(scope, receive, send):
    """Serve one MCP request with a fresh stateless handler.

    Serverless hosts (Vercel) may not run ASGI lifespan events, and the MCP
    session manager can only be started once, so build and start one per request.
    """
    sub = mcp.streamable_http_app(host="0.0.0.0", stateless_http=True, json_response=True)
    async with sub.router.lifespan_context(sub):
        await sub(scope, receive, send)


def _caller(key: str | None) -> str | None:
    """Return '*' for the master key, the app's name for an app key, or None for no/wrong key."""
    if not key:
        return None
    digest = hashlib.sha256(key.encode()).hexdigest()
    if hmac.compare_digest(digest, TOKEN_SHA256):
        return "*"
    for known, name in APP_KEYS.items():
        if hmac.compare_digest(digest, known):
            return name
    return None


async def _send_text(send, status: int, text: str):
    body = text.encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"text/plain; charset=utf-8"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


async def _send_json(send, status: int, obj: dict):
    body = json.dumps(obj).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


async def _read_body(receive, limit: int = 64_000) -> bytes | None:
    body = b""
    while True:
        msg = await receive()
        body += msg.get("body", b"")
        if len(body) > limit:
            return None
        if not msg.get("more_body"):
            return body


CHECKIN_FIELDS = {"agent", "state", "summary", "project", "proof", "needs_trizzy", "task_id", "stage", "details"}


async def _checkin_route(scope, receive, send):
    """POST /checkin: the same check-in as the MCP tool, for callers that only speak HTTP (contract seam 2)."""
    if scope.get("method") != "POST":
        return await _send_json(send, 405, {"ok": False, "error": "Use POST with a JSON body."})
    raw = await _read_body(receive)
    if raw is None:
        return await _send_json(send, 413, {"ok": False, "error": "Body too large (64 KB max)."})
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        return await _send_json(send, 400, {"ok": False, "error": "Body is not JSON."})
    if not isinstance(data, dict):
        return await _send_json(send, 400, {"ok": False, "error": "Body must be a JSON object."})
    unknown = sorted(set(data) - CHECKIN_FIELDS)
    if unknown:
        return await _send_json(send, 400, {"ok": False, "error": f"Unknown fields: {', '.join(unknown)}. Put extras in details."})
    try:
        result = record_checkin(**data)
    except CheckinError as e:
        return await _send_json(send, 400, {"ok": False, "error": str(e)})
    except ToolError as e:  # an app key trying to check in as another app, or a missing name
        code = 403 if "belongs to" in str(e) else 400
        return await _send_json(send, code, {"ok": False, "error": str(e)})
    return await _send_json(send, 200, {"ok": True, **result})


async def app(scope, receive, send):
    if scope["type"] == "lifespan":  # nothing to start up; MCP handlers are per request
        while True:
            msg = await receive()
            if msg["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif msg["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    if scope["type"] != "http":
        return

    path = scope.get("path", "/")
    if path in ("/", "/health"):
        store = "postgres" if PG else ("sqlite (TEMPORARY on serverless!)" if os.environ.get("VERCEL") else "sqlite")
        return await _send_text(send, 200, f"Trio Hub is running. Storage: {store}. MCP endpoint: /k/<KEY>/mcp\n")

    key = None
    if path.startswith("/k/"):
        parts = path.split("/", 3)  # ['', 'k', KEY, rest]
        key = parts[2] if len(parts) > 2 else None
        path = "/" + (parts[3] if len(parts) > 3 else "")
        scope = dict(scope, path=path, raw_path=path.encode())
    if key is None:
        auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode()
        if auth.lower().startswith("bearer "):
            key = auth[7:].strip()
    if key is None:
        key = (parse_qs(scope.get("query_string", b"").decode()).get("key") or [None])[0]

    caller = _caller(key)
    if caller is None:
        return await _send_text(send, 401, "Missing or wrong key.\n")
    if path.rstrip("/") == "/brief":
        b = latest_brief()
        return await _send_text(send, 200, f"{b[0]}\n\n{b[1]}\n" if b else "No brief yet.\n")
    if path.rstrip("/") == "/mcp":
        scope = dict(scope, path="/mcp", raw_path=b"/mcp")
    token = CALLER.set(caller)
    try:
        if path.rstrip("/") == "/checkin":
            return await _checkin_route(scope, receive, send)
        return await inner(scope, receive, send)
    finally:
        CALLER.reset(token)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "7860")), proxy_headers=True, forwarded_allow_ips="*", access_log=False)
