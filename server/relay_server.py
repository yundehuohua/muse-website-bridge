"""HTTP/SSE/Long-Poll Relay Server for muse-website-bridge.

Pure Python 3.10+ stdlib server designed to run on an Oracle Cloud VPS
(ARM64 or AMD64) alongside a personal blog, behind Nginx or Caddy.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.cookies
import json
import mimetypes
import os
import queue
import re
import secrets
import signal
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from server import SERVER_VERSION
from server.storage import (
    IdempotencyConflictError,
    PairCodeError,
    RelayStorage,
    StorageError,
    safe_compare,
)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
COOKIE_NAME = "mwb_session"
SAFE_INLINE_IMAGES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"}
)
BRIDGE_ONLINE_WINDOW_SECS = 75
SSE_TICKET_TTL_SECS = 30
MAX_SSE_PER_SESSION = 5
MAX_SSE_GLOBAL = 64
REQUEST_SOCKET_TIMEOUT = 35.0
STREAM_CHUNK_SIZE = 65536
_REDACT_QS_RE = re.compile(r"(\S+\s+[^\s?]+)\?[^\s]+(\s+HTTP/)")


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(val: str) -> bytes:
    pad = "=" * (-len(val) % 4)
    return base64.urlsafe_b64decode((val + pad).encode("ascii"))


def normalize_base_path(raw: str) -> str:
    s = (raw or "").strip()
    if not s or s == "/":
        return ""
    if not s.startswith("/"):
        s = "/" + s
    return s.rstrip("/")


def _write_initial_credentials_file(data_dir: str, generated: Dict[str, Optional[str]]) -> Optional[str]:
    lines = []
    if generated.get("owner_password"):
        lines.append(f"OWNER_PASSWORD={generated['owner_password']}")
    if generated.get("bridge_token"):
        lines.append(f"BRIDGE_TOKEN={generated['bridge_token']}")
    if not lines:
        return None
    cred_path = os.path.join(os.path.abspath(data_dir), "initial-credentials.txt")
    content = (
        "# Generated once on first boot. Delete this file after saving your credentials.\n"
        + "\n".join(lines)
        + "\n"
    ).encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(cred_path, flags, 0o600)
    try:
        os.write(fd, content)
        try:
            os.fsync(fd)
        except OSError:
            pass
    finally:
        os.close(fd)
    if os.name == "posix":
        try:
            os.chmod(cred_path, 0o600)
        except OSError:
            pass
    return cred_path


class RateLimiter:
    """Thread-safe in-memory sliding-window rate limiter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: Dict[str, List[float]] = {}
        self._last_prune = time.monotonic()

    def allow(self, key: str, limit: int, window_secs: float) -> bool:
        now = time.monotonic()
        cutoff = now - window_secs
        with self._lock:
            if now - self._last_prune > 300:
                self._prune(now - 3600)
                self._last_prune = now
            bucket = [t for t in self._hits.get(key, []) if t > cutoff]
            if len(bucket) >= limit:
                self._hits[key] = bucket
                return False
            bucket.append(now)
            self._hits[key] = bucket
            return True

    def _prune(self, oldest_allowed: float) -> None:
        stale = [
            k for k, v in self._hits.items() if not v or v[-1] < oldest_allowed
        ]
        for k in stale:
            self._hits.pop(k, None)


