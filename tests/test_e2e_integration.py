"""Real end-to-end integration test: VPS RelayServer <-> bridge.py CLI subprocesses."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from server.relay_server import build_server

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE_PY = os.path.join(REPO_ROOT, "bridge.py")


class RealRelayBridgeE2ETest(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["MUSE_SERVER_QUIET"] = "1"
        self.server_dir = tempfile.TemporaryDirectory()
        self.client_dir = tempfile.TemporaryDirectory()
        self.state_dir = tempfile.TemporaryDirectory()
        self.owner_pw = "e2e-owner-pw-2026"
        self.httpd, _ = build_server(
            data_dir=self.server_dir.name,
            host="127.0.0.1",
            port=0,
            base_path="/muse",
            owner_password=self.owner_pw,
        )
        self.port = self.httpd.server_address[1]
        self.server_url = f"http://127.0.0.1:{self.port}/muse"
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
        )
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd.app.storage.close()
        self.thread.join(timeout=3)
        self.server_dir.cleanup()
        self.client_dir.cleanup()
        self.state_dir.cleanup()

    def _web_req(
        self,
        method: str,
        subpath: str,
        body: bytes | dict | None = None,
        headers: dict | None = None,
    ) -> tuple[int, dict, bytes]:
        hdrs = dict(headers or {})
        raw = None
        if isinstance(body, dict):
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, bytes):
            raw = body
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, f"/muse{subpath}", body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
        finally:
            conn.close()

    def _bridge(self, *args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["MUSE_WEB_DATA_DIR"] = self.client_dir.name
        env["MUSE_WEB_HOOK_STATE_DIR"] = self.state_dir.name
        env["PYTHONUTF8"] = "1"
        return subprocess.run(
            [sys.executable, BRIDGE_PY, *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=20,
        )

    def test_full_pair_bind_chat_media_proactive_flow(self) -> None:
        # 1. Owner logs in on VPS web UI and generates one-time pair code
        st, hdrs, raw = self._web_req("POST", "/api/web/login", {"password": self.owner_pw})
        self.assertEqual(st, 200)
        login = json.loads(raw)
        cookie = hdrs["set-cookie"].split(";")[0]
        csrf = login["csrf_token"]
        owner_sid = login["default_session_id"]
        owner_hdrs = {"Cookie": cookie, "X-CSRF-Token": csrf}

        st, _, raw = self._web_req("POST", "/api/web/admin/pair-code", headers=owner_hdrs)
        self.assertEqual(st, 200)
        pair_code = json.loads(raw)["pair_code"]

        # 2. Muse pairs with VPS via bridge.py pair
        r = self._bridge("pair", self.server_url, pair_code)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PAIR_OK", r.stdout)

        # 3. Muse starts bind window; owner sends first message from blog chat
        bind_result: dict = {}

        def run_bind() -> None:
            bind_result["proc"] = self._bridge("bind", "--timeout", "10")

        bt = threading.Thread(target=run_bind)
        bt.start()
        time.sleep(0.4)
        st, _, _ = self._web_req(
            "POST",
            "/api/web/messages",
            {"session_id": owner_sid, "text": "绑定主人"},
            headers=owner_hdrs,
        )
        self.assertEqual(st, 201)
        bt.join(timeout=15)
        self.assertEqual(bind_result["proc"].returncode, 0, bind_result["proc"].stdout + bind_result["proc"].stderr)
        self.assertIn("BIND_OK:owner", bind_result["proc"].stdout)

        # 4. Owner uploads an image and sends a blog message with page_context
        img_bytes = b"\x89PNG\r\n\x1a\n" + b"fake-png-payload-123456"
        st, _, raw = self._web_req(
            "POST",
            "/api/web/media/upload",
            img_bytes,
            headers={
                **owner_hdrs,
                "Content-Type": "image/png",
                "X-Filename": "%E6%88%AA%E5%9B%BE.png",
                "X-Session-Id": owner_sid,
            },
        )
        self.assertEqual(st, 201)
        media_id = json.loads(raw)["media_id"]

        st, _, raw = self._web_req(
            "POST",
            "/api/web/messages",
            {
                "session_id": owner_sid,
                "text": "帮我看看这篇文章和截图",
                "media_id": media_id,
                "page_context": {"url": "https://blog.example.com/posts/oracle", "title": "Oracle VPS Guide"},
            },
            headers=owner_hdrs,
        )
        self.assertEqual(st, 201)
        in_msg = json.loads(raw)["message"]

        # 5. Muse polls and commits two-phase
        r = self._bridge("poll", "--timeout", "3")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        polled = json.loads(r.stdout)
        self.assertEqual(len(polled["msgs"]), 1)
        m = polled["msgs"][0]
        self.assertEqual(m["message_id"], in_msg["message_id"])
        self.assertEqual(m["page_context"]["title"], "Oracle VPS Guide")
        self.assertEqual(m["media_status"], "pending")

        # Write pending batch, fetch media with SHA-256 verification, and commit
        pending_path = os.path.join(self.state_dir.name, "muse-web-pending.json")
        with open(pending_path, "w", encoding="utf-8") as fh:
            json.dump({"msgs": polled["msgs"]}, fh)

        r = self._bridge("fetch-media", "--batch", pending_path)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(pending_path, "r", encoding="utf-8") as fh:
            patched = json.load(fh)
        self.assertEqual(patched["msgs"][0]["media_status"], "ready")
        dl_path = patched["msgs"][0]["media_path"]
        with open(dl_path, "rb") as fh:
            self.assertEqual(hashlib.sha256(fh.read()).hexdigest(), hashlib.sha256(img_bytes).hexdigest())

        r = self._bridge("commit", stdin_text=json.dumps(polled["commit"]))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("COMMIT_OK", r.stdout)

        # 6. Muse replies idempotently and sends a proactive message
        key = f"{in_msg['message_id']}-1"
        r = self._bridge(
            "send", "owner", owner_sid, "-", "--key", key, "--reply-to", in_msg["message_id"],
            stdin_text="已看到你的博客文章和截图！",
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r_dup = self._bridge(
            "send", "owner", owner_sid, "-", "--key", key, "--reply-to", in_msg["message_id"],
            stdin_text="已看到你的博客文章和截图！",
        )
        self.assertEqual(r_dup.returncode, 0)
        self.assertIn("SEND_ALREADY_SENT", r_dup.stdout)

        r_pro = self._bridge("proactive", "owner", "-", "--key", "e2e-pro-1", stdin_text="主动提醒：VPS 运行正常")
        self.assertEqual(r_pro.returncode, 0, r_pro.stdout + r_pro.stderr)

        # 7. Verify all messages appear in web UI history
        st, _, raw = self._web_req("GET", f"/api/web/messages?session_id={owner_sid}", headers=owner_hdrs)
        self.assertEqual(st, 200)
        texts = [item["text"] for item in json.loads(raw)["messages"]]
        self.assertIn("已看到你的博客文章和截图！", texts)
        self.assertIn("主动提醒：VPS 运行正常", texts)

        # 8. Health check passes with exit 0
        r_h = self._bridge("health")
        self.assertEqual(r_h.returncode, 0, r_h.stdout + r_h.stderr)


if __name__ == "__main__":
    unittest.main()
