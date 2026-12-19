"""Windows/Linux client contract tests. No external network, credentials or services."""
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BASE = "/blog/muse/api/bridge/v1/"
CONTENT = b"0123456789" * 100
SHA = hashlib.sha256(CONTENT).hexdigest()


def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def message(seq, user="ada", role="owner", sid="one", **values):
    row = dict(seq=seq, message_id=f"in{seq}", session_id=sid, from_user_id=user,
               sender_role=role, kind="text", text=f"line {seq}", created_at=int(time.time()))
    row.update(values)
    return row


def attachment(**values):
    media = dict(media_id="med_1", filename="../../图片.png", size_bytes=len(CONTENT),
                 sha256=SHA, download_path="/api/bridge/v1/media/med_1")
    media.update(values)
    return message(1, kind="image", media=media)


class Relay(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, status=200, payload=None, **headers):
        data = payload if isinstance(payload, bytes) else json.dumps({"ok": True, **(payload or {})}).encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        app = self.server
        route = self.path.removeprefix(BASE)
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = raw if route == "media/upload" else json.loads(raw or b"{}")
        auth = self.headers.get("Authorization")
        app.calls.append((route, body, self.headers))
        if route == "pair":
            if auth or body["pair_code"] != "code" or app.paired:
                return self.respond(401)
            app.paired = True
            return self.respond(payload=dict(bridge_token="test-token", server_version="1", **app.pair_fields))
        if route == "/llm/chat/completions" and auth == "Bearer llm-secret":
            return self.respond(payload={"choices": [{"message": {"content": "A reply"}}]})
        if auth != "Bearer test-token":
            return self.respond(401)
        if app.fail == route:
            return self.respond(app.fail_status)
        if route == "health":
            return self.respond(payload=dict(bridge_cursor=app.cursor, server_version="1"))
        if route == "poll":
            rows = [m for m in app.rows if m["seq"] > body["cursor"]][:body["limit"]]
            end = rows[-1]["seq"] if rows else body["cursor"]
            return self.respond(payload=dict(msgs=rows, cursor=end + app.offset))
        if route == "commit":
            app.cursor = max(app.cursor, body["cursor"])
            return self.respond(payload=dict(cursor=app.cursor))
        if route in ("send", "proactive"):
            key = body["idempotency_key"]
            if key and key in app.sent and app.sent[key] != body:
                return self.respond(409)
            duplicate = key in app.sent
            app.sent[key] = body
            return self.respond(payload=dict(message_id=f"out{len(app.sent)}",
                                             session_id=body["session_id"] or "default", duplicate=duplicate))
        if route == "typing":
            return self.respond()
        if route == "media/upload":
            return self.respond(payload=dict(media_id="uploaded", sha256=hashlib.sha256(raw).hexdigest()))
        if route == "media/med_1":
            if app.redirect:
                return self.respond(302, Location=BASE + "redirect-target")
            if app.short:
                return self.respond(payload=CONTENT[:123])
            if "Range" in self.headers:
                start = int(self.headers["Range"][6:-1])
                return self.respond(206, CONTENT[start:], **{"Content-Range": f"bytes {start}-999/1000"})
            return self.respond(payload=CONTENT)
        self.respond(404)

    do_POST = do_GET


class ClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
        cls.url = f"http://127.0.0.1:{cls.app.server_port}/blog/muse"
        cls.thread = threading.Thread(target=cls.app.serve_forever, args=(0.02,), daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.app.shutdown()
        cls.thread.join()
        cls.app.server_close()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, MUSE_WEB_DATA_DIR=str(self.root / "data"),
                         MUSE_WEB_HOOK_STATE_DIR=str(self.root / "state"),
                         MERGE_WINDOW="0", NO_PROXY="127.0.0.1")
        env.start()
        self.addCleanup(env.stop)
        self.b = module("bridge")
        with patch.dict(sys.modules, bridge=self.b):
            self.d = module("daemon")
        self.app.calls = []
        self.app.rows = []
        self.app.sent = {}
        self.app.cursor = self.app.offset = 0
        self.app.short = self.app.redirect = self.app.paired = False
        self.app.fail = None
        self.app.fail_status = 503
        self.app.pair_fields = {}

    def cli(self, *args, stdin="", rc=0):
        output = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(stdin)), contextlib.redirect_stdout(output):
            actual = self.b.main(list(map(str, args)))
        self.assertEqual(actual, rc, (args, output.getvalue()))
        return output.getvalue().strip()

    def ready(self):
        self.cli("init", self.url + "/", "test-token")
        self.b.save(self.b.OWNER, dict(owner_id="ada", owner_ids=["ada"], allow_visitors=False))

    def calls(self, route):
        return [c for c in self.app.calls if c[0] == route]

    def test_auth_pair_and_invalid_url(self):
        self.assertEqual(self.cli("poll", rc=1), "NO_TOKEN")
        for url in ("file:///etc/passwd", "https://user@relay", "http://example.com/a?b", "//evil"):
            self.cli("init", url, "x", rc=1)
        self.assertEqual(self.app.calls, [])
        self.assertEqual(self.cli("init", self.url, "wrong", rc=2), "TOKEN_EXPIRED")
        self.assertFalse(self.b.SESSION.exists())
        self.cli("pair", self.url, "code")
        self.cli("pair", self.url, "code", rc=1)
        self.assertEqual(self.b.session()["bridge_token"], "test-token")
        if os.name != "nt":
            self.assertEqual(self.b.SESSION.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.cli("poll", rc=1), "OWNER_CONFIG_ERROR")
        self.b.save(self.b.OWNER, dict(owner_id="ada", owner_ids=["ada"], allow_visitors="false"))
        self.assertEqual(self.cli("poll", rc=1), "OWNER_CONFIG_ERROR")

    def test_two_phase_and_monotonic_cursor(self):
        self.ready()
        b = self.b
        self.app.rows = [message(1), message(2, reply_to_id="in1"), message(3, message_id="in1")]
        payload = json.loads(self.cli("poll"))
        self.assertEqual(payload, b.poll())
        self.assertEqual(len(payload["msgs"]), 2)
        self.assertEqual(payload["msgs"][1]["quoted_text"], "line 1")
        self.assertEqual(b.session()["cursor"], 0)
        self.assertFalse(b.SEEN.exists())
        self.assertEqual(self.app.cursor, 0)
        self.assertEqual(self.cli("commit", stdin=json.dumps(payload["commit"])), "COMMIT_OK")
        self.assertEqual(b.load(b.SEEN), ["in1", "in2"])
        self.assertEqual(b.session()["cursor"], 3)
        self.assertEqual(self.app.cursor, 3)
        b.commit(dict(cursor=1, seen_ids=[]))
        self.assertEqual(b.session()["cursor"], 3)
        self.assertEqual(b.poll()["msgs"], [])
        b.commit(dict(cursor=700, seen_ids=list(map(str, range(700)))))
        self.assertEqual(b.load(b.SEEN), list(map(str, range(200, 700))))
        self.cli("commit", stdin='{"cursor":false,"seen_ids":[]}', rc=1)
        self.app.offset = 99
        self.assertTrue(self.cli("poll", rc=1).startswith("POLL_ERROR:"))
        self.assertEqual(self.app.cursor, 700)

    def test_allowlist_and_unknown(self):
        self.ready()
        self.app.rows = [message(1), message(2, "bob", "visitor", "v", reply_to_id="in1"),
                         message(3, "eve", "owner", "e")]
        self.assertEqual(len(self.b.poll()["msgs"]), 1)
        self.assertEqual(set(self.b.load(self.b.UNKNOWN)), {"bob", "eve"})
        self.cli("allow-visitors", "on")
        rows = self.b.poll()["msgs"]
        self.assertEqual(len(rows), 2)
        self.assertFalse(rows[1].get("quoted_text"))
        self.cli("allow-visitors", "off")
        self.cli("approve-sender", "stranger", rc=1)
        self.cli("approve-sender", "bob")
        self.assertNotIn("bob", self.b.load(self.b.UNKNOWN))
        self.assertEqual(self.b.owner()["owner_ids"], ["ada"])
        self.assertEqual(self.b.owner()["approved_visitors"], ["bob"])
        self.assertEqual(len(self.b.poll()["msgs"]), 2)
        self.cli("approve-sender", "eve")
        self.assertEqual(self.b.owner()["owner_ids"], ["ada", "eve"])
        self.app.rows.extend([message(4, "bob", "owner"), message(5, "ada", "visitor"),
                              message(6, "ada", "other")])
        self.assertEqual([m["seq"] for m in self.b.poll()["msgs"]], [1, 2, 3])
        self.cli("approve-sender", "ada", rc=1)
        self.cli("allow-visitors", "on")
        self.assertEqual([m["seq"] for m in self.b.poll()["msgs"]], [1, 2, 3, 5])
        self.b.save(self.b.OWNER, dict(self.b.owner(), approved_visitors="bob"))
        self.assertEqual(self.cli("poll", rc=1), "OWNER_CONFIG_ERROR")

    def test_pair_cursor_validated_before_single_write(self):
        b = self.b
        self.app.pair_fields = {"bridge_cursor": False}
        with patch.object(b, "save", wraps=b.save) as save:
            self.assertEqual(self.cli("pair", self.url, "code", rc=1), "INVALID_CURSOR")
            save.assert_not_called()
            self.app.paired = False
            self.app.pair_fields = {"bridge_cursor": 23}
            self.cli("pair", self.url, "code")
            save.assert_called_once()
            self.assertEqual(b.session()["cursor"], 23)
        self.assertFalse(self.calls("health"))

    def test_pair_resumes_server_cursor_and_refresh_keeps_local_progress(self):
        self.app.cursor = 123
        self.cli("pair", self.url, "code")
        self.assertEqual(self.b.session()["cursor"], 123)
        self.assertEqual(len(self.calls("health")), 1)
        self.app.cursor = 200
        self.cli("init", self.url, "test-token")
        self.assertEqual(self.b.session()["cursor"], 123)

    def test_interrupted_commit_between_local_writes(self):
        self.ready()
        b = self.b
        save = b.save

        def interrupt(path, value):
            if path == b.SESSION:
                raise OSError("interrupted session write")
            save(path, value)

        with patch.object(b, "save", side_effect=interrupt), self.assertRaises(OSError):
            b.commit(dict(cursor=5, seen_ids=["id5"]))
        self.assertEqual(b.load(b.SEEN), ["id5"])
        self.assertEqual(b.session()["cursor"], 0)
        self.assertFalse(self.calls("commit"))
        self.assertTrue(b.JOURNAL.exists())
        b.commit()
        self.assertEqual(b.load(b.SEEN), ["id5"])
        self.assertEqual(b.session()["cursor"], 5)
        self.assertEqual(self.app.cursor, 5)
        self.assertFalse(b.JOURNAL.exists())

    def test_bind_window_and_driver_lock(self):
        b = self.b
        self.cli("init", self.url, "test-token")
        self.assertIn("BIND_TIMEOUT", self.cli("bind", "--timeout", "0", rc=3))
        with b.lock(b.DRIVER):
            self.assertEqual(self.cli("bind", rc=5), "BIND_DRIVER_RUNNING")
        b.save(b.OWNER, {})
        self.assertEqual(self.cli("bind", rc=1), "BIND_OWNER_CONFIG_ERROR")
        self.app.rows = [message(1, "intruder", "visitor"), message(2), message(3)]
        out = self.cli("bind", "--force", "--timeout", "3")
        self.assertEqual(out.splitlines(), ["BIND_WAITING:3", "BIND_OK:ada"])
        self.assertEqual(b.owner(), dict(owner_id="ada", owner_ids=["ada"], approved_visitors=[],
                                         allow_visitors=False))
        self.assertEqual(self.app.cursor, 2)
        self.assertEqual(len(self.calls("send")), 2)
        self.assertEqual(self.cli("bind"), "ALREADY_BOUND:ada")
        self.assertEqual(b.poll()["msgs"][0]["seq"], 3)

    def test_bind_resumes_interrupted_welcome(self):
        self.cli("init", self.url, "test-token")
        self.app.rows = [message(1)]
        self.app.fail = "send"
        self.cli("bind", "--timeout", "2", rc=1)
        self.assertEqual(self.app.cursor, 0)
        self.app.fail = None
        self.assertEqual(self.cli("bind"), "BIND_OK:ada")
        self.assertEqual(self.app.cursor, 1)

    def test_send_guard_binding_audit_quote_and_typing(self):
        self.ready()
        for text in ("", " \n", "--key", "  --bad"):
            self.assertIn("REJECTED", self.cli("send", "ada", "one", text, rc=1))
        self.cli("proactive", "ada", "-", stdin="--session", rc=1)
        self.cli("send", "ada", "one", "--key", "missing-text", rc=1)
        self.cli("proactive", "ada", "--session", "missing-text", rc=1)
        self.assertFalse(self.calls("send"))
        self.assertFalse(self.calls("proactive"))
        self.cli("send", "ada", "one", "-", "--key", "k", "--reply-to", "in0", stdin="你好")
        self.assertEqual(self.calls("send")[0][1]["reply_to_id"], "in0")
        self.assertEqual(self.cli("send", "ada", "one", "你好", "--key", "k", "--reply-to", "in0"),
                         "SEND_ALREADY_SENT")
        for uid, sid, text in [("bob", "one", "你好"), ("ada", "two", "你好"), ("ada", "one", "changed")]:
            self.assertEqual(self.cli("send", uid, sid, text, "--key", "k", "--reply-to", "in0", rc=1),
                             "KEY_BINDING_MISMATCH")
        self.assertEqual(len(self.calls("send")), 1)
        self.app.rows = [message(1, reply_to_id="out1")]
        self.assertEqual(self.b.poll()["msgs"][0]["quoted_text"], "你好")
        self.cli("typing", "ada", "start")
        self.assertEqual(self.calls("typing")[0][1]["session_id"], "one")
        self.cli("proactive", "ada", "new", "--key", "p")
        self.assertIsNone(self.calls("proactive")[0][1]["session_id"])
        audit = (self.b.DATA / "send_audit.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("你好", audit)
        self.assertEqual(json.loads(audit.splitlines()[0])["status"], "rejected")

    def test_retry_after_lost_response_keeps_original_payload_and_route(self):
        self.ready()
        b = self.b
        api = b.api

        def lose_response(route, body):
            entry = b.load(b.LEDGER)["lost"]
            self.assertEqual(entry["status"], "pending")
            self.assertTrue(entry["proactive"])
            self.assertEqual(entry["payload"], body)
            api(route, body)
            raise TimeoutError()

        with patch.object(b, "api", side_effect=lose_response):
            self.cli("proactive", "ada", "private reply", "--session", "one",
                     "--key", "lost", "--reply-to", "in1", rc=1)
        self.assertEqual(b.load(b.LEDGER)["lost"]["status"], "unknown")
        with patch.object(b, "api", side_effect=ConnectionRefusedError()):
            self.cli("retry-send", "lost", rc=1)
        self.assertEqual(b.load(b.LEDGER)["lost"]["status"], "unknown")
        self.assertEqual(self.cli("proactive", "ada", "different", "--session", "one", "--key",
                                  "lost", "--reply-to", "in1", rc=1), "KEY_BINDING_MISMATCH")
        self.assertEqual(self.cli("send", "ada", "one", "private reply", "--key", "lost",
                                  "--reply-to", "in1", rc=1), "KEY_BINDING_MISMATCH")
        self.assertEqual(self.cli("retry-send", "lost"), "SEND_OK:out1")
        self.assertEqual(self.cli("retry-send", "lost"), "SEND_ALREADY_SENT")
        self.assertEqual(b.load(b.LEDGER)["lost"]["status"], "sent")
        self.assertEqual(len(self.calls("proactive")), 2)
        self.assertEqual(self.calls("proactive")[0][1], self.calls("proactive")[1][1])
        self.assertFalse(self.calls("send"))
        self.assertNotIn("private reply", (b.DATA / "send_audit.jsonl").read_text(encoding="utf-8"))
        self.cli("retry-send", "absent", rc=1)

    def test_refused_send_allows_regeneration_but_pending_does_not(self):
        self.ready()
        b = self.b
        args = ("send", "ada", "one")
        with patch.object(b, "api", side_effect=urllib.error.URLError(ConnectionRefusedError())):
            self.cli(*args, "first", "--key", "k", rc=1)
        self.assertEqual(b.load(b.LEDGER)["k"]["status"], "failed")
        self.cli(*args, "second", "--key", "k")
        self.assertEqual(self.app.sent["k"]["text"], "second")
        with patch.object(b, "api", side_effect=KeyboardInterrupt()), self.assertRaises(KeyboardInterrupt):
            self.cli(*args, "frozen", "--key", "crash")
        self.assertEqual(b.load(b.LEDGER)["crash"]["status"], "pending")
        self.assertEqual(self.cli(*args, "changed", "--key", "crash", rc=1), "KEY_BINDING_MISMATCH")
        self.cli("retry-send", "crash")
        self.assertEqual(self.app.sent["crash"]["text"], "frozen")

    def test_retry_uploaded_media_without_source_file(self):
        self.ready()
        path = self.root / "example.png"
        path.write_bytes(CONTENT)
        self.app.fail = "send"
        self.cli("send-image", "ada", "one", path, "--key", "img", rc=1)
        path.unlink()
        self.app.fail = None
        self.cli("retry-send", "img")
        self.assertEqual(len(self.calls("media/upload")), 1)
        self.assertEqual(self.calls("send")[0][1], self.calls("send")[1][1])

    def test_upload_reuses_media_after_send_failure(self):
        self.ready()
        path = self.root / "图片.png"
        path.write_bytes(CONTENT)
        args = ("send-image", "ada", "one", path, "--key", "img")
        self.app.fail = "send"
        self.cli(*args, rc=1)
        self.app.fail = None
        self.cli(*args)
        self.assertEqual(self.cli(*args), "SEND_ALREADY_SENT")
        self.assertEqual(len(self.calls("media/upload")), 1)
        _, body, headers = self.calls("media/upload")[0]
        self.assertEqual((body, headers["X-SHA256"], headers["X-Session-Id"]), (CONTENT, SHA, "one"))
        self.assertEqual(self.calls("send")[-1][1]["media_id"], "uploaded")
        self.cli("send-file", "ada", "one", path, "--key", "doc")
        self.cli("proactive-file", "ada", path, "--session", "one", "--key", "f")
        self.cli("proactive-image", "ada", path, "--key", "i")
        self.assertEqual([c[1]["kind"] for c in self.calls("proactive")], ["file", "image"])

    def test_media_deferred_resume_and_prune(self):
        self.ready()
        b = self.b
        self.app.rows = [attachment()]
        data = b.poll()
        self.assertEqual(data["msgs"][0]["media_status"], "pending")
        self.assertFalse(self.calls("media/med_1"))
        b.save(b.PROCESSING, data)
        self.app.short = True
        self.cli("fetch-media")
        data = b.load(b.PROCESSING)
        self.assertEqual(data["msgs"][0]["media_status"], "retry_wait")
        data["msgs"][0]["media_retry_at"] = 0
        b.save(b.PROCESSING, data)
        self.app.short = False
        self.cli("fetch-media", "--batch", b.PROCESSING)
        row = b.load(b.PROCESSING)["msgs"][0]
        self.assertEqual(row["media_status"], "ready")
        self.assertEqual(self.calls("media/med_1")[-1][2]["Range"], "bytes=123-")
        path = Path(row["media_path"])
        self.assertEqual(path.parent, b.MEDIA)
        self.assertEqual(path.read_bytes(), CONTENT)
        self.cli("prune-media", "--max-mb", "0")
        self.assertTrue(path.exists())
        b.PROCESSING.unlink()
        self.cli("prune-media", "--dry-run", "--max-mb", "0")
        self.assertTrue(path.exists())
        self.cli("prune-media", "--max-days", "0")
        self.assertFalse(path.exists())

    def test_download_hash_retry_limit_and_origin(self):
        self.ready()
        b = self.b
        self.app.rows = [attachment(sha256="0" * 64)]
        b.save(b.PENDING, b.poll())
        for i in range(5):
            data = b.load(b.PENDING)
            data["msgs"][0]["media_retry_at"] = 0
            b.save(b.PENDING, data)
            b.fetch_media()
        row = b.load(b.PENDING)["msgs"][0]
        self.assertEqual((row["media_status"], row["media_error"]), ("failed", "SHA256_MISMATCH"))
        self.assertEqual(len(list(b.MEDIA.iterdir())), 0)
        for path in ("//other.test/path", "https://other.test/file", "/api/bridge/v1/health"):
            with self.assertRaisesRegex(b.Error, "UNSAFE_DOWNLOAD_PATH"):
                b.download(attachment(download_path=path)["media"])
        self.app.redirect = True
        with self.assertRaisesRegex(b.Error, "HTTP_302"):
            b.download(attachment()["media"])
        self.assertFalse(self.calls("redirect-target"))


    def test_hybrid_queue_failure_replay_and_claim(self):
        self.ready()
        b = self.b
        self.app.rows = [message(1)]
        self.app.fail = "commit"
        self.cli("daemon", "--once", rc=1)
        self.assertTrue(b.JOURNAL.exists())
        self.assertEqual(b.load(b.PENDING)["msgs"][0]["seq"], 1)
        self.assertTrue(b.DAEMON_HEART.exists())
        self.assertFalse(b.load(b.STATUS)["ok"])
        self.assertEqual([c[0] for c in self.app.calls[-3:]], ["poll", "typing", "commit"])
        self.app.fail = None
        self.app.rows.append(message(2))
        self.cli("daemon", "--once")
        self.assertFalse(b.JOURNAL.exists())
        self.assertEqual(self.app.cursor, 1)
        self.assertEqual(len(self.calls("poll")), 1)
        token = self.cli("claim")
        self.cli("renew", token)
        self.cli("claim", rc=1)
        self.cli("daemon", "--once")
        self.assertEqual(self.app.cursor, 2)
        b.save(b.PROCESSING, dict(b.load(b.PROCESSING), lease_at=0))
        self.assertTrue(b.recycle())
        self.assertEqual([m["seq"] for m in b.batch(b.PENDING)["msgs"]], [1, 2])
        current = self.cli("claim")
        self.cli("finish", token, rc=1)
        self.cli("finish", current)
        self.assertFalse(b.PROCESSING.exists())

    def test_crash_before_commit_staging_recovers_in_every_queue_state(self):
        self.ready()
        b = self.b
        save = b.save

        def crash(path, value):
            if path == b.JOURNAL:
                raise OSError("interrupted before staging")
            save(path, value)

        for seq, state in enumerate(("pending", "processing", "finished"), 1):
            with self.subTest(state=state):
                self.app.rows.append(message(seq))
                with patch.object(b, "save", side_effect=crash), self.assertRaises(OSError):
                    b.cycle(1)
                self.assertFalse(b.JOURNAL.exists())
                self.assertEqual(b.load(b.PENDING)["commit"], dict(cursor=seq, seen_ids=[f"in{seq}"]))
                self.assertEqual(self.app.cursor, seq - 1)
                if state != "pending":
                    token = self.cli("claim")
                if state == "finished":
                    self.cli("finish", token)
                n = len(self.app.calls)
                self.assertEqual(b.cycle(1), 0)
                self.assertEqual(self.app.calls[n][0], "commit")
                self.assertEqual(self.app.cursor, seq)
                self.assertIn(f"in{seq}", b.load(b.SEEN))
                if state == "pending":
                    token = self.cli("claim")
                if state != "finished":
                    self.cli("finish", token)
                self.assertFalse(b.PENDING.exists())
                self.assertFalse(b.PROCESSING.exists())

    def test_recycle_preserves_unstaged_newer_commit(self):
        self.ready()
        b = self.b
        b.save(b.PROCESSING, dict(msgs=[message(1)], lease_at=0, commit=dict(cursor=1, seen_ids=["in1"])))
        b.save(b.PENDING, dict(msgs=[message(2)], commit=dict(cursor=2, seen_ids=["in2"])))
        self.assertTrue(b.recycle())
        b.cycle(1)
        self.assertEqual(self.app.cursor, 2)
        self.assertEqual(b.load(b.SEEN), ["in1", "in2"])
        self.assertFalse(self.calls("poll"))

    def test_failed_landing_keeps_cursor_and_seen(self):
        self.ready()
        b = self.b
        self.app.rows = [message(1)]
        save = b.save

        def fail_landing(path, value):
            if path == b.PENDING:
                raise OSError("disk full")
            save(path, value)

        with patch.object(b, "save", side_effect=fail_landing):
            self.cli("daemon", "--once", rc=1)
        self.assertFalse(b.SEEN.exists())
        self.assertFalse(b.JOURNAL.exists())
        self.assertEqual(b.session()["cursor"], 0)
        self.assertFalse(self.calls("commit"))
        self.cli("daemon", "--once")
        self.assertEqual(self.app.cursor, 1)

    def test_hook_and_heartbeat_gate(self):
        self.ready()
        b = self.b
        self.app.rows = [message(1)]
        with b.lock(b.DRIVER):
            b.save(b.DAEMON_HEART, b.now())
            self.assertEqual(b.hook_step(1)[0], "silent")
            self.assertFalse(self.calls("poll"))
        self.assertEqual(b.hook_step(1)[0], "pending_web_messages")
        self.assertEqual(self.cli("warm-wait"), "NEW_MESSAGES")
        self.assertEqual(b.hook_step(1)[0], "silent")
        self.cli("finish", self.cli("claim"))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.d.main(["--once", "--echo"]), 5)
        b.HEART.unlink()
        with b.lock(b.DRIVER), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.d.main(["--once", "--echo"]), 5)

    def test_hook_alert_and_recovery(self):
        b = self.b
        self.assertEqual(b.hook_step(1)[0], "no_token")
        self.assertEqual(b.hook_step(1)[0], "silent")
        self.ready()
        self.assertEqual(b.hook_step(1)[0], "recovered")
        b.save(b.PENDING, dict(msgs=[message(1)], landed_at=b.now() - 100))
        self.assertIn("PENDING_UNCLAIMED", self.cli("pending-watchdog"))
        self.assertEqual(self.cli("pending-watchdog"), "")
        self.cli("maintenance")
        self.assertTrue((b.STATE / "muse-web-dispatch-state.json").exists())

    def test_ops_and_chatlog(self):
        self.cli("health", "--offline", rc=2)
        self.cli("init", self.url, "test-token")
        self.cli("health", "--offline", rc=1)
        self.ready()
        n = len(self.app.calls)
        self.cli("health", "--offline")
        self.assertEqual(len(self.app.calls), n)
        self.cli("preflight")
        self.cli("smoke-test", "--no-send")
        self.assertFalse(self.calls("proactive"))
        self.cli("smoke-test")
        self.assertEqual(json.loads(self.cli("stats"))["sent"], 1)
        self.app.fail = "health"
        self.cli("health", rc=2)
        self.assertEqual(self.cli("watchdog", rc=1), "WATCHDOG_ALERT")
        self.assertEqual(self.cli("watchdog", rc=1), "WATCHDOG_STALE")
        self.b.save(self.b.HEART, 1)
        self.assertEqual(self.cli("watchdog"), "WATCHDOG_RECOVERED")
        self.assertEqual(self.cli("watchdog"), "WATCHDOG_OK")
        self.cli("append-chatlog", stdin='{"text":"first"}\nsecond\n')
        self.cli("rotate-chatlog")
        entries = next(self.b.DATA.glob("chatlog-*.jsonl")).read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(e)["text"] for e in entries], ["first", "second"])

    def test_standalone_burst_dedupe_and_isolation(self):
        self.ready()
        b, d = self.b, self.d
        self.app.rows = [message(1), message(2, message_id="in1"), message(3), message(4, sid="two")]
        first = {"msgs": self.app.rows[:1], "commit": dict(cursor=1, seen_ids=["in1"])}
        burst = d.collect_burst(first, window=1)
        self.assertEqual([m["seq"] for m in burst["msgs"]], [1, 3, 4])
        self.assertEqual([c[1]["cursor"] for c in self.calls("poll")], [1, 4])
        self.assertEqual(b.session()["cursor"], 0)
        self.assertFalse(b.SEEN.exists())
        b.save(d.WORK, burst)
        self.assertEqual(d.main(["--echo", "--once"]), 0)
        self.assertEqual([c[1]["text"] for c in self.calls("send")], ["Echo: line 1\nline 3", "Echo: line 4"])
        self.assertEqual(self.app.cursor, 4)
        self.assertEqual(self.app.calls[-1][0], "commit")

    def test_standalone_byte_limit_only_commits_consumed_prefix(self):
        self.ready()
        b, d = self.b, self.d
        self.app.rows = [message(1, text="中" * 35000), message(2, text="😃" * 27000), message(3)]
        burst = d.collect_burst(b.poll(), window=1)
        self.assertLessEqual(len(json.dumps(burst, ensure_ascii=False).encode()), d.MAX_BURST_BYTES)
        self.assertEqual(burst["commit"], dict(cursor=1, seen_ids=["in1"]))
        self.assertEqual([m["seq"] for m in burst["msgs"]], [1])
        b.commit(burst["commit"])
        self.assertEqual([m["seq"] for m in b.poll()["msgs"]], [2, 3])

    def test_standalone_multibyte_bubbles_resume_at_failed_part(self):
        self.ready()
        b, d = self.b, self.d
        self.app.rows = [message(1)]
        answer = "中😃" * 6000
        api = b.api

        def interrupted(route, body=None, **kwargs):
            if route == "send" and body["idempotency_key"].endswith("-2"):
                raise TimeoutError()
            return api(route, body, **kwargs)

        with patch.object(d, "llm_reply", return_value=answer) as llm:
            with patch.object(b, "api", side_effect=interrupted), self.assertRaises(TimeoutError):
                d.run_once(llm=True)
            self.assertEqual(self.app.cursor, 0)
            self.assertEqual(len(self.app.sent), 1)
            d.run_once(llm=True)
            llm.assert_called_once()
        self.assertEqual(self.app.cursor, 1)
        self.assertEqual(list(self.app.sent), [f"standalone-in1-{i}" for i in range(1, 4)])
        texts = [c[1]["text"] for c in self.calls("send")]
        self.assertTrue(all(len(t.encode()) <= 16 * 1024 for t in texts))
        self.assertEqual("".join(texts), answer)

    def test_standalone_split_preserves_markdown_and_trailing_whitespace(self):
        d = self.d
        for suffix in ("\n---\nnext", "\n"):
            answer = "a" * d.MAX_BUBBLE_BYTES + suffix
            parts = list(d.bubbles(answer))
            self.assertEqual("".join(parts), answer)
            self.assertTrue(all(t.strip() and not t.lstrip().startswith("--") for t in parts))
            self.assertTrue(all(len(t.encode()) <= d.MAX_BUBBLE_BYTES for t in parts))

    def test_standalone_upgrade_keeps_existing_unnumbered_key(self):
        self.ready()
        b, d = self.b, self.d
        self.app.rows = [message(1)]
        burst = b.poll()
        burst["replies"] = {"standalone-in1": "already delivered"}
        b.save(d.WORK, burst)
        b.send("ada", "one", "already delivered", key="standalone-in1", reply="in1")
        d.run_once()
        self.assertEqual(len(self.calls("send")), 1)
        self.assertEqual(self.app.cursor, 1)

    def test_standalone_quarantines_permanent_errors_then_continues(self):
        self.ready()
        b, d = self.b, self.d
        self.app.fail = "send"
        for seq, status in enumerate((400, 403, 404, 409, 413), 1):
            with self.subTest(status=status):
                self.app.rows.append(message(seq))
                self.app.fail_status = status
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    self.assertEqual(d.main(["--echo", "--once"]), 1)
                self.assertIn("BURST_QUARANTINED", stderr.getvalue())
                self.assertFalse(d.WORK.exists())
                self.assertEqual(self.app.cursor, seq)
                self.assertEqual(len(list(b.DATA.glob("standalone-burst.failed-*.json"))), seq)
        self.app.fail = None
        self.app.rows.append(message(6))
        self.assertEqual(d.main(["--echo", "--once"]), 0)
        self.assertEqual(len(self.calls("send")), 6)
        self.assertEqual(self.app.cursor, 6)

    def test_oversized_row_quarantine_survives_interrupted_commit(self):
        self.ready()
        b, d = self.b, self.d
        self.app.rows = [message(1, text="x" * d.MAX_BURST_BYTES), message(2)]
        self.app.fail = "commit"
        with self.assertRaisesRegex(b.Error, "HTTP_503"):
            d.run_once()
        self.assertEqual(b.load(d.WORK)["failure"], "BURST_TOO_LARGE")
        self.app.fail = None
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(d.run_once())
        self.assertEqual(self.app.cursor, 1)
        self.assertFalse(self.calls("send"))
        failed, = b.DATA.glob("standalone-burst.failed-*.json")
        self.assertEqual(b.load(failed)["msgs"], self.app.rows[:1])
        d.run_once()
        self.assertEqual(self.app.cursor, 2)
        self.assertEqual(self.calls("send")[0][1]["text"], "Echo: line 2")

    def test_llm_restart_preserves_response_until_success(self):
        self.ready()
        self.app.rows = [message(1)]
        self.app.fail = "send"
        with patch.dict(os.environ, LLM_BASE_URL=self.url.split("/blog")[0] + "/llm",
                        LLM_API_KEY="llm-secret"), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.d.main(["--llm", "--once"]), 1)
            self.assertEqual(self.b.session()["cursor"], 0)
            self.assertTrue(self.d.WORK.exists())
            self.app.fail = None
            self.assertEqual(self.d.main(["--llm", "--once"]), 0)
        self.assertEqual(len(self.calls("/llm/chat/completions")), 1)
        self.assertEqual(len(self.calls("poll")), 1)
        self.assertEqual(self.calls("send")[-1][1]["text"], "A reply")
        self.assertFalse(self.d.WORK.exists())
        self.assertEqual(self.app.cursor, 1)

    def test_real_cli_utf8_and_process_lock(self):
        self.ready()
        cmd = [sys.executable, "-B", str(ROOT / "bridge.py")]
        result = subprocess.run(cmd + ["send", "ada", "one", "-"], input="你好", encoding="utf-8",
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.calls("send")[0][1]["text"], "你好")
        with self.b.lock(self.b.DRIVER):
            result = subprocess.run(cmd + ["bind", "--timeout", "0"], capture_output=True,
                                    encoding="utf-8", timeout=10)
            self.assertEqual((result.returncode, result.stdout.strip()), (5, "BIND_DRIVER_RUNNING"))


if __name__ == "__main__":
    unittest.main()
