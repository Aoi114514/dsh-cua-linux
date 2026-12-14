"""Niri Wayland compositor IPC client, bounds calculation, and screenshot calibration."""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
from typing import Any, Optional

import numpy as np
from PIL import Image


class NiriError(RuntimeError):
    """Raised when a niri IPC request fails or returns an error."""


class NiriClient:
    """Client for niri IPC socket with CLI fallback."""

    def __init__(self, socket_path: Optional[str] = None) -> None:
        self.socket_path = socket_path if socket_path is not None else os.environ.get("NIRI_SOCKET", "")

    def _socket_request(self, payload: Any, timeout_s: float = 3.0) -> Any:
        sock_path = self.socket_path or os.environ.get("NIRI_SOCKET", "")
        if not sock_path or not os.path.exists(sock_path):
            raise NiriError("NIRI_SOCKET is unavailable")
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout_s)
            sock.connect(sock_path)
            sock.sendall(raw)
            chunks: list[bytes] = []
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                nl = data.find(b"\n")
                if nl >= 0:
                    chunks.append(data[:nl])
                    break
                chunks.append(data)
        line = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not line:
            raise NiriError("Empty response from niri socket")
        resp = json.loads(line)
        if "Err" in resp:
            raise NiriError(str(resp["Err"]))
        if "Ok" in resp:
            return resp["Ok"]
        return resp

    def _cli_request(self, args: list[str], timeout_s: float = 3.0) -> Any:
        niri_bin = shutil.which("niri")
        if not niri_bin:
            raise NiriError("niri binary not found in PATH")
        proc = subprocess.run(
            [niri_bin, "msg", "-j", *args],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise NiriError(f"niri msg failed: {err}")
        out = proc.stdout.strip()
        return json.loads(out) if out else None

    def available(self) -> bool:
        try:
            self.outputs()
            return True
        except Exception:
            return False

    def outputs(self) -> dict[str, Any]:
        try:
            res = self._socket_request("Outputs")
        except Exception:
            res = self._cli_request(["outputs"])
        if isinstance(res, dict) and "Outputs" in res:
            return res["Outputs"]
        return res if isinstance(res, dict) else {}

    def workspaces(self) -> list[dict[str, Any]]:
        try:
            res = self._socket_request("Workspaces")
        except Exception:
            res = self._cli_request(["workspaces"])
        if isinstance(res, dict) and "Workspaces" in res:
            return res["Workspaces"]
        return res if isinstance(res, list) else []

    def windows(self) -> list[dict[str, Any]]:
        try:
            res = self._socket_request("Windows")
        except Exception:
            res = self._cli_request(["windows"])
        if isinstance(res, dict) and "Windows" in res:
            return res["Windows"]
        return res if isinstance(res, list) else []

    def focused_window(self) -> Optional[dict[str, Any]]:
        try:
            res = self._socket_request("FocusedWindow")
        except Exception:
            res = self._cli_request(["focused-window"])
        if isinstance(res, dict) and "FocusedWindow" in res:
            return res["FocusedWindow"]
        return res if isinstance(res, dict) else None

    def focus_window(self, window_id: int) -> None:
        payload = {"Action": {"FocusWindow": {"id": int(window_id)}}}
        try:
            self._socket_request(payload)
        except Exception:
            self._cli_request(["action", "focus-window", "--id", str(int(window_id))])

    def screenshot_window(self, window_id: int, abs_path: str, show_pointer: bool = False, timeout_s: float = 10.0) -> None:
        payload = {
            "Action": {
                "ScreenshotWindow": {
                    "id": int(window_id),
                    "write_to_disk": True,
                    "show_pointer": bool(show_pointer),
                    "path": abs_path,
                }
            }
        }
        try:
            self._socket_request(payload, timeout_s=timeout_s)
        except Exception:
            self._cli_request(
                [
                    "action",
                    "screenshot-window",
                    "--id",
                    str(int(window_id)),
                    "--write-to-disk",
                    "true",
                    "--show-pointer",
                    "true" if show_pointer else "false",
                    "--path",
                    abs_path,
                ],
                timeout_s=timeout_s,
            )


def desktop_logical_bbox(outputs: dict[str, Any]) -> tuple[float, float, float, float]:
    """Return (min_x, min_y, max_x, max_y) across all outputs with active logical geometry."""
    xs: list[float] = []
    ys: list[float] = []
    x2s: list[float] = []
    y2s: list[float] = []
    for out in outputs.values():
        logical = out.get("logical") if isinstance(out, dict) else None
        if not isinstance(logical, dict):
            continue
        x = float(logical.get("x", 0.0))
        y = float(logical.get("y", 0.0))
        w = float(logical.get("width", 0.0))
        h = float(logical.get("height", 0.0))
        if w <= 0 or h <= 0:
            continue
        xs.append(x)
        ys.append(y)
        x2s.append(x + w)
        y2s.append(y + h)
    if not xs:
        return (0.0, 0.0, 1920.0, 1080.0)
    return (min(xs), min(ys), max(x2s), max(y2s))


def compute_window_bounds(
    win: dict[str, Any],
    workspaces_by_id: dict[Any, dict[str, Any]],
    outputs_by_name: dict[str, dict[str, Any]],
    calibrated_pos: Optional[tuple[float, float]] = None,
) -> tuple[dict[str, float], bool, Optional[bool]]:
    """Compute logical window bounds, isOnScreen, and onCurrentSpace from niri state."""
    layout = win.get("layout") or {}
    win_size = layout.get("window_size") or layout.get("tile_size") or [800, 600]
    tile_size = layout.get("tile_size") or win_size
    width = max(1.0, float(win_size[0]))
    height = max(1.0, float(win_size[1]))
    tile_w = max(1.0, float(tile_size[0]))

    ws = workspaces_by_id.get(win.get("workspace_id"))
    on_current_space: Optional[bool] = bool(ws.get("is_active")) if isinstance(ws, dict) else None
    is_on_screen = (not bool(win.get("is_minimized", False))) and (on_current_space is not False)

    out_name = ws.get("output") if isinstance(ws, dict) else None
    out = outputs_by_name.get(out_name) if out_name else None
    logical = (out or {}).get("logical") or {}
    ox = float(logical.get("x", 0.0))
    oy = float(logical.get("y", 0.0))
    ow = float(logical.get("width", width))

    win_offset = layout.get("window_offset_in_tile") or [0.0, 0.0]
    off_x = float(win_offset[0])
    off_y = float(win_offset[1])

    tile_pos = layout.get("tile_pos_in_workspace_view")
    if bool(win.get("is_fullscreen", False)):
        x = ox
        y = oy
    elif isinstance(tile_pos, list) and len(tile_pos) == 2:
        x = ox + float(tile_pos[0]) + off_x
        y = oy + float(tile_pos[1]) + off_y
    elif calibrated_pos is not None:
        x, y = calibrated_pos
    else:
        x = ox + max(0.0, (ow - tile_w) / 2.0) + off_x
        y = oy + 12.0 + off_y

    return ({"x": x, "y": y, "width": width, "height": height}, is_on_screen, on_current_space)


def capture_output_png(output_name: str, timeout_s: float = 3.0) -> Optional[bytes]:
    """Capture an entire output with grim to PNG bytes in memory."""
    grim = shutil.which("grim")
    if not grim or not output_name:
        return None
    proc = subprocess.run(
        [grim, "-o", output_name, "-"],
        capture_output=True,
        timeout=timeout_s,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return None
    return proc.stdout


def calibrate_window_position(
    output_png: bytes,
    win_png: bytes,
    output_logical: dict[str, Any],
    logical_win_size: tuple[float, float],
) -> Optional[tuple[float, float]]:
    """Locate exact logical (x, y) of a window inside an output screenshot via downsampled template matching."""
    try:
        out_img = Image.open(io.BytesIO(output_png)).convert("RGB")
        win_img = Image.open(io.BytesIO(win_png)).convert("RGB")
    except Exception:
        return None

    ow_px, oh_px = out_img.size
    ww_px, wh_px = win_img.size
    if ww_px < 48 or wh_px < 48 or ww_px > ow_px or wh_px > oh_px:
        return None

    scale = float(output_logical.get("scale") or 1.0)
    ox = float(output_logical.get("x", 0.0))
    oy = float(output_logical.get("y", 0.0))

    # Avoid edges where shadows/borders may differ between ScreenshotWindow and output capture.
    margin_x = min(24, max(8, ww_px // 10))
    margin_y = min(40, max(8, wh_px // 10))
    crop_w = min(240, ww_px - 2 * margin_x)
    crop_h = min(160, wh_px - 2 * margin_y)
    if crop_w < 24 or crop_h < 24:
        return None

    patch_x0 = margin_x
    patch_y0 = margin_y
    patch_img = win_img.crop((patch_x0, patch_y0, patch_x0 + crop_w, patch_y0 + crop_h))
    patch_arr = np.asarray(patch_img, dtype=np.int16)
    if float(np.std(patch_arr)) < 4.0:
        return None

    out_arr = np.asarray(out_img, dtype=np.int16)

    # Downsample by 4 for fast coarse search.
    step = 4
    out_small = out_arr[::step, ::step]
    patch_small = patch_arr[::step, ::step]
    sh, sw = patch_small.shape[:2]
    oh_s, ow_s = out_small.shape[:2]
    if sh < 4 or sw < 4 or sh > oh_s or sw > ow_s:
        return None

    best_score = float("inf")
    best_sy, best_sx = 0, 0
    # Slide over coarse grid using vectorized sub-slice subtraction.
    for sy in range(0, oh_s - sh + 1):
        for sx in range(0, ow_s - sw + 1):
            diff = np.abs(out_small[sy : sy + sh, sx : sx + sw] - patch_small)
            score = float(diff.mean())
            if score < best_score:
                best_score = score
                best_sy, best_sx = sy, sx
                if score < 0.8:
                    break
        if best_score < 0.8:
            break

    if best_score > 16.0:
        return None

    # Refine at 1px resolution around coarse candidate.
    cx = best_sx * step
    cy = best_sy * step
    x_min = max(0, cx - 6)
    x_max = min(ow_px - crop_w, cx + 6)
    y_min = max(0, cy - 6)
    y_max = min(oh_px - crop_h, cy + 6)

    fine_best = float("inf")
    fine_x, fine_y = cx, cy
    for fy in range(y_min, y_max + 1):
        for fx in range(x_min, x_max + 1):
            diff = np.abs(out_arr[fy : fy + crop_h, fx : fx + crop_w] - patch_arr)
            score = float(diff.mean())
            if score < fine_best:
                fine_best = score
                fine_x, fine_y = fx, fy

    if fine_best > 6.0:
        return None

    win_px_x = fine_x - patch_x0
    win_px_y = fine_y - patch_y0
    # Convert physical pixel offset to logical coordinates.
    if scale > 0 and logical_win_size[0] > 0:
        px_per_logical = ww_px / logical_win_size[0]
        if px_per_logical <= 0:
            px_per_logical = scale
    else:
        px_per_logical = 1.0
    return (ox + win_px_x / px_per_logical, oy + win_px_y / px_per_logical)
