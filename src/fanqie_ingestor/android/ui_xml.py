from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_DUMPSYS_VIEW_RE = re.compile(
    r"^(\s*)([^\s{}]+)\{[^\s}]+\s+([VGI][A-Za-z.]+)\s+[A-Za-z.]+\s+"
    r"(-?\d+),(-?\d+)-(-?\d+),(-?\d+)(.*)\}\s*$"
)
_DUMPSYS_ID_RE = re.compile(r"#[0-9a-f]+\s+([^\s}]+)")
_BOOK_RATING_RE = re.compile(r"^\d+\.\d+分$")
_ARTIST_SPLIT_RE = re.compile(r"[/&、，,;]+")
_SHARE_URL_RE = re.compile(
    r"https?://(?:m\.|www\.)?(?:novelfm\.com|changdunovel\.com)/[^\s<>\"'\]\u4e00-\u9fff]+"
)
_SHARE_HINT_RE = re.compile(r"\u300a([^\u300b]+)\u300b[\u2014\-\u2013]+([^\u3011\]\s]+)")
_NON_MUSIC_LABELS = frozenset({"阅读", "完结", "连载"})
_NETWORK_ERROR_TERMS = ("网络出错", "请确认网络", "网络异常", "网络连接失败", "加载失败")


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", "", text.lower())


@dataclass(frozen=True, slots=True)
class UiNode:
    """Single parsed Android UI hierarchy element with screen bounds."""

    text: str
    content_desc: str
    resource_id: str
    class_name: str
    left: int
    top: int
    right: int
    bottom: int
    clickable: bool
    selected: bool
    focused: bool

    @property
    def cx(self) -> int:
        return (self.left + self.right) // 2

    @property
    def cy(self) -> int:
        return (self.top + self.bottom) // 2

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    @property
    def norm_text(self) -> str:
        return _normalize_ws(self.text)


def parse_ui_nodes(xml_text: str) -> list[UiNode]:
    """Parse uiautomator XML output safely into UiNode records."""
    idx = xml_text.find("<?xml")
    if idx < 0:
        idx = xml_text.find("<hierarchy")
    if idx < 0:
        return []
    cleaned = xml_text[idx:].strip()
    if not cleaned:
        return []
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError:
        return []
    nodes: list[UiNode] = []
    for elem in root.iter("node"):
        match = _BOUNDS_RE.fullmatch(elem.attrib.get("bounds", "").strip())
        if match is None:
            continue
        left, top, right, bottom = (int(group) for group in match.groups())
        nodes.append(
            UiNode(
                text=elem.attrib.get("text", ""),
                content_desc=elem.attrib.get("content-desc", ""),
                resource_id=elem.attrib.get("resource-id", ""),
                class_name=elem.attrib.get("class", ""),
                left=left,
                top=top,
                right=right,
                bottom=bottom,
                clickable=elem.attrib.get("clickable") == "true",
                selected=elem.attrib.get("selected") == "true",
                focused=elem.attrib.get("focused") == "true",
            )
        )
    return nodes


def _onscreen_search_views(nodes: Sequence[UiNode], display_size: tuple[int, int]) -> list[UiNode]:
    screen_w, _screen_h = display_size
    visible = [
        node
        for node in nodes
        if "EditText" not in node.class_name
        and node.width > 0
        and node.height > 0
        and node.left >= 0
        and node.right <= screen_w
        and node.top >= 160
        and node.text.strip()
    ]
    max_bottom = max((node.bottom for node in visible), default=0)
    return [
        node
        for node in visible
        if not (max_bottom >= 1000 and node.top > max_bottom - 140 and "·" in node.text)
    ]


