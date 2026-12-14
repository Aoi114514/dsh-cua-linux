"""Desktop application discovery, stable authorization identity, and Freedesktop icon loading."""

from __future__ import annotations

import base64
import configparser
import hashlib
import io
import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from PIL import Image

MAX_ICON_DATA_URL_BYTES = 65536
ICON_SIZE = 64

DESKTOP_DIRS = [
    Path.home() / ".local/share/applications",
    Path("/usr/local/share/applications"),
    Path("/usr/share/applications"),
    Path.home() / ".local/share/flatpak/exports/share/applications",
    Path("/var/lib/flatpak/exports/share/applications"),
]

ICON_SEARCH_ROOTS = [
    Path.home() / ".local/share/icons",
    Path.home() / ".icons",
    Path("/usr/local/share/icons"),
    Path("/usr/share/icons"),
    Path("/usr/share/pixmaps"),
]

ICON_SUBPATHS = [
    "hicolor/scalable/apps",
    "hicolor/256x256/apps",
    "hicolor/128x128/apps",
    "hicolor/64x64/apps",
    "hicolor/48x48/apps",
    "hicolor/32x32/apps",
    "Adwaita/scalable/apps",
    "breeze/apps/48",
    "breeze/apps/64",
]


@dataclass
class DesktopAppEntry:
    desktop_id: str
    desktop_path: str
    name: str
    localized_names: list[str]
    generic_name: str
    exec_line: str
    exec_bin: str
    icon_name: str
    startup_wm_class: str
    terminal: bool


@dataclass
class SelectedApp:
    app_handle: str
    auth_id: str
    name: str
    bundle_id: Optional[str]
    executable_path: Optional[str]
    icon_path: Optional[str]
    app_ids: set[str] = field(default_factory=set)
    desktop_id: Optional[str] = None
    exec_line: Optional[str] = None
    pids: set[int] = field(default_factory=set)


def read_proc_exe(pid: int) -> Optional[str]:
    try:
        exe = os.readlink(f"/proc/{int(pid)}/exe")
        if exe.endswith(" (deleted)"):
            exe = exe[:-10]
        return exe if exe and os.path.isabs(exe) else None
    except Exception:
        return None


def compute_auth_id(stable_key: str) -> str:
    return hashlib.sha256(f"linux-app:{stable_key}".encode("utf-8")).hexdigest()


def clean_exec_command(exec_line: str) -> list[str]:
    tokens = shlex.split(exec_line)
    cleaned: list[str] = []
    for tok in tokens:
        if tok in {"%f", "%F", "%u", "%U", "%d", "%D", "%n", "%N", "%i", "%c", "%k", "%v", "%m"}:
            continue
        cleaned.append(tok)
    return cleaned


def _extract_exec_bin(exec_line: str) -> str:
    try:
        parts = clean_exec_command(exec_line)
    except Exception:
        parts = exec_line.split()
    for part in parts:
        if part == "env" or ("=" in part and not part.startswith("/")):
            continue
        return os.path.basename(part)
    return ""


