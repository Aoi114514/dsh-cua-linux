"""Virtual pointer/keyboard via /dev/uinput and Wayland clipboard integration."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Optional

from evdev import AbsInfo, UInput, ecodes as e

CHAR_MAP: dict[str, tuple[int, bool]] = {
    "a": (e.KEY_A, False),
    "b": (e.KEY_B, False),
    "c": (e.KEY_C, False),
    "d": (e.KEY_D, False),
    "e": (e.KEY_E, False),
    "f": (e.KEY_F, False),
    "g": (e.KEY_G, False),
    "h": (e.KEY_H, False),
    "i": (e.KEY_I, False),
    "j": (e.KEY_J, False),
    "k": (e.KEY_K, False),
    "l": (e.KEY_L, False),
    "m": (e.KEY_M, False),
    "n": (e.KEY_N, False),
    "o": (e.KEY_O, False),
    "p": (e.KEY_P, False),
    "q": (e.KEY_Q, False),
    "r": (e.KEY_R, False),
    "s": (e.KEY_S, False),
    "t": (e.KEY_T, False),
    "u": (e.KEY_U, False),
    "v": (e.KEY_V, False),
    "w": (e.KEY_W, False),
    "x": (e.KEY_X, False),
    "y": (e.KEY_Y, False),
    "z": (e.KEY_Z, False),
    "0": (e.KEY_0, False),
    "1": (e.KEY_1, False),
    "2": (e.KEY_2, False),
    "3": (e.KEY_3, False),
    "4": (e.KEY_4, False),
    "5": (e.KEY_5, False),
    "6": (e.KEY_6, False),
    "7": (e.KEY_7, False),
    "8": (e.KEY_8, False),
    "9": (e.KEY_9, False),
    " ": (e.KEY_SPACE, False),
    "\n": (e.KEY_ENTER, False),
    "\r": (e.KEY_ENTER, False),
    "\t": (e.KEY_TAB, False),
    "-": (e.KEY_MINUS, False),
    "_": (e.KEY_MINUS, True),
    "=": (e.KEY_EQUAL, False),
    "+": (e.KEY_EQUAL, True),
    "[": (e.KEY_LEFTBRACE, False),
    "{": (e.KEY_LEFTBRACE, True),
    "]": (e.KEY_RIGHTBRACE, False),
    "}": (e.KEY_RIGHTBRACE, True),
    "\\": (e.KEY_BACKSLASH, False),
    "|": (e.KEY_BACKSLASH, True),
    ";": (e.KEY_SEMICOLON, False),
    ":": (e.KEY_SEMICOLON, True),
    "'": (e.KEY_APOSTROPHE, False),
    '"': (e.KEY_APOSTROPHE, True),
    "`": (e.KEY_GRAVE, False),
    "~": (e.KEY_GRAVE, True),
    ",": (e.KEY_COMMA, False),
    "<": (e.KEY_COMMA, True),
    ".": (e.KEY_DOT, False),
    ">": (e.KEY_DOT, True),
    "/": (e.KEY_SLASH, False),
    "?": (e.KEY_SLASH, True),
    "!": (e.KEY_1, True),
    "@": (e.KEY_2, True),
    "#": (e.KEY_3, True),
    "$": (e.KEY_4, True),
    "%": (e.KEY_5, True),
    "^": (e.KEY_6, True),
    "&": (e.KEY_7, True),
    "*": (e.KEY_8, True),
    "(": (e.KEY_9, True),
    ")": (e.KEY_0, True),
}

SPECIAL_KEY_MAP: dict[str, int] = {
    "enter": e.KEY_ENTER,
    "return": e.KEY_ENTER,
    "tab": e.KEY_TAB,
    "esc": e.KEY_ESC,
    "escape": e.KEY_ESC,
    "space": e.KEY_SPACE,
    "backspace": e.KEY_BACKSPACE,
    "delete": e.KEY_DELETE,
    "del": e.KEY_DELETE,
    "insert": e.KEY_INSERT,
    "home": e.KEY_HOME,
    "end": e.KEY_END,
    "pageup": e.KEY_PAGEUP,
    "page_up": e.KEY_PAGEUP,
    "pagedown": e.KEY_PAGEDOWN,
    "page_down": e.KEY_PAGEDOWN,
    "left": e.KEY_LEFT,
    "arrowleft": e.KEY_LEFT,
    "right": e.KEY_RIGHT,
    "arrowright": e.KEY_RIGHT,
    "up": e.KEY_UP,
    "arrowup": e.KEY_UP,
    "down": e.KEY_DOWN,
    "arrowdown": e.KEY_DOWN,
    "capslock": e.KEY_CAPSLOCK,
    "caps_lock": e.KEY_CAPSLOCK,
    "printscreen": e.KEY_SYSRQ,
    "print": e.KEY_SYSRQ,
    "menu": e.KEY_MENU,
    "ctrl": e.KEY_LEFTCTRL,
    "control": e.KEY_LEFTCTRL,
    "leftctrl": e.KEY_LEFTCTRL,
    "leftcontrol": e.KEY_LEFTCTRL,
    "rightctrl": e.KEY_RIGHTCTRL,
    "rightcontrol": e.KEY_RIGHTCTRL,
    "alt": e.KEY_LEFTALT,
    "option": e.KEY_LEFTALT,
    "leftalt": e.KEY_LEFTALT,
    "rightalt": e.KEY_RIGHTALT,
    "shift": e.KEY_LEFTSHIFT,
    "leftshift": e.KEY_LEFTSHIFT,
    "rightshift": e.KEY_RIGHTSHIFT,
    "win": e.KEY_LEFTMETA,
    "super": e.KEY_LEFTMETA,
    "meta": e.KEY_LEFTMETA,
    "command": e.KEY_LEFTMETA,
    "leftmeta": e.KEY_LEFTMETA,
    "rightmeta": e.KEY_RIGHTMETA,
    **{f"f{i}": getattr(e, f"KEY_F{i}") for i in range(1, 25) if hasattr(e, f"KEY_F{i}")},
}

MODIFIER_MAP: dict[str, int] = {
    "ctrl": e.KEY_LEFTCTRL,
    "control": e.KEY_LEFTCTRL,
    "alt": e.KEY_LEFTALT,
    "option": e.KEY_LEFTALT,
    "shift": e.KEY_LEFTSHIFT,
    "win": e.KEY_LEFTMETA,
    "command": e.KEY_LEFTMETA,
    "super": e.KEY_LEFTMETA,
    "meta": e.KEY_LEFTMETA,
}

MOUSE_BUTTON_MAP: dict[str, int] = {
    "left": e.BTN_LEFT,
    "right": e.BTN_RIGHT,
    "middle": e.BTN_MIDDLE,
}


def resolve_key_code(name: str) -> tuple[int, bool]:
    """Resolve a key name or single ASCII character to (evdev_keycode, needs_shift)."""
    if len(name) == 1:
        if "A" <= name <= "Z":
            return (getattr(e, f"KEY_{name}"), True)
        if name in CHAR_MAP:
            return CHAR_MAP[name]
    low = name.strip().lower()
    if low in SPECIAL_KEY_MAP:
        return (SPECIAL_KEY_MAP[low], False)
    if len(low) == 1 and low in CHAR_MAP:
        return CHAR_MAP[low]
    raise ValueError(f"Unsupported key name: {name}")


def resolve_modifier_code(name: str) -> int:
    low = name.strip().lower()
    if low not in MODIFIER_MAP:
        raise ValueError(f"Unsupported modifier: {name}")
    return MODIFIER_MAP[low]


def map_global_to_abs(gx: float, gy: float, bbox: tuple[float, float, float, float]) -> tuple[int, int]:
    """Map global logical coordinates across output bbox to [0, 65535] ABS coordinates."""
    min_x, min_y, max_x, max_y = bbox
    span_x = max(1.0, max_x - min_x)
    span_y = max(1.0, max_y - min_y)
    nx = max(0.0, min(1.0, (gx - min_x) / span_x))
    ny = max(0.0, min(1.0, (gy - min_y) / span_y))
    return (int(round(nx * 65535.0)), int(round(ny * 65535.0)))


def clipboard_save_text(max_bytes: int = 262144) -> Optional[bytes]:
    """Read current Wayland text clipboard if lightweight text/plain; return None otherwise."""
    wl_paste = shutil.which("wl-paste")
    if not wl_paste:
        return None
    try:
        types = subprocess.run(
            [wl_paste, "--list-types"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if types.returncode != 0:
            return None
        offered = {line.strip() for line in types.stdout.splitlines() if line.strip()}
        if not any(t.startswith("text/plain") for t in offered):
            return None
        data = subprocess.run(
            [wl_paste, "--no-newline", "--type", "text/plain;charset=utf-8"],
            capture_output=True,
            timeout=1.5,
            check=False,
        )
        if data.returncode == 0 and len(data.stdout) <= max_bytes:
            return data.stdout
    except Exception:
        return None
    return None


def clipboard_set(data: bytes, mime_type: Optional[str] = None) -> None:
    """Copy bytes to Wayland clipboard via wl-copy without keeping helper stdio fds open."""
    wl_copy = shutil.which("wl-copy")
    if not wl_copy:
        raise RuntimeError("wl-copy is not installed")
    cmd = [wl_copy]
    if mime_type:
        cmd.extend(["--type", mime_type])
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        proc.communicate(input=data, timeout=2.0)
    except subprocess.TimeoutExpired:
        # wl-copy may stay alive if -f behavior occurred; stdin is closed after write
        pass


def is_ime_active() -> bool:
    """Return True if fcitx5 is running with a non-keyboard (CJK/IME) input method active."""
    fcitx5_remote = shutil.which("fcitx5-remote")
    if not fcitx5_remote:
        return False
    try:
        name_proc = subprocess.run(
            [fcitx5_remote, "--check", "-n"],
            capture_output=True,
            text=True,
            timeout=0.5,
            check=False,
        )
        if name_proc.returncode == 0:
            im_name = name_proc.stdout.strip().lower()
            if im_name and not im_name.startswith("keyboard-"):
                return True
        state_proc = subprocess.run(
            [fcitx5_remote, "--check"],
            capture_output=True,
            text=True,
            timeout=0.5,
            check=False,
        )
        if state_proc.returncode == 0 and state_proc.stdout.strip() == "2":
            return True
    except Exception:
        return False
    return False


@dataclass
class HeldInput:
    kind: str  # 'key' | 'mouse'
    app_handle: str
    window_id: Optional[str]
    mode: str  # 'system'
    key: Optional[str] = None
    button: Optional[str] = None
    code: int = 0

    def to_protocol(self) -> dict[str, Any]:
        if self.kind == "key":
            row: dict[str, Any] = {
                "kind": "key",
                "appHandle": self.app_handle,
                "key": self.key,
                "mode": self.mode,
            }
            if self.window_id is not None:
                row["windowId"] = self.window_id
            return row
        return {
            "kind": "mouse",
            "appHandle": self.app_handle,
            "windowId": self.window_id or "",
            "button": self.button,
            "mode": self.mode,
        }


class UInputDriver:
    """Lazy-initialized /dev/uinput virtual pointer and keyboard with held-input tracking."""

    def __init__(self, text_interval_ms: float = 1.0) -> None:
        self.text_interval_s = max(0.0, text_interval_ms / 1000.0)
        self._pointer: Optional[UInput] = None
        self._keyboard: Optional[UInput] = None
        self._held: list[HeldInput] = []

    def _ensure_pointer(self) -> UInput:
        if self._pointer is not None:
            return self._pointer
        if not os.access("/dev/uinput", os.R_OK | os.W_OK):
            raise PermissionError("No R/W access to /dev/uinput")
        cap = {
            e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE],
            e.EV_ABS: [
                (e.ABS_X, AbsInfo(value=0, min=0, max=65535, fuzz=0, flat=0, resolution=0)),
                (e.ABS_Y, AbsInfo(value=0, min=0, max=65535, fuzz=0, flat=0, resolution=0)),
            ],
            e.EV_REL: [e.REL_WHEEL, e.REL_HWHEEL],
        }
        self._pointer = UInput(cap, name="dsh-cua-linux-pointer", bustype=e.BUS_USB)
        time.sleep(0.35)
        return self._pointer

    def _ensure_keyboard(self) -> UInput:
        if self._keyboard is not None:
            return self._keyboard
        if not os.access("/dev/uinput", os.R_OK | os.W_OK):
            raise PermissionError("No R/W access to /dev/uinput")
        keys: set[int] = set(SPECIAL_KEY_MAP.values())
        for code, _ in CHAR_MAP.values():
            keys.add(code)
        cap = {e.EV_KEY: sorted(keys)}
        self._keyboard = UInput(cap, name="dsh-cua-linux-keyboard", bustype=e.BUS_USB)
        time.sleep(0.35)
        return self._keyboard

    def move_abs(self, abs_x: int, abs_y: int) -> None:
        ptr = self._ensure_pointer()
        ptr.write(e.EV_ABS, e.ABS_X, abs_x)
        ptr.write(e.EV_ABS, e.ABS_Y, abs_y)
        ptr.syn()

    def click(
        self,
        abs_x: int,
        abs_y: int,
        button: str = "left",
        click_count: int = 1,
        hold_ms: Optional[int] = None,
        modifiers: Optional[list[str]] = None,
    ) -> None:
        btn_code = MOUSE_BUTTON_MAP[button]
        mod_codes = [resolve_modifier_code(m) for m in (modifiers or [])]
        kbd = self._ensure_keyboard() if mod_codes else None
        ptr = self._ensure_pointer()

        if kbd and mod_codes:
            for mc in mod_codes:
                kbd.write(e.EV_KEY, mc, 1)
            kbd.syn()
            time.sleep(0.015)

        try:
            self.move_abs(abs_x, abs_y)
            time.sleep(0.015)
            hold_s = (hold_ms / 1000.0) if (hold_ms is not None and hold_ms > 0) else 0.025
            for i in range(click_count):
                ptr.write(e.EV_KEY, btn_code, 1)
                ptr.syn()
                time.sleep(hold_s)
                ptr.write(e.EV_KEY, btn_code, 0)
                ptr.syn()
                if i + 1 < click_count:
                    time.sleep(0.06)
        finally:
            if kbd and mod_codes:
                for mc in reversed(mod_codes):
                    kbd.write(e.EV_KEY, mc, 0)
                kbd.syn()

    def toggle_mouse(self, app_handle: str, window_id: str, button: str, direction: str) -> None:
        btn_code = MOUSE_BUTTON_MAP[button]
        ptr = self._ensure_pointer()
        val = 1 if direction == "down" else 0
        ptr.write(e.EV_KEY, btn_code, val)
        ptr.syn()
        if direction == "down":
            self._held.append(
                HeldInput(
                    kind="mouse",
                    app_handle=app_handle,
                    window_id=window_id,
                    mode="system",
                    button=button,
                    code=btn_code,
                )
            )
        else:
            self._held = [
                h
                for h in self._held
                if not (h.kind == "mouse" and h.app_handle == app_handle and h.window_id == window_id and h.button == button)
            ]

    def drag(
        self,
        from_abs: tuple[int, int],
        to_abs: tuple[int, int],
        button: str = "left",
        duration_ms: int = 400,
        steps: int = 20,
        modifiers: Optional[list[str]] = None,
    ) -> None:
        btn_code = MOUSE_BUTTON_MAP[button]
        mod_codes = [resolve_modifier_code(m) for m in (modifiers or [])]
        kbd = self._ensure_keyboard() if mod_codes else None
        ptr = self._ensure_pointer()

        if kbd and mod_codes:
            for mc in mod_codes:
                kbd.write(e.EV_KEY, mc, 1)
            kbd.syn()
            time.sleep(0.015)

        try:
            self.move_abs(from_abs[0], from_abs[1])
            time.sleep(0.02)
            ptr.write(e.EV_KEY, btn_code, 1)
            ptr.syn()
            step_count = max(1, int(steps))
            sleep_s = max(0.002, (duration_ms / 1000.0) / step_count)
            for idx in range(1, step_count + 1):
                t = idx / step_count
                ix = int(round(from_abs[0] + (to_abs[0] - from_abs[0]) * t))
                iy = int(round(from_abs[1] + (to_abs[1] - from_abs[1]) * t))
                self.move_abs(ix, iy)
                time.sleep(sleep_s)
            ptr.write(e.EV_KEY, btn_code, 0)
            ptr.syn()
        finally:
            if kbd and mod_codes:
                for mc in reversed(mod_codes):
                    kbd.write(e.EV_KEY, mc, 0)
                kbd.syn()

    def scroll(self, abs_x: int, abs_y: int, delta_x: int, delta_y: int) -> None:
        ptr = self._ensure_pointer()
        self.move_abs(abs_x, abs_y)
        time.sleep(0.015)
        # Positive deltaLinesY/X reveal content above or left; evdev REL_WHEEL + is up, REL_HWHEEL - is left.
        if delta_y != 0:
            ptr.write(e.EV_REL, e.REL_WHEEL, int(delta_y))
        if delta_x != 0:
            ptr.write(e.EV_REL, e.REL_HWHEEL, -int(delta_x))
        ptr.syn()

    def press_key(self, key: str, modifiers: Optional[list[str]] = None) -> None:
        code, needs_shift = resolve_key_code(key)
        mod_codes = [resolve_modifier_code(m) for m in (modifiers or [])]
        if needs_shift and e.KEY_LEFTSHIFT not in mod_codes:
            mod_codes.append(e.KEY_LEFTSHIFT)
        kbd = self._ensure_keyboard()
        for mc in mod_codes:
            kbd.write(e.EV_KEY, mc, 1)
        if mod_codes:
            kbd.syn()
            time.sleep(0.01)
        kbd.write(e.EV_KEY, code, 1)
        kbd.syn()
        time.sleep(0.02)
        kbd.write(e.EV_KEY, code, 0)
        kbd.syn()
        for mc in reversed(mod_codes):
            kbd.write(e.EV_KEY, mc, 0)
        if mod_codes:
            kbd.syn()

    def send_key_event(self, app_handle: str, window_id: Optional[str], key: str, direction: str) -> None:
        code, _ = resolve_key_code(key)
        kbd = self._ensure_keyboard()
        val = 1 if direction == "down" else 0
        kbd.write(e.EV_KEY, code, val)
        kbd.syn()
        if direction == "down":
            self._held.append(
                HeldInput(
                    kind="key",
                    app_handle=app_handle,
                    window_id=window_id,
                    mode="system",
                    key=key,
                    code=code,
                )
            )
        else:
            self._held = [
                h
                for h in self._held
                if not (h.kind == "key" and h.app_handle == app_handle and h.window_id == window_id and h.code == code)
            ]

    def type_text(self, text: str) -> None:
        if not text:
            return
        ascii_typeable = all(ch in CHAR_MAP or ("A" <= ch <= "Z") for ch in text)
        use_clipboard = (not ascii_typeable) or (shutil.which("wl-copy") is not None and is_ime_active())
        if not use_clipboard:
            kbd = self._ensure_keyboard()
            delay = max(0.002, self.text_interval_s)
            for ch in text:
                code, needs_shift = resolve_key_code(ch)
                if needs_shift:
                    kbd.write(e.EV_KEY, e.KEY_LEFTSHIFT, 1)
                    kbd.syn()
                kbd.write(e.EV_KEY, code, 1)
                kbd.syn()
                time.sleep(delay)
                kbd.write(e.EV_KEY, code, 0)
                kbd.syn()
                if needs_shift:
                    kbd.write(e.EV_KEY, e.KEY_LEFTSHIFT, 0)
                    kbd.syn()
                time.sleep(delay)
        else:
            saved_clip = clipboard_save_text()
            self.paste(text, "text")
            if saved_clip is not None:
                time.sleep(0.12)
                try:
                    clipboard_set(saved_clip, "text/plain;charset=utf-8")
                except Exception:
                    pass

    def paste(self, text: str, fmt: Optional[str] = None) -> None:
        mime = "text/html" if fmt == "html" else "text/plain;charset=utf-8"
        clipboard_set(text.encode("utf-8"), mime)
        time.sleep(0.06)
        self.press_key("v", ["ctrl"])

    def get_held_inputs(self) -> list[dict[str, Any]]:
        return [h.to_protocol() for h in self._held]

    def release_held_inputs(self) -> list[dict[str, Any]]:
        released: list[dict[str, Any]] = []
        for item in reversed(self._held):
            try:
                if item.kind == "mouse" and self._pointer is not None:
                    self._pointer.write(e.EV_KEY, item.code, 0)
                    self._pointer.syn()
                elif item.kind == "key" and self._keyboard is not None:
                    self._keyboard.write(e.EV_KEY, item.code, 0)
                    self._keyboard.syn()
            except Exception:
                pass
            released.append(item.to_protocol())
        self._held.clear()
        return released

    def close(self) -> None:
        self.release_held_inputs()
        for dev in (self._pointer, self._keyboard):
            if dev is not None:
                try:
                    dev.close()
                except Exception:
                    pass
        self._pointer = None
        self._keyboard = None
