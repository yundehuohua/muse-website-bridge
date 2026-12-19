# muse-website-bridge Architecture & Wire Protocol Specification

## 1. Overview

`muse-website-bridge` connects **Muse** (a personal AI assistant running inside a sandboxed VM without a public inbound IP) to a **personal blog hosted on an Oracle Cloud VPS** (or any Linux VPS).

```
Browser (Blog Widget / Standalone Web Chat)
    │  HTTPS (REST + SSE)
    ▼
Oracle VPS: server/relay_server.py (Python 3.10+ stdlib + SQLite WAL)
    │  HTTPS Outbound Long-Poll (Bearer bridge_token)
    ▼
Muse VM: bridge.py + examples/muse-hook/ (or standalone daemon.py)
    │  Atomic pending queue -> Muse worker agent
    ▼
Muse Replies / Proactive Push / Media / Typing
```

## 2. Design Principles (Inherited from wechat-ilink-muse-bridge & Upgraded for Web)

1. **Zero-dependency Python 3.10+ runtime**: Both `server/` and `bridge.py` / `daemon.py` run on pure Python 3.10+ stdlib (`http.server`, `sqlite3`, `urllib.request`, `hmac`, `hashlib`, `secrets`, `threading`) — zero `pip install` required on either Oracle VPS (ARM64/AMD64) or Muse VM.
2. **Secure by default (Owner-first)**:
   - Bridge transport uses HTTPS (via Nginx/Caddy on VPS) + `Authorization: Bearer <bridge_token>` compared with `hmac.compare_digest`.
   - Web chat defaults to **Owner-only mode** (`owner_password` / access token login -> `HttpOnly; SameSite=Lax; Secure` HMAC-signed cookie + CSRF token header `X-CSRF-Token` on state-changing requests).
   - **Public Visitor mode** is **opt-in** (`PUBLIC_VISITOR_MODE=1` on server AND `allow_visitors: true` in Muse `owner.json`), with isolated visitor sessions, per-IP token-bucket rate limiting, optional visitor invite code, and explicit `sender_role: "visitor"` vs `"owner"` metadata on every message.
   - Unknown/unallowlisted senders are dropped at `bridge.py poll` time and logged to `data/unknown_senders.json` for owner approval from Muse main chat only.
3. **At-least-once inbound delivery (two-phase poll + commit)**:
   - `POST /api/bridge/v1/poll` takes `{ "cursor": <int>, "timeout": <int 1..30>, "limit": <int 1..50> }`.
   - Server holds the request up to `timeout` seconds using a condition variable and returns immediately when new inbound messages exist with `id > cursor`.
   - Server does NOT mutate cursor on poll; `bridge.py poll` returns `{ "msgs": [...], "commit": { "cursor": <max_id>, "seen_ids": [...] } }`.
   - The driver (hook or daemon) atomically writes `msgs` to `pending.json` first, then calls `bridge.py commit` (which updates local `session.json` cursor + `seen_ids` and notifies `POST /api/bridge/v1/commit` with `{ "cursor": <max_id> }`).
4. **Idempotent outbound delivery**:
   - `bridge.py send` / `proactive` maintain a local send ledger (`send_ledger.json`) with `--key <idempotency_key>` bound to `(recipient, session_id, sha256(text))`, plus an anti-flag guard refusing empty text or text starting with `--`.
   - Server ALSO enforces `UNIQUE(idempotency_key)` on outbound messages so network retries never duplicate bubbles in the web UI.
5. **No expiring proactive push**:
   - Unlike WeChat's ~24h `context_token`, the VPS server permanently owns the web chat sessions, so Muse can proactively push messages/images/files to the owner's blog chat at any time!
6. **Blog-native features**:
   - Embeddable Shadow DOM floating widget (`/widget.js`) works on Hexo, Hugo, WordPress, Halo, Astro, Typecho, Ghost, or static HTML via 1 `<script>` tag.
   - Optional `page_context: { url, title, excerpt }` attached when messaging from a blog article.
   - Real-time SSE (`/api/web/events`) for instant message delivery, typing indicators, and bridge online/offline status.
   - Quote reply (`reply_to_id` + server-resolved `quoted_text`), media upload/download with SHA-256 verification and HTTP Range support.
   - Supports subpath deployment (e.g., `https://blog.example.com/muse/`) via configurable `BASE_PATH` / relative URLs as well as dedicated subdomain (`https://muse.example.com`).

## 3. Data Model (SQLite WAL on VPS)

