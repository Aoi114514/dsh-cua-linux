"""Stdio JSONL helper implementing DSH CUA operations on Linux Wayland (niri)."""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Optional

from PIL import Image

from atspi_tree import ATSPI_AVAILABLE, AtspiManager
from desktop_apps import AppCatalog, IconResolver, SelectedApp
from input_uinput import UInputDriver, clipboard_save_text, clipboard_set, map_global_to_abs
from niri_ipc import (
    NiriClient,
    NiriError,
    calibrate_window_position,
    capture_output_png,
    compute_window_bounds,
    desktop_logical_bbox,
)


class HelperError(Exception):
    """Structured error mapped onto protocol reply error frames."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class CuaLinuxHelper:
    """Handles all JSONL methods for one Agent or control NativeClient connection."""

    def __init__(
        self,
        helper_path: str,
        timeout_ms: int = 30_000,
        ax_timeout_ms: int = 5_000,
        screenshot_timeout_ms: int = 15_000,
        text_interval_ms: float = 0.25,
        max_click_hold_ms: int = 5000,
    ) -> None:
        self.helper_path = os.path.abspath(helper_path)
        self.timeout_ms = timeout_ms
        self.ax_timeout_ms = ax_timeout_ms
        self.screenshot_timeout_ms = screenshot_timeout_ms
        self.max_click_hold_ms = max_click_hold_ms

        self.niri = NiriClient()
        self.icons = IconResolver()
        self.catalog = AppCatalog(self.niri, self.icons)
        self.atspi = AtspiManager()
        self.uinput = UInputDriver(text_interval_ms=text_interval_ms)

        self.apps: dict[str, SelectedApp] = {}
        # Cache calibrated window (x, y) keyed by (win_id, width, height, output_name)
        self._calibrated_pos: dict[tuple[str, int, int, str], tuple[float, float]] = {}
        # Cache latest window screenshot PNG bytes keyed by win_id for fast position calibration
        self._recent_win_png: dict[str, tuple[int, int, str, bytes]] = {}

    def close(self) -> None:
        self.uinput.close()

    def _session_locked(self) -> Optional[bool]:
        if not os.environ.get("WAYLAND_DISPLAY") and not os.environ.get("NIRI_SOCKET"):
            return None
        session_id = os.environ.get("XDG_SESSION_ID")
        if session_id and shutil.which("loginctl"):
            try:
                proc = subprocess.run(
                    ["loginctl", "show-session", session_id, "-p", "LockedHint", "--value"],
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                    check=False,
                )
                if proc.returncode == 0:
                    val = proc.stdout.strip().lower()
                    if val == "yes":
                        return True
                    if val == "no":
                        return False
            except Exception:
                pass
        return False

    def _capture_available(self) -> bool:
        if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("NIRI_SOCKET")):
            return False
        return self.niri.available() or shutil.which("grim") is not None

    def _permission_status(self) -> dict[str, Any]:
        # Note: built-in dsh-cua UI accepts only 'darwin' | 'windows' in CuaSystemPermissionState.
        return {
            "platform": "windows",
            "sessionLocked": self._session_locked(),
            "captureAvailable": self._capture_available(),
            "elevated": os.geteuid() == 0,
            "helper": {
                "name": "dsh-cua-linux",
                "path": self.helper_path,
            },
        }

    def _require_app(self, app_handle: str) -> SelectedApp:
        app = self.apps.get(app_handle)
        if app is None:
            raise HelperError("APP_ACCESS_REQUIRED", f"Unknown appHandle: {app_handle}")
        return app

    def _build_windows_snapshot(
        self, app: SelectedApp
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[Any, dict[str, Any]], dict[str, dict[str, Any]]]:
        raw_wins = self.catalog.windows_for_app(app)
        wss = self.niri.workspaces()
        outs = self.niri.outputs()
        ws_map = {ws.get("id"): ws for ws in wss if isinstance(ws, dict)}
        out_map = outs if isinstance(outs, dict) else {}

        formatted: list[dict[str, Any]] = []
        raw_by_id: dict[str, dict[str, Any]] = {}
        for win in raw_wins:
            wid = str(win.get("id"))
            raw_by_id[wid] = win
            layout = win.get("layout") or {}
            win_size = layout.get("window_size") or layout.get("tile_size") or [800, 600]
            w_int = max(1, int(round(float(win_size[0]))))
            h_int = max(1, int(round(float(win_size[1]))))
            ws = ws_map.get(win.get("workspace_id"))
            out_name = str(ws.get("output") or "") if isinstance(ws, dict) else ""
            cal = self._calibrated_pos.get((wid, w_int, h_int, out_name))
            bounds, is_on_screen, on_current_space = compute_window_bounds(win, ws_map, out_map, cal)
            formatted.append(
                {
                    "windowId": wid,
                    "appName": app.name,
                    "title": str(win.get("title") or app.name),
                    "bounds": bounds,
                    "isOnScreen": is_on_screen,
                    "onCurrentSpace": on_current_space,
                }
            )
        return formatted, raw_by_id, ws_map, out_map

    def _resolve_target_window(
        self, app: SelectedApp, window_id: Optional[str] = None
    ) -> tuple[dict[str, Any], dict[str, Any], dict[Any, dict[str, Any]], dict[str, dict[str, Any]]]:
        formatted, raw_by_id, ws_map, out_map = self._build_windows_snapshot(app)
        if not formatted:
            raise HelperError("WINDOW_NOT_FOUND", f'Application "{app.name}" has no open windows')
        if window_id is not None:
            raw = raw_by_id.get(window_id)
            fmt = next((w for w in formatted if w["windowId"] == window_id), None)
            if raw is None or fmt is None:
                raise HelperError("WINDOW_NOT_FOUND", f"Window {window_id} does not belong to {app.name}")
            return raw, fmt, ws_map, out_map

        # Prefer currently focused window of this app, else first on-screen, else first.
        for fmt in formatted:
            raw = raw_by_id[fmt["windowId"]]
            if raw.get("is_focused"):
                return raw, fmt, ws_map, out_map
        for fmt in formatted:
            if fmt["isOnScreen"]:
                return raw_by_id[fmt["windowId"]], fmt, ws_map, out_map
        first_fmt = formatted[0]
        return raw_by_id[first_fmt["windowId"]], first_fmt, ws_map, out_map

    def _focus_window_if_needed(self, win_id_str: str) -> bool:
        try:
            focused = self.niri.focused_window()
            if focused and str(focused.get("id")) == win_id_str:
                return False
            self.niri.focus_window(int(win_id_str))
            time.sleep(0.08)
            return True
        except Exception:
            return False

    def _ensure_calibrated_bounds(
        self,
        raw_win: dict[str, Any],
        fmt_win: dict[str, Any],
        ws_map: dict[Any, dict[str, Any]],
        out_map: dict[str, dict[str, Any]],
    ) -> dict[str, float]:
        layout = raw_win.get("layout") or {}
        if raw_win.get("is_fullscreen") or isinstance(layout.get("tile_pos_in_workspace_view"), list):
            return fmt_win["bounds"]

        wid = fmt_win["windowId"]
        w_int = max(1, int(round(fmt_win["bounds"]["width"])))
        h_int = max(1, int(round(fmt_win["bounds"]["height"])))
        ws = ws_map.get(raw_win.get("workspace_id"))
        out_name = str(ws.get("output") or "") if isinstance(ws, dict) else ""
        cache_key = (wid, w_int, h_int, out_name)
        if cache_key in self._calibrated_pos:
            cx, cy = self._calibrated_pos[cache_key]
            return {"x": cx, "y": cy, "width": fmt_win["bounds"]["width"], "height": fmt_win["bounds"]["height"]}

        recent = self._recent_win_png.get(wid)
        win_png: Optional[bytes] = None
        if recent and recent[0] == w_int and recent[1] == h_int and recent[2] == out_name:
            win_png = recent[3]
        if win_png and out_name:
            out_png = capture_output_png(out_name)
            out_logical = (out_map.get(out_name) or {}).get("logical") or {}
            if out_png and out_logical:
                pos = calibrate_window_position(
                    out_png,
                    win_png,
                    out_logical,
                    (fmt_win["bounds"]["width"], fmt_win["bounds"]["height"]),
                )
                if pos is not None:
                    self._calibrated_pos[cache_key] = pos
                    return {"x": pos[0], "y": pos[1], "width": fmt_win["bounds"]["width"], "height": fmt_win["bounds"]["height"]}

        return fmt_win["bounds"]

    def _point_to_abs(
        self,
        app: SelectedApp,
        params: dict[str, Any],
        x_key: str = "x",
        y_key: str = "y",
    ) -> tuple[int, int, str]:
        window_id = params.get("windowId")
        raw_win, fmt_win, ws_map, out_map = self._resolve_target_window(app, window_id)
        wid = fmt_win["windowId"]

        self._focus_window_if_needed(wid)
        # Re-read window layout after potential focus scroll in niri
        raw_win, fmt_win, ws_map, out_map = self._resolve_target_window(app, wid)
        bounds = self._ensure_calibrated_bounds(raw_win, fmt_win, ws_map, out_map)

        if "elementId" in params:
            snap_id = str(params["snapshotId"])
            elem_id = str(params["elementId"])
            try:
                elem = self.atspi.get_element(snap_id, elem_id)
            except KeyError as err:
                raise HelperError("STALE_SNAPSHOT", str(err)) from err
            if elem.bounds is None:
                raise HelperError("ELEMENT_NOT_FOUND", f"Element {elem_id} has no visible geometry")
            bx, by, bw, bh = elem.bounds
            local_x = bx + bw / 2.0
            local_y = by + bh / 2.0
        else:
            local_x = float(params[x_key])
            local_y = float(params[y_key])

        gx = bounds["x"] + max(0.0, min(bounds["width"] - 1.0, local_x))
        gy = bounds["y"] + max(0.0, min(bounds["height"] - 1.0, local_y))
        bbox = desktop_logical_bbox(out_map)
        ax, ay = map_global_to_abs(gx, gy, bbox)
        return ax, ay, wid

    def _capture_window_png(self, win_id_str: str, raw_win: dict[str, Any], fmt_win: dict[str, Any], ws_map: dict[Any, dict[str, Any]], out_map: dict[str, dict[str, Any]], cancel_event: threading.Event) -> bytes:
        saved_clip = clipboard_save_text()
        tmp_dir = tempfile.mkdtemp(prefix="dsh-cua-shot-")
        tmp_path = os.path.join(tmp_dir, "shot.png")
        try:
            timeout_s = max(1.0, self.screenshot_timeout_ms / 1000.0)
            try:
                self.niri.screenshot_window(int(win_id_str), tmp_path, show_pointer=False, timeout_s=timeout_s)
                deadline = time.monotonic() + min(3.0, timeout_s)
                last_size = -1
                while time.monotonic() < deadline:
                    if cancel_event.is_set():
                        raise HelperError("NATIVE_CANCELLED", "Screenshot cancelled")
                    if os.path.isfile(tmp_path):
                        size = os.path.getsize(tmp_path)
                        if size > 64 and size == last_size:
                            try:
                                with open(tmp_path, "rb") as fh:
                                    data = fh.read()
                                with Image.open(io.BytesIO(data)) as im:
                                    im.verify()
                                return data
                            except Exception:
                                pass
                        last_size = size
                    time.sleep(0.03)
                if os.path.isfile(tmp_path) and os.path.getsize(tmp_path) > 64:
                    with open(tmp_path, "rb") as fh:
                        return fh.read()
            except NiriError:
                pass

            # Fallback: focus window and capture output via grim, then crop.
            self._focus_window_if_needed(win_id_str)
            ws = ws_map.get(raw_win.get("workspace_id"))
            out_name = str(ws.get("output") or "") if isinstance(ws, dict) else ""
            out_png = capture_output_png(out_name, timeout_s=timeout_s)
            if not out_png:
                raise HelperError("SCREENSHOT_FAILED", f"Could not capture window {win_id_str} via niri or grim")
            out_logical = (out_map.get(out_name) or {}).get("logical") or {}
            scale = float(out_logical.get("scale") or 1.0)
            ox = float(out_logical.get("x", 0.0))
            oy = float(out_logical.get("y", 0.0))
            b = fmt_win["bounds"]
            with Image.open(io.BytesIO(out_png)) as im:
                x0 = max(0, int(round((b["x"] - ox) * scale)))
                y0 = max(0, int(round((b["y"] - oy) * scale)))
                x1 = min(im.width, max(x0 + 1, int(round(x0 + b["width"] * scale))))
                y1 = min(im.height, max(y0 + 1, int(round(y0 + b["height"] * scale))))
                cropped = im.crop((x0, y0, x1, y1))
                buf = io.BytesIO()
                cropped.save(buf, format="PNG")
                return buf.getvalue()
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                os.rmdir(tmp_dir)
            except Exception:
                pass
            if saved_clip is not None:
                try:
                    clipboard_set(saved_clip, "text/plain;charset=utf-8")
                except Exception:
                    pass

    def handle(self, method: str, params: dict[str, Any], cancel_event: threading.Event) -> Any:
        if cancel_event.is_set():
            raise HelperError("NATIVE_CANCELLED", "Operation was cancelled")

        if method == "permissionStatus":
            return self._permission_status()
        if method == "requestPermission":
            return self._permission_status()
        if method == "openPermissionSettings":
            return {"opened": True}
        if method == "applicationIcons":
            paths = params.get("paths") or []
            icons: dict[str, str] = {}
            for p in paths:
                if isinstance(p, str) and p:
                    encoded = self.icons.encode_icon_file(p)
                    if encoded:
                        icons[p] = encoded
            return icons
        if method == "getCapabilities":
            locked = self._session_locked()
            cap_ok = self._capture_available()
            return {
                "permissions": {
                    "accessibility": ATSPI_AVAILABLE,
                    "screenRecording": cap_ok,
                },
                "sessionLocked": locked,
            }
        if method == "listApps":
            return self.catalog.list_apps()
        if method == "findApps":
            query = params.get("query")
            max_matches = int(params.get("maxAppMatches") or 20)
            return self.catalog.find_apps(query, max_matches)
        if method == "getApp":
            selector = str(params["selector"])
            try:
                selected, is_running, authorization, app_icon = self.catalog.resolve_app(selector)
            except LookupError as err:
                raise HelperError("APP_NOT_FOUND", str(err)) from err
            self.apps[selected.app_handle] = selected
            res: dict[str, Any] = {
                "appHandle": selected.app_handle,
                "name": selected.name,
                "running": is_running,
                "authorization": authorization,
            }
            if selected.bundle_id:
                res["bundleId"] = selected.bundle_id
            if app_icon:
                res["applicationIcon"] = app_icon
            return res
        if method == "launchApp":
            app = self._require_app(str(params["appHandle"]))
            dispatched, fg_changed = self.catalog.launch_app(app, cancel_event=cancel_event)
            res = {
                "dispatched": dispatched,
                "foregroundChanged": fg_changed,
                "appHandle": app.app_handle,
                "name": app.name,
                "running": True,
            }
            if app.bundle_id:
                res["bundleId"] = app.bundle_id
            return res
        if method == "listWindows":
            app = self._require_app(str(params["appHandle"]))
            formatted, _, _, _ = self._build_windows_snapshot(app)
            return formatted
        if method in {"activate", "show"}:
            app = self._require_app(str(params["appHandle"]))
            wid_arg = params.get("windowId")
            try:
                raw_win, fmt_win, _, _ = self._resolve_target_window(app, wid_arg)
            except HelperError:
                if method == "show":
                    return {"dispatched": False, "windowId": None, "foregroundChanged": False}
                raise
            wid = fmt_win["windowId"]
            changed = self._focus_window_if_needed(wid)
            return {"dispatched": True, "windowId": wid, "foregroundChanged": changed}
        if method == "getState":
            app = self._require_app(str(params["appHandle"]))
            wid_arg = params.get("windowId")
            formatted, raw_by_id, _, _ = self._build_windows_snapshot(app)
            target_win: Optional[dict[str, Any]] = None
            if wid_arg is not None:
                target_win = raw_by_id.get(wid_arg)
                if target_win is None:
                    raise HelperError("WINDOW_NOT_FOUND", f"Window {wid_arg} not found")
            elif formatted:
                target_win = raw_by_id.get(formatted[0]["windowId"])
            app_names = {app.name, *app.app_ids}
            if app.bundle_id:
                app_names.add(app.bundle_id)
            return self.atspi.build_state(
                app_handle=app.app_handle,
                app_pids=app.pids,
                app_names=app_names,
                window_id=wid_arg if wid_arg is not None else None,
                target_win=target_win,
                formatted_windows=formatted,
                include_menus=bool(params.get("includeMenus", False)),
                details=bool(params.get("details", False)),
                show_diff=bool(params.get("showDiff", False)),
                max_elements=int(params.get("maxElements") or 2000),
                max_depth=int(params.get("maxDepth") or 25),
                ax_timeout_ms=self.ax_timeout_ms,
            )
        if method == "listActions":
            self._require_app(str(params["appHandle"]))
            try:
                return self.atspi.list_actions(str(params["snapshotId"]), str(params["elementId"]))
            except KeyError as err:
                raise HelperError("STALE_SNAPSHOT", str(err)) from err
        if method == "getActionSchema":
            return self.atspi.get_action_schema(str(params["action"]))
        if method == "performAction":
            self._require_app(str(params["appHandle"]))
            try:
                ok = self.atspi.perform_action(
                    str(params["snapshotId"]),
                    str(params["elementId"]),
                    str(params["action"]),
                    params.get("argument"),
                )
                return {"dispatched": ok}
            except KeyError as err:
                raise HelperError("STALE_SNAPSHOT", str(err)) from err
        if method == "invoke":
            self._require_app(str(params["appHandle"]))
            try:
                ok = self.atspi.invoke(str(params["snapshotId"]), str(params["elementId"]))
                return {"dispatched": ok}
            except KeyError as err:
                raise HelperError("STALE_SNAPSHOT", str(err)) from err
        if method == "setValue":
            self._require_app(str(params["appHandle"]))
            try:
                ok = self.atspi.set_value(str(params["snapshotId"]), str(params["elementId"]), params.get("value"))
                return {"dispatched": ok}
            except KeyError as err:
                raise HelperError("STALE_SNAPSHOT", str(err)) from err
        if method == "selectText":
            self._require_app(str(params["appHandle"]))
            try:
                ok = self.atspi.select_text(
                    str(params["snapshotId"]),
                    str(params["elementId"]),
                    str(params["text"]),
                    prefix=params.get("prefix"),
                    suffix=params.get("suffix"),
                    selection_type=params.get("selectionType"),
                )
                return {"dispatched": ok}
            except KeyError as err:
                raise HelperError("STALE_SNAPSHOT", str(err)) from err
        if method == "screenshot":
            app = self._require_app(str(params["appHandle"]))
            wid_arg = str(params["windowId"])
            raw_win, fmt_win, ws_map, out_map = self._resolve_target_window(app, wid_arg)
            png_bytes = self._capture_window_png(wid_arg, raw_win, fmt_win, ws_map, out_map, cancel_event)
            with Image.open(io.BytesIO(png_bytes)) as im:
                pw, ph = im.size
            b = fmt_win["bounds"]
            ws = ws_map.get(raw_win.get("workspace_id"))
            out_name = str(ws.get("output") or "") if isinstance(ws, dict) else ""
            w_int = max(1, int(round(b["width"])))
            h_int = max(1, int(round(b["height"])))
            self._recent_win_png[wid_arg] = (w_int, h_int, out_name, png_bytes)
            coord_space = "window-pixels" if (pw == w_int and ph == h_int) else "window-points"
            return {
                "mimeType": "image/png",
                "data": base64.b64encode(png_bytes).decode("ascii"),
                "pixelWidth": pw,
                "pixelHeight": ph,
                "windowId": wid_arg,
                "bounds": b,
                "coordinateSpace": coord_space,
            }
        if method == "mouseMove":
            app = self._require_app(str(params["appHandle"]))
            ax, ay, _ = self._point_to_abs(app, params)
            self.uinput.move_abs(ax, ay)
            return {"dispatched": True, "hoverRoute": "system-pointer", "systemPointerMoved": True}
        if method == "click":
            app = self._require_app(str(params["appHandle"]))
            ax, ay, _ = self._point_to_abs(app, params)
            hold_ms = params.get("holdMs")
            if hold_ms is not None and int(hold_ms) > self.max_click_hold_ms:
                raise HelperError("INVALID_ARGUMENT", f"holdMs exceeds maxClickHoldMs ({self.max_click_hold_ms})")
            self.uinput.click(
                ax,
                ay,
                button=str(params.get("mouseButton") or "left"),
                click_count=int(params.get("clickCount") or 1),
                hold_ms=int(hold_ms) if hold_ms is not None else None,
                modifiers=params.get("modifiers"),
            )
            return {"dispatched": True}
        if method == "toggleMouse":
            app = self._require_app(str(params["appHandle"]))
            wid_arg = str(params["windowId"])
            self._resolve_target_window(app, wid_arg)
            self._focus_window_if_needed(wid_arg)
            self.uinput.toggle_mouse(app.app_handle, wid_arg, str(params["mouseButton"]), str(params["direction"]))
            return {"dispatched": True}
        if method == "drag":
            app = self._require_app(str(params["appHandle"]))
            fx, fy, _ = self._point_to_abs(app, params, x_key="fromX", y_key="fromY")
            tx, ty, _ = self._point_to_abs(app, params, x_key="toX", y_key="toY")
            self.uinput.drag(
                (fx, fy),
                (tx, ty),
                button=str(params.get("mouseButton") or "left"),
                duration_ms=int(params.get("durationMs") or 400),
                steps=int(params.get("steps") or 20),
                modifiers=params.get("modifiers"),
            )
            return {"dispatched": True}
        if method == "scroll":
            app = self._require_app(str(params["appHandle"]))
            ax, ay, _ = self._point_to_abs(app, params)
            self.uinput.scroll(ax, ay, int(params.get("deltaLinesX") or 0), int(params.get("deltaLinesY") or 0))
            return {"dispatched": True}
        if method == "typeText":
            app = self._require_app(str(params["appHandle"]))
            _, fmt_win, _, _ = self._resolve_target_window(app, params.get("windowId"))
            self._focus_window_if_needed(fmt_win["windowId"])
            self.uinput.type_text(str(params["text"]))
            return {"dispatched": True}
        if method == "paste":
            app = self._require_app(str(params["appHandle"]))
            _, fmt_win, _, _ = self._resolve_target_window(app, params.get("windowId"))
            self._focus_window_if_needed(fmt_win["windowId"])
            max_clip = int(params.get("maxClipboardBytes") or 32 * 1024 * 1024)
            text = str(params["text"])
            if len(text.encode("utf-8")) > max_clip:
                raise HelperError("INVALID_ARGUMENT", "Paste payload exceeds maxClipboardBytes")
            saved_clip = clipboard_save_text()
            self.uinput.paste(text, params.get("format"))
            if saved_clip is not None:
                time.sleep(0.12)
                try:
                    clipboard_set(saved_clip, "text/plain;charset=utf-8")
                except Exception:
                    pass
            return {"dispatched": True}
        if method == "pressKey":
            app = self._require_app(str(params["appHandle"]))
            _, fmt_win, _, _ = self._resolve_target_window(app, params.get("windowId"))
            self._focus_window_if_needed(fmt_win["windowId"])
            self.uinput.press_key(str(params["key"]), params.get("modifiers"))
            return {"dispatched": True}
        if method == "sendKeyEvent":
            app = self._require_app(str(params["appHandle"]))
            wid_opt = params.get("windowId")
            _, fmt_win, _, _ = self._resolve_target_window(app, wid_opt)
            self._focus_window_if_needed(fmt_win["windowId"])
            self.uinput.send_key_event(app.app_handle, wid_opt, str(params["key"]), str(params["direction"]))
            return {"dispatched": True}
        if method == "getHeldInputs":
            return self.uinput.get_held_inputs()
        if method == "releaseHeldInputs":
            return self.uinput.release_held_inputs()

        raise HelperError("UNSUPPORTED_METHOD", f"Unsupported method: {method}")


def _write_frame(payload: dict[str, Any]) -> None:
    line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n"
    sys.stdout.write(line)
    sys.stdout.flush()


def main() -> int:
    parser = argparse.ArgumentParser(description="DSH Linux CUA native helper")
    parser.add_argument("--timeout-ms", type=int, default=30_000)
    parser.add_argument("--ax-timeout-ms", type=int, default=5_000)
    parser.add_argument("--screenshot-timeout-ms", type=int, default=15_000)
    parser.add_argument("--text-interval-ms", type=float, default=0.25)
    parser.add_argument("--max-click-hold-ms", type=int, default=5000)
    args = parser.parse_args()

    helper = CuaLinuxHelper(
        helper_path=__file__,
        timeout_ms=args.timeout_ms,
        ax_timeout_ms=args.ax_timeout_ms,
        screenshot_timeout_ms=args.screenshot_timeout_ms,
        text_interval_ms=args.text_interval_ms,
        max_click_hold_ms=args.max_click_hold_ms,
    )

    req_queue: queue.Queue[Optional[dict[str, Any]]] = queue.Queue()
    stop_event = threading.Event()
    cancel_lock = threading.Lock()
    active_cancels: dict[str, threading.Event] = {}

    def on_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()
        req_queue.put(None)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    def reader_loop() -> None:
        try:
            for raw_line in sys.stdin:
                if stop_event.is_set():
                    break
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception as err:
                    print(f"[cua_linux_helper] invalid JSON frame: {err}", file=sys.stderr, flush=True)
                    continue
                msg_type = msg.get("type")
                if msg_type == "close":
                    stop_event.set()
                    req_queue.put(None)
                    return
                if msg_type == "cancel":
                    cid = str(msg.get("id") or "")
                    with cancel_lock:
                        ev = active_cancels.get(cid)
                    if ev is not None:
                        ev.set()
                    continue
                if msg_type == "dispatch":
                    continue
                req_queue.put(msg)
        except Exception as err:
            print(f"[cua_linux_helper] stdin reader error: {err}", file=sys.stderr, flush=True)
        finally:
            stop_event.set()
            req_queue.put(None)

    reader = threading.Thread(target=reader_loop, daemon=True)
    reader.start()

    try:
        while True:
            item = req_queue.get()
            if item is None:
                break
            req_id = str(item.get("id") or "")
            method = str(item.get("method") or "")
            params = item.get("params")
            if not isinstance(params, dict):
                params = {}
            cancel_ev = threading.Event()
            with cancel_lock:
                active_cancels[req_id] = cancel_ev
            try:
                result = helper.handle(method, params, cancel_ev)
                _write_frame({"id": req_id, "result": result})
            except HelperError as err:
                _write_frame({"id": req_id, "error": {"code": err.code, "message": err.message}})
            except PermissionError as err:
                _write_frame({"id": req_id, "error": {"code": "PERMISSION_DENIED", "message": str(err)}})
            except ValueError as err:
                _write_frame({"id": req_id, "error": {"code": "INVALID_ARGUMENT", "message": str(err)}})
            except Exception as err:
                print(f"[cua_linux_helper] error handling {method}: {err}", file=sys.stderr, flush=True)
                _write_frame({"id": req_id, "error": {"code": "NATIVE_ERROR", "message": str(err)}})
            finally:
                with cancel_lock:
                    active_cancels.pop(req_id, None)
    finally:
        helper.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
