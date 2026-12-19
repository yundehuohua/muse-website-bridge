#!/usr/bin/env python3
"""Muse website bridge client and durable hook queue. Python 3.10+, stdlib."""
import argparse
import contextlib
import hashlib
import http.client
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import secrets
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

DATA = Path(os.environ.get("MUSE_WEB_DATA_DIR", "./data")).expanduser().absolute()
STATE = Path(os.environ.get("MUSE_WEB_HOOK_STATE_DIR", "~/hooks/state")).expanduser().absolute()
API = "/api/bridge/v1/"
SESSION = DATA / "session.json"
OWNER = DATA / "owner.json"
SEEN = DATA / "seen_ids.json"
UNKNOWN = DATA / "unknown_senders.json"
CONTACTS = DATA / "contacts.json"
QUOTES = DATA / "quote_cache.json"
LEDGER = DATA / "send_ledger.json"
MEDIA = DATA / "media"
PENDING = STATE / "muse-web-pending.json"
PROCESSING = STATE / "muse-web-processing.json"
JOURNAL = STATE / "muse-web-commit-pending.json"
DRIVER = STATE / "muse-web-driver.lock"
QUEUE = STATE / "muse-web-queue.lock"
CONFIG = DATA / "config.lock"
HEART = STATE / "muse-web-heartbeat"
DAEMON_HEART = STATE / "muse-web-daemon-heartbeat"
STATUS = STATE / "muse-web-daemon-status.json"
WARM = STATE / "muse-web-warm.json"
DAY = 86400


class Error(Exception):
    pass


class Busy(Error):
    pass


FAILURES = (Error, OSError, ValueError, LookupError, TypeError, http.client.HTTPException)


def now():
    return int(time.time())


def age(path):
    try:
        return time.time() - path.stat().st_mtime
    except FileNotFoundError:
        return math.inf


