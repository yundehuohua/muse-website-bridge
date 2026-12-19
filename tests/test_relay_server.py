"""Unit and HTTP integration tests for server/relay_server.py and server/storage.py."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from server.relay_server import build_server


class RelayServerTest(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["MUSE_SERVER_QUIET"] = "1"
        self.tmpdir = tempfile.TemporaryDirectory()
        self.owner_pw = "test-owner-secret-123"
        self.bridge_tok = "mwb_test_bridge_token_abc"
        self.httpd, _ = build_server(
            data_dir=self.tmpdir.name,
            host="127.0.0.1",
            port=0,
            owner_password=self.owner_pw,
            bridge_token=self.bridge_tok,
            allowed_origins=["https://blog.example.com"],
        )
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd.app.storage.close()
        self.thread.join(timeout=3)
        self.tmpdir.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: bytes | dict | None = None,
        headers: dict | None = None,
    ) -> tuple[int, dict, bytes]:
        hdrs = dict(headers or {})
        raw_body = None
        if isinstance(body, dict):
            raw_body = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, bytes):
            raw_body = body
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=raw_body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def _login_owner(self) -> tuple[str, str, str]:
        st, hdrs, raw = self._req("POST", "/api/web/login", {"password": self.owner_pw})
        self.assertEqual(st, 200)
        obj = json.loads(raw.decode("utf-8"))
        cookie = hdrs["set-cookie"].split(";")[0]
        return cookie, obj["csrf_token"], obj["default_session_id"]

    def _bridge_headers(self, token: str | None = None) -> dict:
        return {"Authorization": f"Bearer {token or self.bridge_tok}"}

    def test_auth_csrf_and_static_assets(self) -> None:
        st, _, raw = self._req("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(b"Muse Blog Chat", raw)

        st, _, raw = self._req("GET", "/widget.js")
        self.assertEqual(st, 200)
        self.assertIn(b"muse-website-bridge-widget", raw)

        # Wrong password rejected
        st, _, _ = self._req("POST", "/api/web/login", {"password": "wrong"})
        self.assertEqual(st, 401)

        cookie, csrf, sid = self._login_owner()
        # Missing CSRF rejected for cookie-auth POST
        st, _, _ = self._req(
            "POST",
            "/api/web/messages",
            {"session_id": sid, "text": "no csrf"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(st, 403)

        # With CSRF succeeds
        st, _, raw = self._req(
            "POST",
            "/api/web/messages",
            {"session_id": sid, "text": "hello muse"},
            headers={"Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(st, 201)
        msg = json.loads(raw)["message"]
        self.assertEqual(msg["text"], "hello muse")

    def test_pair_code_single_use_and_rotates_token(self) -> None:
        cookie, csrf, _ = self._login_owner()
        st, _, raw = self._req(
            "POST",
            "/api/web/admin/pair-code",
            headers={"Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(st, 200)
        code = json.loads(raw)["pair_code"]

        st, _, raw = self._req("POST", "/api/bridge/v1/pair", {"pair_code": code})
        self.assertEqual(st, 200)
        new_tok = json.loads(raw)["bridge_token"]
        self.assertNotEqual(new_tok, self.bridge_tok)

        # Second redeem must fail
        st, _, _ = self._req("POST", "/api/bridge/v1/pair", {"pair_code": code})
        self.assertEqual(st, 401)

        # Old token invalidated, new token works
        st, _, _ = self._req("GET", "/api/bridge/v1/health", headers=self._bridge_headers(self.bridge_tok))
        self.assertEqual(st, 401)
        st, _, raw = self._req("GET", "/api/bridge/v1/health", headers=self._bridge_headers(new_tok))
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["ok"])

    def test_long_poll_wakes_immediately_and_two_phase_commit(self) -> None:
        cookie, csrf, sid = self._login_owner()
        result: dict = {}

        def do_poll() -> None:
            t0 = time.monotonic()
            st, _, raw = self._req(
                "POST",
                "/api/bridge/v1/poll",
                {"cursor": 0, "timeout": 10, "limit": 20},
                headers=self._bridge_headers(),
            )
            result["elapsed"] = time.monotonic() - t0
            result["status"] = st
            result["data"] = json.loads(raw)

        t = threading.Thread(target=do_poll)
        t.start()
        time.sleep(0.25)

        st, _, _ = self._req(
            "POST",
            "/api/web/messages",
            {
                "session_id": sid,
                "text": "ping from blog",
                "page_context": {"url": "https://blog.example.com/post/1", "title": "Post 1"},
            },
            headers={"Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(st, 201)
        t.join(timeout=5)
        self.assertEqual(result["status"], 200)
        self.assertLess(result["elapsed"], 3.0)
        msgs = result["data"]["msgs"]
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["text"], "ping from blog")
        self.assertEqual(msgs[0]["page_context"]["title"], "Post 1")
        cursor = result["data"]["cursor"]

        # Without commit, polling again from cursor=0 returns the same message (at-least-once)
        st, _, raw = self._req(
            "POST",
            "/api/bridge/v1/poll",
            {"cursor": 0, "timeout": 0, "limit": 20},
            headers=self._bridge_headers(),
        )
        self.assertEqual(st, 200)
        self.assertEqual(len(json.loads(raw)["msgs"]), 1)

        # Commit advances server cursor
        st, _, raw = self._req(
            "POST",
            "/api/bridge/v1/commit",
            {"cursor": cursor},
            headers=self._bridge_headers(),
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["cursor"], cursor)

        # Poll from committed cursor returns empty
        st, _, raw = self._req(
            "POST",
            "/api/bridge/v1/poll",
            {"cursor": cursor, "timeout": 0, "limit": 20},
            headers=self._bridge_headers(),
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["msgs"], [])

    def test_outbound_send_idempotency_conflict_and_proactive(self) -> None:
        _, _, sid = self._login_owner()
        payload = {
            "to_user_id": "owner",
            "session_id": sid,
            "kind": "text",
            "text": "hello back",
            "idempotency_key": "k-1",
        }
        st, _, raw1 = self._req("POST", "/api/bridge/v1/send", payload, headers=self._bridge_headers())
        self.assertEqual(st, 200)
        d1 = json.loads(raw1)
        self.assertFalse(d1["duplicate"])

        # Same key + same payload -> duplicate=True
        st, _, raw2 = self._req("POST", "/api/bridge/v1/send", payload, headers=self._bridge_headers())
        self.assertEqual(st, 200)
        d2 = json.loads(raw2)
        self.assertTrue(d2["duplicate"])
        self.assertEqual(d2["message_id"], d1["message_id"])

        # Same key + different text -> 409 conflict
        bad = dict(payload, text="changed text")
        st, _, _ = self._req("POST", "/api/bridge/v1/send", bad, headers=self._bridge_headers())
        self.assertEqual(st, 409)

        # Proactive push without session_id targets default owner session
        st, _, raw3 = self._req(
            "POST",
            "/api/bridge/v1/proactive",
            {"to_user_id": "owner", "text": "daily reminder", "idempotency_key": "pro-1"},
            headers=self._bridge_headers(),
        )
        self.assertEqual(st, 200)
        d3 = json.loads(raw3)
        self.assertEqual(d3["session_id"], sid)

    def test_visitor_isolation_and_idor_blocked(self) -> None:
        cookie, csrf, owner_sid = self._login_owner()
        # Visitor disabled by default
        st, _, _ = self._req("POST", "/api/web/visitor/session", {"nickname": "Bob"})
        self.assertEqual(st, 403)

        # Enable visitor mode with invite code
        st, _, _ = self._req(
            "POST",
            "/api/web/admin/settings",
            {"visitor_enabled": True, "visitor_invite_code": "BLOG2026"},
            headers={"Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(st, 200)

        # Wrong invite code fails
        st, _, _ = self._req("POST", "/api/web/visitor/session", {"invite_code": "NOPE"})
        self.assertEqual(st, 403)

        # Correct invite code succeeds
        st, _, raw = self._req("POST", "/api/web/visitor/session", {"nickname": "Alice", "invite_code": "BLOG2026"})
        self.assertEqual(st, 200)
        v_obj = json.loads(raw)
        v_tok = v_obj["web_session_token"]
        v_sid = v_obj["session"]["id"]

        # Visitor CANNOT read owner's session or admin endpoints
        st, _, _ = self._req("GET", f"/api/web/messages?session_id={owner_sid}", headers={"X-Web-Session": v_tok})
        self.assertEqual(st, 403)
        st, _, _ = self._req("GET", "/api/web/admin/status", headers={"X-Web-Session": v_tok})
        self.assertEqual(st, 403)

        # Visitor CAN post to own session via X-Web-Session header (cross-origin widget flow)
        st, _, raw = self._req(
            "POST",
            "/api/web/messages",
            {"session_id": v_sid, "text": "great blog!"},
            headers={"X-Web-Session": v_tok, "Origin": "https://blog.example.com"},
        )
        self.assertEqual(st, 201)

    def test_media_upload_range_sha256_and_svg_attachment(self) -> None:
        cookie, csrf, sid = self._login_owner()
        svg_bytes = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
        st, _, raw = self._req(
            "POST",
            "/api/web/media/upload",
            svg_bytes,
            headers={
                "Cookie": cookie,
                "X-CSRF-Token": csrf,
                "Content-Type": "image/svg+xml",
                "X-Filename": "evil.svg",
                "X-Session-Id": sid,
            },
        )
        self.assertEqual(st, 201)
        meta = json.loads(raw)
        self.assertEqual(meta["sha256"], hashlib.sha256(svg_bytes).hexdigest())

        # SVG must be served as attachment (never inline XSS)
        st, hdrs, body = self._req(
            "GET",
            f"/api/web/media/{meta['media_id']}",
            headers={"Cookie": cookie},
        )
        self.assertEqual(st, 200)
        self.assertTrue(hdrs["content-disposition"].startswith("attachment"))
        self.assertEqual(body, svg_bytes)

        # Bridge download supports HTTP Range resume
        st, hdrs, partial = self._req(
            "GET",
            f"/api/bridge/v1/media/{meta['media_id']}",
            headers={**self._bridge_headers(), "Range": "bytes=0-9"},
        )
        self.assertEqual(st, 206)
        self.assertEqual(partial, svg_bytes[:10])
        self.assertEqual(hdrs["x-media-sha256"], meta["sha256"])

        # Bridge upload validates X-SHA256
        payload = b"hello binary payload"
        st, _, _ = self._req(
            "POST",
            "/api/bridge/v1/media/upload",
            payload,
            headers={
                **self._bridge_headers(),
                "X-Filename": "doc.txt",
                "X-SHA256": "0" * 64,
            },
        )
        self.assertEqual(st, 400)
        st, _, raw = self._req(
            "POST",
            "/api/bridge/v1/media/upload",
            payload,
            headers={
                **self._bridge_headers(),
                "X-Filename": "doc.txt",
                "X-SHA256": hashlib.sha256(payload).hexdigest(),
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["size_bytes"], len(payload))

    def test_sse_receives_outbound_message_and_typing(self) -> None:
        cookie, _, sid = self._login_owner()
        events: list[str] = []

        def read_sse() -> None:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request("GET", f"/api/web/events?session_id={sid}", headers={"Cookie": cookie})
            resp = conn.getresponse()
            buf = b""
            while len(events) < 4:
                chunk = resp.read1(1024)
                if not chunk:
                    break
                buf += chunk
                while b"\n\n" in buf:
                    frame, buf = buf.split(b"\n\n", 1)
                    events.append(frame.decode("utf-8"))
            conn.close()

        t = threading.Thread(target=read_sse)
        t.start()
        time.sleep(0.2)
        self._req(
            "POST",
            "/api/bridge/v1/typing",
            {"session_id": sid, "status": "start"},
            headers=self._bridge_headers(),
        )
        self._req(
            "POST",
            "/api/bridge/v1/send",
            {"to_user_id": "owner", "session_id": sid, "text": "sse hello", "idempotency_key": "sse-1"},
            headers=self._bridge_headers(),
        )
        t.join(timeout=5)
        joined = "\n".join(events)
        self.assertIn("event: bridge_status", joined)
        self.assertIn("event: typing", joined)
        self.assertIn("sse hello", joined)

    def test_subpath_base_path_serving(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            srv, _ = build_server(
                data_dir=td,
                host="127.0.0.1",
                port=0,
                base_path="/muse",
                owner_password="pw123456",
                bridge_token="tok_subpath",
            )
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            th.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/muse/")
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn('window.__MUSE_BASE_PATH__ = "/muse"', body)
                conn.request("GET", "/muse/api/bridge/v1/health", headers={"Authorization": "Bearer tok_subpath"})
                resp2 = conn.getresponse()
                self.assertEqual(resp2.status, 200)
                conn.close()
            finally:
                srv.shutdown()
                srv.server_close()
                srv.app.storage.close()
                th.join(timeout=3)

    def test_protocol_hardening_ownership_proactive_retry_and_unicode_filename(self) -> None:
        cookie, csrf, sid1 = self._login_owner()

        # 1. Pair response includes bridge_cursor
        self._req(
            "POST",
            "/api/bridge/v1/commit",
            {"cursor": 5},
            headers=self._bridge_headers(),
        )
        st, _, raw = self._req(
            "POST",
            "/api/web/admin/pair-code",
            headers={"Cookie": cookie, "X-CSRF-Token": csrf},
        )
        code = json.loads(raw)["pair_code"]
        st, _, raw = self._req("POST", "/api/bridge/v1/pair", {"pair_code": code})
        self.assertEqual(st, 200)
        pair_resp = json.loads(raw)
        self.assertEqual(pair_resp["bridge_cursor"], 5)
        new_tok = pair_resp["bridge_token"]
        b_hdrs = self._bridge_headers(new_tok)

        # 2. Send rejects wrong to_user_id for target session (403)
        st, _, _ = self._req(
            "POST",
            "/api/bridge/v1/send",
            {"to_user_id": "someone_else", "session_id": sid1, "text": "nope"},
            headers=b_hdrs,
        )
        self.assertEqual(st, 403)

        # 3. Proactive retry resolves to original session even after a newer owner session is created
        st, _, raw = self._req(
            "POST",
            "/api/bridge/v1/proactive",
            {"to_user_id": "owner", "text": "hello proactive", "idempotency_key": "pro-retry-1"},
            headers=b_hdrs,
        )
        self.assertEqual(st, 200)
        first = json.loads(raw)
        self.assertEqual(first["session_id"], sid1)

        # Create a newer owner session so default active session shifts to sid2
        time.sleep(1.1)
        st, _, raw = self._req(
            "POST",
            "/api/web/sessions",
            {"title": "Newer Session"},
            headers={"Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(st, 201)
        sid2 = json.loads(raw)["session"]["id"]
        self.assertNotEqual(sid1, sid2)

        # Retry same proactive key without session_id -> duplicate=True on original sid1
        st, _, raw = self._req(
            "POST",
            "/api/bridge/v1/proactive",
            {"to_user_id": "owner", "text": "hello proactive", "idempotency_key": "pro-retry-1"},
            headers=b_hdrs,
        )
        self.assertEqual(st, 200)
        retry = json.loads(raw)
        self.assertTrue(retry["duplicate"])
        self.assertEqual(retry["session_id"], sid1)
        self.assertEqual(retry["message_id"], first["message_id"])

        # 4. Outbound cross-session media rejected (403) + Unicode filename Content-Disposition works
        payload = b"chinese-doc-content"
        st, _, raw = self._req(
            "POST",
            "/api/bridge/v1/media/upload",
            payload,
            headers={
                **b_hdrs,
                "X-Filename": "%E6%8A%A5%E5%91%8A.txt",
                "X-Session-Id": sid1,
                "Content-Type": "text/plain",
            },
        )
        self.assertEqual(st, 200)
        media_id = json.loads(raw)["media_id"]

        # Sending sid1's media into sid2 must be forbidden
        st, _, _ = self._req(
            "POST",
            "/api/bridge/v1/send",
            {"to_user_id": "owner", "session_id": sid2, "kind": "file", "media_id": media_id},
            headers=b_hdrs,
        )
        self.assertEqual(st, 403)

        # Downloading Unicode filename must succeed without latin-1 header crash
        st, hdrs, body = self._req("GET", f"/api/web/media/{media_id}", headers={"Cookie": cookie})
        self.assertEqual(st, 200)
        self.assertEqual(body, payload)
        self.assertIn("filename*=UTF-8''%E6%8A%A5%E5%91%8A.txt", hdrs["content-disposition"])

    def test_security_hardening_h1_h2_h4_h5_h6_h8_m10_m11(self) -> None:
        cookie, csrf, owner_sid = self._login_owner()

        # H2: Wildcard '*' origin must raise ValueError
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                build_server(data_dir=td, host="127.0.0.1", port=0, allowed_origins=["*"])

        # H2: Cross-origin owner admin & login must be blocked (403)
        st, hdrs, _ = self._req(
            "GET",
            "/api/web/admin/status",
            headers={"Cookie": cookie, "Origin": "https://blog.example.com"},
        )
        self.assertEqual(st, 403)
        self.assertNotIn("access-control-allow-origin", hdrs)

        st, _, _ = self._req(
            "POST",
            "/api/web/login",
            {"password": self.owner_pw},
            headers={"Origin": "https://blog.example.com"},
        )
        self.assertEqual(st, 403)

        # M10: Chinese visitor invite code works without hmac.compare_digest TypeError
        st, _, _ = self._req(
            "POST",
            "/api/web/admin/settings",
            {"visitor_enabled": True, "visitor_invite_code": "博客通行证2026"},
            headers={"Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(st, 200)

        st, _, raw = self._req(
            "POST",
            "/api/web/visitor/session",
            {"nickname": "读者", "invite_code": "博客通行证2026"},
            headers={"Origin": "https://blog.example.com"},
        )
        self.assertEqual(st, 200)
        v_obj = json.loads(raw)
        v_tok = v_obj["web_session_token"]
        v_sid = v_obj["session"]["id"]

        # H1: Reusable ?token=... is rejected on SSE; single-use /api/web/sse-ticket works once
        st, _, _ = self._req("GET", f"/api/web/events?session_id={v_sid}&token={v_tok}")
        self.assertEqual(st, 401)
        st, _, raw = self._req(
            "POST",
            "/api/web/sse-ticket",
            {"session_id": v_sid},
            headers={"X-Web-Session": v_tok, "Origin": "https://blog.example.com"},
        )
        self.assertEqual(st, 200)
        ticket = json.loads(raw)["ticket"]
        # Consume once via consume_sse_ticket directly (avoids blocking HTTP stream)
        auth_once = self.httpd.app.hub.consume_sse_ticket(ticket, v_sid)
        self.assertIsNotNone(auth_once)
        self.assertIsNone(self.httpd.app.hub.consume_sse_ticket(ticket, v_sid))

        # H6: Owner can READ visitor session, but CANNOT post messages or upload into it
        st, _, _ = self._req("GET", f"/api/web/messages?session_id={v_sid}", headers={"Cookie": cookie})
        self.assertEqual(st, 200)
        st, _, _ = self._req(
            "POST",
            "/api/web/messages",
            {"session_id": v_sid, "text": "accidental private reply"},
            headers={"Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(st, 403)

        # H8: Visitor uploads disabled by default
        st, _, _ = self._req(
            "POST",
            "/api/web/media/upload",
            b"abc",
            headers={"X-Web-Session": v_tok, "X-Session-Id": v_sid, "X-Filename": "a.txt"},
        )
        self.assertEqual(st, 403)

        # M11: Unbound assistant upload cannot be attached to an inbound owner message
        st, _, raw = self._req(
            "POST",
            "/api/bridge/v1/media/upload",
            b"assistant-only",
            headers={**self._bridge_headers(), "X-Filename": "bot.txt"},
        )
        self.assertEqual(st, 200)
        bot_med_id = json.loads(raw)["media_id"]
        st, _, _ = self._req(
            "POST",
            "/api/web/messages",
            {"session_id": owner_sid, "text": "steal", "media_id": bot_med_id},
            headers={"Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(st, 403)

        # H5: Logout revokes session cookie immediately; password change revokes all owner sessions
        st, _, _ = self._req(
            "POST",
            "/api/web/logout",
            {},
            headers={"Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(st, 200)
        st, _, _ = self._req("GET", "/api/web/sessions", headers={"Cookie": cookie})
        self.assertEqual(st, 401)

        cookie2, _, _ = self._login_owner()
        self.httpd.app.storage.set_owner_password("new-strong-password-999")
        st, _, _ = self._req("GET", "/api/web/sessions", headers={"Cookie": cookie2})
        self.assertEqual(st, 401)

        # H4: Restarting with env overrides must NOT revert rotated token, password, or visitor settings
        rotated_tok = self.httpd.app.storage.rotate_bridge_token()
        self.httpd.app.storage.ensure_bootstrap(
            owner_password="old-env-password",
            bridge_token=self.bridge_tok,
            visitor_enabled=False,
            visitor_invite_code="",
        )
        self.assertTrue(self.httpd.app.storage.verify_bridge_token(rotated_tok))
        self.assertFalse(self.httpd.app.storage.verify_bridge_token(self.bridge_tok))
        self.assertTrue(self.httpd.app.storage.verify_owner_password("new-strong-password-999"))
        self.assertTrue(self.httpd.app.storage.get_config_bool("visitor_enabled", False))
        self.assertEqual(self.httpd.app.storage.get_config("visitor_invite_code"), "博客通行证2026")


if __name__ == "__main__":
    unittest.main()
