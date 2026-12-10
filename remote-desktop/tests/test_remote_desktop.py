"""Unit and end-to-end integration tests for MyDesk remote desktop."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

import tornado.httpclient
import tornado.httpserver
import tornado.websocket

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from auth import AuthManager, RateLimiter, hash_password, verify_password
from capture import DemoScreenCapturer, FMT_PNG, unpack_frame
from input_win import (
    JS_CODE_TO_WIN32,
    InputController,
    MonitorBounds,
    compute_virtual_desktop_abs,
)
from server import DesktopAppState, create_app


class AuthTests(unittest.TestCase):
    def test_password_hash_and_verify(self) -> None:
        encoded = hash_password("MyStrongPass123!")
        self.assertTrue(encoded.startswith("pbkdf2_sha256$"))
        self.assertTrue(verify_password("MyStrongPass123!", encoded))
        self.assertFalse(verify_password("wrong", encoded))
        self.assertFalse(verify_password("MyStrongPass123!", "invalid_format"))

    def test_rate_limiter_lockout(self) -> None:
        rl = RateLimiter(max_attempts=3, window_seconds=60, lockout_seconds=120)
        now = 1000.0
        self.assertEqual(rl.check("1.2.3.4", now), (True, 0))
        self.assertEqual(rl.record_failure("1.2.3.4", now), (2, 0))
        self.assertEqual(rl.record_failure("1.2.3.4", now + 1), (1, 0))
        self.assertEqual(rl.record_failure("1.2.3.4", now + 2), (0, 120))
        allowed, retry = rl.check("1.2.3.4", now + 10)
        self.assertFalse(allowed)
        self.assertGreater(retry, 100)
        # Unlocked after lockout expires
        self.assertEqual(rl.check("1.2.3.4", now + 130), (True, 0))

    def test_token_sign_expire_and_revoke(self) -> None:
        auth = AuthManager(password_hash=hash_password("secret123"), session_ttl=60)
        tok = auth.create_token(now=1_700_000_000)
        self.assertTrue(auth.verify_token(tok, now=1_700_000_010))
        self.assertFalse(auth.verify_token(tok + "x", now=1_700_000_010))
        self.assertFalse(auth.verify_token(tok, now=1_700_000_100))

    def test_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            AuthManager.save_password_config(cfg, "CorrectHorseBattery!")
            mgr, ephemeral = AuthManager.from_config_or_env(cfg, env_password="")
            self.assertIsNone(ephemeral)
            ok, tok, _ = mgr.authenticate("CorrectHorseBattery!", "127.0.0.1")
            self.assertTrue(ok)
            self.assertIsNotNone(tok)


class InputAndCaptureTests(unittest.TestCase):
    def test_virtual_desktop_multimonitor_negative_offset(self) -> None:
        # Left monitor at (-1920, 0, 1920x1080), primary at (0, 0, 1920x1080)
        # Virtual desktop: vx=-1920, vy=0, vw=3840, vh=1080
        left_mon = MonitorBounds(left=-1920, top=0, width=1920, height=1080)
        primary_mon = MonitorBounds(left=0, top=0, width=1920, height=1080)

        # Top-left of left monitor -> (0, 0)
        self.assertEqual(
            compute_virtual_desktop_abs(0.0, 0.0, left_mon, -1920, 0, 3840, 1080),
            (0, 0),
        )
        # Bottom-right of primary monitor -> (65535, 65535)
        self.assertEqual(
            compute_virtual_desktop_abs(1.0, 1.0, primary_mon, -1920, 0, 3840, 1080),
            (65535, 65535),
        )
        # Top-left of primary monitor -> roughly halfway horizontally (~32776)
        ax, ay = compute_virtual_desktop_abs(0.0, 0.0, primary_mon, -1920, 0, 3840, 1080)
        self.assertTrue(32750 <= ax <= 32790)
        self.assertEqual(ay, 0)

    def test_key_mapping_and_release_all(self) -> None:
        for key in ("KeyA", "Enter", "ControlLeft", "AltRight", "MetaLeft", "ArrowUp", "F12"):
            self.assertIn(key, JS_CODE_TO_WIN32)

        ctrl = InputController()
        self.assertTrue(ctrl.key_event("ControlLeft", True))
        self.assertTrue(ctrl.key_event("KeyC", True))
        self.assertEqual(ctrl.pressed_keys, {"ControlLeft", "KeyC"})
        ctrl.release_all_keys()
        self.assertEqual(ctrl.pressed_keys, set())

    def test_demo_frame_pack_unpack_png(self) -> None:
        capturer = DemoScreenCapturer()
        frame = capturer.capture_frame(monitor_idx=1, seq=42)
        self.assertIsNotNone(frame)
        packed = frame.pack()
        unpacked = unpack_frame(packed)
        self.assertEqual(unpacked.seq, 42)
        self.assertEqual(unpacked.fmt, FMT_PNG)
        self.assertEqual(unpacked.width, 640)
        self.assertEqual(unpacked.height, 360)
        self.assertTrue(unpacked.payload.startswith(b"\x89PNG\r\n\x1a\n"))


class EndToEndServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.auth = AuthManager(password_hash=hash_password("TestPass99!"))
        self.state = DesktopAppState(auth=self.auth, demo=True, default_fps=30)
        self.app = create_app(self.state)
        self.server = tornado.httpserver.HTTPServer(self.app)
        sockets = tornado.netutil.bind_sockets(0, "127.0.0.1")
        self.port = sockets[0].getsockname()[1]
        self.server.add_sockets(sockets)
        self.base_http = f"http://127.0.0.1:{self.port}"
        self.base_ws = f"ws://127.0.0.1:{self.port}"
        self.client = tornado.httpclient.AsyncHTTPClient()

    async def asyncTearDown(self) -> None:
        self.server.stop()
        self.state.close()

    async def test_auth_and_websocket_session(self) -> None:
        # 1. Index page loads
        idx_res = await self.client.fetch(f"{self.base_http}/")
        self.assertEqual(idx_res.code, 200)
        self.assertIn(b"MyDesk", idx_res.body)

        # 2. Unauthenticated status
        st_res = await self.client.fetch(f"{self.base_http}/api/status")
        self.assertEqual(json.loads(st_res.body)["authenticated"], False)

        # 3. Unauthenticated WebSocket rejected with 403
        ws_req_unauth = tornado.httpclient.HTTPRequest(
            f"{self.base_ws}/ws",
            headers={"Origin": self.base_http},
        )
        with self.assertRaises(tornado.httpclient.HTTPClientError) as ctx:
            await tornado.websocket.websocket_connect(ws_req_unauth)
        self.assertEqual(ctx.exception.code, 403)

        # 4. Wrong password rejected with 401
        bad_login = await self.client.fetch(
            f"{self.base_http}/api/login",
            method="POST",
            body=json.dumps({"password": "wrong"}),
            raise_error=False,
        )
        self.assertEqual(bad_login.code, 401)

        # 5. Valid password returns session cookie
        good_login = await self.client.fetch(
            f"{self.base_http}/api/login",
            method="POST",
            body=json.dumps({"password": "TestPass99!"}),
        )
        self.assertEqual(good_login.code, 200)
        set_cookie = good_login.headers.get("Set-Cookie", "")
        self.assertIn("rd_session=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        cookie_pair = set_cookie.split(";", 1)[0]

        # 6. Cross-origin WebSocket rejected even with valid cookie
        ws_req_bad_origin = tornado.httpclient.HTTPRequest(
            f"{self.base_ws}/ws",
            headers={"Cookie": cookie_pair, "Origin": "https://evil.example"},
        )
        with self.assertRaises(tornado.httpclient.HTTPClientError) as ctx_origin:
            await tornado.websocket.websocket_connect(ws_req_bad_origin)
        self.assertEqual(ctx_origin.exception.code, 403)

        # 7. Authenticated same-origin WebSocket streams frames & handles inputs
        ws_req = tornado.httpclient.HTTPRequest(
            f"{self.base_ws}/ws",
            headers={"Cookie": cookie_pair, "Origin": self.base_http},
        )
        conn = await tornado.websocket.websocket_connect(ws_req)

        try:
            hello_raw = await asyncio.wait_for(conn.read_message(), timeout=3.0)
            hello = json.loads(hello_raw)
            self.assertEqual(hello["type"], "hello")
            self.assertTrue(hello["demo"])
            self.assertGreaterEqual(len(hello["monitors"]), 1)

            # Read first binary PNG frame
            frame_raw = await asyncio.wait_for(conn.read_message(), timeout=3.0)
            self.assertIsInstance(frame_raw, bytes)
            frame = unpack_frame(frame_raw)
            self.assertEqual(frame.seq, 1)
            self.assertTrue(frame.payload.startswith(b"\x89PNG\r\n\x1a\n"))

            # Ack + ping + input commands + clipboard
            await conn.write_message(json.dumps({"type": "ack", "seq": frame.seq}))
            await conn.write_message(json.dumps({"type": "ping", "t": 12345}))
            await conn.write_message(json.dumps({"type": "mouse_move", "nx": 0.25, "ny": 0.75}))
            await conn.write_message(json.dumps({"type": "key", "code": "ShiftLeft", "down": True}))
            await conn.write_message(
                json.dumps({"type": "clipboard_set", "text": "hello remote", "paste": False})
            )
            await conn.write_message(json.dumps({"type": "clipboard_get"}))

            got_pong = False
            got_clip = False
            for _ in range(15):
                msg = await asyncio.wait_for(conn.read_message(), timeout=3.0)
                if isinstance(msg, bytes):
                    continue
                parsed = json.loads(msg)
                if parsed.get("type") == "pong" and parsed.get("t") == 12345:
                    got_pong = True
                elif parsed.get("type") == "clipboard" and parsed.get("text") == "hello remote":
                    got_clip = True
                if got_pong and got_clip:
                    break

            self.assertTrue(got_pong)
            self.assertTrue(got_clip)
            self.assertEqual(self.state.input_controller.last_cursor, (0.25, 0.75))
            self.assertIn("ShiftLeft", self.state.input_controller.pressed_keys)
        finally:
            conn.close()

        # 8. Wait briefly and verify ShiftLeft was auto-released on disconnect
        await asyncio.sleep(0.15)
        self.assertEqual(self.state.input_controller.pressed_keys, set())


if __name__ == "__main__":
    unittest.main()
