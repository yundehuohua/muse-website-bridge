"""SQLite WAL storage layer for muse-website-bridge VPS relay server."""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple


class StorageError(Exception):
    """Base storage error."""


class IdempotencyConflictError(StorageError):
    """Raised when an idempotency key is reused with different payload."""


class PairCodeError(StorageError):
    """Raised when a pairing code is invalid or expired."""


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_compare(a: str, b: str) -> bool:
    """Constant-time string comparison safe for non-ASCII UTF-8 strings."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def hash_secret_token(token: str) -> str:
    return _sha256_hex(token.encode("utf-8"))


def hash_password(password: str, salt: Optional[str] = None) -> str:
    if salt is None:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        200_000,
    )
    return f"pbkdf2_sha256$200000${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    if not stored or "$" not in stored:
        return False
    parts = stored.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iters = int(parts[1])
    except ValueError:
        return False
    salt, expected_hex = parts[2], parts[3]
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        iters,
    )
    return safe_compare(dk.hex(), expected_hex)


def sanitize_filename(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    cleaned = "".join(ch if (ch.isalnum() or ch in "._- ()") else "_" for ch in base)
    cleaned = cleaned.strip(" .")
    if not cleaned:
        return "attachment.bin"
    return cleaned[:160]


class RelayStorage:
    """Thread-safe SQLite WAL storage for sessions, messages, media, and config."""

    def __init__(
        self,
        data_dir: str,
        create: bool = True,
        max_total_media_bytes: int = 500 * 1024 * 1024,
    ) -> None:
        self.data_dir = os.path.abspath(data_dir)
        self.media_dir = os.path.join(self.data_dir, "media")
        self.db_path = os.path.join(self.data_dir, "relay.db")
        self.max_total_media_bytes = max(1024 * 1024, int(max_total_media_bytes))
        if not create and not os.path.isfile(self.db_path):
            raise StorageError(
                f"database_not_found: {self.db_path} (pass --data-dir pointing to your server data directory)"
            )
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.media_dir, exist_ok=True)
        self._tighten_dir(self.data_dir)
        self._tighten_dir(self.media_dir)
        self._lock = threading.RLock()
        self._in_tx = False
        self._conn = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    @staticmethod
    def _tighten_dir(path: str) -> None:
        if os.name == "posix":
            try:
                os.chmod(path, 0o700)
            except OSError as exc:
                sys.stderr.write(
                    f"[muse-website-bridge] WARNING: failed to chmod 0700 {path}: {exc}\n"
                )

    @staticmethod
    def _tighten_file(path: str) -> None:
        if os.name == "posix":
            try:
                os.chmod(path, 0o600)
            except OSError as exc:
                sys.stderr.write(
                    f"[muse-website-bridge] WARNING: failed to chmod 0600 {path}: {exc}\n"
                )

    @contextlib.contextmanager
    def _tx(self) -> Iterator[None]:
        """Explicit BEGIN IMMEDIATE transaction for multi-statement crash-safe writes."""
        with self._lock:
            if self._in_tx:
                yield
                return
            self._conn.execute("BEGIN IMMEDIATE")
            self._in_tx = True
            try:
                yield
                self._conn.execute("COMMIT")
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                self._in_tx = False

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def _init_db(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS config (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS revoked_sessions (
                    nonce TEXT PRIMARY KEY,
                    exp INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('owner', 'visitor')),
                    title TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    last_ip TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS media (
                    media_id TEXT PRIMARY KEY,
                    session_id TEXT,
                    uploader_role TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    storage_path TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id TEXT UNIQUE NOT NULL,
                    session_id TEXT NOT NULL,
                    direction TEXT NOT NULL CHECK(direction IN ('inbound', 'outbound')),
                    sender_id TEXT NOT NULL,
                    sender_role TEXT NOT NULL CHECK(sender_role IN ('owner', 'visitor', 'assistant', 'system')),
                    kind TEXT NOT NULL DEFAULT 'text',
                    text TEXT NOT NULL DEFAULT '',
                    reply_to_id TEXT,
                    quoted_text TEXT,
                    page_context_json TEXT,
                    media_id TEXT,
                    idempotency_key TEXT UNIQUE,
                    created_at INTEGER NOT NULL,
                    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_messages_dir_id
                    ON messages(direction, id);
                CREATE INDEX IF NOT EXISTS idx_messages_session_id
                    ON messages(session_id, id);
                CREATE INDEX IF NOT EXISTS idx_messages_media_id
                    ON messages(media_id);
                CREATE INDEX IF NOT EXISTS idx_sessions_user_updated
                    ON sessions(user_id, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_revoked_exp
                    ON revoked_sessions(exp);
                """
            )
            self._tighten_file(self.db_path)

    # --- Config helpers ---

    def get_config(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM config WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row is not None else default

    def set_config(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO config(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_config_int(self, key: str, default: int = 0) -> int:
        val = self.get_config(key)
        if val is None:
            return default
        try:
            return int(val)
        except ValueError:
            return default

    def get_config_bool(self, key: str, default: bool = False) -> bool:
        val = self.get_config(key)
        if val is None:
            return default
        return val.strip().lower() in ("1", "true", "yes", "on")

    def ensure_bootstrap(
        self,
        owner_password: Optional[str] = None,
        bridge_token: Optional[str] = None,
        owner_user_id: str = "owner",
        site_title: Optional[str] = None,
        bot_name: Optional[str] = None,
        visitor_enabled: Optional[bool] = None,
        visitor_invite_code: Optional[str] = None,
    ) -> Dict[str, Optional[str]]:
        """Initialize missing database keys on first boot.

        NEVER overwrites already-persisted credentials or admin settings on restart,
        so password changes, bridge token rotations, and web UI settings stick.
        """
        generated: Dict[str, Optional[str]] = {
            "owner_password": None,
            "bridge_token": None,
        }
        with self._tx():
            if not self.get_config("cookie_secret"):
                self.set_config("cookie_secret", secrets.token_hex(32))
            if not self.get_config("owner_user_id"):
                self.set_config("owner_user_id", owner_user_id or "owner")
            if self.get_config("owner_session_gen") is None:
                self.set_config("owner_session_gen", "1")
            if self.get_config("site_title") is None:
                self.set_config("site_title", site_title or "Muse Blog Chat")
            if self.get_config("bot_name") is None:
                self.set_config("bot_name", bot_name or "Muse")
            if self.get_config("welcome_message") is None:
                self.set_config(
                    "welcome_message",
                    "你好！我是你的 Muse，直接在这里发消息就可以和我聊。",
                )
            if self.get_config("visitor_enabled") is None:
                self.set_config("visitor_enabled", "1" if visitor_enabled else "0")
            if self.get_config("visitor_invite_code") is None:
                self.set_config("visitor_invite_code", (visitor_invite_code or "").strip())

            if not self.get_config("owner_password_hash"):
                if owner_password:
                    if len(owner_password) < 6:
                        raise StorageError("Owner password must be at least 6 characters")
                    self.set_config("owner_password_hash", hash_password(owner_password))
                else:
                    pwd = secrets.token_urlsafe(14)
                    self.set_config("owner_password_hash", hash_password(pwd))
                    generated["owner_password"] = pwd

            if not self.get_config("bridge_token_hash"):
                if bridge_token:
                    self.set_config("bridge_token_hash", hash_secret_token(bridge_token))
                else:
                    tok = "mwb_" + secrets.token_urlsafe(32)
                    self.set_config("bridge_token_hash", hash_secret_token(tok))
                    generated["bridge_token"] = tok

            if self.get_config("bridge_cursor") is None:
                self.set_config("bridge_cursor", "0")
            if self.get_config("bridge_last_seen") is None:
                self.set_config("bridge_last_seen", "0")

        return generated

    # --- Auth & Revocation ---

    def get_owner_session_gen(self) -> int:
        return self.get_config_int("owner_session_gen", 1)

    def bump_owner_session_gen(self) -> int:
        with self._tx():
            new_gen = self.get_config_int("owner_session_gen", 1) + 1
            self.set_config("owner_session_gen", str(new_gen))
            return new_gen

    def revoke_session_nonce(self, nonce: str, exp: int) -> None:
        if not nonce:
            return
        now = int(time.time())
        with self._tx():
            self._conn.execute("DELETE FROM revoked_sessions WHERE exp < ?", (now,))
            self._conn.execute(
                "INSERT INTO revoked_sessions(nonce, exp) VALUES(?, ?) "
                "ON CONFLICT(nonce) DO UPDATE SET exp = excluded.exp",
                (nonce, int(exp)),
            )

    def is_nonce_revoked(self, nonce: str) -> bool:
        if not nonce:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM revoked_sessions WHERE nonce = ?", (nonce,)
            ).fetchone()
            return row is not None

    def verify_bridge_token(self, token: str) -> bool:
        if not token:
            return False
        stored = self.get_config("bridge_token_hash", "") or ""
        if not stored:
            return False
        return safe_compare(hash_secret_token(token), stored)

    def rotate_bridge_token(self) -> str:
        tok = "mwb_" + secrets.token_urlsafe(32)
        with self._tx():
            self.set_config("bridge_token_hash", hash_secret_token(tok))
        return tok

    def verify_owner_password(self, password: str) -> bool:
        stored = self.get_config("owner_password_hash", "") or ""
        return verify_password(password, stored)

    def set_owner_password(self, password: str) -> None:
        if len(password) < 6:
            raise StorageError("Owner password must be at least 6 characters")
        with self._tx():
            self.set_config("owner_password_hash", hash_password(password))
            new_gen = self.get_config_int("owner_session_gen", 1) + 1
            self.set_config("owner_session_gen", str(new_gen))

    def create_pair_code(self, ttl_seconds: int = 600) -> Tuple[str, int]:
        """Generate a single-use short-lived pairing code."""
        code = f"PAIR-{secrets.token_hex(4).upper()}-{secrets.token_hex(4).upper()}"
        expires_at = int(time.time()) + max(60, min(int(ttl_seconds), 1800))
        with self._tx():
            self.set_config("pair_code_hash", hash_secret_token(code))
            self.set_config("pair_expires_at", str(expires_at))
        return code, expires_at

    def redeem_pair_code(self, code: str) -> Tuple[str, int]:
        """Atomically redeem a one-time pairing code and issue a fresh bridge token."""
        cleaned = (code or "").strip()
        if not cleaned:
            raise PairCodeError("pair_code_required")
        with self._tx():
            stored_hash = self.get_config("pair_code_hash", "") or ""
            expires_at = self.get_config_int("pair_expires_at", 0)
            now = int(time.time())
            if not stored_hash:
                raise PairCodeError("no_active_pair_code")
            if expires_at <= now:
                self.set_config("pair_code_hash", "")
                self.set_config("pair_expires_at", "0")
                raise PairCodeError("pair_code_expired")
            if not safe_compare(hash_secret_token(cleaned), stored_hash):
                raise PairCodeError("invalid_pair_code")
            # Consume pair code immediately (single-use) and rotate bridge token
            self.set_config("pair_code_hash", "")
            self.set_config("pair_expires_at", "0")
            new_token = "mwb_" + secrets.token_urlsafe(32)
            self.set_config("bridge_token_hash", hash_secret_token(new_token))
            cur = self.get_config_int("bridge_cursor", 0)
            return new_token, cur

    def touch_bridge_last_seen(self, ts: Optional[int] = None) -> int:
        now = int(ts if ts is not None else time.time())
        self.set_config("bridge_last_seen", str(now))
        return now

    def commit_bridge_cursor(self, cursor: int) -> int:
        with self._tx():
            cur = self.get_config_int("bridge_cursor", 0)
            new_cur = max(cur, int(cursor))
            self.set_config("bridge_cursor", str(new_cur))
            return new_cur

    def get_bridge_cursor(self) -> int:
        return self.get_config_int("bridge_cursor", 0)

    def get_bridge_last_seen(self) -> int:
        return self.get_config_int("bridge_last_seen", 0)

    # --- Sessions ---

    def create_session(
        self,
        user_id: str,
        role: str,
        title: str = "",
        last_ip: str = "",
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if role not in ("owner", "visitor"):
            raise StorageError("invalid_role")
        now = int(time.time())
        sid = session_id or f"sess_{secrets.token_hex(12)}"
        clean_title = (title or ("主对话" if role == "owner" else "访客对话")).strip()[:80]
        with self._tx():
            self._conn.execute(
                "INSERT INTO sessions(id, user_id, role, title, created_at, updated_at, last_ip) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (sid, user_id, role, clean_title, now, now, last_ip[:64]),
            )
            return self.get_session(sid)  # type: ignore[return-value]

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, user_id, role, title, created_at, updated_at, last_ip "
                "FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_or_create_default_owner_session(self, user_id: Optional[str] = None) -> Dict[str, Any]:
        uid = user_id or (self.get_config("owner_user_id", "owner") or "owner")
        with self._tx():
            row = self._conn.execute(
                "SELECT id, user_id, role, title, created_at, updated_at, last_ip "
                "FROM sessions WHERE user_id = ? AND role = 'owner' "
                "ORDER BY updated_at DESC, created_at DESC LIMIT 1",
                (uid,),
            ).fetchone()
            if row is not None:
                return dict(row)
            return self.create_session(user_id=uid, role="owner", title="主对话")

    def list_sessions(
        self,
        user_id: str,
        role: str,
        include_visitors: bool = False,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        with self._lock:
            if role == "owner" and include_visitors:
                rows = self._conn.execute(
                    "SELECT s.id, s.user_id, s.role, s.title, s.created_at, s.updated_at, "
                    "(SELECT text FROM messages m WHERE m.session_id = s.id ORDER BY m.id DESC LIMIT 1) AS last_text, "
                    "(SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS message_count "
                    "FROM sessions s ORDER BY s.updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT s.id, s.user_id, s.role, s.title, s.created_at, s.updated_at, "
                    "(SELECT text FROM messages m WHERE m.session_id = s.id ORDER BY m.id DESC LIMIT 1) AS last_text, "
                    "(SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS message_count "
                    "FROM sessions s WHERE s.user_id = ? AND s.role = ? "
                    "ORDER BY s.updated_at DESC LIMIT ?",
                    (user_id, role, limit),
                ).fetchall()
            return [dict(r) for r in rows]

    # --- Media ---

    def total_media_bytes(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(SUM(size_bytes), 0) FROM media").fetchone()
            return int(row[0]) if row else 0

    def prune_orphan_media(self, max_age_secs: int = 3600) -> int:
        """Delete media rows & files older than max_age_secs that are not attached to any message."""
        cutoff = int(time.time()) - max(60, int(max_age_secs))
        removed_paths: List[str] = []
        with self._tx():
            rows = self._conn.execute(
                "SELECT m.media_id, m.storage_path FROM media m "
                "WHERE m.created_at < ? "
                "AND NOT EXISTS (SELECT 1 FROM messages msg WHERE msg.media_id = m.media_id)",
                (cutoff,),
            ).fetchall()
            for r in rows:
                self._conn.execute("DELETE FROM media WHERE media_id = ?", (r["media_id"],))
                abs_p = os.path.abspath(
                    os.path.join(self.media_dir, os.path.basename(r["storage_path"]))
                )
                if abs_p.startswith(self.media_dir + os.sep):
                    removed_paths.append(abs_p)
        for p in removed_paths:
            try:
                if os.path.isfile(p):
                    os.remove(p)
            except OSError:
                pass
        return len(removed_paths)

    def save_media(
        self,
        content: bytes,
        filename: str,
        content_type: str,
        uploader_role: str,
        session_id: Optional[str] = None,
        expected_sha256: Optional[str] = None,
    ) -> Dict[str, Any]:
        digest = _sha256_hex(content)
        if expected_sha256 and not safe_compare(
            digest.lower(), expected_sha256.strip().lower()
        ):
            raise StorageError("sha256_mismatch")

        # Validate session existence if supplied and enforce aggregate media quota
        with self._lock:
            if session_id:
                if self.get_session(session_id) is None:
                    raise StorageError("session_not_found")
            if self.total_media_bytes() + len(content) > self.max_total_media_bytes:
                # Reclaim stale orphan uploads once before failing quota
                self.prune_orphan_media(max_age_secs=3600)
                if self.total_media_bytes() + len(content) > self.max_total_media_bytes:
                    raise StorageError("media_quota_exceeded")

        media_id = f"med_{secrets.token_hex(12)}"
        safe_name = sanitize_filename(filename)
        safe_ct = (content_type or "application/octet-stream").split(";")[0].strip().lower()
        storage_name = f"{media_id}.bin"
        storage_path = os.path.join(self.media_dir, storage_name)
        tmp_path = f"{storage_path}.tmp.{secrets.token_hex(4)}"
        with open(tmp_path, "wb") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, storage_path)
        self._tighten_file(storage_path)
        now = int(time.time())
        try:
            with self._tx():
                self._conn.execute(
                    "INSERT INTO media(media_id, session_id, uploader_role, filename, content_type, "
                    "size_bytes, sha256, storage_path, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        media_id,
                        session_id,
                        uploader_role,
                        safe_name,
                        safe_ct,
                        len(content),
                        digest,
                        storage_name,
                        now,
                    ),
                )
        except Exception:
            try:
                os.remove(storage_path)
            except OSError:
                pass
            raise
        return {
            "media_id": media_id,
            "session_id": session_id,
            "uploader_role": uploader_role,
            "filename": safe_name,
            "content_type": safe_ct,
            "size_bytes": len(content),
            "sha256": digest,
            "created_at": now,
        }

    def get_media(self, media_id: str) -> Optional[Dict[str, Any]]:
        if not media_id or not media_id.startswith("med_"):
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT media_id, session_id, uploader_role, filename, content_type, "
                "size_bytes, sha256, storage_path, created_at FROM media WHERE media_id = ?",
                (media_id,),
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            abs_path = os.path.abspath(
                os.path.join(self.media_dir, os.path.basename(item["storage_path"]))
            )
            if not abs_path.startswith(self.media_dir + os.sep):
                return None
            item["abs_path"] = abs_path
            return item

    # --- Messages ---

    def _serialize_message(self, row: sqlite3.Row, for_bridge: bool = False) -> Dict[str, Any]:
        page_ctx = None
        if row["page_context_json"]:
            try:
                page_ctx = json.loads(row["page_context_json"])
            except ValueError:
                page_ctx = None
        media_obj = None
        if row["media_id"]:
            m = self.get_media(row["media_id"])
            if m is not None:
                media_obj = {
                    "media_id": m["media_id"],
                    "filename": m["filename"],
                    "content_type": m["content_type"],
                    "size_bytes": m["size_bytes"],
                    "sha256": m["sha256"],
                    "download_path": (
                        f"/api/bridge/v1/media/{m['media_id']}"
                        if for_bridge
                        else f"/api/web/media/{m['media_id']}"
                    ),
                }
        return {
            "seq": row["id"],
            "message_id": row["message_id"],
            "session_id": row["session_id"],
            "direction": row["direction"],
            "from_user_id": row["sender_id"],
            "sender_role": row["sender_role"],
            "kind": row["kind"],
            "text": row["text"],
            "created_at": row["created_at"],
            "reply_to_id": row["reply_to_id"],
            "quoted_text": row["quoted_text"],
            "page_context": page_ctx,
            "media": media_obj,
        }

    def _resolve_quote(self, session_id: str, reply_to_id: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
        if not reply_to_id:
            return None, None
        row = self._conn.execute(
            "SELECT message_id, kind, text, media_id FROM messages "
            "WHERE message_id = ? AND session_id = ?",
            (reply_to_id, session_id),
        ).fetchone()
        if row is None:
            return None, None
        qtext = row["text"] or ""
        if not qtext and row["media_id"]:
            m = self.get_media(row["media_id"])
            fname = m["filename"] if m else row["kind"]
            qtext = f"[{row['kind']}: {fname}]"
        return row["message_id"], qtext[:500]

    def insert_inbound_message(
        self,
        session_id: str,
        sender_id: str,
        sender_role: str,
        text: str = "",
        kind: str = "text",
        reply_to_id: Optional[str] = None,
        page_context: Optional[Dict[str, Any]] = None,
        media_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if sender_role not in ("owner", "visitor"):
            raise StorageError("invalid_sender_role")
        if kind not in ("text", "image", "file"):
            raise StorageError("invalid_kind")
        now = int(time.time())
        msg_id = f"msg_{secrets.token_hex(12)}"
        ctx_json = None
        if isinstance(page_context, dict):
            safe_ctx: Dict[str, str] = {}
            for k in ("url", "title", "excerpt"):
                v = page_context.get(k)
                if isinstance(v, str) and v.strip():
                    safe_ctx[k] = v.strip()[:500]
            if safe_ctx:
                ctx_json = json.dumps(safe_ctx, ensure_ascii=False)
        with self._tx():
            sess = self.get_session(session_id)
            if sess is None:
                raise StorageError("session_not_found")
            if sess["role"] != sender_role or sess["user_id"] != sender_id:
                raise StorageError("session_user_mismatch")
            if media_id:
                m = self.get_media(media_id)
                # Strict exact session match (never allow NULL / assistant-uploaded media)
                if m is None or m["session_id"] != session_id or m["uploader_role"] != sender_role:
                    raise StorageError("forbidden_media")
            resolved_reply_id, quoted_text = self._resolve_quote(session_id, reply_to_id)
            cur = self._conn.execute(
                "INSERT INTO messages(message_id, session_id, direction, sender_id, sender_role, "
                "kind, text, reply_to_id, quoted_text, page_context_json, media_id, created_at) "
                "VALUES(?, ?, 'inbound', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    msg_id,
                    session_id,
                    sender_id,
                    sender_role,
                    kind,
                    text,
                    resolved_reply_id,
                    quoted_text,
                    ctx_json,
                    media_id,
                    now,
                ),
            )
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now, session_id),
            )
            row = self._conn.execute(
                "SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return self._serialize_message(row, for_bridge=False)

    def fetch_inbound_since(self, cursor: int, limit: int = 50) -> Tuple[List[Dict[str, Any]], int]:
        cur_int = max(0, int(cursor))
        lim = max(1, min(int(limit), 100))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE direction = 'inbound' AND id > ? "
                "ORDER BY id ASC LIMIT ?",
                (cur_int, lim),
            ).fetchall()
            msgs = [self._serialize_message(r, for_bridge=True) for r in rows]
            max_seq = max((m["seq"] for m in msgs), default=cur_int)
            return msgs, max_seq

    def insert_outbound_message(
        self,
        to_user_id: str,
        session_id: Optional[str],
        kind: str = "text",
        text: str = "",
        reply_to_id: Optional[str] = None,
        media_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        proactive: bool = False,
    ) -> Tuple[Dict[str, Any], bool]:
        if kind not in ("text", "image", "file"):
            raise StorageError("invalid_kind")
        clean_key = (idempotency_key or "").strip() or None
        with self._tx():
            requested_sid = (session_id or "").strip() or None
            existing = None
            if clean_key:
                existing = self._conn.execute(
                    "SELECT * FROM messages WHERE idempotency_key = ?",
                    (clean_key,),
                ).fetchone()
                if existing is not None and proactive and not requested_sid:
                    orig_sess = self.get_session(existing["session_id"])
                    same_owner = (
                        orig_sess is not None
                        and (not to_user_id or orig_sess["user_id"] == to_user_id)
                    )
                    same_kind = existing["kind"] == kind
                    same_text = existing["text"] == text
                    same_media = (existing["media_id"] or None) == (media_id or None)
                    if same_owner and same_kind and same_text and same_media:
                        return self._serialize_message(existing, for_bridge=False), True
                    raise IdempotencyConflictError("idempotency_key_conflict")

            target_sid = requested_sid
            if target_sid:
                sess = self.get_session(target_sid)
                if sess is None:
                    if proactive:
                        sess = self.get_or_create_default_owner_session(to_user_id or None)
                        target_sid = sess["id"]
                    else:
                        raise StorageError("session_not_found")
                elif to_user_id and sess["user_id"] != to_user_id:
                    raise StorageError("session_user_mismatch")
            else:
                if not proactive:
                    raise StorageError("session_id_required")
                sess = self.get_or_create_default_owner_session(to_user_id or None)
                target_sid = sess["id"]

            if existing is not None:
                same_target = existing["session_id"] == target_sid
                same_kind = existing["kind"] == kind
                same_text = existing["text"] == text
                same_media = (existing["media_id"] or None) == (media_id or None)
                if same_target and same_kind and same_text and same_media:
                    return self._serialize_message(existing, for_bridge=False), True
                raise IdempotencyConflictError("idempotency_key_conflict")

            if media_id:
                m = self.get_media(media_id)
                if m is None:
                    raise StorageError("invalid_media_id")
                if m["session_id"] and m["session_id"] != target_sid:
                    raise StorageError("forbidden_media")
                if not m["session_id"]:
                    if m["uploader_role"] != "assistant":
                        raise StorageError("forbidden_media")
                    self._conn.execute(
                        "UPDATE media SET session_id = ? WHERE media_id = ?",
                        (target_sid, media_id),
                    )

            resolved_reply_id, quoted_text = self._resolve_quote(target_sid, reply_to_id)
            now = int(time.time())
            msg_id = f"msg_{secrets.token_hex(12)}"
            cur = self._conn.execute(
                "INSERT INTO messages(message_id, session_id, direction, sender_id, sender_role, "
                "kind, text, reply_to_id, quoted_text, media_id, idempotency_key, created_at) "
                "VALUES(?, ?, 'outbound', 'muse', 'assistant', ?, ?, ?, ?, ?, ?, ?)",
                (
                    msg_id,
                    target_sid,
                    kind,
                    text,
                    resolved_reply_id,
                    quoted_text,
                    media_id,
                    clean_key,
                    now,
                ),
            )
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now, target_sid),
            )
            row = self._conn.execute(
                "SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return self._serialize_message(row, for_bridge=False), False

    def list_messages(
        self,
        session_id: str,
        after_seq: int = 0,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        lim = max(1, min(int(limit), 500))
        after = max(0, int(after_seq))
        with self._lock:
            if after > 0:
                rows = self._conn.execute(
                    "SELECT * FROM messages WHERE session_id = ? AND id > ? "
                    "ORDER BY id ASC LIMIT ?",
                    (session_id, after, lim),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM ("
                    "  SELECT * FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ?"
                    ") sub ORDER BY id ASC",
                    (session_id, lim),
                ).fetchall()
            return [self._serialize_message(r, for_bridge=False) for r in rows]

    def count_pending_inbound(self) -> int:
        with self._lock:
            cur = self.get_bridge_cursor()
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM messages WHERE direction = 'inbound' AND id > ?",
                (cur,),
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0

    def get_stats(self) -> Dict[str, Any]:
        with self._lock:
            sess_cnt = self._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            msg_cnt = self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            media_cnt = self._conn.execute("SELECT COUNT(*) FROM media").fetchone()[0]
            return {
                "sessions": int(sess_cnt),
                "messages": int(msg_cnt),
                "media": int(media_cnt),
                "media_bytes": self.total_media_bytes(),
                "bridge_cursor": self.get_bridge_cursor(),
                "bridge_last_seen": self.get_bridge_last_seen(),
                "pending_inbound": self.count_pending_inbound(),
                "visitor_enabled": self.get_config_bool("visitor_enabled", False),
            }