def load(path, default=None):
    try:
        with path.open(encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def sync_dir(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix="." + path.name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        sync_dir(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def append(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600),
                   "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


@contextlib.contextmanager
def lock(path, wait=True):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except (PermissionError, BlockingIOError) as exc:
            raise Busy("DRIVER_RUNNING") from exc
        yield
    finally:
        os.close(fd)  # releases flock / Windows byte lock even on exceptions


def valid_id(value):
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


def cursor(value):
    if type(value) is not int or value < 0:
        raise Error("INVALID_CURSOR")
    return value


def base_url(url):
    if not isinstance(url, str) or re.search(r"[\s\\?#\x00-\x1f]", url):
        raise Error("INVALID_URL")
    u = urllib.parse.urlsplit(url)
    if (u.scheme not in ("http", "https") or not u.hostname or u.username is not None
            or u.port == 0 or ".." in urllib.parse.unquote(u.path).split("/")):
        raise Error("INVALID_URL")
    return url.rstrip("/")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # never forward a bearer credential to a redirect target


HTTP = urllib.request.build_opener(NoRedirect())


def request(url, token, body=None, headers=None, timeout=15):
    headers = dict(headers or {})
    if token:
        headers["Authorization"] = "Bearer " + token
    if isinstance(body, dict):
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        return HTTP.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code == 401:
            raise Error("TOKEN_EXPIRED" if token else "PAIR_REJECTED") from exc
        raise Error(f"HTTP_{exc.code}") from exc


def session():
    s = load(SESSION, {})
    if not isinstance(s, dict) or not valid_id(s.get("bridge_token")):
        raise Error("NO_TOKEN")
    base_url(s["server_url"])
    cursor(s["cursor"])
    return s


def api(route, body=None, *, s=None, headers=None, timeout=15):
    if s is None:
        s = session()
    with request(base_url(s["server_url"]) + API + route, s.get("bridge_token"),
                 body, headers, timeout) as r:
        out = json.load(r)
    if not isinstance(out, dict) or out.get("ok") is not True:
        raise Error("INVALID_RESPONSE")
    return out


def configure(command, url, credential):
    url = base_url(url)
    with lock(DRIVER, False), lock(DATA / "commit.lock"):
        old = load(SESSION, {})
        if old and old.get("server_url") != url:
            raise Error("USE_SEPARATE_DATA_AND_STATE_DIRS")
        s = dict(server_url=url, created_at=now(), cursor=old.get("cursor", 0))
        if command == "pair":
            reply = api("pair", {"pair_code": credential}, s=s)
            credential = reply["bridge_token"]
            if "bridge_cursor" in reply:
                remote = cursor(reply["bridge_cursor"])
                if not old:
                    s["cursor"] = remote
        else:
            s["bridge_token"] = credential
            reply = api("health", s=s)
            if not old:
                s["cursor"] = cursor(reply.get("bridge_cursor", 0))
        if not valid_id(credential):
            raise Error("NO_TOKEN")
        s.update(bridge_token=credential, server_version=reply.get("server_version", ""))
        save(SESSION, s)
        if command == "pair" and not old and "bridge_cursor" not in reply:
            # Persist the one-use credential before any additional network IO.
            # A new VM should not replay the relay's entire committed history.
            health = api("health", s=s)
            s["cursor"] = cursor(health.get("bridge_cursor", 0))
            save(SESSION, s)


def owner():
    try:
        o = load(OWNER)
        if (isinstance(o, dict) and valid_id(o.get("owner_id"))
                and isinstance(o.get("owner_ids"), list) and o["owner_id"] in o["owner_ids"]
                and all(map(valid_id, o["owner_ids"]))
                and isinstance(o.get("approved_visitors", []), list)
                and all(map(valid_id, o.get("approved_visitors", [])))
                and type(o.get("allow_visitors", False)) is bool):
            return o
    except (ValueError, OSError):
        pass
    raise Error("OWNER_CONFIG_ERROR")


def change_access(toggle=None, uid=None):
    with lock(CONFIG):
        o = owner()
        if uid is None:
            o["allow_visitors"] = toggle == "on"
            save(OWNER, o)
        else:
            unknown = load(UNKNOWN, {})
            if uid not in unknown or not valid_id(uid):
                raise Error("UNKNOWN_SENDER_NOT_FOUND")
            role = unknown[uid].get("sender_role", "owner")
            if role not in ("owner", "visitor"):
                raise Error("INVALID_SENDER_ROLE")
            allowed = o["owner_ids"] if role == "owner" else o.setdefault("approved_visitors", [])
            if uid not in allowed:
                allowed.append(uid)
            save(OWNER, o)
            del unknown[uid]
            save(UNKNOWN, unknown)


def remember(msgs):
    """Resolve quotes only within the same conversation, including earlier rows."""
    if not msgs:
        return
    with lock(DATA / "cache.lock"):
        contacts = load(CONTACTS, {})
        quotes = {k: v for k, v in load(QUOTES, {}).items() if v["ts"] > now() - 30 * DAY}
        for m in msgs:
            user, sid = m["from_user_id"], m["session_id"]
            contacts[user] = sid
            q = quotes.get(m.get("reply_to_id"))
            if q and q["session_id"] == sid and q["user_id"] == user and not m.get("quoted_text"):
                m["quoted_text"] = q["text"]
            key = m["message_id"]
            existing = quotes.pop(key, {})
            quotes[key] = dict(user_id=user, session_id=sid, text=m.get("text", ""),
                               kind=m.get("kind", "text"), ts=now(),
                               media_path=m.get("media_path") or existing.get("media_path"))
        save(CONTACTS, contacts)
        save(QUOTES, dict(list(quotes.items())[-10000:]))


def receive(s, start, timeout, limit=50, budget=None):
    body = dict(cursor=start, timeout=timeout, limit=limit)
    reply = api("poll", body, s=s, timeout=min(timeout + 8, budget or math.inf))
    rows = reply["msgs"]
    if not isinstance(rows, list) or len(rows) > limit:
        raise Error("INVALID_BATCH")
    end = start
    for m in rows:
        if not isinstance(m, dict) or not all(valid_id(m.get(k)) for k in
                                               ("message_id", "session_id", "from_user_id", "sender_role")):
            raise Error("INVALID_MESSAGE")
        end = max(end, cursor(m["seq"]))
    if cursor(reply["cursor"]) != end:
        raise Error("INVALID_POLL_CURSOR")
    return rows, end


def reject(unknown, m):
    uid = m["from_user_id"]
    unknown[uid] = dict(sender_role=m["sender_role"], last_seen=now(),
                        session_id=m["session_id"], message_id=m["message_id"])


def poll(start=None, timeout=25):
    if start is None:
        recover_commits()
    s = session()
    if (DATA / "bind_state.json").exists():
        raise Error("BIND_INCOMPLETE")
    owner()  # fail closed before entering the long poll
    start = s["cursor"] if start is None else cursor(start)
    rows, end = receive(s, start, timeout)
    seen = set(load(SEEN, []))
    msgs, ids = [], []
    with lock(CONFIG):
        o = owner()  # access may have changed while blocked
        unknown = load(UNKNOWN, {})
        for m in rows:
            mid = m["message_id"]
            if mid in seen or m["seq"] <= start:
                continue
            seen.add(mid)
            ids.append(mid)
            uid, role = m["from_user_id"], m["sender_role"]
            if not ((role == "owner" and uid in o["owner_ids"]) or
                    (role == "visitor" and (o.get("allow_visitors") is True
                                            or uid in o.get("approved_visitors", [])))):
                reject(unknown, m)
                continue
            for k in ("media_path", "media_status", "media_attempts", "media_retry_at", "media_error"):
                m.pop(k, None)
            if m.get("media") is not None:
                m["media_status"] = "pending"
            msgs.append(m)
        if unknown:
            save(UNKNOWN, unknown)
    remember(msgs)
    return {"msgs": msgs, "commit": dict(cursor=end, seen_ids=ids)}


def apply_commit(block):
    """Replayable after interruption between either replace and the HTTP ack."""
    s = session()
    s["cursor"] = max(s["cursor"], cursor(block["cursor"]))
    ids = load(SEEN, []) + block["seen_ids"]
    save(SEEN, list(dict.fromkeys(ids))[-500:])
    save(SESSION, s)
    reply = api("commit", {"cursor": s["cursor"]}, s=s)
    if cursor(reply["cursor"]) < s["cursor"]:
        raise Error("CURSOR_NOT_ACKNOWLEDGED")
    JOURNAL.unlink()
    sync_dir(STATE)


def stage_commit(block):
    """Write under commit.lock, after the previous journal has been replayed."""
    if not isinstance(block, dict) or not isinstance(block.get("seen_ids"), list) or not all(
            map(valid_id, block["seen_ids"])):
        raise Error("INVALID_COMMIT")
    if cursor(block["cursor"]) < session()["cursor"]:
        return False
    save(JOURNAL, {"cursor": block["cursor"], "seen_ids": block["seen_ids"]})
    return True


def commit(block=None):
    with lock(DATA / "commit.lock"):
        if JOURNAL.exists():
            apply_commit(load(JOURNAL))
        if block is not None and stage_commit(block):
            apply_commit(block)


def recover_commits():
    # A claim may have moved a newly landed batch before its journal was written.
    # Snapshot both files together, then release the queue during network I/O.
    with lock(QUEUE):
        blocks = [batch(p).get("commit") for p in (PROCESSING, PENDING)]
    commit()
    for block in blocks:
        if block is not None and cursor(block["cursor"]) > session()["cursor"]:
            commit(block)


def typing(uid, status, sid=None):
    sid = sid or load(CONTACTS, {}).get(uid)
    if not sid:
        raise Error("NO_SESSION")
    api("typing", dict(user_id=uid, session_id=sid, status=status), timeout=4)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def upload(path, data, sid, sha):
    headers = {"X-Filename": urllib.parse.quote(path.name, safe=""),
               "Content-Type": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
               "X-SHA256": sha}
    if sid:
        headers["X-Session-Id"] = sid
    result = api("media/upload", data, headers=headers, timeout=60)
    if result.get("sha256", sha) != sha:
        raise Error("UPLOAD_HASH_MISMATCH")
    return result["media_id"]


@contextlib.contextmanager
def send_audit(key):
    audit = dict(key=key)
    with lock(DATA / "send.lock"):
        try:
            yield audit
        except FAILURES as exc:
            audit["status"] = "rejected" if str(exc) in ("SEND_REJECTED", "KEY_BINDING_MISMATCH") else "error"
            audit["reason"] = str(exc) if isinstance(exc, Error) else type(exc).__name__
            raise
        finally:
            append(DATA / "send_audit.jsonl", dict(audit, ts=now()))


def transmit(ledger, key, entry, audit):
    """Caller holds send.lock. A previous ambiguous attempt can never be unbound."""
    payload = entry["payload"]
    route = "proactive" if entry["proactive"] else "send"
    audit.update(route=route, to_user_id=payload["to_user_id"], session_id=payload["session_id"],
                 kind=payload["kind"], sha256=entry["binding"]["sha256"])
    if entry.get("message_id"):
        audit.update(status="already_sent", message_id=entry["message_id"])
        return "SEND_ALREADY_SENT"
    if key:
        ambiguous = key in ledger and entry.get("status") != "failed"
        entry["status"] = "pending"
        ledger[key] = entry
        save(LEDGER, ledger)
    try:
        result = api(route, payload)
        mid, sid = result["message_id"], result["session_id"]
        if not valid_id(mid) or not valid_id(sid):
            raise Error("INVALID_RESPONSE")
    except FAILURES as exc:
        if key:
            cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            refused = isinstance(cause, (ConnectionRefusedError, socket.gaierror)) or str(exc) in (
                "NO_TOKEN", "TOKEN_EXPIRED", "INVALID_URL", "INVALID_CURSOR",
                "HTTP_400", "HTTP_403", "HTTP_404", "HTTP_413")
            entry["status"] = "failed" if refused and not ambiguous else "unknown"
            save(LEDGER, ledger)
            if str(exc) == "HTTP_409":
                raise Error("KEY_BINDING_MISMATCH") from exc
        raise
    if key:
        entry.update(status="sent", message_id=mid, sent_at=now(), resolved_session=sid)
        save(LEDGER, ledger)
    audit.update(status="sent", message_id=mid, duplicate=result.get("duplicate", False))
    remember([dict(from_user_id=payload["to_user_id"], session_id=sid, message_id=mid,
                   kind=payload["kind"], text=payload["text"])])
    return "SEND_OK:" + mid


def retry_send(key):
    with send_audit(key) as audit:
        ledger = load(LEDGER, {})
        entry = ledger.get(key)
        if not entry or "payload" not in entry:
            raise Error("SEND_PAYLOAD_UNAVAILABLE")
        return transmit(ledger, key, entry, audit)


def send(uid, sid, text="", *, key=None, reply=None, proactive=False, kind="text", path=None):
    with send_audit(key) as audit:
        audit.update(to_user_id=uid, session_id=sid, kind=kind, route="proactive" if proactive else "send")
        if kind == "text" and (not text.strip() or text.lstrip().startswith("--")):
            raise Error("SEND_REJECTED")
        if not valid_id(uid) or (not proactive and not valid_id(sid)) or (
                key is not None and not valid_id(key)):
            raise Error("SEND_REJECTED")
        if path:
            limit = int(os.getenv("MUSE_WEB_MAX_MEDIA_BYTES", 20 * 1024**2))
            if not path.is_file() or path.stat().st_size > limit:
                raise Error("INVALID_UPLOAD")
        data = path.read_bytes() if path else text.encode()
        sha = digest(data)
        audit["sha256"] = sha
        binding = dict(to_user_id=uid, session_id=sid, sha256=sha, kind=kind, reply_to_id=reply)
        ledger = load(LEDGER, {}) if key else {}
        entry = ledger.get(key, {"binding": binding})
        if entry["binding"] != binding or entry.get("proactive", proactive) != proactive:
            if entry.get("status") != "failed":
                raise Error("KEY_BINDING_MISMATCH")
            entry = dict(binding=binding, status="failed")
        if path and not entry.get("media_id"):
            entry["media_id"] = upload(path, data, sid, sha)
        payload = dict(to_user_id=uid, session_id=sid, kind=kind, text=text,
                       idempotency_key=key, reply_to_id=reply, media_id=entry.get("media_id"))
        if entry.get("payload", payload) != payload and entry.get("status") != "failed":
            raise Error("KEY_BINDING_MISMATCH")
        entry.update(payload=payload, proactive=proactive)
        return transmit(ledger, key, entry, audit)


def bind(timeout, force):
    claim = DATA / "bind_state.json"
    with lock(DRIVER, False):
        session()
        commit()
        pending = load(claim)
        if OWNER.exists():
            try:
                bound = owner()
            except Error:
                if not force:
                    print("BIND_OWNER_CONFIG_ERROR")
                    return 1
            else:
                if not pending and not force:
                    print("ALREADY_BOUND:" + bound["owner_id"])
                    return 0
        if not pending:
            print(f"BIND_WAITING:{timeout}", flush=True)
            deadline = time.monotonic() + timeout
            while (left := deadline - time.monotonic()) > 0:
                s = session()
                try:
                    # Consume at most the binding message. Leave follow-ups for Muse.
                    rows, end = receive(s, s["cursor"], min(25, math.ceil(left)), 1, left)
                except FAILURES as exc:
                    if str(exc) == "TOKEN_EXPIRED":
                        raise
                    time.sleep(min(1, max(0, deadline - time.monotonic())))
                    continue
                if not rows or end <= s["cursor"]:
                    time.sleep(min(0.2, max(0, deadline - time.monotonic())))
                    continue
                m = rows[0]
                if m["sender_role"] != "owner" or m["message_id"] in load(SEEN, []):
                    if m["sender_role"] != "owner":
                        with lock(CONFIG):
                            unknown = load(UNKNOWN, {})
                            reject(unknown, m)
                            save(UNKNOWN, unknown)
                    commit(dict(cursor=end, seen_ids=[m["message_id"]]))
                    continue
                pending = dict(owner_id=m["from_user_id"], session_id=m["session_id"],
                               message_id=m["message_id"], cursor=end)
                save(claim, pending)
                break
            else:
                print("BIND_TIMEOUT")
                return 3
        uid = pending["owner_id"]
        mid = pending["message_id"]
        with lock(CONFIG):
            save(OWNER, dict(owner_id=uid, owner_ids=[uid], approved_visitors=[], allow_visitors=False))
        for i, line in enumerate(("Muse is connected to this website.", "You can chat with me here now.")):
            send(uid, pending["session_id"], line, key=f"bind-{mid}-{i}")
        commit(dict(cursor=pending["cursor"], seen_ids=[mid]))
        claim.unlink()
        print("BIND_OK:" + uid)
        return 0


def media_paths(media):
    mid = media["media_id"]
    if not isinstance(mid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", mid):
        raise Error("INVALID_MEDIA_ID")
    suffix = Path(media.get("filename", "")).suffix
    if not re.fullmatch(r"\.[a-zA-Z0-9]{1,10}", suffix):
        suffix = ".bin"
    path = MEDIA / ("web-" + mid + suffix)
    return path, path.with_name(path.name + ".part")


def file_hash(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def download(media):
    final, part = media_paths(media)
    s = session()
    # Construct the URL from a validated opaque ID. Never join an untrusted URL.
    route = API + "media/" + media["media_id"]
    prefix = urllib.parse.urlsplit(s["server_url"]).path.rstrip("/")
    if media.get("download_path", route) not in (route, prefix + route):
        raise Error("UNSAFE_DOWNLOAD_PATH")
    size = cursor(media["size_bytes"])
    sha = str(media["sha256"]).lower()
    if size > int(os.getenv("MUSE_WEB_MAX_MEDIA_BYTES", 20 * 1024**2)) or not re.fullmatch("[a-f0-9]{64}", sha):
        raise Error("INVALID_MEDIA_METADATA")
    MEDIA.mkdir(mode=0o700, parents=True, exist_ok=True)
    if part.is_symlink() or final.is_symlink():
        raise Error("INVALID_MEDIA_PATH")
    if final.exists() and final.stat().st_size == size and file_hash(final) == sha:
        return str(final)
    start = part.stat().st_size if part.exists() else 0
    if start > size:
        part.unlink()
        start = 0
    if start < size or not part.exists():
        headers = {"Range": f"bytes={start}-"} if start else {}
        with request(s["server_url"] + route, s["bridge_token"], headers=headers, timeout=15) as r:
            if r.status == 200:
                start = 0  # Range ignored, truncate before writing
            elif r.status != 206 or r.headers.get("Content-Range") != f"bytes {start}-{size-1}/{size}":
                raise Error("INVALID_CONTENT_RANGE")
            flags = os.O_CREAT | os.O_WRONLY | (os.O_APPEND if start else os.O_TRUNC)
            with os.fdopen(os.open(part, flags, 0o600), "ab" if start else "wb") as f:
                remaining = size - start
                while chunk := r.read(min(65536, remaining + 1)):
                    if len(chunk) > remaining:
                        raise Error("MEDIA_SIZE_MISMATCH")
                    f.write(chunk)
                    remaining -= len(chunk)
                f.flush()
                os.fsync(f.fileno())
    if part.stat().st_size != size:
        raise Error("SHORT_DOWNLOAD")
    if file_hash(part) != sha:
        part.unlink()
        raise Error("SHA256_MISMATCH")
    os.replace(part, final)
    sync_dir(MEDIA)
    return str(final)


def batch(path):
    obj = load(path, {"msgs": []})
    if not isinstance(obj, dict) or not isinstance(obj.get("msgs"), list):
        raise Error("INVALID_BATCH")
    return obj


def fetch_media(path=None, limit=None):
    """Perform one pass. Do not hold the queue lock during network IO."""
    count = 0
    with lock(DATA / "media.lock"):
        for p in ([path] if path else [PROCESSING, PENDING]):
            for m in batch(p)["msgs"]:
                if m.get("media_status") not in ("pending", "retry_wait") or m.get("media_retry_at", 0) > now():
                    continue
                attempts = m.get("media_attempts", 0) + 1
                patch = dict(media_attempts=attempts)
                try:
                    patch.update(media_path=download(m["media"]), media_status="ready")
                except FAILURES as exc:
                    patch.update(media_error=str(exc) if isinstance(exc, Error) else type(exc).__name__,
                                 media_status="failed" if attempts >= 5 else "retry_wait",
                                 media_retry_at=now() + 2**attempts)
                with lock(QUEUE):
                    # A worker may have claimed, completed or recycled this batch.
                    for target in ([PENDING, PROCESSING] if p in (PENDING, PROCESSING) else [p]):
                        current = batch(target)
                        row = next((r for r in current["msgs"] if r["message_id"] == m["message_id"]
                                    and r.get("media") == m["media"]), None)
                        if row is None:
                            continue
                        row.pop("media_retry_at", None)
                        row.pop("media_error", None)
                        row.update(patch)
                        save(target, current)
                        break
                if "media_path" in patch:
                    with lock(DATA / "cache.lock"):
                        quotes = load(QUOTES, {})
                        if m["message_id"] in quotes:
                            quotes[m["message_id"]]["media_path"] = patch["media_path"]
                            save(QUOTES, quotes)
                count += 1
                if limit and count >= limit:
                    return count
    return count


def prune(days, mb, dry):
    if min(days, mb) < 0:
        raise Error("INVALID_LIMIT")
    with lock(DATA / "media.lock"), lock(QUEUE):
        keep = set()
        for path in (PENDING, PROCESSING):
            for m in batch(path)["msgs"]:
                if m.get("media_path"):
                    keep.add(Path(m["media_path"]))
                if m.get("media"):
                    keep.update(media_paths(m["media"]))
        files = sorted((p for p in MEDIA.glob("*") if not p.is_symlink() and p.is_file()),
                       key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        deleted = 0
        for p in files:
            if p not in keep and (age(p) > days * DAY or total > mb * 1024**2):
                total -= p.stat().st_size
                deleted += 1
                if not dry:
                    p.unlink()
        return dict(dry_run=dry, removed=deleted, remaining_bytes=total)


def cycle(timeout=25):
    """One hybrid round, called under the shared driver lock."""
    if (DATA / "standalone-burst.json").exists():
        raise Error("STANDALONE_BURST_PENDING")
    count = 0
    if PENDING.exists():
        recover_commits()
    else:
        payload = poll(timeout=timeout)
        msgs, block = payload["msgs"], payload["commit"]
        if msgs:
            with lock(QUEUE):
                if PENDING.exists():  # stale lease recovered while polling
                    return 0
                save(PENDING, {"msgs": msgs, "commit": block, "landed_at": now()})
            count = len(msgs)
            m = msgs[0]
            with contextlib.suppress(*FAILURES):
                typing(m["from_user_id"], "start", m["session_id"])
        if block["seen_ids"] or block["cursor"] > session()["cursor"]:
            commit(block)
    fetch_media(limit=1)
    return count


def problem(exc):
    return str(exc) if isinstance(exc, Error) else type(exc).__name__


def daemon(once=False, timeout=25):
    with lock(DRIVER, False):
        while True:
            save(DAEMON_HEART, now())
            try:
                count = cycle(timeout)
                status = dict(ok=True, msgs=count, ts=now())
            except FAILURES as exc:
                status = dict(ok=False, error=problem(exc), ts=now())
            save(STATUS, status)
            save(DAEMON_HEART, now())
            if once:
                print(json.dumps(status))
                return int(not status["ok"])
            time.sleep(0.3 if status["ok"] else 5)


def lease(action, token=None):
    """Only the current lease holder may acknowledge or renew a claim."""
    with lock(QUEUE):
        if action == "claim":
            if PROCESSING.exists() or not PENDING.exists():
                raise Error("NO_CLAIM")
            obj = batch(PENDING)
            obj.update(lease=secrets.token_hex(16), lease_at=now())
            save(PENDING, obj)
            os.replace(PENDING, PROCESSING)
            print(obj["lease"])
        else:
            obj = batch(PROCESSING)
            if not token or obj.get("lease") != token:
                raise Error("LEASE_LOST")
            if action == "renew":
                obj["lease_at"] = now()
                save(PROCESSING, obj)
            else:
                # A fast worker can finish even before the driver stages its
                # journal. Never unlink the last durable copy of that commit.
                if "commit" in obj and cursor(obj["commit"]["cursor"]) > session()["cursor"]:
                    with lock(DATA / "commit.lock"):
                        block = obj["commit"]
                        if not JOURNAL.exists() and block["cursor"] > session()["cursor"]:
                            stage_commit(block)
                PROCESSING.unlink()
        sync_dir(STATE)


def recycle():
    with lock(QUEUE):
        if PROCESSING.exists():
            obj = batch(PROCESSING)
            if now() - obj.get("lease_at", PROCESSING.stat().st_mtime) >= 600:
                obj.pop("lease", None)
                obj.pop("lease_at", None)
                # A newer batch can already be waiting. Merge before unlinking
                # the stale claim, deduping if interrupted between these steps.
                old_ids = {m["message_id"] for m in obj["msgs"]}
                waiting = batch(PENDING)
                obj["msgs"].extend(m for m in waiting["msgs"] if m["message_id"] not in old_ids)
                if "commit" in waiting:
                    older = obj.get("commit", {"cursor": 0, "seen_ids": []})
                    newer = waiting["commit"]
                    obj["commit"] = dict(cursor=max(older["cursor"], newer["cursor"]),
                                         seen_ids=list(dict.fromkeys(older["seen_ids"] + newer["seen_ids"])))
                save(PENDING, obj)
                PROCESSING.unlink()
                sync_dir(STATE)
                return True
    return False


def hook_alert(error):
    path = STATE / "muse-web-alert-state.json"
    state = load(path, {})
    if not error:
        if state:
            path.unlink()
            if state.get("sent"):
                return "recovered", {"previous": state["error"]}
        return None
    if error != state.get("error"):
        state = dict(error=error, since=now())
    elapsed = now() - state["since"]
    names = {"TOKEN_EXPIRED": "token_expired", "NO_TOKEN": "no_token",
             "BIND_INCOMPLETE": "bind_incomplete", "STANDALONE_BURST_PENDING": "standalone_burst_pending",
             "OWNER_CONFIG_ERROR": "owner_config_failing", "DAEMON_STALE": "daemon_stale",
             "INVALID_BATCH": "pending_corrupt", "COMMIT_PENDING": "commit_failing"}
    due = (error in names or elapsed >= 600) and now() - state.get("sent", 0) >= 3600
    if due:
        state["sent"] = now()
    save(path, state)
    if due:
        return names.get(error, "poll_failing"), {"error": error, "minutes": elapsed // 60}


def hook_step(timeout):
    with lock(STATE / "muse-web-watch.lock", False):
        save(HEART, now())
        error = None
        recycled = False
        count = 0
        try:
            recycled = recycle()
            try:
                with lock(DRIVER, False):
                    cycle(timeout)
            except Busy:
                # Hybrid daemon owns polling. Hook still owns worker wakeups.
                if age(DAEMON_HEART) < 60:
                    status = load(STATUS, {})
                    error = status.get("error")
                elif DAEMON_HEART.exists():
                    error = "DAEMON_STALE"
        except FAILURES as exc:
            error = problem(exc)
        try:
            with lock(QUEUE):
                count = len(batch(PENDING)["msgs"])
                if PENDING.exists() and not count:
                    error = "INVALID_BATCH"
        except FAILURES:
            error = "INVALID_BATCH"
        if JOURNAL.exists() and age(JOURNAL) > 30 and error != "TOKEN_EXPIRED":
            error = "COMMIT_PENDING"
        alert = hook_alert(error)
        if alert:
            return alert
        if count and not PROCESSING.exists() and age(WARM) >= 20:
            return "pending_web_messages", dict(count=count, pending_file=str(PENDING), recycled=recycled)
        return "silent", {}


def warm_wait():
    start = now()
    since = load(WARM, {}).get("since", start)
    cap = since + int(os.getenv("MUSE_WEB_WARM_TOTAL", 1800))
    deadline = min(cap, start + int(os.getenv("MUSE_WEB_WARM_IDLE", 180)))
    while now() < deadline:
        save(WARM, dict(since=since, heartbeat=now(), until=cap))
        if PENDING.exists() and not PROCESSING.exists():
            print("NEW_MESSAGES")
            return
        time.sleep(max(1, min(int(os.getenv("MUSE_WEB_WARM_POLL", 5)), deadline - now(), 10)))
    WARM.unlink(missing_ok=True)
    print("TOTAL_CAP" if now() >= cap else "IDLE_TIMEOUT")


def stats():
    sent = 0
    with lock(DATA / "send.lock"):
        audit = DATA / "send_audit.jsonl"
        if audit.exists():
            with audit.open(encoding="utf-8") as f:
                for line in f:
                    with contextlib.suppress(ValueError):
                        sent += json.loads(line).get("status") == "sent"
    with lock(QUEUE):
        return dict(cursor=load(SESSION, {}).get("cursor"), seen_ids=len(load(SEEN, [])),
                    pending=len(batch(PENDING)["msgs"]), processing=len(batch(PROCESSING)["msgs"]),
                    commit_pending=JOURNAL.exists(), unknown_senders=len(load(UNKNOWN, {})),
                    sent=sent,
                    media_bytes=sum(p.stat().st_size for p in MEDIA.glob("*") if p.is_file()))


def check(cmd, offline=False, no_send=False):
    warnings, errors = [], []
    try:
        session()
        if not offline:
            api("health")
        if not OWNER.exists():
            warnings.append("UNBOUND")
        else:
            owner()
        if JOURNAL.exists():
            warnings.append("COMMIT_PENDING")
        if PENDING.exists() and age(PENDING) > 600:
            warnings.append("PENDING_STALE")
        if cmd == "preflight":
            for folder in (DATA, STATE):
                folder.mkdir(parents=True, exist_ok=True, mode=0o700)
                with tempfile.TemporaryFile(dir=folder):
                    pass
            stats()
        if cmd == "smoke-test" and not no_send:
            send(owner()["owner_id"], None, "Muse website bridge smoke test", proactive=True)
    except FAILURES as exc:
        errors.append(problem(exc))
    print(json.dumps(dict(ok=not errors and not warnings, warnings=warnings, errors=errors)))
    return 2 if errors else int(bool(warnings))


def watchdog(max_age):
    state = STATE / "muse-web-watchdog-state.json"
    with lock(STATE / "muse-web-watchdog.lock"):
        if age(STATE / "muse-web-watchdog-off") < DAY:
            print("WATCHDOG_DISABLED")
            return 0
        if age(HEART) > max_age * 60:
            print("WATCHDOG_STALE" if state.exists() else "WATCHDOG_ALERT")
            save(state, now())
            return 1
        print("WATCHDOG_RECOVERED" if state.exists() else "WATCHDOG_OK")
        state.unlink(missing_ok=True)
        return 0


def pending_watchdog():
    marker = STATE / "muse-web-pending-alert.json"
    with lock(QUEUE):
        obj = batch(PENDING)
        rows = obj["msgs"]
        elapsed = now() - obj["landed_at"] if "landed_at" in obj else age(PENDING)
        if not rows or PROCESSING.exists() or elapsed < 60:
            marker.unlink(missing_ok=True)
        elif load(marker) != rows[0]["message_id"] or age(marker) >= 3600:
            save(marker, rows[0]["message_id"])
            print(f"PENDING_UNCLAIMED count={len(rows)} seconds={int(elapsed)}")


def chatlog(rotate):
    path = DATA / "chatlog.jsonl"
    with lock(DATA / "chatlog.lock"):
        if path.exists() and path.stat().st_size:
            stamp = time.strftime("%Y-%m", time.localtime(path.stat().st_mtime))
            if rotate or stamp != time.strftime("%Y-%m"):
                dest = DATA / f"chatlog-{stamp}-{time.time_ns()}.jsonl"
                os.replace(path, dest)
                sync_dir(DATA)
        if rotate:
            print("ROTATE_OK")
        else:
            n = 0
            for line in sys.stdin:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    obj = line.rstrip("\r\n")
                append(path, obj if isinstance(obj, dict) else dict(ts=now(), text=obj))
                n += 1
            print(f"APPEND_OK:{n}")


def maintenance():
    path = STATE / "muse-web-dispatch-state.json"
    with lock(STATE / "muse-web-dispatch.lock", False):
        state = load(path, {})
        month = time.strftime("%Y-%m")
        if state.get("month") != month:
            log = DATA / "chatlog.jsonl"
            if log.exists() and time.strftime("%Y-%m", time.localtime(log.stat().st_mtime)) != month:
                chatlog(True)
            state["month"] = month
        if now() - state.get("prune", 0) >= DAY:
            prune(30, 500, False)
            state["prune"] = now()
        save(path, state)


def cli(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    subs = parser.add_subparsers(dest="cmd", required=True)

    def command(name):
        return subs.add_parser(name, allow_abbrev=False)

    for name in ("init", "pair"):
        p = command(name)
        p.add_argument("server_url")
        p.add_argument("credential", metavar="bridge_token" if name == "init" else "pair_code")
    p = command("bind")
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--force", action="store_true")
    for name in ("poll", "daemon", "hook-step"):
        p = command(name)
        p.add_argument("--timeout", type=int, default=25)
        if name == "daemon":
            p.add_argument("--once", action="store_true")
    command("commit")
    command("retry-send").add_argument("key")
    for route in ("send", "proactive"):
        for suffix in ("", "-image", "-file"):
            p = command(route + suffix)
            p.add_argument("uid")
            p.add_argument("--session" if route == "proactive" else "session")
            p.add_argument("content", metavar="path" if suffix else "text")
            p.add_argument("--key")
            p.add_argument("--reply-to")
    p = command("typing")
    p.add_argument("uid")
    p.add_argument("status", choices=["start", "stop"])
    p.add_argument("--session")
    command("fetch-media").add_argument("--batch", type=Path)
    command("allow-visitors").add_argument("toggle", choices=["on", "off"])
    command("approve-sender").add_argument("uid")
    command("health").add_argument("--offline", action="store_true")
    command("smoke-test").add_argument("--no-send", action="store_true")
    command("watchdog").add_argument("--max-age-mins", type=float, default=30)
    p = command("prune-media")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--max-days", type=float, default=30)
    p.add_argument("--max-mb", type=float, default=500)
    for name in ("preflight", "stats", "append-chatlog", "rotate-chatlog", "warm-wait",
                 "claim", "maintenance", "pending-watchdog"):
        command(name)
    for name in ("renew", "finish"):
        command(name).add_argument("token")
    # argparse would discard flag-shaped text as a parse error before auditing it.
    if argv and argv[0] in ("send", "proactive"):
        i = 3 if argv[0] == "send" else 2
        if (len(argv) >= i and not any(x in ("-h", "--help") for x in argv[1:i])
                and (len(argv) == i or argv[i].startswith("--"))):
            # The documented positional slot is mandatory. Never reinterpret
            # an option value as message text when the text was omitted.
            send(argv[1], argv[2] if i == 3 else None, proactive=i == 2)
    a = parser.parse_args(argv)
    cmd = a.cmd
    if cmd in ("init", "pair"):
        configure(cmd, a.server_url, a.credential)
        print(cmd.upper() + "_OK")
    elif cmd == "bind":
        return bind(max(0, a.timeout), a.force)
    elif cmd == "poll":
        print(json.dumps(poll(timeout=max(1, min(a.timeout, 30))), ensure_ascii=False))
    elif cmd == "commit":
        block = json.load(sys.stdin)
        if not isinstance(block, dict) or ("commit" in block and not isinstance(block["commit"], dict)):
            raise Error("INVALID_COMMIT")
        commit(block.get("commit", block))
        print("COMMIT_OK")
    elif cmd == "retry-send":
        print(retry_send(a.key))
    elif cmd.startswith(("send", "proactive")):
        kind = cmd.partition("-")[2] or "text"
        path = Path(a.content) if kind != "text" else None
        text = "" if path else (sys.stdin.read() if a.content == "-" else a.content)
        print(send(a.uid, a.session, text, key=a.key, reply=a.reply_to,
                   proactive=cmd.startswith("proactive"), kind=kind, path=path))
    elif cmd == "typing":
        typing(a.uid, a.status, a.session)
        print("TYPING_OK")
    elif cmd == "fetch-media":
        print(f"FETCH_OK:{fetch_media(a.batch.absolute() if a.batch else None)}")
    elif cmd == "daemon":
        return daemon(a.once, max(1, min(a.timeout, 30)))
    elif cmd == "allow-visitors":
        change_access(toggle=a.toggle)
        print("VISITORS_" + a.toggle.upper())
    elif cmd == "approve-sender":
        change_access(uid=a.uid)
        print("APPROVED:" + a.uid)
    elif cmd in ("health", "preflight", "smoke-test"):
        return check(cmd, getattr(a, "offline", False), getattr(a, "no_send", False))
    elif cmd == "stats":
        print(json.dumps(stats()))
    elif cmd == "watchdog":
        return watchdog(a.max_age_mins)
    elif cmd == "prune-media":
        print(json.dumps(prune(a.max_days, a.max_mb, a.dry_run)))
    elif cmd in ("append-chatlog", "rotate-chatlog"):
        chatlog(cmd == "rotate-chatlog")
    elif cmd == "hook-step":
        event, data = hook_step(max(1, min(a.timeout, 30)))
        print(event, json.dumps(data), sep="\t")
    elif cmd in ("claim", "renew", "finish"):
        lease(cmd, getattr(a, "token", None))
    elif cmd == "warm-wait":
        warm_wait()
    elif cmd == "maintenance":
        maintenance()
    elif cmd == "pending-watchdog":
        pending_watchdog()
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        return cli(argv)
    except Busy:
        print("BIND_DRIVER_RUNNING" if argv[0] == "bind" else "DRIVER_RUNNING")
        return 5
    except FAILURES as exc:
        msg = problem(exc)
        if argv and argv[0] == "poll" and msg not in ("NO_TOKEN", "TOKEN_EXPIRED", "OWNER_CONFIG_ERROR"):
            msg = "POLL_ERROR:" + msg
        print(msg)
        return 2 if msg == "TOKEN_EXPIRED" else 1


if __name__ == "__main__":
    for stream in (sys.stdin, sys.stdout):
        if stream is not None:
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())

