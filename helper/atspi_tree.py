"""Bounded AT-SPI2 accessibility tree inspection and element actions."""

from __future__ import annotations

import difflib
import time
from dataclasses import dataclass, field
from typing import Any, Optional


try:
    import gi

    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi

    ATSPI_AVAILABLE = True
except Exception:
    Atspi = None  # type: ignore[assignment]
    ATSPI_AVAILABLE = False


@dataclass
class ElementEntry:
    element_id: str
    accessible: Any
    role: str
    name: str
    bounds: Optional[tuple[float, float, float, float]]  # window-relative (x, y, w, h)
    actions: list[str]
    has_editable_text: bool = False
    has_value: bool = False
    has_text: bool = False


@dataclass
class SnapshotRecord:
    snapshot_id: str
    app_handle: str
    window_id: Optional[str]
    tree_lines: list[str]
    elements: dict[str, ElementEntry] = field(default_factory=dict)


def _safe_call(fn: Any, default: Any = None) -> Any:
    try:
        return fn()
    except Exception:
        return default


def _state_flags(acc: Any) -> list[str]:
    flags: list[str] = []
    state_set = _safe_call(acc.get_state_set)
    if state_set is None or not ATSPI_AVAILABLE:
        return flags
    checks = [
        (Atspi.StateType.FOCUSED, "focused"),
        (Atspi.StateType.CHECKED, "checked"),
        (Atspi.StateType.SELECTED, "selected"),
        (Atspi.StateType.EXPANDED, "expanded"),
        (Atspi.StateType.EDITABLE, "editable"),
    ]
    for st, label in checks:
        if _safe_call(lambda s=st: state_set.contains(s), False):
            flags.append(label)
    if not _safe_call(lambda: state_set.contains(Atspi.StateType.ENABLED), True):
        flags.append("disabled")
    return flags


def _element_actions(acc: Any) -> list[str]:
    action_iface = _safe_call(acc.get_action_iface)
    if action_iface is None:
        return []
    count = int(_safe_call(action_iface.get_n_actions, 0) or 0)
    names: list[str] = []
    for idx in range(min(count, 32)):
        name = _safe_call(lambda i=idx: action_iface.get_name(i), "")
        if name:
            names.append(str(name))
    return names


def _element_value_preview(acc: Any) -> Optional[str]:
    text_iface = _safe_call(acc.get_text_iface)
    if text_iface is not None:
        char_count = int(_safe_call(text_iface.get_character_count, 0) or 0)
        if 0 < char_count <= 200:
            txt = _safe_call(lambda: text_iface.get_text(0, char_count), "")
            if txt:
                return str(txt).replace("\n", "\\n")[:120]
    val_iface = _safe_call(acc.get_value_iface)
    if val_iface is not None:
        val = _safe_call(val_iface.get_current_value)
        if val is not None:
            return str(val)
    return None


def _element_bounds(acc: Any) -> Optional[tuple[float, float, float, float]]:
    comp = _safe_call(acc.get_component_iface)
    if comp is None or not ATSPI_AVAILABLE:
        return None
    rect = _safe_call(lambda: comp.get_extents(Atspi.CoordType.WINDOW))
    if rect is None:
        return None
    w = float(getattr(rect, "width", 0))
    h = float(getattr(rect, "height", 0))
    if w <= 0 or h <= 0:
        return None
    return (float(getattr(rect, "x", 0)), float(getattr(rect, "y", 0)), w, h)


