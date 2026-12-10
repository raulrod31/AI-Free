"""Native Windows keyboard, mouse, clipboard, and lock control via Win32 SendInput.

Provides a zero-dependency ctypes backend on Windows (with full hardware scan codes,
multi-monitor virtual desktop mouse mapping, DPI awareness, clipboard sync, and
automatic key release on disconnect), plus a safe recording/no-op backend for
non-Windows platforms and --demo testing.
"""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

# Mapping from JavaScript KeyboardEvent.code -> (PS/2 Set-1 ScanCode, Win32 VK, is_extended)
# Scan codes enable full compatibility with shortcuts, games, and system hotkeys.
JS_CODE_TO_WIN32: Dict[str, Tuple[int, int, bool]] = {
    # Letters
    "KeyA": (0x1E, 0x41, False),
    "KeyB": (0x30, 0x42, False),
    "KeyC": (0x2E, 0x43, False),
    "KeyD": (0x20, 0x44, False),
    "KeyE": (0x12, 0x45, False),
    "KeyF": (0x21, 0x46, False),
    "KeyG": (0x22, 0x47, False),
    "KeyH": (0x23, 0x48, False),
    "KeyI": (0x17, 0x49, False),
    "KeyJ": (0x24, 0x4A, False),
    "KeyK": (0x25, 0x4B, False),
    "KeyL": (0x26, 0x4C, False),
    "KeyM": (0x32, 0x4D, False),
    "KeyN": (0x31, 0x4E, False),
    "KeyO": (0x18, 0x4F, False),
    "KeyP": (0x19, 0x50, False),
    "KeyQ": (0x10, 0x51, False),
    "KeyR": (0x13, 0x52, False),
    "KeyS": (0x1F, 0x53, False),
    "KeyT": (0x14, 0x54, False),
    "KeyU": (0x16, 0x55, False),
    "KeyV": (0x2F, 0x56, False),
    "KeyW": (0x11, 0x57, False),
    "KeyX": (0x2D, 0x58, False),
    "KeyY": (0x15, 0x59, False),
    "KeyZ": (0x2C, 0x5A, False),
    # Top-row digits
    "Digit1": (0x02, 0x31, False),
    "Digit2": (0x03, 0x32, False),
    "Digit3": (0x04, 0x33, False),
    "Digit4": (0x05, 0x34, False),
    "Digit5": (0x06, 0x35, False),
    "Digit6": (0x07, 0x36, False),
    "Digit7": (0x08, 0x37, False),
    "Digit8": (0x09, 0x38, False),
    "Digit9": (0x0A, 0x39, False),
    "Digit0": (0x0B, 0x30, False),
    # Punctuation & symbols
    "Minus": (0x0C, 0xBD, False),
    "Equal": (0x0D, 0xBB, False),
    "BracketLeft": (0x1A, 0xDB, False),
    "BracketRight": (0x1B, 0xDD, False),
    "Backslash": (0x2B, 0xDC, False),
    "Semicolon": (0x27, 0xBA, False),
    "Quote": (0x28, 0xDE, False),
    "Backquote": (0x29, 0xC0, False),
    "Comma": (0x33, 0xBC, False),
    "Period": (0x34, 0xBE, False),
    "Slash": (0x35, 0xBF, False),
    "IntlBackslash": (0x56, 0xE2, False),
    # Whitespace & control
    "Escape": (0x01, 0x1B, False),
    "Backspace": (0x0E, 0x08, False),
    "Tab": (0x0F, 0x09, False),
    "Enter": (0x1C, 0x0D, False),
    "Space": (0x39, 0x20, False),
    # Modifiers
    "ShiftLeft": (0x2A, 0xA0, False),
    "ShiftRight": (0x36, 0xA1, False),
    "ControlLeft": (0x1D, 0xA2, False),
    "ControlRight": (0x1D, 0xA3, True),
    "AltLeft": (0x38, 0xA4, False),
    "AltRight": (0x38, 0xA5, True),
    "MetaLeft": (0x5B, 0x5B, True),
    "MetaRight": (0x5C, 0x5C, True),
    "OSLeft": (0x5B, 0x5B, True),
    "OSRight": (0x5C, 0x5C, True),
    "ContextMenu": (0x5D, 0x5D, True),
    # Locks & system keys
    "CapsLock": (0x3A, 0x14, False),
    "NumLock": (0x45, 0x90, True),
    "ScrollLock": (0x46, 0x91, False),
    "PrintScreen": (0x37, 0x2C, True),
    "Pause": (0x45, 0x13, False),
    # Navigation
    "Insert": (0x52, 0x2D, True),
    "Delete": (0x53, 0x2E, True),
    "Home": (0x47, 0x24, True),
    "End": (0x4F, 0x23, True),
    "PageUp": (0x49, 0x21, True),
    "PageDown": (0x51, 0x22, True),
    "ArrowUp": (0x48, 0x26, True),
    "ArrowDown": (0x50, 0x28, True),
    "ArrowLeft": (0x4B, 0x25, True),
    "ArrowRight": (0x4D, 0x27, True),
    # Function keys
    "F1": (0x3B, 0x70, False),
    "F2": (0x3C, 0x71, False),
    "F3": (0x3D, 0x72, False),
    "F4": (0x3E, 0x73, False),
    "F5": (0x3F, 0x74, False),
    "F6": (0x40, 0x75, False),
    "F7": (0x41, 0x76, False),
    "F8": (0x42, 0x77, False),
    "F9": (0x43, 0x78, False),
    "F10": (0x44, 0x79, False),
    "F11": (0x57, 0x7A, False),
    "F12": (0x58, 0x7B, False),
    # Numpad
    "Numpad0": (0x52, 0x60, False),
    "Numpad1": (0x4F, 0x61, False),
    "Numpad2": (0x50, 0x62, False),
    "Numpad3": (0x51, 0x63, False),
    "Numpad4": (0x4B, 0x64, False),
    "Numpad5": (0x4C, 0x65, False),
    "Numpad6": (0x4D, 0x66, False),
    "Numpad7": (0x47, 0x67, False),
    "Numpad8": (0x48, 0x68, False),
    "Numpad9": (0x49, 0x69, False),
    "NumpadDecimal": (0x53, 0x6E, False),
    "NumpadAdd": (0x4E, 0x6B, False),
    "NumpadSubtract": (0x4A, 0x6D, False),
    "NumpadMultiply": (0x37, 0x6A, False),
    "NumpadDivide": (0x35, 0x6F, True),
    "NumpadEnter": (0x1C, 0x0D, True),
    # Media keys (sent via VK)
    "AudioVolumeMute": (0x00, 0xAD, True),
    "AudioVolumeDown": (0x00, 0xAE, True),
    "AudioVolumeUp": (0x00, 0xAF, True),
    "MediaTrackNext": (0x00, 0xB0, True),
    "MediaTrackPrevious": (0x00, 0xB1, True),
    "MediaStop": (0x00, 0xB2, True),
    "MediaPlayPause": (0x00, 0xB3, True),
}