class EventHub:
    """Coordinates long-poll wakeups, single-use SSE tickets, and bounded SSE fan-out."""

    def __init__(
        self,
        max_sse_global: int = MAX_SSE_GLOBAL,
        max_sse_per_session: int = MAX_SSE_PER_SESSION,
    ) -> None:
        self._poll_cond = threading.Condition()
        self._closed = False
        self._sse_lock = threading.Lock()
        self._session_subs: Dict[str, Set[queue.Queue]] = {}
        self._owner_subs: Set[queue.Queue] = set()
        self._all_subs: Set[queue.Queue] = set()
        self._max_sse_global = max(1, int(max_sse_global))
        self._max_sse_per_session = max(1, int(max_sse_per_session))
        self._tickets: Dict[str, Dict[str, Any]] = {}

    def close(self) -> None:
        with self._poll_cond:
            self._closed = True
            self._poll_cond.notify_all()
        with self._sse_lock:
            for q in list(self._all_subs):
                self._try_put(q, None)

    @property
    def closed(self) -> bool:
        return self._closed

    def issue_sse_ticket(
        self,
        auth: Dict[str, Any],
        session_id: Optional[str],
        ttl_secs: int = SSE_TICKET_TTL_SECS,
    ) -> str:
        """Issue a short-lived, single-use, session-scoped opaque SSE ticket."""
        now = time.monotonic()
        ticket = f"sse_{secrets.token_urlsafe(24)}"
        with self._sse_lock:
            # Prune expired tickets
            expired = [k for k, v in self._tickets.items() if v["exp"] <= now]
            for k in expired:
                self._tickets.pop(k, None)
            if len(self._tickets) > 1000:
                oldest = sorted(self._tickets.items(), key=lambda kv: kv[1]["exp"])[:200]
                for k, _ in oldest:
                    self._tickets.pop(k, None)
            self._tickets[ticket] = {
                "auth": dict(auth),
                "session_id": session_id,
                "exp": now + max(5, min(int(ttl_secs), 120)),
            }
        return ticket

    def consume_sse_ticket(self, ticket: str, session_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not ticket:
            return None
        now = time.monotonic()
        with self._sse_lock:
            entry = self._tickets.pop(ticket, None)
        if entry is None or entry["exp"] <= now:
            return None
        if entry["session_id"] and session_id and entry["session_id"] != session_id:
            return None
        return entry["auth"]

    def notify_inbound(self) -> None:
        with self._poll_cond:
            self._poll_cond.notify_all()

    def wait_for_inbound(
        self,
        storage: RelayStorage,
        cursor: int,
        timeout: float,
        limit: int = 50,
    ) -> Tuple[List[Dict[str, Any]], int]:
        timeout = max(0.0, min(float(timeout), 30.0))
        deadline = time.monotonic() + timeout
        while True:
            msgs, max_seq = storage.fetch_inbound_since(cursor, limit=limit)
            if msgs or self._closed:
                return msgs, max_seq
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return [], cursor
            with self._poll_cond:
                if self._closed:
                    return [], cursor
                msgs, max_seq = storage.fetch_inbound_since(cursor, limit=limit)
                if msgs:
                    return msgs, max_seq
                self._poll_cond.wait(timeout=min(remaining, 1.0))

    def subscribe_sse(
        self, session_id: Optional[str], is_owner: bool
    ) -> Optional[Tuple[queue.Queue, Callable[[], None]]]:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._sse_lock:
            if len(self._all_subs) >= self._max_sse_global:
                return None
            if session_id and len(self._session_subs.get(session_id, ())) >= self._max_sse_per_session:
                return None
            self._all_subs.add(q)
            if session_id:
                self._session_subs.setdefault(session_id, set()).add(q)
            if is_owner:
                self._owner_subs.add(q)

        def unsubscribe() -> None:
            with self._sse_lock:
                self._all_subs.discard(q)
                if session_id and session_id in self._session_subs:
                    self._session_subs[session_id].discard(q)
                    if not self._session_subs[session_id]:
                        self._session_subs.pop(session_id, None)
                if is_owner:
                    self._owner_subs.discard(q)

        return q, unsubscribe

    @staticmethod
    def _try_put(q: queue.Queue, item: Any) -> None:
        try:
            q.put_nowait(item)
        except queue.Full:
            # Drop oldest item and signal resync if overflowing
            try:
                q.get_nowait()
                q.put_nowait(("resync", {"reason": "queue_overflow"}))
            except Exception:
                pass

    def publish_sse(
        self,
        event: str,
        payload: Dict[str, Any],
        session_id: Optional[str] = None,
        broadcast_owners: bool = False,
        broadcast_all: bool = False,
    ) -> None:
        item = (event, payload)
        targets: Set[queue.Queue] = set()
        with self._sse_lock:
            if broadcast_all:
                targets.update(self._all_subs)
            else:
                if session_id and session_id in self._session_subs:
                    targets.update(self._session_subs[session_id])
                if broadcast_owners:
                    targets.update(self._owner_subs)
        for q in targets:
            self._try_put(q, item)


class RelayApp:
    """Shared application state attached to the HTTP server."""

    def __init__(
        self,
        storage: RelayStorage,
        base_path: str = "",
        allowed_origins: Optional[List[str]] = None,
        max_upload_bytes: int = 20 * 1024 * 1024,
        visitor_rate_limit: int = 20,
        visitor_allow_uploads: bool = False,
        trusted_proxies: Optional[List[str]] = None,
        max_concurrent: int = 64,
    ) -> None:
        self.storage = storage
        self.base_path = normalize_base_path(base_path)
        cleaned_origins: Set[str] = set()
        for raw_o in allowed_origins or []:
            o = raw_o.strip().rstrip("/")
            if not o:
                continue
            if o == "*":
                raise ValueError("Wildcard '*' is forbidden in ALLOWED_ORIGINS")
            parsed = urllib.parse.urlsplit(o)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError(f"Invalid origin in ALLOWED_ORIGINS: {o}")
            cleaned_origins.add(f"{parsed.scheme}://{parsed.netloc}")
        self.allowed_origins = cleaned_origins
        self.max_upload_bytes = max(64 * 1024, int(max_upload_bytes))
        self.visitor_rate_limit = max(1, int(visitor_rate_limit))
        self.visitor_allow_uploads = bool(visitor_allow_uploads)
        self.trusted_proxies = {
            p.strip()
            for p in (trusted_proxies if trusted_proxies is not None else ["127.0.0.1", "::1"])
            if p.strip()
        }
        self.hub = EventHub()
        self.limiter = RateLimiter()
        self.conn_sem = threading.BoundedSemaphore(max(8, int(max_concurrent)))
        self._last_online_broadcast = False
        self._status_lock = threading.Lock()
        self._last_orphan_prune = time.monotonic()

    def cookie_secret(self) -> bytes:
        return (self.storage.get_config("cookie_secret", "") or "").encode("utf-8")

    def sign_web_session(
        self,
        role: str,
        user_id: str,
        session_id: Optional[str] = None,
        ttl_secs: int = 86400 * 30,
    ) -> str:
        payload: Dict[str, Any] = {
            "role": role,
            "user_id": user_id,
            "sid": session_id or "",
            "exp": int(time.time()) + ttl_secs,
            "nonce": secrets.token_hex(12),
        }
        if role == "owner":
            payload["gen"] = self.storage.get_owner_session_gen()
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        encoded = _b64url_encode(raw)
        sig = hmac.new(self.cookie_secret(), encoded.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{encoded}.{sig}"

    def verify_web_session(self, token: str) -> Optional[Dict[str, Any]]:
        if not token or "." not in token:
            return None
        encoded, sig = token.rsplit(".", 1)
        try:
            expected = hmac.new(
                self.cookie_secret(), encoded.encode("ascii"), hashlib.sha256
            ).hexdigest()
        except UnicodeEncodeError:
            return None
        if not safe_compare(sig, expected):
            return None
        try:
            payload = json.loads(_b64url_decode(encoded).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        role = payload.get("role")
        if role not in ("owner", "visitor"):
            return None
        nonce = str(payload.get("nonce") or "")
        if nonce and self.storage.is_nonce_revoked(nonce):
            return None
        if role == "owner":
            if int(payload.get("gen", 0)) != self.storage.get_owner_session_gen():
                return None
        payload["_sig"] = sig
        return payload

    def csrf_token_for(self, sig: str) -> str:
        return hmac.new(
            self.cookie_secret(), f"csrf:{sig}".encode("utf-8"), hashlib.sha256
        ).hexdigest()[:32]

    def bridge_is_online(self) -> bool:
        last = self.storage.get_bridge_last_seen()
        return last > 0 and (int(time.time()) - last) <= BRIDGE_ONLINE_WINDOW_SECS

    def note_bridge_activity(self) -> None:
        ts = self.storage.touch_bridge_last_seen()
        with self._status_lock:
            was_online = self._last_online_broadcast
            self._last_online_broadcast = True
        if not was_online:
            self.hub.publish_sse(
                "bridge_status",
                {"online": True, "bridge_last_seen": ts},
                broadcast_all=True,
            )
        # Opportunistically clean up abandoned uploads at most once every 30 min
        now_m = time.monotonic()
        if now_m - self._last_orphan_prune > 1800:
            self._last_orphan_prune = now_m
            try:
                self.storage.prune_orphan_media(max_age_secs=3600)
            except Exception:
                pass

    def sync_offline_status_if_needed(self) -> bool:
        online = self.bridge_is_online()
        if not online:
            with self._status_lock:
                if self._last_online_broadcast:
                    self._last_online_broadcast = False
        return online


def _parse_range_header(range_header: str, total_size: int) -> Optional[Tuple[int, int]]:
    if not range_header or not range_header.startswith("bytes="):
        return None
    spec = range_header[6:].strip()
    if "," in spec or "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    try:
        if start_s == "":
            suffix = int(end_s)
            if suffix <= 0:
                return None
            start = max(0, total_size - suffix)
            end = total_size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else total_size - 1
    except ValueError:
        return None
    if start < 0 or end < start or start >= total_size:
        return None
    return start, min(end, total_size - 1)


class RelayHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], app: RelayApp) -> None:
        self.app = app
        super().__init__(server_address, RelayRequestHandler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.app.conn_sem.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: 33\r\n"
                    b"Connection: close\r\n\r\n"
                    b'{"ok":false,"error":"server_busy"}'
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.app.conn_sem.release()

    def server_close(self) -> None:
        self.app.hub.close()
        super().server_close()


class RelayRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: RelayHTTPServer

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(REQUEST_SOCKET_TIMEOUT)

    def log_message(self, fmt: str, *args: Any) -> None:
        if os.environ.get("MUSE_SERVER_QUIET") == "1":
            return
        msg = fmt % args
        msg = _REDACT_QS_RE.sub(r"\1?[redacted]\2", msg)
        sys.stderr.write(
            "[%s] %s - %s\n"
            % (time.strftime("%Y-%m-%d %H:%M:%S"), self._client_ip(), msg)
        )

    @property
    def app(self) -> RelayApp:
        return self.server.app

    def _peer_ip(self) -> str:
        return self.client_address[0] if self.client_address else "unknown"

    def _from_trusted_proxy(self) -> bool:
        return self._peer_ip() in self.app.trusted_proxies

    def _client_ip(self) -> str:
        if self._from_trusted_proxy():
            # Use rightmost X-Forwarded-For or X-Real-IP written by the trusted proxy
            xri = (self.headers.get("X-Real-IP") or "").strip()
            if xri:
                return xri
            xff = (self.headers.get("X-Forwarded-For") or "").strip()
            if xff:
                parts = [p.strip() for p in xff.split(",") if p.strip()]
                if parts:
                    return parts[-1]
        return self._peer_ip()

    def _is_https(self) -> bool:
        if self._from_trusted_proxy():
            proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
            if proto == "https":
                return True
        return False

    def _self_origin(self) -> str:
        host = (self.headers.get("Host") or "").strip()
        if not host:
            return ""
        scheme = "https" if self._is_https() else "http"
        return f"{scheme}://{host}"

    def _request_origin(self) -> str:
        return (self.headers.get("Origin") or "").strip().rstrip("/")

    def _is_same_origin_request(self) -> bool:
        origin = self._request_origin()
        if not origin:
            return True
        self_orig = self._self_origin()
        return bool(self_orig and origin == self_orig)

    def _is_cross_origin_allowed_route(self, route: str) -> bool:
        # Owner admin and owner login are strictly same-origin only (never exposed to cross-origin blog JS)
        if route.startswith("/api/web/admin/") or route in ("/api/web/login", "/api/web/logout"):
            return False
        if route.startswith("/api/web/") or route == "/widget.js":
            return True
        return False

    def _cors_origin(self, route: str) -> Optional[str]:
        origin = self._request_origin()
        if not origin:
            return None
        self_orig = self._self_origin()
        if self_orig and origin == self_orig:
            return origin
        if self._is_cross_origin_allowed_route(route) and origin in self.app.allowed_origins:
            return origin
        return None

    def _current_route(self) -> str:
        parsed = urllib.parse.urlsplit(self.path)
        return self._strip_base_path(parsed.path)

    def _send_common_headers(self, route: Optional[str] = None) -> None:
        r = route if route is not None else self._current_route()
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        origin = self._cors_origin(r)
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")

    def _send_json(
        self,
        data: Dict[str, Any],
        status: int = 200,
        extra_headers: Optional[List[Tuple[str, str]]] = None,
        close: bool = False,
    ) -> None:
        if close:
            self.close_connection = True
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_common_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        if close:
            self.send_header("Connection", "close")
        for k, v in extra_headers or []:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_bytes(
        self,
        raw: bytes,
        content_type: str,
        status: int = 200,
        extra_headers: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        self.send_response(status)
        self._send_common_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        for k, v in extra_headers or []:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self, max_bytes: int = 256 * 1024) -> Optional[bytes]:
        if self.headers.get("Transfer-Encoding"):
            self._send_json(
                {"ok": False, "error": "transfer_encoding_not_supported"},
                501,
                close=True,
            )
            return None
        cl_hdr = self.headers.get("Content-Length")
        if cl_hdr is None:
            return b""
        try:
            length = int(cl_hdr)
        except ValueError:
            self._send_json({"ok": False, "error": "invalid_content_length"}, 400, close=True)
            return None
        if length < 0:
            self._send_json({"ok": False, "error": "invalid_content_length"}, 400, close=True)
            return None
        if length > max_bytes:
            self._send_json(
                {"ok": False, "error": "payload_too_large", "max_bytes": max_bytes},
                413,
                close=True,
            )
            return None
        if length == 0:
            return b""
        chunks: List[bytes] = []
        remaining = length
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(STREAM_CHUNK_SIZE, remaining))
                if not chunk:
                    self._send_json({"ok": False, "error": "incomplete_body"}, 400, close=True)
                    return None
                chunks.append(chunk)
                remaining -= len(chunk)
        except socket.timeout:
            self._send_json({"ok": False, "error": "request_timeout"}, 408, close=True)
            return None
        return b"".join(chunks)

    def _read_json(self, max_bytes: int = 256 * 1024) -> Optional[Dict[str, Any]]:
        raw = self._read_body(max_bytes=max_bytes)
        if raw is None:
            return None
        if not raw:
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json({"ok": False, "error": "invalid_json"}, 400, close=True)
            return None
        if not isinstance(obj, dict):
            self._send_json({"ok": False, "error": "json_object_required"}, 400, close=True)
            return None
        return obj

    def _strip_base_path(self, path: str) -> str:
        bp = self.app.base_path
        if bp and (path == bp or path.startswith(bp + "/")):
            stripped = path[len(bp):]
            return stripped or "/"
        return path

    def _extract_web_auth(self) -> Tuple[Optional[Dict[str, Any]], str]:
        """Returns (auth_payload, source) where source is 'header' or 'cookie'."""
        hdr_tok = (self.headers.get("X-Web-Session") or "").strip()
        if hdr_tok:
            auth = self.app.verify_web_session(hdr_tok)
            if auth is not None:
                return auth, "header"
        cookie_hdr = self.headers.get("Cookie") or ""
        if cookie_hdr:
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(cookie_hdr)
            except Exception:
                return None, ""
            morsel = jar.get(COOKIE_NAME)
            if morsel is not None:
                auth = self.app.verify_web_session(morsel.value)
                if auth is not None:
                    return auth, "cookie"
        return None, ""

    def _require_web_auth(
        self,
        require_owner: bool = False,
        check_csrf: bool = False,
        same_origin_only: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if same_origin_only and not self._is_same_origin_request():
            self._send_json({"ok": False, "error": "cross_origin_forbidden"}, 403, close=True)
            return None
        auth, src = self._extract_web_auth()
        if auth is None:
            self._send_json({"ok": False, "error": "unauthorized"}, 401, close=True)
            return None
        # Owner sessions cannot be exercised cross-origin (protects owner chats/admin from host blog JS)
        if auth["role"] == "owner" and not self._is_same_origin_request():
            self._send_json({"ok": False, "error": "cross_origin_owner_forbidden"}, 403, close=True)
            return None
        if require_owner and auth["role"] != "owner":
            self._send_json({"ok": False, "error": "forbidden"}, 403, close=True)
            return None
        if check_csrf and src == "cookie":
            sent = (self.headers.get("X-CSRF-Token") or "").strip()
            expected = self.app.csrf_token_for(auth["_sig"])
            if not sent or not safe_compare(sent, expected):
                self._send_json({"ok": False, "error": "csrf_failed"}, 403, close=True)
                return None
        return auth

    def _require_bridge_auth(self) -> bool:
        auth = (self.headers.get("Authorization") or "").strip()
        if not auth.startswith("Bearer "):
            self._send_json({"ok": False, "error": "unauthorized"}, 401, close=True)
            return False
        token = auth[7:].strip()
        if not self.app.storage.verify_bridge_token(token):
            self._send_json({"ok": False, "error": "unauthorized"}, 401, close=True)
            return False
        return True

    def _session_cookie_header(self, token: str, clear: bool = False) -> Tuple[str, str]:
        path = self.app.base_path or "/"
        is_https = self._is_https()
        if clear:
            val = f"{COOKIE_NAME}=; Path={path}; HttpOnly; SameSite=Lax; Max-Age=0"
        else:
            val = f"{COOKIE_NAME}={token}; Path={path}; HttpOnly; SameSite=Lax; Max-Age={86400 * 30}"
        if is_https:
            val += "; Secure"
        return ("Set-Cookie", val)

    def _can_read_session(self, auth: Dict[str, Any], sess: Dict[str, Any]) -> bool:
        if auth["role"] == "owner":
            return True
        return (
            sess["role"] == "visitor"
            and sess["user_id"] == auth["user_id"]
            and (not auth.get("sid") or sess["id"] == auth["sid"])
        )

    def _can_write_session(self, auth: Dict[str, Any], sess: Dict[str, Any]) -> bool:
        """Write access strictly requires matching role and user_id (owner cannot post into visitor sessions)."""
        if sess["role"] != auth["role"] or sess["user_id"] != auth["user_id"]:
            return False
        if auth["role"] == "visitor" and auth.get("sid") and sess["id"] != auth["sid"]:
            return False
        return True

    # --- HTTP Verbs ---

    def do_OPTIONS(self) -> None:
        route = self._current_route()
        self.send_response(204)
        self._send_common_headers(route)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, X-CSRF-Token, X-Web-Session, X-Filename, X-Session-Id, X-SHA256",
        )
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        route = self._strip_base_path(parsed.path)
        query = urllib.parse.parse_qs(parsed.query)

        if route == "/healthz":
            self._send_json({"ok": True, "version": SERVER_VERSION})
            return

        if route == "/api/bridge/v1/health":
            self._handle_bridge_health()
            return
        if route.startswith("/api/bridge/v1/media/"):
            media_id = route[len("/api/bridge/v1/media/"):].strip("/")
            self._handle_bridge_media_get(media_id)
            return

        if route == "/api/web/config":
            self._handle_web_config()
            return
        if route == "/api/web/sessions":
            self._handle_web_sessions_list(query)
            return
        if route == "/api/web/messages":
            self._handle_web_messages_list(query)
            return
        if route == "/api/web/events":
            self._handle_web_sse(query)
            return
        if route.startswith("/api/web/media/"):
            media_id = route[len("/api/web/media/"):].strip("/")
            self._handle_web_media_get(media_id)
            return
        if route == "/api/web/admin/status":
            self._handle_admin_status()
            return

        # Static frontend & embeddable widget
        if route in ("/", "/index.html"):
            self._serve_index()
            return
        if route == "/widget.js":
            self._serve_widget_js()
            return
        if route in ("/app.js", "/style.css"):
            self._serve_static_file(route.lstrip("/"))
            return

        self._send_json({"ok": False, "error": "not_found"}, 404)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        route = self._strip_base_path(parsed.path)

        # Bridge API
        if route == "/api/bridge/v1/pair":
            self._handle_bridge_pair()
            return
        if route == "/api/bridge/v1/poll":
            self._handle_bridge_poll()
            return
        if route == "/api/bridge/v1/commit":
            self._handle_bridge_commit()
            return
        if route == "/api/bridge/v1/send":
            self._handle_bridge_send(proactive=False)
            return
        if route == "/api/bridge/v1/proactive":
            self._handle_bridge_send(proactive=True)
            return
        if route == "/api/bridge/v1/typing":
            self._handle_bridge_typing()
            return
        if route == "/api/bridge/v1/media/upload":
            self._handle_bridge_media_upload()
            return

        # Web API
        if route == "/api/web/login":
            self._handle_web_login()
            return
        if route == "/api/web/logout":
            self._handle_web_logout()
            return
        if route == "/api/web/visitor/session":
            self._handle_web_visitor_session()
            return
        if route == "/api/web/sse-ticket":
            self._handle_web_sse_ticket()
            return
        if route == "/api/web/sessions":
            self._handle_web_sessions_create()
            return
        if route == "/api/web/messages":
            self._handle_web_messages_create()
            return
        if route == "/api/web/media/upload":
            self._handle_web_media_upload()
            return
        if route == "/api/web/admin/pair-code":
            self._handle_admin_pair_code()
            return
        if route == "/api/web/admin/settings":
            self._handle_admin_settings()
            return

        self._send_json({"ok": False, "error": "not_found"}, 404, close=True)

    # --- Bridge API Handlers ---

    def _handle_bridge_pair(self) -> None:
        ip = self._client_ip()
        if not self.app.limiter.allow(f"pair:{ip}", limit=10, window_secs=300):
            self._send_json({"ok": False, "error": "rate_limited"}, 429, close=True)
            return
        body = self._read_json()
        if body is None:
            return
        code = str(body.get("pair_code") or "")
        try:
            token, cursor = self.app.storage.redeem_pair_code(code)
        except PairCodeError as exc:
            status = 410 if str(exc) == "pair_code_expired" else 401
            self._send_json({"ok": False, "error": str(exc)}, status)
            return
        self.app.note_bridge_activity()
        self._send_json(
            {
                "ok": True,
                "bridge_token": token,
                "server_version": SERVER_VERSION,
                "bridge_cursor": cursor,
            }
        )

    def _handle_bridge_health(self) -> None:
        if not self._require_bridge_auth():
            return
        self.app.note_bridge_activity()
        self._send_json(
            {
                "ok": True,
                "server_version": SERVER_VERSION,
                "server_time": int(time.time()),
                "bridge_cursor": self.app.storage.get_bridge_cursor(),
                "pending_inbound": self.app.storage.count_pending_inbound(),
                "visitor_enabled": self.app.storage.get_config_bool("visitor_enabled", False),
            }
        )

    def _handle_bridge_poll(self) -> None:
        if not self._require_bridge_auth():
            return
        body = self._read_json()
        if body is None:
            return
        try:
            cursor = max(0, int(body.get("cursor", 0)))
            timeout = max(0.0, min(float(body.get("timeout", 25)), 30.0))
            limit = max(1, min(int(body.get("limit", 50)), 50))
        except (TypeError, ValueError):
            self._send_json({"ok": False, "error": "invalid_poll_params"}, 400)
            return
        self.app.note_bridge_activity()
        msgs, max_seq = self.app.hub.wait_for_inbound(
            self.app.storage, cursor=cursor, timeout=timeout, limit=limit
        )
        self.app.note_bridge_activity()
        self._send_json(
            {
                "ok": True,
                "cursor": max(cursor, max_seq),
                "server_time": int(time.time()),
                "msgs": msgs,
            }
        )

    def _handle_bridge_commit(self) -> None:
        if not self._require_bridge_auth():
            return
        body = self._read_json()
        if body is None:
            return
        try:
            cursor = max(0, int(body.get("cursor", 0)))
        except (TypeError, ValueError):
            self._send_json({"ok": False, "error": "invalid_cursor"}, 400)
            return
        new_cur = self.app.storage.commit_bridge_cursor(cursor)
        self.app.note_bridge_activity()
        self._send_json({"ok": True, "cursor": new_cur})

    def _handle_bridge_send(self, proactive: bool) -> None:
        if not self._require_bridge_auth():
            return
        body = self._read_json(max_bytes=512 * 1024)
        if body is None:
            return
        to_user_id = str(body.get("to_user_id") or "").strip() or (
            self.app.storage.get_config("owner_user_id", "owner") or "owner"
        )
        session_id = body.get("session_id")
        session_id = str(session_id).strip() if session_id else None
        kind = str(body.get("kind") or "text").strip()
        text = str(body.get("text") or "")
        reply_to_id = body.get("reply_to_id")
        reply_to_id = str(reply_to_id).strip() if reply_to_id else None
        media_id = body.get("media_id")
        media_id = str(media_id).strip() if media_id else None
        idempotency_key = body.get("idempotency_key")
        idempotency_key = str(idempotency_key).strip() if idempotency_key else None

        if kind == "text" and not text.strip():
            self._send_json({"ok": False, "error": "empty_text"}, 400)
            return
        if kind in ("image", "file") and not media_id:
            self._send_json({"ok": False, "error": "media_id_required"}, 400)
            return

        try:
            msg, duplicate = self.app.storage.insert_outbound_message(
                to_user_id=to_user_id,
                session_id=session_id,
                kind=kind,
                text=text,
                reply_to_id=reply_to_id,
                media_id=media_id,
                idempotency_key=idempotency_key,
                proactive=proactive,
            )
        except IdempotencyConflictError:
            self._send_json({"ok": False, "error": "idempotency_key_conflict"}, 409)
            return
        except StorageError as exc:
            err = str(exc)
            if err == "session_not_found":
                code = 404
            elif err in ("session_user_mismatch", "forbidden_media"):
                code = 403
            else:
                code = 400
            self._send_json({"ok": False, "error": err}, code)
            return

        self.app.note_bridge_activity()
        if not duplicate:
            self.app.hub.publish_sse(
                "message",
                msg,
                session_id=msg["session_id"],
                broadcast_owners=True,
            )
            self.app.hub.publish_sse(
                "typing",
                {"session_id": msg["session_id"], "status": "stop"},
                session_id=msg["session_id"],
            )
        self._send_json(
            {
                "ok": True,
                "message_id": msg["message_id"],
                "session_id": msg["session_id"],
                "duplicate": duplicate,
                "created_at": msg["created_at"],
            }
        )

    def _handle_bridge_typing(self) -> None:
        if not self._require_bridge_auth():
            return
        body = self._read_json()
        if body is None:
            return
        status = str(body.get("status") or "start").strip().lower()
        if status not in ("start", "stop"):
            self._send_json({"ok": False, "error": "invalid_typing_status"}, 400)
            return
        session_id = str(body.get("session_id") or "").strip()
        if not session_id:
            uid = str(body.get("user_id") or "").strip() or None
            sess = self.app.storage.get_or_create_default_owner_session(uid)
            session_id = sess["id"]
        self.app.note_bridge_activity()
        self.app.hub.publish_sse(
            "typing",
            {"session_id": session_id, "status": status, "ts": int(time.time())},
            session_id=session_id,
            broadcast_owners=False,
        )
        self._send_json({"ok": True})

    def _handle_bridge_media_upload(self) -> None:
        if not self._require_bridge_auth():
            return
        raw = self._read_body(max_bytes=self.app.max_upload_bytes)
        if raw is None:
            return
        if not raw:
            self._send_json({"ok": False, "error": "empty_file"}, 400)
            return
        filename = urllib.parse.unquote(self.headers.get("X-Filename") or "file.bin")
        ctype = self.headers.get("Content-Type") or "application/octet-stream"
        sid = (self.headers.get("X-Session-Id") or "").strip() or None
        expected_sha = (self.headers.get("X-SHA256") or "").strip() or None
        try:
            meta = self.app.storage.save_media(
                content=raw,
                filename=filename,
                content_type=ctype,
                uploader_role="assistant",
                session_id=sid,
                expected_sha256=expected_sha,
            )
        except StorageError as exc:
            err = str(exc)
            code = 507 if err == "media_quota_exceeded" else (404 if err == "session_not_found" else 400)
            self._send_json({"ok": False, "error": err}, code)
            return
        self.app.note_bridge_activity()
        self._send_json({"ok": True, **meta})

    def _handle_bridge_media_get(self, media_id: str) -> None:
        if not self._require_bridge_auth():
            return
        meta = self.app.storage.get_media(media_id)
        if meta is None or not os.path.isfile(meta["abs_path"]):
            self._send_json({"ok": False, "error": "not_found"}, 404)
            return
        self._serve_media_file(meta, allow_inline=False)

    # --- Web & Widget API Handlers ---

    def _handle_web_config(self) -> None:
        auth, _ = self._extract_web_auth()
        # Never expose owner auth or CSRF token to cross-origin requests
        if auth and auth["role"] == "owner" and not self._is_same_origin_request():
            auth = None
        csrf = self.app.csrf_token_for(auth["_sig"]) if auth else ""
        self._send_json(
            {
                "ok": True,
                "server_version": SERVER_VERSION,
                "base_path": self.app.base_path,
                "site_title": self.app.storage.get_config("site_title", "Muse Blog Chat"),
                "bot_name": self.app.storage.get_config("bot_name", "Muse"),
                "welcome_message": self.app.storage.get_config("welcome_message", ""),
                "visitor_enabled": self.app.storage.get_config_bool("visitor_enabled", False),
                "visitor_invite_required": bool(
                    self.app.storage.get_config("visitor_invite_code", "")
                ),
                "visitor_allow_uploads": self.app.visitor_allow_uploads,
                "same_origin": self._is_same_origin_request(),
                "authenticated": auth is not None,
                "role": auth["role"] if auth else None,
                "user_id": auth["user_id"] if auth else None,
                "session_id": auth.get("sid") if auth else None,
                "csrf_token": csrf,
                "bridge_online": self.app.bridge_is_online(),
                "bridge_last_seen": self.app.storage.get_bridge_last_seen(),
                "max_upload_bytes": self.app.max_upload_bytes,
            }
        )

    def _handle_web_login(self) -> None:
        if not self._is_same_origin_request():
            self._send_json({"ok": False, "error": "cross_origin_forbidden"}, 403, close=True)
            return
        ip = self._client_ip()
        if not self.app.limiter.allow(f"login:{ip}", limit=12, window_secs=300):
            self._send_json({"ok": False, "error": "too_many_attempts"}, 429, close=True)
            return
        body = self._read_json()
        if body is None:
            return
        password = str(body.get("password") or "")
        if not self.app.storage.verify_owner_password(password):
            self._send_json({"ok": False, "error": "invalid_password"}, 401)
            return
        owner_uid = self.app.storage.get_config("owner_user_id", "owner") or "owner"
        default_sess = self.app.storage.get_or_create_default_owner_session(owner_uid)
        token = self.app.sign_web_session(role="owner", user_id=owner_uid)
        sig = token.rsplit(".", 1)[1]
        csrf = self.app.csrf_token_for(sig)
        self._send_json(
            {
                "ok": True,
                "role": "owner",
                "user_id": owner_uid,
                "default_session_id": default_sess["id"],
                "csrf_token": csrf,
            },
            extra_headers=[self._session_cookie_header(token)],
        )

    def _handle_web_logout(self) -> None:
        if not self._is_same_origin_request():
            self._send_json({"ok": False, "error": "cross_origin_forbidden"}, 403, close=True)
            return
        auth, src = self._extract_web_auth()
        if auth is not None:
            if src == "cookie":
                sent = (self.headers.get("X-CSRF-Token") or "").strip()
                expected = self.app.csrf_token_for(auth["_sig"])
                if not sent or not safe_compare(sent, expected):
                    self._send_json({"ok": False, "error": "csrf_failed"}, 403, close=True)
                    return
            body = self._read_json() or {}
            if auth["role"] == "owner" and body.get("all") is True:
                self.app.storage.bump_owner_session_gen()
            else:
                self.app.storage.revoke_session_nonce(
                    str(auth.get("nonce") or ""), int(auth.get("exp") or time.time() + 3600)
                )
        self._send_json(
            {"ok": True},
            extra_headers=[self._session_cookie_header("", clear=True)],
        )

    def _handle_web_visitor_session(self) -> None:
        if not self.app.storage.get_config_bool("visitor_enabled", False):
            self._send_json({"ok": False, "error": "visitor_mode_disabled"}, 403, close=True)
            return
        ip = self._client_ip()
        if not self.app.limiter.allow(f"v_sess:{ip}", limit=10, window_secs=300):
            self._send_json({"ok": False, "error": "rate_limited"}, 429, close=True)
            return
        body = self._read_json()
        if body is None:
            return
        required_code = (self.app.storage.get_config("visitor_invite_code", "") or "").strip()
        if required_code:
            given = str(body.get("invite_code") or "").strip()
            if not safe_compare(given, required_code):
                self._send_json({"ok": False, "error": "invalid_invite_code"}, 403)
                return
        nickname = str(body.get("nickname") or "").strip()[:30]
        visitor_uid = f"visitor_{secrets.token_hex(6)}"
        title = f"访客 {nickname}" if nickname else f"访客 {visitor_uid[-4:]}"
        sess = self.app.storage.create_session(
            user_id=visitor_uid, role="visitor", title=title, last_ip=ip
        )
        token = self.app.sign_web_session(
            role="visitor", user_id=visitor_uid, session_id=sess["id"], ttl_secs=86400 * 7
        )
        sig = token.rsplit(".", 1)[1]
        csrf = self.app.csrf_token_for(sig)
        extra = [self._session_cookie_header(token)] if self._is_same_origin_request() else []
        self._send_json(
            {
                "ok": True,
                "role": "visitor",
                "user_id": visitor_uid,
                "session": sess,
                "csrf_token": csrf,
                "web_session_token": token,
            },
            extra_headers=extra,
        )

    def _handle_web_sse_ticket(self) -> None:
        auth = self._require_web_auth(check_csrf=True)
        if auth is None:
            return
        body = self._read_json()
        if body is None:
            return
        sid = str(body.get("session_id") or auth.get("sid") or "").strip() or None
        if sid:
            sess = self.app.storage.get_session(sid)
            if sess is None or not self._can_read_session(auth, sess):
                self._send_json({"ok": False, "error": "forbidden"}, 403)
                return
        ticket = self.app.hub.issue_sse_ticket(auth=auth, session_id=sid)
        self._send_json({"ok": True, "ticket": ticket, "ttl_seconds": SSE_TICKET_TTL_SECS})

    def _handle_web_sessions_list(self, query: Dict[str, List[str]]) -> None:
        auth = self._require_web_auth()
        if auth is None:
            return
        include_visitors = (
            auth["role"] == "owner"
            and (query.get("include_visitors", ["0"])[0] in ("1", "true"))
        )
        sessions = self.app.storage.list_sessions(
            user_id=auth["user_id"],
            role=auth["role"],
            include_visitors=include_visitors,
        )
        if auth["role"] == "owner" and not sessions:
            sessions = [self.app.storage.get_or_create_default_owner_session(auth["user_id"])]
        self._send_json({"ok": True, "sessions": sessions})

    def _handle_web_sessions_create(self) -> None:
        auth = self._require_web_auth(require_owner=True, check_csrf=True, same_origin_only=True)
        if auth is None:
            return
        body = self._read_json()
        if body is None:
            return
        title = str(body.get("title") or "").strip() or "新对话"
        sess = self.app.storage.create_session(
            user_id=auth["user_id"],
            role="owner",
            title=title,
            last_ip=self._client_ip(),
        )
        self._send_json({"ok": True, "session": sess}, 201)

    def _handle_web_messages_list(self, query: Dict[str, List[str]]) -> None:
        auth = self._require_web_auth()
        if auth is None:
            return
        sid = (query.get("session_id", [""])[0] or "").strip()
        if not sid:
            self._send_json({"ok": False, "error": "session_id_required"}, 400)
            return
        sess = self.app.storage.get_session(sid)
        if sess is None:
            self._send_json({"ok": False, "error": "session_not_found"}, 404)
            return
        if not self._can_read_session(auth, sess):
            self._send_json({"ok": False, "error": "forbidden"}, 403)
            return
        try:
            after = int(query.get("after", ["0"])[0] or "0")
            limit = int(query.get("limit", ["100"])[0] or "100")
        except ValueError:
            self._send_json({"ok": False, "error": "invalid_query"}, 400)
            return
        msgs = self.app.storage.list_messages(sid, after_seq=after, limit=limit)
        self._send_json({"ok": True, "session": sess, "messages": msgs})

    def _handle_web_messages_create(self) -> None:
        auth = self._require_web_auth(check_csrf=True)
        if auth is None:
            return
        if auth["role"] == "visitor":
            if not self.app.storage.get_config_bool("visitor_enabled", False):
                self._send_json({"ok": False, "error": "visitor_mode_disabled"}, 403, close=True)
                return
            ip = self._client_ip()
            if not self.app.limiter.allow(
                f"v_msg:{ip}", limit=self.app.visitor_rate_limit, window_secs=60
            ):
                self._send_json({"ok": False, "error": "rate_limited"}, 429, close=True)
                return
        body = self._read_json(max_bytes=128 * 1024)
        if body is None:
            return
        sid = str(body.get("session_id") or auth.get("sid") or "").strip()
        if not sid and auth["role"] == "owner":
            sid = self.app.storage.get_or_create_default_owner_session(auth["user_id"])["id"]
        sess = self.app.storage.get_session(sid)
        if sess is None:
            self._send_json({"ok": False, "error": "session_not_found"}, 404)
            return
        if not self._can_write_session(auth, sess):
            self._send_json({"ok": False, "error": "read_only_session"}, 403)
            return

        text = str(body.get("text") or "").strip()
        media_id = str(body.get("media_id") or "").strip() or None
        reply_to_id = str(body.get("reply_to_id") or "").strip() or None
        page_context = body.get("page_context")
        if not text and not media_id:
            self._send_json({"ok": False, "error": "empty_message"}, 400)
            return
        if len(text) > 16000:
            self._send_json({"ok": False, "error": "text_too_long"}, 400)
            return

        kind = "text"
        if media_id:
            meta = self.app.storage.get_media(media_id)
            if meta is None or meta["session_id"] != sid or meta["uploader_role"] != auth["role"]:
                self._send_json({"ok": False, "error": "forbidden_media"}, 403)
                return
            kind = "image" if meta["content_type"] in SAFE_INLINE_IMAGES else "file"

        try:
            msg = self.app.storage.insert_inbound_message(
                session_id=sid,
                sender_id=auth["user_id"],
                sender_role=auth["role"],
                text=text,
                kind=kind,
                reply_to_id=reply_to_id,
                page_context=page_context if isinstance(page_context, dict) else None,
                media_id=media_id,
            )
        except StorageError as exc:
            err = str(exc)
            code = 403 if err in ("session_user_mismatch", "forbidden_media") else 400
            self._send_json({"ok": False, "error": err}, code)
            return

        self.app.hub.notify_inbound()
        self.app.hub.publish_sse("message", msg, session_id=sid, broadcast_owners=True)
        self._send_json({"ok": True, "message": msg}, 201)

    def _handle_web_media_upload(self) -> None:
        auth = self._require_web_auth(check_csrf=True)
        if auth is None:
            return
        if auth["role"] == "visitor":
            if not self.app.storage.get_config_bool("visitor_enabled", False):
                self._send_json({"ok": False, "error": "visitor_mode_disabled"}, 403, close=True)
                return
            if not self.app.visitor_allow_uploads:
                self._send_json({"ok": False, "error": "visitor_uploads_disabled"}, 403, close=True)
                return
            if not self.app.limiter.allow(f"v_up:{self._client_ip()}", limit=5, window_secs=60):
                self._send_json({"ok": False, "error": "rate_limited"}, 429, close=True)
                return
        sid = (self.headers.get("X-Session-Id") or auth.get("sid") or "").strip()
        if not sid and auth["role"] == "owner":
            sid = self.app.storage.get_or_create_default_owner_session(auth["user_id"])["id"]
        sess = self.app.storage.get_session(sid) if sid else None
        if sess is None or not self._can_write_session(auth, sess):
            self._send_json({"ok": False, "error": "forbidden_session"}, 403, close=True)
            return
        raw = self._read_body(max_bytes=self.app.max_upload_bytes)
        if raw is None:
            return
        if not raw:
            self._send_json({"ok": False, "error": "empty_file"}, 400)
            return
        filename = urllib.parse.unquote(self.headers.get("X-Filename") or "upload.bin")
        ctype = self.headers.get("Content-Type") or ""
        if not ctype or ctype == "application/octet-stream":
            guessed, _ = mimetypes.guess_type(filename)
            ctype = guessed or "application/octet-stream"
        try:
            meta = self.app.storage.save_media(
                content=raw,
                filename=filename,
                content_type=ctype,
                uploader_role=auth["role"],
                session_id=sid,
            )
        except StorageError as exc:
            err = str(exc)
            code = 507 if err == "media_quota_exceeded" else 400
            self._send_json({"ok": False, "error": err}, code)
            return
        self._send_json({"ok": True, **meta}, 201)

    def _handle_web_media_get(self, media_id: str) -> None:
        auth = self._require_web_auth()
        if auth is None:
            return
        meta = self.app.storage.get_media(media_id)
        if meta is None or not os.path.isfile(meta["abs_path"]):
            self._send_json({"ok": False, "error": "not_found"}, 404)
            return
        if auth["role"] != "owner":
            if not meta["session_id"]:
                self._send_json({"ok": False, "error": "forbidden"}, 403)
                return
            sess = self.app.storage.get_session(meta["session_id"])
            if sess is None or not self._can_read_session(auth, sess):
                self._send_json({"ok": False, "error": "forbidden"}, 403)
                return
        self._serve_media_file(meta, allow_inline=True)

    def _serve_media_file(self, meta: Dict[str, Any], allow_inline: bool) -> None:
        path = meta["abs_path"]
        total = os.path.getsize(path)
        ctype = meta["content_type"] or "application/octet-stream"
        disposition = (
            "inline"
            if (allow_inline and ctype in SAFE_INLINE_IMAGES)
            else "attachment"
        )
        ascii_fn = (
            "".join(
                ch if (32 <= ord(ch) < 127 and ch not in '"\\;') else "_"
                for ch in meta["filename"]
            ).strip(" .")
            or "file.bin"
        )
        utf8_fn = urllib.parse.quote(meta["filename"], safe="")
        range_hdr = self.headers.get("Range") or ""
        byte_range = _parse_range_header(range_hdr, total) if range_hdr else None
        if range_hdr and byte_range is None:
            self.send_response(416)
            self._send_common_headers()
            self.send_header("Content-Range", f"bytes */{total}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if byte_range is not None:
            start, end = byte_range
            length = end - start + 1
            self.send_response(206)
            self._send_common_headers()
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        else:
            start = 0
            length = total
            self.send_response(200)
            self._send_common_headers()

        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", ctype)
        self.send_header(
            "Content-Disposition",
            f'{disposition}; filename="{ascii_fn}"; filename*=UTF-8\'\'{utf8_fn}',
        )
        self.send_header("X-Media-SHA256", meta["sha256"])
        self.send_header("Cache-Control", "private, max-age=3600")
        self.send_header("Content-Length", str(length))
        self.end_headers()
        with open(path, "rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(STREAM_CHUNK_SIZE, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _is_auth_still_valid(self, auth: Dict[str, Any]) -> bool:
        if int(auth.get("exp", 0)) < int(time.time()):
            return False
        nonce = str(auth.get("nonce") or "")
        if nonce and self.app.storage.is_nonce_revoked(nonce):
            return False
        if auth.get("role") == "owner":
            if int(auth.get("gen", 0)) != self.app.storage.get_owner_session_gen():
                return False
        return True

    def _handle_web_sse(self, query: Dict[str, List[str]]) -> None:
        sid = (query.get("session_id", [""])[0] or "").strip() or None
        ticket = (query.get("ticket", [""])[0] or "").strip()
        auth: Optional[Dict[str, Any]] = None
        if ticket:
            auth = self.app.hub.consume_sse_ticket(ticket, session_id=sid)
        if auth is None:
            auth, _ = self._extract_web_auth()
            if auth and auth["role"] == "owner" and not self._is_same_origin_request():
                auth = None
        if auth is None or not self._is_auth_still_valid(auth):
            self._send_json({"ok": False, "error": "unauthorized"}, 401, close=True)
            return

        sid = sid or auth.get("sid") or None
        if sid:
            sess = self.app.storage.get_session(sid)
            if sess is None or not self._can_read_session(auth, sess):
                self._send_json({"ok": False, "error": "forbidden"}, 403, close=True)
                return

        sub = self.app.hub.subscribe_sse(
            session_id=sid, is_owner=(auth["role"] == "owner")
        )
        if sub is None:
            self._send_json({"ok": False, "error": "too_many_sse_connections"}, 429, close=True)
            return
        q, unsub = sub

        self.send_response(200)
        self._send_common_headers()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def write_sse(event_name: str, payload: Dict[str, Any]) -> None:
            lines = []
            if event_name == "message" and payload.get("seq") is not None:
                lines.append(f"id: {payload['seq']}")
            lines.append(f"event: {event_name}")
            lines.append(f"data: {json.dumps(payload, ensure_ascii=False)}")
            chunk = ("\n".join(lines) + "\n\n").encode("utf-8")
            self.wfile.write(chunk)
            self.wfile.flush()

        try:
            last_online = self.app.sync_offline_status_if_needed()
            write_sse(
                "bridge_status",
                {
                    "online": last_online,
                    "bridge_last_seen": self.app.storage.get_bridge_last_seen(),
                },
            )
            last_ping = time.monotonic()
            last_auth_check = time.monotonic()
            while not self.app.hub.closed:
                now_m = time.monotonic()
                if now_m - last_auth_check >= 5.0:
                    last_auth_check = now_m
                    if not self._is_auth_still_valid(auth):
                        write_sse("auth_expired", {"reason": "revoked"})
                        break
                    cur_online = self.app.sync_offline_status_if_needed()
                    if cur_online != last_online:
                        last_online = cur_online
                        write_sse(
                            "bridge_status",
                            {
                                "online": cur_online,
                                "bridge_last_seen": self.app.storage.get_bridge_last_seen(),
                            },
                        )
                try:
                    item = q.get(timeout=1.0)
                except queue.Empty:
                    if time.monotonic() - last_ping >= 15.0:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_ping = time.monotonic()
                    continue
                if item is None:
                    break
                ev, data = item
                if ev == "bridge_status":
                    last_online = bool(data.get("online"))
                write_sse(ev, data)
                last_ping = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            unsub()
            self.close_connection = True

    # --- Owner Admin Endpoints (strictly same-origin) ---

    def _handle_admin_status(self) -> None:
        auth = self._require_web_auth(require_owner=True, same_origin_only=True)
        if auth is None:
            return
        stats = self.app.storage.get_stats()
        stats["bridge_online"] = self.app.bridge_is_online()
        stats["site_title"] = self.app.storage.get_config("site_title", "Muse Blog Chat")
        stats["bot_name"] = self.app.storage.get_config("bot_name", "Muse")
        stats["welcome_message"] = self.app.storage.get_config("welcome_message", "")
        stats["visitor_invite_code"] = self.app.storage.get_config("visitor_invite_code", "")
        self._send_json({"ok": True, **stats})

    def _handle_admin_pair_code(self) -> None:
        auth = self._require_web_auth(require_owner=True, check_csrf=True, same_origin_only=True)
        if auth is None:
            return
        code, expires_at = self.app.storage.create_pair_code(ttl_seconds=600)
        self._send_json(
            {"ok": True, "pair_code": code, "expires_at": expires_at, "ttl_seconds": 600}
        )

    def _handle_admin_settings(self) -> None:
        auth = self._require_web_auth(require_owner=True, check_csrf=True, same_origin_only=True)
        if auth is None:
            return
        body = self._read_json()
        if body is None:
            return
        if "visitor_enabled" in body:
            self.app.storage.set_config(
                "visitor_enabled", "1" if bool(body["visitor_enabled"]) else "0"
            )
        if "visitor_invite_code" in body:
            self.app.storage.set_config(
                "visitor_invite_code", str(body["visitor_invite_code"] or "").strip()[:64]
            )
        if "bot_name" in body and str(body["bot_name"]).strip():
            self.app.storage.set_config("bot_name", str(body["bot_name"]).strip()[:40])
        if "site_title" in body and str(body["site_title"]).strip():
            self.app.storage.set_config("site_title", str(body["site_title"]).strip()[:60])
        if "welcome_message" in body:
            self.app.storage.set_config(
                "welcome_message", str(body["welcome_message"] or "").strip()[:400]
            )
        self._send_json(
            {
                "ok": True,
                "visitor_enabled": self.app.storage.get_config_bool("visitor_enabled", False),
                "visitor_invite_code": self.app.storage.get_config("visitor_invite_code", ""),
                "bot_name": self.app.storage.get_config("bot_name", "Muse"),
                "site_title": self.app.storage.get_config("site_title", "Muse Blog Chat"),
                "welcome_message": self.app.storage.get_config("welcome_message", ""),
            }
        )

    # --- Static Frontend ---

    def _serve_index(self) -> None:
        path = os.path.join(STATIC_DIR, "index.html")
        if not os.path.isfile(path):
            self._send_json({"ok": False, "error": "ui_missing"}, 500)
            return
        with open(path, "r", encoding="utf-8") as fh:
            html = fh.read()
        bp_json = json.dumps(self.app.base_path)
        html = html.replace("__MUSE_BASE_PATH_JSON__", bp_json)
        html = html.replace("__MUSE_ASSET_PREFIX__", self.app.base_path)
        self._send_bytes(
            html.encode("utf-8"),
            "text/html; charset=utf-8",
            extra_headers=[("Cache-Control", "no-cache")],
        )

    def _serve_widget_js(self) -> None:
        path = os.path.join(STATIC_DIR, "widget.js")
        if not os.path.isfile(path):
            self._send_json({"ok": False, "error": "widget_missing"}, 500)
            return
        with open(path, "r", encoding="utf-8") as fh:
            js = fh.read()
        js = js.replace("__MUSE_BASE_PATH_JSON__", json.dumps(self.app.base_path))
        self._send_bytes(
            js.encode("utf-8"),
            "application/javascript; charset=utf-8",
            extra_headers=[("Cache-Control", "public, max-age=300")],
        )

    def _serve_static_file(self, filename: str) -> None:
        safe = os.path.basename(filename)
        path = os.path.join(STATIC_DIR, safe)
        if not os.path.isfile(path):
            self._send_json({"ok": False, "error": "not_found"}, 404)
            return
        ctype = (
            "text/css; charset=utf-8"
            if safe.endswith(".css")
            else "application/javascript; charset=utf-8"
        )
        with open(path, "rb") as fh:
            raw = fh.read()
        self._send_bytes(
            raw,
            ctype,
            extra_headers=[("Cache-Control", "public, max-age=300")],
        )


def build_server(
    data_dir: str,
    host: str = "127.0.0.1",
    port: int = 8765,
    base_path: str = "",
    allowed_origins: Optional[List[str]] = None,
    owner_password: Optional[str] = None,
    bridge_token: Optional[str] = None,
    visitor_enabled: Optional[bool] = None,
    visitor_invite_code: Optional[str] = None,
    max_upload_mb: int = 20,
    max_total_media_mb: int = 500,
    visitor_rate_limit: int = 20,
    visitor_allow_uploads: bool = False,
    trusted_proxies: Optional[List[str]] = None,
    max_concurrent: int = 64,
) -> Tuple[RelayHTTPServer, Dict[str, Optional[str]]]:
    storage = RelayStorage(
        data_dir,
        create=True,
        max_total_media_bytes=max(1, int(max_total_media_mb)) * 1024 * 1024,
    )
    generated = storage.ensure_bootstrap(
        owner_password=owner_password,
        bridge_token=bridge_token,
        visitor_enabled=visitor_enabled,
        visitor_invite_code=visitor_invite_code,
    )
    app = RelayApp(
        storage=storage,
        base_path=base_path,
        allowed_origins=allowed_origins,
        max_upload_bytes=max_upload_mb * 1024 * 1024,
        visitor_rate_limit=visitor_rate_limit,
        visitor_allow_uploads=visitor_allow_uploads,
        trusted_proxies=trusted_proxies,
        max_concurrent=max_concurrent,
    )
    httpd = RelayHTTPServer((host, port), app)
    return httpd, generated


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="muse-website-bridge VPS Relay Server"
    )
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("MUSE_SERVER_DATA_DIR", "./server-data"),
        help="Persistent data directory for SQLite DB and media (default: ./server-data)",
    )
    sub = parser.add_subparsers(dest="cmd")

    p_serve = sub.add_parser("serve", help="Run the HTTP/SSE/Long-Poll relay server")
    p_serve.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    p_serve.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8765")))
    p_serve.add_argument("--base-path", default=os.environ.get("BASE_PATH", ""))
    p_serve.add_argument(
        "--allowed-origins",
        default=os.environ.get("ALLOWED_ORIGINS", ""),
        help="Comma-separated allowed blog origins for cross-origin widget embeds (no '*')",
    )
    p_serve.add_argument(
        "--max-upload-mb",
        type=int,
        default=int(os.environ.get("MAX_UPLOAD_MB", "20")),
    )
    p_serve.add_argument(
        "--max-total-media-mb",
        type=int,
        default=int(os.environ.get("MAX_TOTAL_MEDIA_MB", "500")),
    )

    p_pair = sub.add_parser("pair-code", help="Generate a 10-minute one-time pairing code")
    p_pair.add_argument("--ttl", type=int, default=600)

    p_pwd = sub.add_parser(
        "set-password",
        help="Set or rotate the Owner web login password (pass '-' to read from stdin)",
    )
    p_pwd.add_argument("password", help="New password (min 6 chars), or '-' to read from stdin")

    sub.add_parser("rotate-token", help="Generate a fresh Bridge Bearer token")
    sub.add_parser("status", help="Show server SQLite stats")
    p_prune = sub.add_parser("prune-orphans", help="Remove unattached uploaded media files")
    p_prune.add_argument("--max-age-secs", type=int, default=3600)

    args = parser.parse_args(argv)
    cmd = args.cmd or "serve"

    if cmd in ("pair-code", "set-password", "rotate-token", "status", "prune-orphans"):
        try:
            st = RelayStorage(args.data_dir, create=False)
        except StorageError as exc:
            sys.stderr.write(f"ERROR: {exc}\n")
            return 2
        try:
            if cmd == "pair-code":
                code, exp = st.create_pair_code(ttl_seconds=args.ttl)
                print(f"PAIR_CODE={code}")
                print(f"EXPIRES_AT={exp}")
                return 0
            if cmd == "set-password":
                pwd = sys.stdin.read().strip() if args.password == "-" else args.password
                st.set_owner_password(pwd)
                print("OWNER_PASSWORD_UPDATED")
                return 0
            if cmd == "rotate-token":
                tok = st.rotate_bridge_token()
                print(f"BRIDGE_TOKEN={tok}")
                return 0
            if cmd == "prune-orphans":
                removed = st.prune_orphan_media(max_age_secs=args.max_age_secs)
                print(f"PRUNED_ORPHANS={removed}")
                return 0
            print(json.dumps(st.get_stats(), ensure_ascii=False, indent=2))
            return 0
        finally:
            st.close()

    # serve
    host = getattr(args, "host", os.environ.get("HOST", "127.0.0.1"))
    port = getattr(args, "port", int(os.environ.get("PORT", "8765")))
    base_path = getattr(args, "base_path", os.environ.get("BASE_PATH", ""))
    origins_raw = getattr(args, "allowed_origins", os.environ.get("ALLOWED_ORIGINS", ""))
    origins = [o.strip() for o in origins_raw.split(",") if o.strip()]
    max_upload_mb = getattr(args, "max_upload_mb", int(os.environ.get("MAX_UPLOAD_MB", "20")))
    max_total_media_mb = getattr(
        args, "max_total_media_mb", int(os.environ.get("MAX_TOTAL_MEDIA_MB", "500"))
    )
    proxies_raw = os.environ.get("TRUSTED_PROXIES", "127.0.0.1,::1")
    trusted_proxies = [p.strip() for p in proxies_raw.split(",") if p.strip()]

    vis_env = os.environ.get("PUBLIC_VISITOR_MODE")
    visitor_enabled = None
    if vis_env is not None and vis_env.strip() != "":
        visitor_enabled = vis_env.strip().lower() in ("1", "true", "yes", "on")

    httpd, generated = build_server(
        data_dir=args.data_dir,
        host=host,
        port=port,
        base_path=base_path,
        allowed_origins=origins,
        owner_password=os.environ.get("OWNER_PASSWORD") or None,
        bridge_token=os.environ.get("BRIDGE_TOKEN") or None,
        visitor_enabled=visitor_enabled,
        visitor_invite_code=os.environ.get("VISITOR_INVITE_CODE"),
        max_upload_mb=max_upload_mb,
        max_total_media_mb=max_total_media_mb,
        visitor_rate_limit=int(os.environ.get("VISITOR_RATE_LIMIT", "20")),
        visitor_allow_uploads=os.environ.get("VISITOR_ALLOW_UPLOADS", "0").strip().lower()
        in ("1", "true", "yes", "on"),
        trusted_proxies=trusted_proxies,
        max_concurrent=int(os.environ.get("MAX_CONCURRENT_REQUESTS", "64")),
    )

    print(
        f"[muse-website-bridge] Server v{SERVER_VERSION} listening on http://{host}:{port}{normalize_base_path(base_path)}",
        flush=True,
    )
    cred_path = _write_initial_credentials_file(args.data_dir, generated)
    if cred_path:
        print(
            f"[muse-website-bridge] Initial first-boot credentials written to {cred_path} (mode 0600). "
            "Read and delete that file once saved.",
            flush=True,
        )

    def _handle_sig(_signum: int, _frame: Any) -> None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_sig)
            except Exception:
                pass

    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
        httpd.app.storage.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