- `config` (`key TEXT PRIMARY KEY, value TEXT`): stores `bridge_token_hash`, `owner_password_hash`, `owner_user_id`, `pair_code_hash`, `pair_expires_at`, `bridge_last_seen`, `bridge_cursor`, `visitor_enabled`, etc.
- `sessions` (`id TEXT PRIMARY KEY, user_id TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('owner','visitor')), title TEXT, created_at INTEGER, updated_at INTEGER, last_ip TEXT`)
- `messages` (`id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT UNIQUE NOT NULL, session_id TEXT NOT NULL, direction TEXT NOT NULL CHECK(direction IN ('inbound','outbound')), sender_id TEXT NOT NULL, sender_role TEXT NOT NULL CHECK(sender_role IN ('owner','visitor','assistant','system')), kind TEXT NOT NULL DEFAULT 'text', text TEXT NOT NULL DEFAULT '', reply_to_id TEXT, quoted_text TEXT, page_context_json TEXT, media_id TEXT, idempotency_key TEXT UNIQUE, created_at INTEGER NOT NULL`)
- `media` (`media_id TEXT PRIMARY KEY, session_id TEXT, uploader_role TEXT NOT NULL, filename TEXT NOT NULL, content_type TEXT NOT NULL, size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, storage_path TEXT NOT NULL, created_at INTEGER NOT NULL`)

## 4. Wire Protocol

### 4.1 Bridge API (`/api/bridge/v1/*`)

All endpoints except `/pair` require `Authorization: Bearer <bridge_token>`.

- `POST /api/bridge/v1/pair`
  - Request: `{ "pair_code": "..." }`
  - Exchanges a one-time short-lived pairing code (generated on VPS CLI or admin panel) for `{ "ok": true, "bridge_token": "...", "server_version": "...", "bridge_cursor": <int> }`. Single-use, expires in 10 minutes.
- `GET /api/bridge/v1/health`
  - Updates `bridge_last_seen`.
  - Response: `{ "ok": true, "server_version": "...", "server_time": <epoch>, "bridge_cursor": <int>, "pending_inbound": <int>, "visitor_enabled": <bool> }`
- `POST /api/bridge/v1/poll`
  - Request: `{ "cursor": <int>, "timeout": <int 1..30>, "limit": <int 1..50> }`
  - Updates `bridge_last_seen`.
  - Response:
    ```json
    {
      "ok": true,
      "cursor": 42,
      "server_time": 1766130000,
      "msgs": [
        {
          "seq": 42,
          "message_id": "msg_...",
          "session_id": "sess_...",
          "from_user_id": "owner",
          "sender_role": "owner",
          "kind": "text",
          "text": "你好 Muse",
          "created_at": 1766129998,
          "reply_to_id": null,
          "quoted_text": null,
          "page_context": {"url": "https://blog.example.com/posts/hello", "title": "Hello"},
          "media": null
        }
      ]
    }
    ```
  - When `media` is present:
    ```json
    {
      "media_id": "med_...",
      "filename": "photo.png",
      "content_type": "image/png",
      "size_bytes": 12345,
      "sha256": "...",
      "download_path": "/api/bridge/v1/media/med_..."
    }
    ```
- `POST /api/bridge/v1/commit`
  - Request: `{ "cursor": <int> }`
  - Response: `{ "ok": true, "cursor": <int> }`
- `POST /api/bridge/v1/send`
  - Request:
    ```json
    {
      "to_user_id": "owner",
      "session_id": "sess_...",
      "kind": "text",
      "text": "收到！",
      "reply_to_id": null,
      "media_id": null,
      "idempotency_key": "msg_...-1"
    }
    ```
  - `kind` is one of `"text"`, `"image"`, `"file"`.
  - Response (`200`): `{ "ok": true, "message_id": "msg_...", "session_id": "...", "duplicate": false, "created_at": ... }`
  - Idempotency: if `idempotency_key` already exists with identical `(session_id, kind, text, media_id)`, return `200` with `"duplicate": true` and original `message_id`. If `idempotency_key` exists with different payload, return `409` with `{ "ok": false, "error": "idempotency_key_conflict" }`.
  - Auth error on any Bridge API endpoint returns `401` with `{ "ok": false, "error": "unauthorized" }`.
  - `POST /api/bridge/v1/poll` always returns `cursor = max(request.cursor, max_seq_in_msgs)`.
- `POST /api/bridge/v1/proactive`
  - Request: `{ "to_user_id": "owner", "session_id": null, "kind": "text", "text": "...", "media_id": null, "idempotency_key": "..." }`
  - If `session_id` is omitted, targets the owner's most recent active session (or creates a new default owner session `sess_...`). On idempotency retry with `session_id: null`, resolves against the original message's session.
  - Response: `{ "ok": true, "message_id": "msg_...", "session_id": "...", "duplicate": false, "created_at": ... }`
- `POST /api/bridge/v1/typing`
  - Request: `{ "session_id": "sess_...", "user_id": "owner", "status": "start" | "stop" }`
  - Broadcasts SSE `typing` event to connected web clients on that session (auto-expires after 35s on UI if `stop` is missed).
- `POST /api/bridge/v1/media/upload`
  - Raw binary body with headers: `X-Filename`, `Content-Type`, `X-Session-Id` (optional), `X-SHA256` (optional integrity check). Max 20 MB by default.
  - Response: `{ "ok": true, "media_id": "med_...", "filename": "...", "content_type": "...", "size_bytes": 123, "sha256": "..." }`