def find_song_node(
    nodes: Sequence[UiNode],
    title: str,
    artist: str = "",
    *,
    display_size: tuple[int, int],
) -> tuple[int, int] | None:
    """Rank visible song title matches in search results and return tap center."""
    normalized_title = _normalize_ws(title)
    if not normalized_title:
        return None
    artist_tokens = [
        _normalize_ws(part) for part in _ARTIST_SPLIT_RE.split(artist) if part.strip()
    ]
    views = _onscreen_search_views(nodes, display_size)
    candidates = [node for node in views if node.norm_text == normalized_title]
    if not candidates:
        return None

    ranked: list[tuple[tuple[int, int, int, int], bool, bool, UiNode]] = []
    for cand in candidates:
        nearby = [
            other
            for other in views
            if other is not cand
            and cand.top - 40 <= other.top <= cand.bottom + 160
            and cand.left - 120 <= other.left <= cand.right + 500
        ]
        artist_match = bool(artist_tokens) and any(
            tok in other.norm_text for other in nearby for tok in artist_tokens
        )
        non_music = any(
            other.text.strip() in _NON_MUSIC_LABELS
            or "人在读" in other.text
            or "潜力好书" in other.text
            or _BOOK_RATING_RE.fullmatch(other.text.strip()) is not None
            for other in nearby
        )
        music_meta = any("热度" in other.text or "·" in other.text for other in nearby)
        key = (1 if non_music else 0, 0 if artist_match else 1, 0 if music_meta else 1, cand.top)
        ranked.append((key, non_music, artist_match, cand))

    ranked.sort(key=lambda item: item[0])
    _key, best_non_music, best_artist_match, best_node = ranked[0]
    if best_non_music and not best_artist_match:
        return None
    return best_node.cx, best_node.cy


def detect_search_ui_error(
    nodes: Sequence[UiNode], *, display_size: tuple[int, int]
) -> tuple[str, str, bool] | None:
    """Detect visible search verification gates or network error banners."""
    joined = " ".join(node.text.strip() for node in _onscreen_search_views(nodes, display_size))
    if not joined:
        return None
    if (
        "安全验证" in joined
        or "请完成验证" in joined
        or (("滑块" in joined or "拼图" in joined) and "验证" in joined)
    ):
        return (
            "search_verification_required",
            "App 搜索页要求完成安全验证，请先人工处理后再继续",
            False,
        )
    if any(term in joined for term in _NETWORK_ERROR_TERMS):
        return ("search_network_error", "App 搜索页提示网络出错，请检查网络或账号状态", True)
    return None


def find_node_by_text(
    nodes: Sequence[UiNode],
    targets: Sequence[str],
    *,
    display_size: tuple[int, int] | None = None,
    exact: bool = True,
) -> UiNode | None:
    """Return the first UI node whose text or content-desc matches targets."""
    for node in nodes:
        if display_size is not None:
            screen_w, screen_h = display_size
            if node.width <= 0 or node.height <= 0:
                continue
            if not (0 <= node.cx <= screen_w and 0 <= node.cy <= screen_h):
                continue
        text = node.text.strip()
        desc = node.content_desc.strip()
        if exact:
            matched = any(text == target or desc == target for target in targets)
        else:
            matched = any(target in text or target in desc for target in targets)
        if matched:
            return node
    return None


def find_edit_text_value(nodes: Sequence[UiNode]) -> str:
    """Read pasted clipboard text from the search EditText node."""
    for node in nodes:
        if node.resource_id == "com.xs.fm.lite:id/fp3" and node.text:
            return node.text
    for node in nodes:
        if "EditText" in node.class_name and node.text.strip():
            return node.text
    return ""


def extract_share_url(text: str) -> str | None:
    """Extract the first novelfm/changdunovel URL from share-copy clipboard text."""
    match = _SHARE_URL_RE.search(text or "")
    if match is None:
        return None
    return match.group(0).rstrip(".,;:!?)") or None


def extract_share_hint(text: str) -> tuple[str | None, str | None]:
    """Parse optional (title, artist) hint from Fanqie's Chinese share text."""
    match = _SHARE_HINT_RE.search(text or "")
    if match is None:
        return None, None
    title = match.group(1).strip() or None
    artist = match.group(2).strip() or None
    return title, artist


def find_node_by_id_suffix(
    nodes: Sequence[UiNode], suffix: str, *, display_size: tuple[int, int] | None = None
) -> UiNode | None:
    """Return the first on-screen node whose resource_id ends with suffix."""
    for node in nodes:
        if not node.resource_id.endswith(suffix):
            continue
        if display_size is not None:
            screen_w, screen_h = display_size
            if node.width <= 0 or node.height <= 0:
                continue
            if not (0 <= node.cx <= screen_w and 0 <= node.cy <= screen_h):
                continue
        return node
    return None


