#!/usr/bin/env python3
"""Self-hosted browser Remote Desktop server (Tornado HTTP + binary WebSocket).

Run on your Windows home PC:
    python server.py set-password
    python server.py

Or test in demo mode on any OS:
    python server.py --demo
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import getpass
import json
import logging
import ssl
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import tornado.httpserver
import tornado.ioloop
import tornado.web
import tornado.websocket

from auth import AuthManager
from capture import BaseScreenCapturer, create_screen_capturer
from input_win import InputController, create_input_controller

APP_DIR = Path(__file__).resolve().parent
WEB_DIR = APP_DIR / "web"
DEFAULT_CONFIG_PATH = APP_DIR / "config.json"
SESSION_COOKIE = "rd_session"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("remote_desktop")


class CaptureWorker:
    """Runs screen capture on a dedicated single thread (required by Windows mss/GDI)."""

    def __init__(self, demo: bool, input_controller: InputController) -> None:
        self._demo = demo
        self._input = input_controller
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="screen-capture"
        )
        self._capturer: Optional[BaseScreenCapturer] = None

    def _ensure_capturer(self) -> BaseScreenCapturer:
        if self._capturer is None:
            self._capturer = create_screen_capturer(
                demo=self._demo, input_controller=self._input
            )
        return self._capturer

    async def get_monitors(self) -> list:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, lambda: self._ensure_capturer().get_monitors())

    async def get_monitor_bounds(self, monitor_idx: int):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor, lambda: self._ensure_capturer().get_monitor_bounds(monitor_idx)
        )

    async def capture_frame(
        self,
        monitor_idx: int,
        quality: int,
        scale: float,
        fmt: str,
        force: bool,
        seq: int,
    ):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor,
            lambda: self._ensure_capturer().capture_frame(
                monitor_idx=monitor_idx,
                quality=quality,
                scale=scale,
                fmt=fmt,
                force=force,
                seq=seq,
            ),
        )

    def close(self) -> None:
        def _cleanup():
            if self._capturer is not None:
                self._capturer.close()
                self._capturer = None

        try:
            self._executor.submit(_cleanup).result(timeout=2.0)
        except Exception:
            pass
        self._executor.shutdown(wait=False)


class DesktopAppState:
    """Shared application state attached to Tornado Application."""

    def __init__(
        self,
        auth: AuthManager,
        demo: bool = False,
        default_fps: int = 24,
        default_quality: int = 70,
        auto_lock_on_disconnect: bool = False,
    ) -> None:
        self.auth = auth
        self.demo = demo
        self.default_fps = max(5, min(60, default_fps))
        self.default_quality = max(25, min(95, default_quality))
        self.auto_lock_on_disconnect = auto_lock_on_disconnect
        self.input_controller: InputController = create_input_controller(demo=demo)
        self.capture_worker = CaptureWorker(demo=demo, input_controller=self.input_controller)
        self.active_ws: Optional["RemoteDesktopWebSocket"] = None

    def close(self) -> None:
        self.input_controller.release_all_keys()
        self.capture_worker.close()


def _client_ip(handler: tornado.web.RequestHandler) -> str:
    # Support reverse proxy / tunnel headers cleanly
    forwarded = handler.request.headers.get("CF-Connecting-IP") or handler.request.headers.get(
        "X-Forwarded-For"
    )
    if forwarded:
        return forwarded.split(",")[0].strip()
    return handler.request.remote_ip or "unknown"


def _is_https_request(handler: tornado.web.RequestHandler) -> bool:
    if handler.request.protocol == "https":
        return True
    proto = handler.request.headers.get("X-Forwarded-Proto", "")
    return proto.lower() == "https"


class BaseAPIHandler(tornado.web.RequestHandler):
    @property
    def state(self) -> DesktopAppState:
        return self.application.settings["rd_state"]

    def set_default_headers(self) -> None:
        self.set_header("X-Content-Type-Options", "nosniff")
        self.set_header("X-Frame-Options", "DENY")
        self.set_header("Referrer-Policy", "no-referrer")

    def is_authenticated(self) -> bool:
        token = self.get_cookie(SESSION_COOKIE)
        return self.state.auth.verify_token(token)


class IndexHandler(BaseAPIHandler):
    def get(self) -> None:
        self.set_header("Content-Type", "text/html; charset=utf-8")
        self.set_header("Cache-Control", "no-store")
        self.write((WEB_DIR / "index.html").read_text(encoding="utf-8"))


class StatusHandler(BaseAPIHandler):
    def get(self) -> None:
        self.set_header("Cache-Control", "no-store")
        self.write(
            {
                "authenticated": self.is_authenticated(),
                "demo": self.state.demo,
            }
        )


class LoginHandler(BaseAPIHandler):
    def post(self) -> None:
        try:
            body = json.loads(self.request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            self.set_status(400)
            self.write({"ok": False, "error": "Invalid JSON body."})
            return

        password = body.get("password", "")
        if not isinstance(password, str) or not password:
            self.set_status(400)
            self.write({"ok": False, "error": "Password is required."})
            return

        ip = _client_ip(self)
        ok, token, err = self.state.auth.authenticate(password, ip)
        if not ok or not token:
            log.warning("Failed login attempt from %s: %s", ip, err)
            status = 429 if "Too many" in err else 401
            self.set_status(status)
            self.write({"ok": False, "error": err})
            return

        log.info("Successful login from %s", ip)
        self.set_cookie(
            SESSION_COOKIE,
            token,
            httponly=True,
            secure=_is_https_request(self),
            samesite="Strict",
            max_age=self.state.auth.session_ttl,
            path="/",
        )
        self.write({"ok": True})


class LogoutHandler(BaseAPIHandler):
    def post(self) -> None:
        self.clear_cookie(SESSION_COOKIE, path="/")
        self.write({"ok": True})


class RemoteDesktopWebSocket(tornado.websocket.WebSocketHandler):
    @property
    def state(self) -> DesktopAppState:
        return self.application.settings["rd_state"]

    def check_origin(self, origin: str) -> bool:
        """Require same-origin WebSocket connections to block cross-site hijacking."""
        if not origin:
            return False
        parsed_origin = urlparse(origin)
        host_header = self.request.headers.get("Host", "")
        return parsed_origin.netloc.lower() == host_header.lower()

    async def prepare(self) -> None:
        token = self.get_cookie(SESSION_COOKIE)
        if not self.state.auth.verify_token(token):
            self.set_status(403)
            self.finish({"error": "Authentication required"})

    def open(self) -> None:
        # Replace any previously active session cleanly
        prev = self.state.active_ws
        if prev is not None and prev is not self:
            log.info("Replacing previous viewer session.")
            prev.close(code=4000, reason="Replaced by new session")

        self.state.active_ws = self
        self._closed = False
        self._monitor_idx = 1
        self._fps = self.state.default_fps
        self._quality = self.state.default_quality
        self._scale = 1.0
        self._fmt = "jpeg"
        self._seq = 0
        self._acked_seq = 0
        self._force_keyframe = True
        self._max_in_flight = 2
        self._monitor_bounds = None

        self.set_nodelay(True)
        log.info("WebSocket viewer connected from %s", _client_ip(self))
        self._stream_task = asyncio.create_task(self._run_session())

    async def _run_session(self) -> None:
        try:
            monitors = await self.state.capture_worker.get_monitors()
            if len(monitors) <= 1:
                self._monitor_idx = 0
            self._monitor_bounds = await self.state.capture_worker.get_monitor_bounds(
                self._monitor_idx
            )
            self._send_json(
                {
                    "type": "hello",
                    "monitors": monitors,
                    "active_monitor": self._monitor_idx,
                    "fps": self._fps,
                    "quality": self._quality,
                    "scale": self._scale,
                    "fmt": self._fmt,
                    "demo": self.state.demo,
                }
            )
            await self._stream_loop()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.exception("Session loop error: %s", exc)
        finally:
            self.state.input_controller.release_all_keys()

    async def _stream_loop(self) -> None:
        last_sent_time = 0.0
        while not self._closed:
            frame_interval = 1.0 / max(1, self._fps)
            now = time.monotonic()
            wait_s = frame_interval - (now - last_sent_time)
            if wait_s > 0.002:
                await asyncio.sleep(wait_s)

            # Flow control: avoid buffering frames when client/network is busy
            in_flight = self._seq - self._acked_seq
            if in_flight >= self._max_in_flight:
                # Allow recovery if an ack was lost after >1.5s
                if (time.monotonic() - last_sent_time) < 1.5:
                    await asyncio.sleep(0.01)
                    continue

            next_seq = self._seq + 1
            force = self._force_keyframe
            frame = await self.state.capture_worker.capture_frame(
                monitor_idx=self._monitor_idx,
                quality=self._quality,
                scale=self._scale,
                fmt=self._fmt,
                force=force,
                seq=next_seq,
            )
            if self._closed:
                break

            if frame is None:
                # Screen unchanged
                await asyncio.sleep(min(frame_interval, 0.03))
                continue

            self._force_keyframe = False
            self._seq = next_seq
            last_sent_time = time.monotonic()

            try:
                await self.write_message(frame.pack(), binary=True)
            except tornado.websocket.WebSocketClosedError:
                break

    def _send_json(self, payload: Dict[str, Any]) -> None:
        if self._closed:
            return
        try:
            self.write_message(json.dumps(payload), binary=False)
        except tornado.websocket.WebSocketClosedError:
            pass

    def on_message(self, message) -> None:
        if isinstance(message, bytes):
            return
        try:
            msg = json.loads(message)
        except ValueError:
            return

        mtype = msg.get("type")
        ctrl = self.state.input_controller

        if mtype == "ack":
            seq = int(msg.get("seq", 0))
            if seq > self._acked_seq:
                self._acked_seq = seq
            return

        if mtype == "ping":
            self._send_json({"type": "pong", "t": msg.get("t", 0)})
            return

        if mtype == "mouse_move":
            if self._monitor_bounds is not None:
                ctrl.move_mouse_abs(
                    float(msg.get("nx", 0.0)),
                    float(msg.get("ny", 0.0)),
                    self._monitor_bounds,
                )
            return

        if mtype == "mouse_move_rel":
            ctrl.move_mouse_rel(int(msg.get("dx", 0)), int(msg.get("dy", 0)))
            return

        if mtype == "mouse_button":
            ctrl.mouse_button(int(msg.get("button", 0)), bool(msg.get("down", False)))
            return

        if mtype == "mouse_wheel":
            ctrl.mouse_wheel(int(msg.get("dx", 0)), int(msg.get("dy", 0)))
            return

        if mtype == "key":
            code = msg.get("code")
            if isinstance(code, str):
                ctrl.key_event(code, bool(msg.get("down", False)))
            return

        if mtype == "key_combo":
            codes = msg.get("codes", [])
            if isinstance(codes, list) and all(isinstance(c, str) for c in codes) and len(codes) <= 5:
                ctrl.send_combo(codes)
            return

        if mtype == "type_text":
            text = msg.get("text", "")
            if isinstance(text, str) and len(text) <= 4096:
                ctrl.send_unicode_text(text)
            return

        if mtype == "release_keys":
            ctrl.release_all_keys()
            return

        if mtype == "config":
            asyncio.create_task(self._apply_config(msg))
            return

        if mtype == "refresh":
            self._force_keyframe = True
            return

        if mtype == "clipboard_get":
            text = ctrl.get_clipboard()
            self._send_json({"type": "clipboard", "text": text})
            return

        if mtype == "clipboard_set":
            text = msg.get("text", "")
            if isinstance(text, str) and len(text) <= 100_000:
                ok = ctrl.set_clipboard(text)
                if ok and msg.get("paste"):
                    ctrl.send_combo(["ControlLeft", "KeyV"])
                self._send_json(
                    {
                        "type": "notice",
                        "message": "Clipboard sent to host PC" + (" & pasted." if msg.get("paste") else "."),
                    }
                )
            return

        if mtype == "lock_pc":
            ctrl.release_all_keys()
            ctrl.lock_workstation()
            self._send_json({"type": "notice", "message": "Lock workstation command sent."})
            return

    async def _apply_config(self, msg: Dict[str, Any]) -> None:
        if "fps" in msg:
            self._fps = max(5, min(60, int(msg["fps"])))
        if "quality" in msg:
            self._quality = max(25, min(95, int(msg["quality"])))
        if "scale" in msg:
            self._scale = max(0.35, min(1.0, float(msg["scale"])))
        if "fmt" in msg and msg["fmt"] in ("jpeg", "webp"):
            self._fmt = msg["fmt"]
        if "monitor" in msg:
            new_mon = int(msg["monitor"])
            self._monitor_idx = new_mon
            self._monitor_bounds = await self.state.capture_worker.get_monitor_bounds(new_mon)
        self._force_keyframe = True

    def on_close(self) -> None:
        self._closed = True
        if hasattr(self, "_stream_task"):
            self._stream_task.cancel()
        self.state.input_controller.release_all_keys()
        if self.state.active_ws is self:
            self.state.active_ws = None
            if self.state.auto_lock_on_disconnect:
                log.info("Auto-locking workstation after viewer disconnect.")
                self.state.input_controller.lock_workstation()
        log.info("WebSocket viewer disconnected.")


def create_app(state: DesktopAppState) -> tornado.web.Application:
    return tornado.web.Application(
        [
            (r"/", IndexHandler),
            (r"/api/status", StatusHandler),
            (r"/api/login", LoginHandler),
            (r"/api/logout", LogoutHandler),
            (r"/ws", RemoteDesktopWebSocket),
            (r"/static/(.*)", tornado.web.StaticFileHandler, {"path": str(WEB_DIR)}),
        ],
        rd_state=state,
        websocket_max_message_size=2 * 1024 * 1024,
    )


def run_set_password(config_path: Path, password_arg: Optional[str]) -> int:
    if password_arg:
        pw = password_arg
    else:
        pw = getpass.getpass("Enter new remote desktop password (min 8 chars): ")
        confirm = getpass.getpass("Confirm password: ")
        if pw != confirm:
            print("Passwords do not match.", file=sys.stderr)
            return 1
    if len(pw) < 8:
        print("Password must be at least 8 characters long.", file=sys.stderr)
        return 1
    AuthManager.save_password_config(config_path, pw)
    print(f"Password saved securely (PBKDF2-SHA256) to {config_path}")
    return 0


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Self-Hosted Browser Remote Desktop Host")
    parser.add_argument(
        "command",
        nargs="?",
        choices=["serve", "set-password"],
        default="serve",
        help="Command to run (default: serve)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Port to listen on (default: 8765)")
    parser.add_argument("--fps", type=int, default=24, help="Default max FPS (default: 24)")
    parser.add_argument("--quality", type=int, default=70, help="Default JPEG quality 25-95 (default: 70)")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to config.json")
    parser.add_argument("--password", default=None, help="Password for set-password command")
    parser.add_argument("--cert", default=None, help="Optional TLS certificate file (.pem)")
    parser.add_argument("--key", default=None, help="Optional TLS private key file (.pem)")
    parser.add_argument("--demo", action="store_true", help="Run with synthetic demo screen & mock input")
    parser.add_argument(
        "--auto-lock-on-disconnect",
        action="store_true",
        help="Automatically lock Windows when the remote browser disconnects",
    )
    return parser.parse_args(argv)


async def _serve_forever(args: argparse.Namespace) -> None:
    auth, ephemeral_pw = AuthManager.from_config_or_env(args.config)
    state = DesktopAppState(
        auth=auth,
        demo=args.demo,
        default_fps=args.fps,
        default_quality=args.quality,
        auto_lock_on_disconnect=args.auto_lock_on_disconnect,
    )
    app = create_app(state)

    ssl_ctx = None
    scheme = "http"
    if args.cert and args.key:
        ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_ctx.load_cert_chain(certfile=args.cert, keyfile=args.key)
        scheme = "https"

    server = tornado.httpserver.HTTPServer(app, ssl_options=ssl_ctx)
    server.listen(args.port, address=args.host)

    print("=" * 60)
    print("  MyDesk — Self-Hosted Browser Remote Desktop")
    print("=" * 60)
    print(f"  Listening on : {scheme}://{args.host}:{args.port}")
    print(f"  Mode         : {'DEMO (synthetic display)' if args.demo else 'LIVE DESKTOP'}")
    if ephemeral_pw:
        print(f"  One-time PIN : {ephemeral_pw}")
        print("  (Tip: run `python server.py set-password` to set a permanent password)")
    else:
        print(f"  Auth         : Configured ({args.config.name} / env)")
    print("=" * 60)

    try:
        await asyncio.Event().wait()
    finally:
        server.stop()
        state.close()


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.command == "set-password":
        return run_set_password(args.config, args.password)

    try:
        asyncio.run(_serve_forever(args))
    except KeyboardInterrupt:
        print("\nShutting down.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
