from __future__ import annotations

import contextlib
import re
from collections.abc import Callable

from .adb import AdbClient, AdbError
from .ui_xml import (
    UiNode,
    find_node_by_id_suffix,
    find_node_by_text,
    parse_dumpsys_view_hierarchy,
    parse_ui_nodes,
)

_DISMISS_LABELS = ("Cancel", "取消", "暂不", "以后再说", "跳过", "关闭")
_COMPONENT_PKG_RE = re.compile(r"([A-Za-z0-9_]+\.[A-Za-z0-9_.]+)/[A-Za-z0-9_.$]+")


def is_foreign_window(focused: str, package_name: str) -> bool:
    """Return True when focused window belongs to another Android package."""
    if not focused.strip():
        return False
    focus_lines = [line for line in focused.splitlines() if "mCurrentFocus" in line]
    for line in focus_lines:
        pkgs = _COMPONENT_PKG_RE.findall(line)
        if pkgs:
            return any(pkg != package_name for pkg in pkgs)
    all_pkgs = _COMPONENT_PKG_RE.findall(focused)
    return bool(all_pkgs) and any(pkg != package_name for pkg in all_pkgs)


def _safe_focused_window(adb: AdbClient) -> str:
    with contextlib.suppress(AdbError):
        return adb.focused_window()
    return ""


def dismiss_foreign_overlay(
    adb: AdbClient,
    package_name: str,
    display_size: tuple[int, int],
    sleep: Callable[[float], None],
    *,
    focused: str | None = None,
    max_attempts: int = 2,
) -> bool:
    """Dismiss non-app dialogs (e.g. launcher AddItemActivity) blocking automation."""
    current = focused if focused is not None else _safe_focused_window(adb)
    if not is_foreign_window(current, package_name):
        return False
    for _ in range(max_attempts):
        with contextlib.suppress(AdbError):
            adb.press(4)
        sleep(0.4)
        current = _safe_focused_window(adb)
        if not is_foreign_window(current, package_name):
            return True
        nodes: list[UiNode] = []
        with contextlib.suppress(AdbError):
            nodes = parse_ui_nodes(adb.dump_ui_xml())
        btn = find_node_by_text(nodes, _DISMISS_LABELS, display_size=display_size, exact=True)
        if btn is not None:
            with contextlib.suppress(AdbError):
                adb.tap(btn.cx, btn.cy)
            sleep(0.4)
            current = _safe_focused_window(adb)
            if not is_foreign_window(current, package_name):
                return True
    return True


def read_player_nodes(adb: AdbClient, package_name: str, focused: str) -> list[UiNode]:
    """Read player View hierarchy via dumpsys first (even while animating), then UI XML fallback."""
    comp_match = re.search(rf"{re.escape(package_name)}/[A-Za-z0-9_.$]+", focused)
    component = comp_match.group(0) if comp_match else None
    dumpsys_fn = getattr(adb, "dumpsys_activity", None)
    if callable(dumpsys_fn):
        with contextlib.suppress(AdbError):
            raw = dumpsys_fn(component)
            if isinstance(raw, str):
                nodes = parse_dumpsys_view_hierarchy(raw)
                if nodes and (
                    find_node_by_id_suffix(nodes, ":id/g43") is not None
                    or find_node_by_id_suffix(nodes, ":id/d67") is not None
                    or any(node.clickable for node in nodes)
                ):
                    return nodes
    return parse_ui_nodes(adb.dump_ui_xml())


def recover_ui_state(
    adb: AdbClient,
    package_name: str,
    display_size: tuple[int, int],
    sleep: Callable[[float], None],
) -> None:
    """Clear foreign overlays, pause audio playback, and leave the full-screen player."""
    dismiss_foreign_overlay(adb, package_name, display_size, sleep)
    with contextlib.suppress(AdbError):
        adb.press(127)
    focused = _safe_focused_window(adb)
    if "AudioPlaySingleActivity" in focused:
        with contextlib.suppress(AdbError):
            adb.press(4)


def reset_app_process(
    adb: AdbClient,
    package_name: str,
    sleep: Callable[[float], None],
    *,
    cooldown_seconds: float = 0.0,
) -> None:
    """Force-stop target app process to clear accumulated UI stack or session drift."""
    force_stop_fn = getattr(adb, "force_stop", None)
    if callable(force_stop_fn):
        with contextlib.suppress(AdbError):
            force_stop_fn(package_name)
    if cooldown_seconds > 0:
        sleep(cooldown_seconds)
