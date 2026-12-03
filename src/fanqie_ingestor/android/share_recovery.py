from __future__ import annotations

import contextlib
import re
from collections.abc import Callable

from .adb import AdbClient, AdbError
from .ui_xml import (
    UiNode,
    extract_share_url,
    find_edit_text_value,
    find_node_by_id_suffix,
    find_node_by_text,
    parse_dumpsys_view_hierarchy,
    parse_ui_nodes,
)

_DISMISS_LABELS = (
    "Cancel", "Close app", "No thanks", "Not now",
    "取消", "关闭应用", "暂不", "以后再说", "不再提示", "跳过", "关闭",
)
_APP_ERROR_WINDOW_MARKERS = ("Application Not Responding", "Application Error")
_COMPONENT_PKG_RE = re.compile(r"([A-Za-z0-9_]+\.[A-Za-z0-9_.]+)/[A-Za-z0-9_.$]+")


def is_app_error_dialog(focused: str) -> bool:
    """Return True when focused window shows an Android ANR or crash system dialog."""
    if not focused.strip():
        return False
    focus_lines = [line for line in focused.splitlines() if "mCurrentFocus" in line]
    lines = focus_lines or [focused]
    return any(marker in line for line in lines for marker in _APP_ERROR_WINDOW_MARKERS)


def is_foreign_window(focused: str, package_name: str) -> bool:
    """Return True when focused window belongs to another Android package."""
    if not focused.strip():
        return False
    if is_app_error_dialog(focused):
        return True
    focus_lines = [line for line in focused.splitlines() if "mCurrentFocus" in line]
    for line in focus_lines:
        pkgs = _COMPONENT_PKG_RE.findall(line)
        if pkgs:
            return any(pkg != package_name for pkg in pkgs)
    all_pkgs = _COMPONENT_PKG_RE.findall(focused)
    return bool(all_pkgs) and any(pkg != package_name for pkg in all_pkgs)


def has_foreign_overlay(adb: AdbClient, package_name: str) -> bool:
    """Return True when the current focused window belongs to another package."""
    return is_foreign_window(_safe_focused_window(adb), package_name)


def is_search_window_missing(adb: AdbClient, package_name: str) -> bool:
    """Return True when focus sits on Main/Splash instead of SearchActivity."""
    focused = _safe_focused_window(adb)
    if not focused.strip() or package_name not in focused:
        return False
    focus_lines = [
        line for line in focused.splitlines()
        if "mCurrentFocus" in line and "mCurrentFocus=null" not in line
    ]
    lines = focus_lines or [focused]
    return any(
        package_name in line
        and ("MainFragmentActivity" in line or "SplashActivity" in line)
        for line in lines
    )


def should_exit_search_poll(adb: AdbClient, package_name: str, *, elapsed: float) -> bool:
    """Exit result polling early on foreign overlay or Splash->MainFragment redirect."""
    return has_foreign_overlay(adb, package_name) or (
        elapsed >= 2.0 and is_search_window_missing(adb, package_name)
    )


def recover_failed_search(
    adb: AdbClient,
    package_name: str,
    display_size: tuple[int, int],
    sleep: Callable[[float], None],
) -> bool:
    """Return True when search should retry (overlay cleared or app returned to Main/Splash)."""
    dismissed = dismiss_foreign_overlay(adb, package_name, display_size, sleep)
    return dismissed or is_search_window_missing(adb, package_name)


def _safe_focused_window(adb: AdbClient) -> str:
    with contextlib.suppress(AdbError):
        return adb.focused_window()
    return ""


def _safe_ui_nodes(adb: AdbClient) -> list[UiNode]:
    with contextlib.suppress(AdbError):
        return parse_ui_nodes(adb.dump_ui_xml())
    return []


def _dismiss_app_error(
    adb: AdbClient,
    package_name: str,
    display_size: tuple[int, int],
    sleep: Callable[[float], None],
) -> None:
    nodes = _safe_ui_nodes(adb)
    close_btn = find_node_by_id_suffix(
        nodes, ":id/aerr_close", display_size=display_size
    ) or find_node_by_text(
        nodes, ("Close app", "关闭应用"), display_size=display_size, exact=True
    )
    if close_btn is not None:
        with contextlib.suppress(AdbError):
            adb.tap(close_btn.cx, close_btn.cy)
        sleep(0.5)
    reset_app_process(adb, package_name, sleep, cooldown_seconds=1.0)
    if is_app_error_dialog(_safe_focused_window(adb)):
        with contextlib.suppress(AdbError):
            adb.press(4)
        sleep(0.4)


def _find_add_item_cancel_target(
    adb: AdbClient, display_size: tuple[int, int]
) -> tuple[int, int]:
    dumpsys_fn = getattr(adb, "dumpsys_activity", None)
    if callable(dumpsys_fn):
        with contextlib.suppress(AdbError):
            raw = dumpsys_fn("top")
            if isinstance(raw, str):
                d_nodes = parse_dumpsys_view_hierarchy(raw)
                container = find_node_by_id_suffix(
                    d_nodes, ":id/actions_container", display_size=display_size
                )
                if container is not None:
                    buttons = [
                        n
                        for n in d_nodes
                        if n.clickable
                        and "Button" in n.class_name
                        and container.left <= n.left
                        and n.right <= container.right
                        and container.top <= n.top
                        and n.bottom <= container.bottom
                    ]
                    if buttons:
                        cancel_btn = min(buttons, key=lambda n: n.left)
                        return cancel_btn.cx, cancel_btn.cy
    return display_size[0] // 2, round(display_size[1] * 0.25)