def find_mini_player_target(
    nodes: Sequence[UiNode], display_size: tuple[int, int]
) -> tuple[int, int]:
    """Locate SearchActivity bottom mini-player or proportional fallback above nav bar."""
    screen_w, screen_h = display_size
    mini = find_node_by_id_suffix(nodes, ":id/bwy", display_size=display_size)
    if mini is not None:
        return mini.cx, mini.cy
    return round(screen_w * 0.50), round(screen_h * 0.8875)


def find_player_share_target(
    nodes: Sequence[UiNode], display_size: tuple[int, int], *, attempt: int
) -> tuple[int, int]:
    """Locate player Share icon via text, edm container, Like/More anchor, or fallback."""
    text_node = find_node_by_text(nodes, ("分享",), display_size=display_size, exact=False)
    if text_node is not None:
        return text_node.cx, text_node.cy
    screen_w, screen_h = display_size
    edm = find_node_by_id_suffix(nodes, ":id/edm", display_size=display_size)
    if edm is not None:
        edm_icons = [
            n
            for n in nodes
            if n is not edm and n.clickable
            and edm.left <= n.left and n.right <= edm.right and abs(n.cy - edm.cy) <= 40
            and 20 <= n.width <= screen_w // 3 and n.height >= 20
        ]
        if edm_icons:
            best_edm = max(edm_icons, key=lambda n: n.left)
            return best_edm.cx, best_edm.cy
    anchor = (
        find_node_by_id_suffix(nodes, ":id/g43", display_size=display_size)
        or find_node_by_text(nodes, ("喜欢",), display_size=display_size)
        or find_node_by_id_suffix(nodes, ":id/d67", display_size=display_size)
    )
    if anchor is not None:
        row_icons = [
            n
            for n in nodes
            if n is not anchor and n.clickable and not n.resource_id.endswith(":id/c9a")
            and 0 <= n.cx <= screen_w and 0 <= n.cy <= screen_h
            and abs(n.cy - anchor.cy) <= 40 and n.left >= 0 and n.right <= anchor.left
            and 20 <= n.width <= screen_w // 3 and n.height >= 20
        ]
        if row_icons:
            menu_items = [
                n for n in row_icons if n.class_name.endswith(("PlayerMenuItemView", "ViewGroup"))
            ]
            best = max(menu_items or row_icons, key=lambda n: n.left)
            return best.cx, best.cy
    ratio_y = 0.719 if attempt == 0 else 0.747
    return round(screen_w * 0.40), round(screen_h * ratio_y)


def parse_dumpsys_view_hierarchy(dump_text: str) -> list[UiNode]:
    """Parse window-absolute visible UiNodes from `dumpsys activity` output."""
    nodes: list[UiNode] = []
    in_vh = False
    stack: list[tuple[int, int, int, bool]] = []
    for line in dump_text.splitlines():
        stripped = line.strip()
        if "View Hierarchy:" in line:
            stack.clear()
            in_vh = True
            continue
        if not in_vh:
            continue
        if stripped.startswith(("Looper", "ACTIVITY ")):
            in_vh = False
            stack.clear()
            continue
        match = _DUMPSYS_VIEW_RE.match(line)
        if match is None:
            continue
        indent = len(match.group(1))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        px, py, anc_vis = stack[-1][1:] if stack else (0, 0, True)
        flags = match.group(3)
        is_vis = anc_vis and flags.startswith("V")
        ax1, ay1 = px + int(match.group(4)), py + int(match.group(5))
        ax2, ay2 = px + int(match.group(6)), py + int(match.group(7))
        stack.append((indent, ax1, ay1, is_vis))
        if not is_vis or ax2 <= ax1 or ay2 <= ay1:
            continue
        id_match = _DUMPSYS_ID_RE.search(match.group(8))
        nodes.append(
            UiNode(
                text="",
                content_desc="",
                resource_id=id_match.group(1) if id_match else "",
                class_name=match.group(2),
                left=ax1,
                top=ay1,
                right=ax2,
                bottom=ay2,
                clickable="C" in flags,
                selected=False,
                focused=False,
            )
        )
    return nodes