- `GET /api/bridge/v1/media/{media_id}`
  - Supports HTTP `Range: bytes=start-end` (`206 Partial Content`), returns `X-Media-SHA256` and `Accept-Ranges: bytes`.

### 4.2 Web & Widget API (`/api/web/*`)

- `GET /api/web/config` — Public safe metadata (`site_title`, `bot_name`, `visitor_enabled`, `authenticated`, `role`, `user_id`, `bridge_online`, `bridge_last_seen`, `csrf_token`, `max_upload_bytes`).
- `POST /api/web/login` — Same-origin only. `{ "password": "..." }` -> sets signed `HttpOnly; SameSite=Lax` session cookie (`Secure` when behind trusted HTTPS proxy). Rate-limited against brute force.
- `POST /api/web/logout` — Same-origin only. Revokes the session nonce (or bumps `owner_session_gen` when `{"all": true}`) and clears the cookie.
- `POST /api/web/visitor/session` — When `visitor_enabled=true`, creates an isolated visitor session and returns a signed `web_session_token` (optional `invite_code`, per-IP rate limited).
- `POST /api/web/sse-ticket` — Issues a 30-second, single-use, session-scoped opaque SSE ticket for cross-origin widgets so reusable session credentials never appear in URLs.
- `GET /api/web/events?session_id=...[&ticket=...]` — Server-Sent Events (SSE) stream pushing `message` (with `id: <seq>`), `typing`, `bridge_status`, `resync`, `auth_expired`, and `: keepalive` heartbeats every 15s.
- `GET /api/web/sessions` — Lists sessions belonging to the authenticated caller (owner sees owner sessions + optionally visitor sessions in admin view; visitor sees only their own session).
- `POST /api/web/sessions` — Creates a new chat session.
- `GET /api/web/messages?session_id=...&after=<int>&limit=<int>` — Lists messages in a session owned by the caller.
- `POST /api/web/messages` — Sends a message from web/widget to Muse: `{ "session_id": "...", "text": "...", "reply_to_id": null, "media_id": null, "page_context": { ... } }`. Immediately notifies waiting `poll` threads!
- `POST /api/web/media/upload` & `GET /api/web/media/{media_id}` — Authenticated media upload/download scoped strictly to session ownership (prevents IDOR!).
- `GET /api/web/events?session_id=...` — Server-Sent Events (SSE) stream pushing `message`, `typing`, `bridge_status`, and `: keepalive` heartbeats every 15s (prevents Nginx/Cloudflare idle disconnects!).
- Owner Admin endpoints (require owner auth + CSRF):
  - `POST /api/web/admin/pair-code` — Generates a 10-minute one-time pairing code for Muse.
  - `GET /api/web/admin/status` — Detailed bridge health, cursor, queue depth, visitor toggle.
  - `POST /api/web/admin/settings` — Toggle `visitor_enabled` / `visitor_invite_code` / `bot_name` / `welcome_message`.

## 5. Muse Client & Hook Contract

### 5.1 Environment Variables
- `MUSE_WEB_DATA_DIR` (default `./data`) — Persistent directory (in Muse VM, e.g. `~/muse-website-data`, NOT `/tmp`).
- `MUSE_WEB_HOOK_STATE_DIR` (default `~/hooks/state`) — Hook queue, locks, heartbeats, warm marker.
- `MUSE_WEB_CLIENT` (default `$MUSE_WEB_DATA_DIR/bridge.py`) — Path to `bridge.py`.

### 5.2 Key Files in `MUSE_WEB_DATA_DIR` (all mode `0600`)
- `session.json` — `{ server_url, bridge_token, cursor, created_at, server_version }`
- `owner.json` — `{ owner_id, owner_ids: [...], allow_visitors: false }`
- `seen_ids.json` — Last 500 committed `message_id`s
- `quote_cache.json` — Local `message_id -> {text, kind, media_path, ts}` cache (30d / 10k cap)
- `send_ledger.json` — Idempotency ledger keyed by `--key`
- `send_audit.jsonl` — Append-only send audit trail
- `unknown_senders.json` — Rejected senders awaiting owner approval in Muse main chat
- `media/` — Downloaded inbound media files
- `chatlog.jsonl` — Monthly rotatable chat log

### 5.3 Key Files in `MUSE_WEB_HOOK_STATE_DIR`
- `muse-web-watch.lock` — Hook single-instance flock
- `muse-web-driver.lock` — Shared driver lock (daemon vs hook, hybrid-compatible)
- `muse-web-heartbeat` — Hook liveness heartbeat
- `muse-web-daemon-heartbeat` — Hybrid daemon heartbeat
- `muse-web-daemon-status.json` — Hybrid daemon status for hook alert sync
- `muse-web-pending.json` — Inbound batch waiting for worker
- `muse-web-processing.json` — Claimed batch (atomic `mv` + periodic `touch` lease)
- `muse-web-commit-pending.json` — Two-phase commit staging ledger
- `muse-web-warm.json` — Warm worker stay-alive marker
- `muse-web-dispatch-state.json` — Maintenance dispatcher timestamps
