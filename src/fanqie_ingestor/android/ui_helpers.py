from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from urllib.parse import quote

from .adb import AdbClient, AdbError
from .frida_bridge import AndroidMusicMetadata, FridaBridge, FridaBridgeError


def search_cue(title: str, artist: str) -> str:
    return " ".join(part.strip() for part in (title, artist) if part and part.strip())


def search_deeplink_uri(query: str) -> str:
    encoded = quote(query, safe="")
    return f"novelfm8661://search?target_tab_type=MUSIC&search_cue={encoded}&auto_search=1"


def is_no_visible_edittext(exc: FridaBridgeError) -> bool:
    return "no-visible-edittext" in str(exc)


def try_set_search_text(bridge: FridaBridge, query: str) -> bool:
    try:
        bridge.set_text(query)
        return True
    except FridaBridgeError as exc:
        if not is_no_visible_edittext(exc):
            raise
        return False


def open_search_and_fill(
    adb: AdbClient,
    bridge: FridaBridge,
    display_size: tuple[int, int],
    query: str,
    *,
    package_name: str,
    timeout_seconds: float,
    poll_interval: float,
) -> None:
    with contextlib.suppress(AdbError):
        adb.open_uri("novelfm8661://search", package_name)
        try:
            fill_search_box(
                bridge,
                query,
                initial_delay=0.2,
                timeout_seconds=timeout_seconds,
                poll_interval=poll_interval,
            )
            return
        except FridaBridgeError as exc:
            if not is_no_visible_edittext(exc):
                raise
    if try_set_search_text(bridge, query):
        return
    for target in (search_bar_target(display_size), search_target(display_size)):
        adb.tap(*target)
        try:
            fill_search_box(
                bridge,
                query,
                timeout_seconds=timeout_seconds,
                poll_interval=poll_interval,
            )
            return
        except FridaBridgeError as exc:
            if not is_no_visible_edittext(exc):
                raise
    adb.press(4)
    if timeout_seconds > 0:
        time.sleep(min(0.6, timeout_seconds))
    if try_set_search_text(bridge, query):
        return
    adb.tap(*search_bar_target(display_size))
    fill_search_box(
        bridge,
        query,
        timeout_seconds=timeout_seconds,
        poll_interval=poll_interval,
    )


def fill_search_box(
    bridge: FridaBridge,
    query: str,
    *,
    timeout_seconds: float,
    poll_interval: float,
    initial_delay: float = 0.4,
) -> None:
    if timeout_seconds <= 0:
        bridge.set_text(query)
        return
    deadline = time.monotonic() + timeout_seconds
    if initial_delay > 0:
        time.sleep(min(initial_delay, timeout_seconds))
    step = max(0.05, poll_interval)
    while True:
        try:
            bridge.set_text(query)
            return
        except FridaBridgeError as exc:
            remaining = deadline - time.monotonic()
            if not is_no_visible_edittext(exc) or remaining <= 0:
                raise
            time.sleep(min(step, remaining))


def poll_optional[T](
    probe: Callable[[], T | None],
    *,
    initial_delay: float,
    timeout_seconds: float,
    poll_interval: float,
) -> T | None:
    if timeout_seconds <= 0:
        return probe()
    deadline = time.monotonic() + timeout_seconds
    time.sleep(min(initial_delay, timeout_seconds))
    step = max(0.05, poll_interval)
    while True:
        value = probe()
        if value is not None:
            return value
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(step, remaining))


def wait_for_song_result(
    bridge: FridaBridge,
    title: str,
    artist: str = "",
    *,
    timeout_seconds: float,
    poll_interval: float,
) -> tuple[int, int] | None:
    return poll_optional(
        lambda: bridge.find_song(title, artist) if artist.strip() else bridge.find_song(title),
        initial_delay=0.8,
        timeout_seconds=timeout_seconds,
        poll_interval=poll_interval,
    )


def wait_for_current_book_id(
    bridge: FridaBridge,
    title: str,
    artist: str = "",
    *,
    timeout_seconds: float,
    poll_interval: float,
) -> str | None:
    return poll_optional(
        lambda: (
            bridge.current_book_id(title, artist)
            if artist.strip()
            else bridge.current_book_id(title)
        ),
        initial_delay=0.25,
        timeout_seconds=timeout_seconds,
        poll_interval=poll_interval,
    )


def wait_for_metadata(
    bridge: FridaBridge,
    book_id: str | None,
    *,
    timeout_seconds: float = 1.5,
    poll_interval: float = 0.25,
) -> AndroidMusicMetadata | None:
    """Retry briefly until current_metadata captures author_id or return last seen metadata."""
    if not book_id:
        return None
    last_meta: AndroidMusicMetadata | None = None
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    step = max(0.05, poll_interval)
    while True:
        with contextlib.suppress(FridaBridgeError):
            meta = bridge.current_metadata(book_id)
            if meta is not None:
                last_meta = meta
                if meta.author_id and meta.author_id.isdecimal():
                    return meta
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return last_meta
        time.sleep(min(step, remaining))


def first_music_result_target(display_size: tuple[int, int]) -> tuple[int, int]:
    width, height = display_size
    return round(width * 0.3), round(height * 0.2)


def search_bar_target(display_size: tuple[int, int]) -> tuple[int, int]:
    width, height = display_size
    return round(width * 0.48), round(height * 0.057)


def search_target(display_size: tuple[int, int]) -> tuple[int, int]:
    width, height = display_size
    return round(width * 0.945), round(height * 0.044)
