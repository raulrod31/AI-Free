"""Screen capture, adaptive encoding, dirty-frame detection, and binary frame packing.

Uses mss + Pillow on Windows for fast multi-monitor capture, and includes a
zero-dependency DemoScreenCapturer (pure-Python PNG) for headless testing.
"""

from __future__ import annotations

import hashlib
import io
import struct
import time
import zlib
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from input_win import MonitorBounds

FRAME_MAGIC = 0x52  # 'R' for Remote Desktop binary frame
FMT_JPEG = 1
FMT_WEBP = 2
FMT_PNG = 3

HEADER_STRUCT = struct.Struct("!BBHHHII")  # 16 bytes total


@dataclass
class EncodedFrame:
    monitor_idx: int
    width: int
    height: int
    fmt: int
    seq: int
    ts_ms: int
    payload: bytes

    def pack(self) -> bytes:
        header = HEADER_STRUCT.pack(
            FRAME_MAGIC,
            self.fmt,
            self.monitor_idx,
            self.width,
            self.height,
            self.seq & 0xFFFFFFFF,
            self.ts_ms & 0xFFFFFFFF,
        )
        return header + self.payload


def unpack_frame(data: bytes) -> EncodedFrame:
    if len(data) < HEADER_STRUCT.size:
        raise ValueError("Frame too short")
    magic, fmt, monitor_idx, width, height, seq, ts_ms = HEADER_STRUCT.unpack_from(data, 0)
    if magic != FRAME_MAGIC:
        raise ValueError(f"Invalid frame magic: {magic:#x}")
    return EncodedFrame(
        monitor_idx=monitor_idx,
        width=width,
        height=height,
        fmt=fmt,
        seq=seq,
        ts_ms=ts_ms,
        payload=data[HEADER_STRUCT.size :],
    )


class BaseScreenCapturer:
    """Abstract screen capturer interface."""

    def get_monitors(self) -> List[Dict]:
        raise NotImplementedError

    def get_monitor_bounds(self, monitor_idx: int) -> MonitorBounds:
        monitors = self.get_monitors()
        if not monitors:
            return MonitorBounds(0, 0, 1280, 720)
        idx = monitor_idx if 0 <= monitor_idx < len(monitors) else (1 if len(monitors) > 1 else 0)
        m = monitors[idx]
        return MonitorBounds(m["left"], m["top"], m["width"], m["height"])

    def capture_frame(
        self,
        monitor_idx: int = 1,
        quality: int = 70,
        scale: float = 1.0,
        fmt: str = "jpeg",
        force: bool = False,
        seq: int = 0,
    ) -> Optional[EncodedFrame]:
        raise NotImplementedError

    def close(self) -> None:
        pass


class MssScreenCapturer(BaseScreenCapturer):
    """High-speed Windows/cross-platform screen capturer using mss + Pillow."""

    def __init__(self) -> None:
        import mss  # type: ignore
        from PIL import Image  # type: ignore

        self._mss_mod = mss
        self._image_mod = Image
        self._sct = mss.mss()
        self._last_digest: Optional[bytes] = None
        self._last_key: Optional[Tuple[int, int, float, str]] = None

    def get_monitors(self) -> List[Dict]:
        result: List[Dict] = []
        for idx, mon in enumerate(self._sct.monitors):
            label = "All Monitors" if idx == 0 else f"Monitor {idx}"
            result.append(
                {
                    "index": idx,
                    "label": label,
                    "left": int(mon["left"]),
                    "top": int(mon["top"]),
                    "width": int(mon["width"]),
                    "height": int(mon["height"]),
                }
            )
        return result

    def capture_frame(
        self,
        monitor_idx: int = 1,
        quality: int = 70,
        scale: float = 1.0,
        fmt: str = "jpeg",
        force: bool = False,
        seq: int = 0,
    ) -> Optional[EncodedFrame]:
        monitors = self._sct.monitors
        if not monitors:
            return None
        if monitor_idx < 0 or monitor_idx >= len(monitors):
            monitor_idx = 1 if len(monitors) > 1 else 0

        mon = monitors[monitor_idx]
        shot = self._sct.grab(mon)

        # Fast sampled digest over raw BGRA buffer to skip completely unchanged frames
        raw = shot.raw
        sample = memoryview(raw)[::64]
        digest = hashlib.blake2b(sample, digest_size=16).digest()
        cache_key = (monitor_idx, quality, round(scale, 2), fmt)
        if not force and digest == self._last_digest and cache_key == self._last_key:
            return None

        self._last_digest = digest
        self._last_key = cache_key

        img = self._image_mod.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

        scale = max(0.25, min(1.0, float(scale)))
        out_w, out_h = shot.size
        if scale < 0.99:
            out_w = max(64, int(out_w * scale))
            out_h = max(64, int(out_h * scale))
            img = img.resize((out_w, out_h), self._image_mod.Resampling.BILINEAR)

        buf = io.BytesIO()
        quality = max(20, min(95, int(quality)))
        if fmt == "webp":
            img.save(buf, format="WEBP", quality=quality, method=0)
            fmt_code = FMT_WEBP
        else:
            img.save(buf, format="JPEG", quality=quality, optimize=False, subsampling="4:2:0")
            fmt_code = FMT_JPEG

        return EncodedFrame(
            monitor_idx=monitor_idx,
            width=out_w,
            height=out_h,
            fmt=fmt_code,
            seq=seq,
            ts_ms=int(time.monotonic() * 1000),
            payload=buf.getvalue(),
        )

    def close(self) -> None:
        try:
            self._sct.close()
        except Exception:
            pass