def dismiss_foreign_overlay(
    adb: AdbClient,
    package_name: str,
    display_size: tuple[int, int],
    sleep: Callable[[float], None],
    *,
    focused: str | None = None,
    max_attempts: int = 2,
) -> bool:
    """Dismiss non-app dialogs (e.g. launcher AddItemActivity or ANR) blocking automation."""
    current = focused if focused is not None else _safe_focused_window(adb)
    if not is_foreign_window(current, package_name):
        return False
    if is_app_error_dialog(current):
        _dismiss_app_error(adb, package_name, display_size, sleep)
        return True
    for _ in range(max_attempts):
        with contextlib.suppress(AdbError):
            adb.press(4)
        sleep(0.4)
        current = _safe_focused_window(adb)
        if not is_foreign_window(current, package_name):
            return True
        nodes = _safe_ui_nodes(adb)
        btn = find_node_by_text(nodes, _DISMISS_LABELS, display_size=display_size, exact=True)
        if btn is not None:
            with contextlib.suppress(AdbError):
                adb.tap(btn.cx, btn.cy)
            sleep(0.4)
            current = _safe_focused_window(adb)
            if not is_foreign_window(current, package_name):
                return True
        if "AddItemActivity" in current:
            tx, ty = _find_add_item_cancel_target(adb, display_size)
            with contextlib.suppress(AdbError):
                adb.tap(tx, ty)
            sleep(0.5)
            current = _safe_focused_window(adb)
            if not is_foreign_window(current, package_name):
                return True
    if "AddItemActivity" in current:
        with contextlib.suppress(AdbError):
            adb.press(3)
        sleep(0.4)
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


def _has_ready_app_window(focused: str, package_name: str) -> bool:
    if not focused.strip():
        return True
    if is_app_error_dialog(focused):
        return False
    focus_lines = [line for line in focused.splitlines() if "mCurrentFocus" in line]
    for line in focus_lines or [focused]:
        if "mCurrentFocus=null" in line:
            continue
        if package_name in line and "SplashActivity" not in line:
            return True
        if "PopupWindow" in line and package_name in focused and "SplashActivity" not in focused:
            return True
    return False


def wait_for_app_ready(
    adb: AdbClient,
    package_name: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    initial_delay: float,
    timeout_seconds: float,
    poll_interval: float = 1.0,
) -> None:
    """Poll focused window after cold launch until a non-splash window or error dialog appears."""
    started = clock()
    deadline = started + max(initial_delay, timeout_seconds)
    if initial_delay > 0:
        sleep(initial_delay)
    step = max(0.2, poll_interval)
    while True:
        focused = _safe_focused_window(adb)
        if (
            _has_ready_app_window(focused, package_name)
            or is_app_error_dialog(focused)
            or "AddItemActivity" in focused
        ):
            return
        remaining = deadline - clock()
        if remaining <= 0:
            return
        sleep(min(step, remaining))


def ensure_app_running(
    adb: AdbClient,
    package_name: str,
    activity_name: str,
    *,
    app_start_seconds: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> bool:
    """Start target app if not running, wait for non-splash window, and settle on cold launch."""
    launched = adb.start_app(package_name, activity_name)
    if launched and app_start_seconds > 0:
        ready_timeout = 60.0 if app_start_seconds >= 1.0 else app_start_seconds
        wait_for_app_ready(
            adb,
            package_name,
            clock=clock,
            sleep=sleep,
            initial_delay=app_start_seconds,
            timeout_seconds=ready_timeout,
        )
        if app_start_seconds >= 1.0:
            sleep(2.5)
    return launched


def read_clipboard_via_search_box(
    adb: AdbClient,
    package_name: str,
    display_size: tuple[int, int],
    sleep: Callable[[float], None],
) -> str:
    """Paste clipboard into Fanqie search input so zero-root Android 14 can read the share URL."""
    adb.open_uri("novelfm8661://search", package_name)
    sleep(0.8)
    adb.press(279)
    sleep(0.4)
    nodes = parse_ui_nodes(adb.dump_ui_xml())
    value = find_edit_text_value(nodes)
    if extract_share_url(value) is not None:
        return value
    screen_w, screen_h = display_size
    edit_node = find_node_by_id_suffix(nodes, ":id/fp3") or next(
        (n for n in nodes if "EditText" in n.class_name), None
    )
    target = (
        (edit_node.cx, edit_node.cy)
        if edit_node is not None
        else (round(screen_w * 0.45), round(screen_h * 0.097))
    )
    adb.tap(*target)
    adb.press(279)
    sleep(0.4)
    return find_edit_text_value(parse_ui_nodes(adb.dump_ui_xml()))