class IconResolver:
    """Resolve icon names, desktop files, or image paths into bounded PNG data URLs."""

    def __init__(self) -> None:
        self._cache: dict[str, Optional[str]] = {}

    def resolve_icon_path(self, icon_ref: str) -> Optional[str]:
        if not icon_ref:
            return None
        if os.path.isabs(icon_ref) and os.path.isfile(icon_ref):
            return icon_ref

        exts = (".png", ".svg", ".webp", ".jpg", ".jpeg", ".xpm")
        candidates: list[Path] = []
        for root in ICON_SEARCH_ROOTS:
            if not root.is_dir():
                continue
            if root.name == "pixmaps":
                for ext in exts:
                    candidates.append(root / f"{icon_ref}{ext}")
                continue
            for sub in ICON_SUBPATHS:
                sub_dir = root / sub
                if not sub_dir.is_dir():
                    continue
                for ext in exts:
                    candidates.append(sub_dir / f"{icon_ref}{ext}")
        for cand in candidates:
            if cand.is_file():
                return str(cand)
        return None

    def encode_icon_file(self, path: str) -> Optional[str]:
        if path in self._cache:
            return self._cache[path]

        data_url = self._encode_uncached(path)
        self._cache[path] = data_url
        return data_url

    def _encode_uncached(self, path: str) -> Optional[str]:
        target = path
        if path.endswith(".desktop") and os.path.isfile(path):
            entry = parse_desktop_file(Path(path))
            if not entry or not entry.icon_name:
                return None
            resolved = self.resolve_icon_path(entry.icon_name)
            if not resolved:
                return None
            target = resolved
        elif not os.path.isfile(target):
            resolved = self.resolve_icon_path(target)
            if not resolved:
                return None
            target = resolved

        png_bytes: Optional[bytes] = None
        lower = target.lower()
        if lower.endswith(".svg") or lower.endswith(".svgz"):
            try:
                import gi

                gi.require_version("GdkPixbuf", "2.0")
                from gi.repository import GdkPixbuf

                pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(target, ICON_SIZE, ICON_SIZE, True)
                ok, buf = pixbuf.save_to_bufferv("png", [], [])
                if ok:
                    png_bytes = bytes(buf)
            except Exception:
                png_bytes = None
        else:
            try:
                with Image.open(target) as img:
                    rgba = img.convert("RGBA")
                    rgba.thumbnail((ICON_SIZE, ICON_SIZE), Image.Resampling.LANCZOS)
                    out = io.BytesIO()
                    rgba.save(out, format="PNG", optimize=True)
                    png_bytes = out.getvalue()
            except Exception:
                png_bytes = None

        if not png_bytes:
            return None
        encoded = base64.b64encode(png_bytes).decode("ascii")
        data_url = f"data:image/png;base64,{encoded}"
        if len(data_url) > MAX_ICON_DATA_URL_BYTES:
            return None
        return data_url


def _locale_candidates() -> list[str]:
    raw = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG") or ""
    loc = raw.split(".", 1)[0].split("@", 1)[0].strip()
    if not loc or loc in {"C", "POSIX"}:
        return []
    parts = [loc]
    if "_" in loc:
        parts.append(loc.split("_", 1)[0])
    return parts


def parse_desktop_file(path: Path) -> Optional[DesktopAppEntry]:
    parser = configparser.RawConfigParser(interpolation=None)
    parser.optionxform = str  # preserve case of keys like Name[zh_CN]
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            parser.read_file(fh)
    except Exception:
        return None

    if not parser.has_section("Desktop Entry"):
        return None
    sec = parser["Desktop Entry"]
    if sec.get("Type", "") != "Application":
        return None
    if sec.get("Hidden", "false").lower() == "true":
        return None
    if sec.get("NoDisplay", "false").lower() == "true":
        return None

    exec_line = sec.get("Exec", "").strip()
    name = sec.get("Name", "").strip()
    if not name or not exec_line:
        return None

    localized: list[str] = [name]
    for k, v in sec.items():
        if k.startswith("Name[") and v.strip():
            localized.append(v.strip())

    display_name = name
    for loc in _locale_candidates():
        val = sec.get(f"Name[{loc}]", "").strip()
        if val:
            display_name = val
            break

    desktop_id = path.stem
    return DesktopAppEntry(
        desktop_id=desktop_id,
        desktop_path=str(path),
        name=display_name,
        localized_names=localized,
        generic_name=sec.get("GenericName", "").strip(),
        exec_line=exec_line,
        exec_bin=_extract_exec_bin(exec_line),
        icon_name=sec.get("Icon", "").strip(),
        startup_wm_class=sec.get("StartupWMClass", "").strip(),
        terminal=sec.get("Terminal", "false").lower() == "true",
    )