def _encode_rgb_png(width: int, height: int, rgb_rows: List[bytes]) -> bytes:
    """Minimal pure-Python valid PNG encoder (used in --demo mode without Pillow)."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

    raw = b"".join(b"\x00" + row for row in rgb_rows)
    ihdr = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, level=1))
        + chunk(b"IEND", b"")
    )


class DemoScreenCapturer(BaseScreenCapturer):
    """Generates a live animated test desktop (no display or Pillow required)."""

    def __init__(self, input_controller=None) -> None:
        self._input = input_controller
        self._tick = 0
        self._width = 640
        self._height = 360

    def get_monitors(self) -> List[Dict]:
        return [
            {
                "index": 0,
                "label": "All Monitors (Demo)",
                "left": 0,
                "top": 0,
                "width": self._width,
                "height": self._height,
            },
            {
                "index": 1,
                "label": "Demo Monitor 1 (640x360)",
                "left": 0,
                "top": 0,
                "width": self._width,
                "height": self._height,
            },
        ]

    def capture_frame(
        self,
        monitor_idx: int = 1,
        quality: int = 70,
        scale: float = 1.0,
        fmt: str = "jpeg",
        force: bool = False,
        seq: int = 0,
    ) -> Optional[EncodedFrame]:
        self._tick += 1
        w, h = self._width, self._height

        # Cursor position from demo input controller
        cx, cy = (0.5, 0.5)
        if self._input is not None:
            cx, cy = self._input.last_cursor
        cursor_x = int(cx * (w - 1))
        cursor_y = int(cy * (h - 1))

        # Moving indicator box to show live FPS
        box_x = (self._tick * 12) % (w - 60)
        box_y = 48

        rows: List[bytes] = []
        bg_top = bytes([18, 24, 38])
        taskbar = bytes([12, 16, 26])
        window_bg = bytes([30, 41, 59])
        accent = bytes([56, 189, 248])
        cursor_col = bytes([250, 204, 21])

        for y in range(h):
            if y >= h - 32:
                row = bytearray(taskbar * w)
            else:
                row = bytearray(bg_top * w)

            # Synthetic app window in the middle
            if 60 <= y < h - 60:
                if y < 84:
                    row[90 * 3 : (w - 90) * 3] = accent * (w - 180)
                else:
                    row[90 * 3 : (w - 90) * 3] = window_bg * (w - 180)

            # Moving animation bar
            if box_y <= y < box_y + 10:
                row[box_x * 3 : (box_x + 50) * 3] = accent * 50

            # Draw cursor crosshair
            if abs(y - cursor_y) <= 6:
                x0 = max(0, cursor_x - 6)
                x1 = min(w, cursor_x + 7)
                row[x0 * 3 : x1 * 3] = cursor_col * (x1 - x0)

            rows.append(bytes(row))

        png_bytes = _encode_rgb_png(w, h, rows)
        return EncodedFrame(
            monitor_idx=1 if monitor_idx not in (0, 1) else monitor_idx,
            width=w,
            height=h,
            fmt=FMT_PNG,
            seq=seq,
            ts_ms=int(time.monotonic() * 1000),
            payload=png_bytes,
        )


def create_screen_capturer(demo: bool = False, input_controller=None) -> BaseScreenCapturer:
    if demo:
        return DemoScreenCapturer(input_controller=input_controller)
    return MssScreenCapturer()