# Win32 SendInput constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_XDOWN = 0x0080
MOUSEEVENTF_XUP = 0x0100
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

XBUTTON1 = 0x0001
XBUTTON2 = 0x0002

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_uint16),
        ("wParamH", ctypes.c_uint16),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("union", _INPUT_UNION),
    ]


@dataclass
class MonitorBounds:
    left: int
    top: int
    width: int
    height: int


def compute_virtual_desktop_abs(
    nx: float,
    ny: float,
    monitor: MonitorBounds,
    vx: int,
    vy: int,
    vw: int,
    vh: int,
) -> Tuple[int, int]:
    """Convert normalized [0..1] monitor coordinates to Win32 absolute [0..65535] coordinates."""
    nx = max(0.0, min(1.0, float(nx)))
    ny = max(0.0, min(1.0, float(ny)))
    px = monitor.left + nx * max(0, monitor.width - 1)
    py = monitor.top + ny * max(0, monitor.height - 1)

    abs_x = int(round(((px - vx) * 65535.0) / max(1, vw - 1)))
    abs_y = int(round(((py - vy) * 65535.0) / max(1, vh - 1)))
    return max(0, min(65535, abs_x)), max(0, min(65535, abs_y))


def enable_windows_dpi_awareness() -> None:
    """Make the host process Per-Monitor DPI Aware v2 on Windows so coordinates match pixels."""
    if sys.platform != "win32":
        return
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