class DesktopIndex:
    """Cached scanner for installed XDG .desktop applications."""

    def __init__(self, ttl_s: float = 15.0) -> None:
        self.ttl_s = ttl_s
        self._last_scan = 0.0
        self._entries: list[DesktopAppEntry] = []
        self._by_id: dict[str, DesktopAppEntry] = {}
        self._by_wm_class: dict[str, DesktopAppEntry] = {}
        self._by_exec_bin: dict[str, DesktopAppEntry] = {}

    def refresh(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and self._entries and (now - self._last_scan) < self.ttl_s:
            return
        seen_ids: set[str] = set()
        entries: list[DesktopAppEntry] = []
        for root in DESKTOP_DIRS:
            if not root.is_dir():
                continue
            try:
                paths = sorted(root.glob("*.desktop"))
            except Exception:
                continue
            for p in paths:
                if p.stem in seen_ids:
                    continue
                entry = parse_desktop_file(p)
                if entry:
                    seen_ids.add(p.stem)
                    entries.append(entry)

        self._entries = entries
        self._by_id = {}
        self._by_wm_class = {}
        self._by_exec_bin = {}
        for entry in entries:
            self._by_id[entry.desktop_id.lower()] = entry
            if entry.startup_wm_class:
                self._by_wm_class.setdefault(entry.startup_wm_class.lower(), entry)
            if entry.exec_bin:
                ek = entry.exec_bin.lower()
                prev = self._by_exec_bin.get(ek)
                if prev is None or (entry.desktop_id.lower() == ek and prev.desktop_id.lower() != ek):
                    self._by_exec_bin[ek] = entry
        self._last_scan = now

    def entries(self) -> list[DesktopAppEntry]:
        self.refresh()
        return self._entries

    def match_window(self, app_id: str, exe_path: Optional[str]) -> Optional[DesktopAppEntry]:
        self.refresh()
        candidates = [c for c in [app_id, app_id.lower() if app_id else ""] if c]
        for key in candidates:
            low = key.lower()
            if low in self._by_id:
                return self._by_id[low]
            if low.endswith(".desktop") and low[:-8] in self._by_id:
                return self._by_id[low[:-8]]
            if low in self._by_wm_class:
                return self._by_wm_class[low]
            # Handle reverse-DNS app_id matching short desktop id or suffix
            short = low.split(".")[-1]
            if short in self._by_id:
                return self._by_id[short]
            if short in self._by_exec_bin:
                return self._by_exec_bin[short]
        if exe_path:
            base = os.path.basename(exe_path).lower()
            if base in self._by_id:
                return self._by_id[base]
            if base in self._by_exec_bin:
                return self._by_exec_bin[base]
        return None


class AppCatalog:
    """Combines running niri windows and installed .desktop entries for app discovery & selection."""

    def __init__(self, niri_client: Any, icons: IconResolver) -> None:
        self.niri = niri_client
        self.desktop = DesktopIndex()
        self.icons = icons
        self._counter = 0

    def _running_groups(self) -> list[dict[str, Any]]:
        windows = self.niri.windows()
        groups: dict[str, dict[str, Any]] = {}
        for win in windows:
            app_id = (win.get("app_id") or "").strip()
            pid = win.get("pid")
            pid_int = int(pid) if isinstance(pid, int) and pid > 0 else None
            exe = read_proc_exe(pid_int) if pid_int else None
            group_key = app_id.lower() if app_id else (exe or f"pid:{pid_int or win.get('id')}")

            grp = groups.get(group_key)
            if grp is None:
                entry = self.desktop.match_window(app_id, exe)
                display_name = (entry.name if entry else None) or app_id or (os.path.basename(exe) if exe else "") or (win.get("title") or "Unknown App")
                selector_id = (entry.desktop_id if entry else None) or app_id or exe or f"pid:{pid_int}"
                grp = {
                    "id": selector_id,
                    "identity": app_id or (entry.desktop_id if entry else None),
                    "name": display_name,
                    "bundleId": entry.desktop_id if entry else (app_id or None),
                    "isRunning": True,
                    "pid": pid_int,
                    "pids": set(),
                    "app_ids": set(),
                    "exe": exe,
                    "desktop": entry,
                    "windows": [],
                }
                groups[group_key] = grp
            if pid_int:
                grp["pids"].add(pid_int)
                if grp["pid"] is None:
                    grp["pid"] = pid_int
            if app_id:
                grp["app_ids"].add(app_id)
            if not grp["exe"] and exe:
                grp["exe"] = exe
            grp["windows"].append(win)
        return list(groups.values())

    def list_apps(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for grp in self._running_groups():
            row: dict[str, Any] = {
                "id": grp["id"],
                "identity": grp["identity"],
                "name": grp["name"],
                "isRunning": True,
            }
            if grp["bundleId"]:
                row["bundleId"] = grp["bundleId"]
            if grp["pid"] is not None:
                row["pid"] = grp["pid"]
            rows.append(row)
        return rows

    def find_apps(self, query: Optional[str], max_matches: int) -> list[dict[str, Any]]:
        running = self._running_groups()
        running_desktop_ids = {grp["desktop"].desktop_id.lower() for grp in running if grp["desktop"]}
        q = (query or "").strip().lower()

        results: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        def matches(fields: list[str]) -> bool:
            if not q:
                return True
            return any(q in f.lower() for f in fields if f)

        for grp in running:
            entry = grp["desktop"]
            haystack = [grp["id"], grp["name"], grp["identity"] or "", grp["exe"] or ""]
            if entry:
                haystack.extend([entry.desktop_id, entry.generic_name, entry.exec_bin, *entry.localized_names])
            if matches(haystack):
                row: dict[str, Any] = {
                    "id": grp["id"],
                    "identity": grp["identity"],
                    "displayName": grp["name"],
                    "isRunning": True,
                }
                if grp["pid"] is not None:
                    row["pid"] = grp["pid"]
                results.append(row)
                seen_ids.add(grp["id"].lower())

        for entry in self.desktop.entries():
            if len(results) >= max_matches:
                break
            if entry.desktop_id.lower() in running_desktop_ids or entry.desktop_id.lower() in seen_ids:
                continue
            haystack = [entry.desktop_id, entry.name, entry.generic_name, entry.exec_bin, entry.startup_wm_class, *entry.localized_names]
            if matches(haystack):
                results.append(
                    {
                        "id": entry.desktop_id,
                        "identity": entry.startup_wm_class or entry.desktop_id,
                        "displayName": entry.name,
                        "isRunning": False,
                    }
                )
                seen_ids.add(entry.desktop_id.lower())

        if query and os.path.isabs(query) and os.path.isfile(query) and os.access(query, os.X_OK):
            if query.lower() not in seen_ids and len(results) < max_matches:
                results.append(
                    {
                        "id": query,
                        "identity": os.path.basename(query),
                        "displayName": os.path.basename(query),
                        "isRunning": False,
                    }
                )

        return results[:max_matches]

    def resolve_app(self, selector: str) -> tuple[SelectedApp, bool, dict[str, Any], Optional[str]]:
        sel = selector.strip()
        sel_low = sel.lower()
        running = self._running_groups()

        matched_running: Optional[dict[str, Any]] = None
        if sel.isdigit():
            target_pid = int(sel)
            for grp in running:
                if target_pid in grp["pids"]:
                    matched_running = grp
                    break

        if matched_running is None:
            for grp in running:
                candidates = {
                    grp["id"].lower(),
                    (grp["identity"] or "").lower(),
                    grp["name"].lower(),
                    (grp["exe"] or "").lower(),
                }
                candidates.update(aid.lower() for aid in grp["app_ids"])
                if grp["desktop"]:
                    candidates.add(grp["desktop"].desktop_id.lower())
                    candidates.update(n.lower() for n in grp["desktop"].localized_names)
                candidates.discard("")
                if sel_low in candidates:
                    matched_running = grp
                    break

        if matched_running is None:
            for grp in running:
                if sel_low in grp["name"].lower() or any(sel_low in aid.lower() for aid in grp["app_ids"]):
                    matched_running = grp
                    break

        entry: Optional[DesktopAppEntry] = matched_running["desktop"] if matched_running else None
        if matched_running is None:
            entries = self.desktop.entries()
            entry = next(
                (
                    cand
                    for cand in entries
                    if cand.desktop_id.lower() == sel_low or f"{cand.desktop_id.lower()}.desktop" == sel_low
                ),
                None,
            )
            if entry is None:
                entry = next(
                    (
                        cand
                        for cand in entries
                        if (cand.startup_wm_class and cand.startup_wm_class.lower() == sel_low)
                        or any(n.lower() == sel_low for n in cand.localized_names)
                    ),
                    None,
                )
            if entry is None:
                exec_matches = [
                    cand for cand in entries if cand.exec_bin and cand.exec_bin.lower() == sel_low
                ]
                if exec_matches:
                    entry = min(exec_matches, key=lambda cand: len(cand.desktop_id))

        exe_path: Optional[str] = None
        if matched_running and matched_running["exe"]:
            exe_path = matched_running["exe"]
        elif entry:
            try:
                parts = clean_exec_command(entry.exec_line)
                for part in parts:
                    if part == "env" or ("=" in part and not part.startswith("/")):
                        continue
                    resolved = part if os.path.isabs(part) else shutil.which(part)
                    if resolved and os.path.isfile(resolved):
                        exe_path = resolved
                    break
            except Exception:
                exe_path = None
        elif os.path.isabs(sel) and os.path.isfile(sel) and os.access(sel, os.X_OK):
            exe_path = sel

        if matched_running is None and entry is None and exe_path is None:
            raise LookupError(f'Application "{selector}" was not found')

        self._counter += 1
        app_handle = f"app-{self._counter}-{os.getpid()}"
        display_name = (
            (matched_running["name"] if matched_running else None)
            or (entry.name if entry else None)
            or (os.path.basename(exe_path) if exe_path else selector)
        )
        bundle_id = (matched_running["bundleId"] if matched_running else None) or (entry.desktop_id if entry else None)
        app_ids = set(matched_running["app_ids"]) if matched_running else set()
        if entry and entry.startup_wm_class:
            app_ids.add(entry.startup_wm_class)

        stable_key = (
            (entry.desktop_id if entry else None)
            or (sorted(app_ids)[0] if app_ids else None)
            or exe_path
            or display_name
        )
        auth_id = compute_auth_id(stable_key)

        icon_path: Optional[str] = None
        if entry and entry.icon_name:
            icon_path = self.icons.resolve_icon_path(entry.icon_name) or entry.desktop_path
        elif exe_path:
            # Check if any desktop file matches this exe
            matched_desktop = self.desktop.match_window("", exe_path)
            if matched_desktop and matched_desktop.icon_name:
                icon_path = self.icons.resolve_icon_path(matched_desktop.icon_name) or matched_desktop.desktop_path

        attributes: dict[str, list[str]] = {}
        if app_ids:
            attributes["linux.app_id"] = sorted(app_ids)
        if entry:
            attributes["linux.desktop"] = [entry.desktop_id]
        if exe_path:
            attributes["linux.exe"] = [exe_path]

        authorization: dict[str, Any] = {
            "id": auth_id,
            "name": display_name,
        }
        if exe_path:
            authorization["executablePath"] = exe_path
        if icon_path:
            authorization["iconPath"] = icon_path
        if attributes:
            authorization["attributes"] = attributes

        app_icon = self.icons.encode_icon_file(icon_path) if icon_path else None
        selected = SelectedApp(
            app_handle=app_handle,
            auth_id=auth_id,
            name=display_name,
            bundle_id=bundle_id,
            executable_path=exe_path,
            icon_path=icon_path,
            app_ids=app_ids,
            desktop_id=entry.desktop_id if entry else None,
            exec_line=entry.exec_line if entry else None,
            pids=set(matched_running["pids"]) if matched_running else set(),
        )
        return selected, bool(matched_running is not None), authorization, app_icon

    def windows_for_app(self, app: SelectedApp) -> list[dict[str, Any]]:
        all_wins = self.niri.windows()
        app_ids_low = {a.lower() for a in app.app_ids if a}
        desktop_low = app.desktop_id.lower() if app.desktop_id else ""
        exe_base = os.path.basename(app.executable_path).lower() if app.executable_path else ""
        matched: list[dict[str, Any]] = []
        for win in all_wins:
            pid = win.get("pid")
            w_app_id = (win.get("app_id") or "").strip()
            w_low = w_app_id.lower()
            if isinstance(pid, int) and pid in app.pids:
                matched.append(win)
                continue
            if w_low and (w_low in app_ids_low or (desktop_low and (w_low == desktop_low or w_low.split(".")[-1] == desktop_low))):
                if isinstance(pid, int) and pid > 0:
                    app.pids.add(pid)
                matched.append(win)
                continue
            if app.executable_path and isinstance(pid, int) and pid > 0:
                p_exe = read_proc_exe(pid)
                if p_exe and (p_exe == app.executable_path or (exe_base and os.path.basename(p_exe).lower() == exe_base)):
                    app.pids.add(pid)
                    if w_app_id:
                        app.app_ids.add(w_app_id)
                    matched.append(win)
        return matched

    def launch_app(self, app: SelectedApp, cancel_event: Any = None) -> tuple[bool, bool]:
        existing = self.windows_for_app(app)
        if existing:
            return (True, False)

        argv: list[str] = []
        if app.exec_line:
            argv = clean_exec_command(app.exec_line)
        elif app.executable_path:
            argv = [app.executable_path]
        if not argv:
            raise RuntimeError(f'No launch command available for "{app.name}"')

        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        app.pids.add(proc.pid)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                break
            if self.windows_for_app(app):
                return (True, True)
            time.sleep(0.12)
        return (True, False)