class AtspiManager:
    """Builds bounded AT-SPI2 snapshots and executes semantic element operations."""

    def __init__(self, max_snapshots: int = 32) -> None:
        self.max_snapshots = max_snapshots
        self._seq = 0
        self._snapshots: dict[str, SnapshotRecord] = {}
        self._last_tree: dict[tuple[str, Optional[str]], list[str]] = {}

    def get_snapshot(self, snapshot_id: str) -> SnapshotRecord:
        snap = self._snapshots.get(snapshot_id)
        if snap is None:
            raise KeyError(f"Unknown or expired snapshotId: {snapshot_id}")
        return snap

    def get_element(self, snapshot_id: str, element_id: str) -> ElementEntry:
        snap = self.get_snapshot(snapshot_id)
        elem = snap.elements.get(element_id)
        if elem is None:
            raise KeyError(f"Element {element_id} not found in snapshot {snapshot_id}")
        return elem

    def _find_atspi_apps(self, pids: set[int], app_names: set[str]) -> list[Any]:
        if not ATSPI_AVAILABLE:
            return []
        desktop = _safe_call(lambda: Atspi.get_desktop(0))
        if desktop is None:
            return []
        count = int(_safe_call(desktop.get_child_count, 0) or 0)
        matched: list[Any] = []
        names_low = {n.lower() for n in app_names if n}
        for i in range(count):
            child = _safe_call(lambda idx=i: desktop.get_child_at_index(idx))
            if child is None:
                continue
            pid = _safe_call(child.get_process_id, -1)
            cname = str(_safe_call(child.get_name, "") or "").lower()
            if (isinstance(pid, int) and pid in pids) or (cname and cname in names_low):
                matched.append(child)
        return matched

    def build_state(
        self,
        app_handle: str,
        app_pids: set[int],
        app_names: set[str],
        window_id: Optional[str],
        target_win: Optional[dict[str, Any]],
        formatted_windows: list[dict[str, Any]],
        include_menus: bool,
        details: bool,
        show_diff: bool,
        max_elements: int,
        max_depth: int,
        ax_timeout_ms: int,
    ) -> dict[str, Any]:
        self._seq += 1
        snapshot_id = f"snap-{self._seq}"
        deadline = time.monotonic() + max(0.2, ax_timeout_ms / 1000.0)

        elements: dict[str, ElementEntry] = {}
        tree_lines: list[str] = []
        truncated = False
        has_unreadable = False

        atspi_apps = self._find_atspi_apps(app_pids, app_names)
        roots: list[Any] = []
        target_title = (target_win.get("title") or "") if target_win else ""

        for app_node in atspi_apps:
            w_count = int(_safe_call(app_node.get_child_count, 0) or 0)
            for idx in range(w_count):
                win_node = _safe_call(lambda a=app_node, i=idx: a.get_child_at_index(i))
                if win_node is None:
                    continue
                w_name = str(_safe_call(win_node.get_name, "") or "")
                if target_win is not None and target_title:
                    if w_name == target_title or target_title in w_name or w_name in target_title:
                        roots.append(win_node)
                else:
                    roots.append(win_node)

        if target_win is not None and not roots:
            # Fallback to first AT-SPI window of matched app if title changed slightly
            for app_node in atspi_apps:
                w_count = int(_safe_call(app_node.get_child_count, 0) or 0)
                for idx in range(w_count):
                    win_node = _safe_call(lambda a=app_node, i=idx: a.get_child_at_index(i))
                    if win_node is not None:
                        roots.append(win_node)
                        break

        elem_counter = 0

        def visit(node: Any, depth: int) -> None:
            nonlocal elem_counter, truncated
            if elem_counter >= max_elements or time.monotonic() >= deadline:
                truncated = True
                return
            role = str(_safe_call(node.get_role_name, "unknown") or "unknown")
            if not include_menus and role in {"menu", "menu item", "popup menu"} and depth > 1:
                return
            name = str(_safe_call(node.get_name, "") or "").replace("\n", " ").strip()
            elem_counter += 1
            eid = f"e{elem_counter}"
            actions = _element_actions(node)
            bounds = _element_bounds(node)
            flags = _state_flags(node)
            val_preview = _element_value_preview(node)
            has_editable = _safe_call(node.get_editable_text_iface) is not None
            has_value = _safe_call(node.get_value_iface) is not None
            has_text = _safe_call(node.get_text_iface) is not None

            elements[eid] = ElementEntry(
                element_id=eid,
                accessible=node,
                role=role,
                name=name,
                bounds=bounds,
                actions=actions,
                has_editable_text=has_editable,
                has_value=has_value,
                has_text=has_text,
            )

            parts = [f"{'  ' * depth}[{eid}] {role}"]
            if name:
                parts.append(json_quote(name))
            if val_preview is not None:
                parts.append(f"value={json_quote(val_preview)}")
            if flags:
                parts.append(f"({','.join(flags)})")
            if details:
                if bounds:
                    parts.append(f"rect=({int(bounds[0])},{int(bounds[1])},{int(bounds[2])},{int(bounds[3])})")
                if actions:
                    parts.append(f"actions=[{','.join(actions)}]")
            tree_lines.append(" ".join(parts))

            if depth + 1 >= max_depth:
                if int(_safe_call(node.get_child_count, 0) or 0) > 0:
                    truncated = True
                return
            child_count = int(_safe_call(node.get_child_count, 0) or 0)
            for idx in range(child_count):
                if elem_counter >= max_elements or time.monotonic() >= deadline:
                    truncated = True
                    return
                ch = _safe_call(lambda n=node, i=idx: n.get_child_at_index(i))
                if ch is not None:
                    visit(ch, depth + 1)

        for root in roots:
            visit(root, 0)

        if not tree_lines:
            has_unreadable = True
            for w in formatted_windows:
                b = w["bounds"]
                tree_lines.append(
                    f"[window:{w['windowId']}] {json_quote(w['title'])} "
                    f"({int(b['width'])}x{int(b['height'])} at {int(b['x'])},{int(b['y'])}) "
                    "[AT-SPI2 tree unavailable; use screenshot() and coordinate input]"
                )
            if not tree_lines:
                tree_lines.append("[no visible windows]")

        key = (app_handle, window_id)
        if show_diff and key in self._last_tree:
            diff_lines = list(
                difflib.unified_diff(
                    self._last_tree[key],
                    tree_lines,
                    fromfile="previous",
                    tofile="current",
                    lineterm="",
                    n=1,
                )
            )
            tree_text = "\n".join(diff_lines) if diff_lines else "[no changes]"
        else:
            tree_text = "\n".join(tree_lines)
        self._last_tree[key] = tree_lines

        self._snapshots[snapshot_id] = SnapshotRecord(
            snapshot_id=snapshot_id,
            app_handle=app_handle,
            window_id=window_id,
            tree_lines=tree_lines,
            elements=elements,
        )
        while len(self._snapshots) > self.max_snapshots:
            oldest = next(iter(self._snapshots))
            del self._snapshots[oldest]

        focused_win = next((w["windowId"] for w in formatted_windows if target_win and w["windowId"] == str(target_win.get("id")) and target_win.get("is_focused")), None)
        if focused_win is None:
            for w in formatted_windows:
                if w.get("isOnScreen"):
                    focused_win = w["windowId"]
                    break

        res: dict[str, Any] = {
            "appHandle": app_handle,
            "windowId": window_id,
            "focusedWindowId": focused_win,
            "snapshotId": snapshot_id,
            "tree": tree_text,
            "windows": formatted_windows,
            "truncated": truncated,
        }
        if has_unreadable:
            res["hasUnreadableElements"] = True
        return res

    def list_actions(self, snapshot_id: str, element_id: str) -> list[str]:
        elem = self.get_element(snapshot_id, element_id)
        actions = list(elem.actions)
        if elem.has_editable_text or elem.has_value:
            actions.append("setValue")
        if elem.has_text:
            actions.append("selectText")
        return actions

    def get_action_schema(self, action: str) -> dict[str, Any]:
        if action in {"setValue", "Value.SetValue"}:
            return {
                "type": "object",
                "properties": {"argument": {"type": ["string", "number"]}},
                "required": ["argument"],
                "additionalProperties": False,
            }
        return {
            "type": "object",
            "properties": {"argument": {"type": "null"}},
            "required": [],
            "additionalProperties": False,
        }

    def perform_action(self, snapshot_id: str, element_id: str, action: str, argument: Any = None) -> bool:
        elem = self.get_element(snapshot_id, element_id)
        if action == "setValue":
            return self.set_value(snapshot_id, element_id, argument)
        action_iface = _safe_call(elem.accessible.get_action_iface)
        if action_iface is None:
            return False
        count = int(_safe_call(action_iface.get_n_actions, 0) or 0)
        for idx in range(count):
            name = str(_safe_call(lambda i=idx: action_iface.get_name(i), "") or "")
            if name == action:
                return bool(_safe_call(lambda i=idx: action_iface.do_action(i), False))
        return False

    def invoke(self, snapshot_id: str, element_id: str) -> bool:
        elem = self.get_element(snapshot_id, element_id)
        action_iface = _safe_call(elem.accessible.get_action_iface)
        if action_iface is None:
            return False
        count = int(_safe_call(action_iface.get_n_actions, 0) or 0)
        if count == 0:
            return False
        preferred = ["click", "press", "activate", "toggle", "open"]
        for pref in preferred:
            for idx in range(count):
                name = str(_safe_call(lambda i=idx: action_iface.get_name(i), "") or "")
                if name.lower() == pref:
                    return bool(_safe_call(lambda i=idx: action_iface.do_action(i), False))
        return bool(_safe_call(lambda: action_iface.do_action(0), False))

    def set_value(self, snapshot_id: str, element_id: str, value: Any) -> bool:
        elem = self.get_element(snapshot_id, element_id)
        editable = _safe_call(elem.accessible.get_editable_text_iface)
        if editable is not None:
            return bool(_safe_call(lambda: editable.set_text_contents("" if value is None else str(value)), False))
        val_iface = _safe_call(elem.accessible.get_value_iface)
        if val_iface is not None and isinstance(value, (int, float)):
            return bool(_safe_call(lambda: val_iface.set_current_value(float(value)), False))
        return False

    def select_text(
        self,
        snapshot_id: str,
        element_id: str,
        text: str,
        prefix: Optional[str] = None,
        suffix: Optional[str] = None,
        selection_type: Optional[str] = None,
    ) -> bool:
        elem = self.get_element(snapshot_id, element_id)
        text_iface = _safe_call(elem.accessible.get_text_iface)
        if text_iface is None:
            return False
        total = int(_safe_call(text_iface.get_character_count, 0) or 0)
        content = str(_safe_call(lambda: text_iface.get_text(0, total), "") or "")
        needle = f"{prefix or ''}{text}{suffix or ''}"
        pos = content.find(needle)
        if pos < 0:
            return False
        start = pos + len(prefix or "")
        end = start + len(text)
        if selection_type == "cursor_before":
            end = start
        elif selection_type == "cursor_after":
            start = end
        if start == end:
            return bool(_safe_call(lambda: text_iface.set_caret_offset(start), False))
        return bool(_safe_call(lambda: text_iface.add_selection(start, end), False))


def json_quote(val: str) -> str:
    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'