class InputController:
    """Base input controller interface (also acts as a recording mock for demo/tests)."""

    def __init__(self) -> None:
        self.pressed_keys: Set[str] = set()
        self.clipboard_text: str = ""
        self.last_cursor: Tuple[float, float] = (0.5, 0.5)
        self.event_log: List[dict] = []

    def _log(self, event: dict) -> None:
        self.event_log.append(event)
        if len(self.event_log) > 200:
            self.event_log = self.event_log[-100:]

    def move_mouse_abs(self, nx: float, ny: float, monitor: MonitorBounds) -> None:
        self.last_cursor = (max(0.0, min(1.0, nx)), max(0.0, min(1.0, ny)))
        self._log({"type": "mouse_move", "nx": self.last_cursor[0], "ny": self.last_cursor[1]})

    def move_mouse_rel(self, dx: int, dy: int) -> None:
        self._log({"type": "mouse_move_rel", "dx": int(dx), "dy": int(dy)})

    def mouse_button(self, button: int, down: bool) -> None:
        self._log({"type": "mouse_button", "button": int(button), "down": bool(down)})

    def mouse_wheel(self, dx: int, dy: int) -> None:
        self._log({"type": "mouse_wheel", "dx": int(dx), "dy": int(dy)})

    def key_event(self, code: str, down: bool) -> bool:
        if code not in JS_CODE_TO_WIN32:
            return False
        if down:
            self.pressed_keys.add(code)
        else:
            self.pressed_keys.discard(code)
        self._log({"type": "key", "code": code, "down": bool(down)})
        return True

    def send_combo(self, codes: List[str]) -> None:
        for c in codes:
            self.key_event(c, True)
        for c in reversed(codes):
            self.key_event(c, False)

    def send_unicode_text(self, text: str) -> None:
        self._log({"type": "unicode", "text": text})

    def release_all_keys(self) -> None:
        for code in list(self.pressed_keys):
            self.key_event(code, False)
        self.pressed_keys.clear()

    def get_clipboard(self) -> str:
        return self.clipboard_text

    def set_clipboard(self, text: str) -> bool:
        self.clipboard_text = text
        return True

    def lock_workstation(self) -> bool:
        self._log({"type": "lock_workstation"})
        return True


class WindowsInputController(InputController):
    """Real Windows input injection via user32.SendInput and Win32 Clipboard APIs."""

    def __init__(self) -> None:
        super().__init__()
        if sys.platform != "win32":
            raise RuntimeError("WindowsInputController requires Windows")
        enable_windows_dpi_awareness()
        self._user32 = ctypes.windll.user32
        self._kernel32 = ctypes.windll.kernel32
        self._user32.SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(INPUT), ctypes.c_int]
        self._user32.SendInput.restype = ctypes.c_uint

        self._kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        self._kernel32.GlobalAlloc.restype = ctypes.c_void_p
        self._kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        self._kernel32.GlobalLock.restype = ctypes.c_void_p
        self._kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        self._kernel32.GlobalUnlock.restype = ctypes.c_int
        self._user32.GetClipboardData.argtypes = [ctypes.c_uint]
        self._user32.GetClipboardData.restype = ctypes.c_void_p
        self._user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        self._user32.SetClipboardData.restype = ctypes.c_void_p

    def _send(self, *inputs: INPUT) -> None:
        if not inputs:
            return
        arr = (INPUT * len(inputs))(*inputs)
        self._user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))

    def move_mouse_abs(self, nx: float, ny: float, monitor: MonitorBounds) -> None:
        vx = self._user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = self._user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw = self._user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
        vh = self._user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
        abs_x, abs_y = compute_virtual_desktop_abs(nx, ny, monitor, vx, vy, vw, vh)

        inp = INPUT(type=INPUT_MOUSE)
        inp.union.mi = MOUSEINPUT(
            dx=abs_x,
            dy=abs_y,
            mouseData=0,
            dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            time=0,
            dwExtraInfo=0,
        )
        self._send(inp)
        self.last_cursor = (nx, ny)

    def move_mouse_rel(self, dx: int, dy: int) -> None:
        inp = INPUT(type=INPUT_MOUSE)
        inp.union.mi = MOUSEINPUT(
            dx=int(dx),
            dy=int(dy),
            mouseData=0,
            dwFlags=MOUSEEVENTF_MOVE,
            time=0,
            dwExtraInfo=0,
        )
        self._send(inp)

    def mouse_button(self, button: int, down: bool) -> None:
        # Browser MouseEvent.button: 0=left, 1=middle, 2=right, 3=back(X1), 4=forward(X2)
        mouse_data = 0
        if button == 0:
            flags = MOUSEEVENTF_LEFTDOWN if down else MOUSEEVENTF_LEFTUP
        elif button == 1:
            flags = MOUSEEVENTF_MIDDLEDOWN if down else MOUSEEVENTF_MIDDLEUP
        elif button == 2:
            flags = MOUSEEVENTF_RIGHTDOWN if down else MOUSEEVENTF_RIGHTUP
        elif button == 3:
            flags = MOUSEEVENTF_XDOWN if down else MOUSEEVENTF_XUP
            mouse_data = XBUTTON1
        elif button == 4:
            flags = MOUSEEVENTF_XDOWN if down else MOUSEEVENTF_XUP
            mouse_data = XBUTTON2
        else:
            return

        inp = INPUT(type=INPUT_MOUSE)
        inp.union.mi = MOUSEINPUT(
            dx=0, dy=0, mouseData=mouse_data, dwFlags=flags, time=0, dwExtraInfo=0
        )
        self._send(inp)

    def mouse_wheel(self, dx: int, dy: int) -> None:
        events: List[INPUT] = []
        if dy:
            # Browser deltaY > 0 means scroll down; Win32 positive WHEEL_DELTA is up
            v = INPUT(type=INPUT_MOUSE)
            v.union.mi = MOUSEINPUT(
                dx=0,
                dy=0,
                mouseData=ctypes.c_uint32(int(-dy)).value,
                dwFlags=MOUSEEVENTF_WHEEL,
                time=0,
                dwExtraInfo=0,
            )
            events.append(v)
        if dx:
            h = INPUT(type=INPUT_MOUSE)
            h.union.mi = MOUSEINPUT(
                dx=0,
                dy=0,
                mouseData=ctypes.c_uint32(int(dx)).value,
                dwFlags=MOUSEEVENTF_HWHEEL,
                time=0,
                dwExtraInfo=0,
            )
            events.append(h)
        self._send(*events)

    def key_event(self, code: str, down: bool) -> bool:
        mapping = JS_CODE_TO_WIN32.get(code)
        if not mapping:
            return False
        scancode, vk, is_extended = mapping

        flags = 0
        if scancode != 0:
            flags |= KEYEVENTF_SCANCODE
            w_vk = 0
            w_scan = scancode
        else:
            w_vk = vk
            w_scan = 0

        if is_extended:
            flags |= KEYEVENTF_EXTENDEDKEY
        if not down:
            flags |= KEYEVENTF_KEYUP

        inp = INPUT(type=INPUT_KEYBOARD)
        inp.union.ki = KEYBDINPUT(wVk=w_vk, wScan=w_scan, dwFlags=flags, time=0, dwExtraInfo=0)
        self._send(inp)

        if down:
            self.pressed_keys.add(code)
        else:
            self.pressed_keys.discard(code)
        return True

    def send_unicode_text(self, text: str) -> None:
        events: List[INPUT] = []
        for ch in text:
            code_unit = ord(ch)
            if code_unit > 0xFFFF:
                # Encode UTF-16 surrogate pair
                utf16 = ch.encode("utf-16-le")
                units = [int.from_bytes(utf16[i : i + 2], "little") for i in range(0, len(utf16), 2)]
            else:
                units = [code_unit]
            for unit in units:
                dn = INPUT(type=INPUT_KEYBOARD)
                dn.union.ki = KEYBDINPUT(
                    wVk=0, wScan=unit, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0
                )
                up = INPUT(type=INPUT_KEYBOARD)
                up.union.ki = KEYBDINPUT(
                    wVk=0,
                    wScan=unit,
                    dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                    time=0,
                    dwExtraInfo=0,
                )
                events.extend([dn, up])
        if events:
            self._send(*events)

    def get_clipboard(self) -> str:
        if not self._user32.OpenClipboard(0):
            return ""
        try:
            handle = self._user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return ""
            ptr = self._kernel32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr)
            finally:
                self._kernel32.GlobalUnlock(handle)
        finally:
            self._user32.CloseClipboard()

    def set_clipboard(self, text: str) -> bool:
        data = (text + "\0").encode("utf-16-le")
        if not self._user32.OpenClipboard(0):
            return False
        try:
            self._user32.EmptyClipboard()
            h_mem = self._kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not h_mem:
                return False
            ptr = self._kernel32.GlobalLock(h_mem)
            if not ptr:
                return False
            ctypes.memmove(ptr, data, len(data))
            self._kernel32.GlobalUnlock(h_mem)
            res = self._user32.SetClipboardData(CF_UNICODETEXT, h_mem)
            return bool(res)
        finally:
            self._user32.CloseClipboard()

    def lock_workstation(self) -> bool:
        return bool(self._user32.LockWorkStation())


def create_input_controller(demo: bool = False) -> InputController:
    """Instantiate WindowsInputController on Windows (unless demo=True), else mock controller."""
    if not demo and sys.platform == "win32":
        return WindowsInputController()
    return InputController()
