from __future__ import annotations

import importlib
import queue
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any


class FridaBridgeError(RuntimeError):
    pass


class SearchStateError(RuntimeError):
    """Raised when the App UI explicitly displays a blocking search error or CAPTCHA."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str,
        retryable: bool,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class AndroidMusicMetadata:
    book_id: str
    title: str | None
    artist: str | None
    album_id: str | None
    album_title: str | None
    version: str | None
    author_id: str | None = None


class FridaBridge:
    """Frida runtime bridge attached to Fanqie Android process."""

    def __init__(self, package_name: str, device_id: str | None = None) -> None:
        self.package_name = package_name
        self.device_id = device_id
        self._messages: queue.Queue[str] = queue.Queue()
        self._errors: queue.Queue[str] = queue.Queue()
        self._session: Any = None
        self._script: Any = None

    def connect(self, timeout_seconds: float) -> None:
        frida = _load_frida()
        try:
            device = _get_device(frida, self.device_id, timeout_seconds)
            target = _application_pid(device, self.package_name) or self.package_name
            self._session = device.attach(target)
            source = Path(__file__).with_name("observe_requests.bundle.js").read_text(
                encoding="utf-8"
            )
            self._script = self._session.create_script(source)
            self._script.on("message", self._on_message)
            self._script.load()
        except Exception as exc:
            self.close()
            raise FridaBridgeError(f"无法将 Frida 注入 {self.package_name}: {exc}") from exc

    def set_text(self, value: str) -> None:
        if self._script is None:
            raise FridaBridgeError("Frida 未连接")
        try:
            result = self._script.exports_sync.settext(value)
        except Exception as exc:
            raise FridaBridgeError(f"无法填充搜索框: {exc}") from exc
        if result != "ok":
            raise FridaBridgeError(f"App 搜索框不可用: {result}")

    def find_song(self, title: str, artist: str = "") -> tuple[int, int] | None:
        if self._script is None:
            raise FridaBridgeError("Frida 未连接")
        try:
            result = (
                self._script.exports_sync.findsong(title, artist)
                if artist.strip()
                else self._script.exports_sync.findsong(title)
            )
        except Exception as exc:
            raise FridaBridgeError(f"无法在搜索页定位歌曲: {exc}") from exc
        if result == "no-exact-title":
            return None
        if result == "search-network-error":
            raise SearchStateError(
                "App 搜索页提示网络出错，请检查网络或账号状态",
                error_code="search_network_error",
                retryable=True,
            )
        if result == "search-verification-required":
            raise SearchStateError(
                "App 搜索页触发人机验证，需人工处理",
                error_code="search_verification_required",
                retryable=False,
            )
        if isinstance(result, str):
            parts = result.split(",", maxsplit=1)
            if len(parts) == 2 and all(part.isdecimal() for part in parts):
                return int(parts[0]), int(parts[1])
        raise FridaBridgeError(f"搜索页定位返回异常结果: {result}")

    def current_book_id(self, title: str, artist: str = "") -> str | None:
        if self._script is None:
            raise FridaBridgeError("Frida 未连接")
        try:
            result = (
                self._script.exports_sync.currentbook(title, artist)
                if artist.strip()
                else self._script.exports_sync.currentbook(title)
            )
        except Exception as exc:
            raise FridaBridgeError(f"无法读取当前播放歌曲 ID: {exc}") from exc
        if result == "no-exact-current-song":
            return None
        if isinstance(result, str) and result.isdecimal():
            return result
        raise FridaBridgeError(f"当前歌曲返回的 book_id 无效: {result}")

    def current_metadata(self, book_id: str) -> AndroidMusicMetadata | None:
        if self._script is None:
            raise FridaBridgeError("Frida 未连接")
        try:
            result = self._script.exports_sync.currentmetadata(book_id)
        except Exception as exc:
            raise FridaBridgeError(f"无法读取当前歌曲元数据: {exc}") from exc
        if result == "no-exact-current-song":
            return None
        if not isinstance(result, dict) or result.get("bookId") != book_id:
            raise FridaBridgeError(f"App 返回了不匹配的元数据: {book_id}")
        return AndroidMusicMetadata(
            book_id=book_id,
            title=_optional_text(result.get("title")),
            artist=_optional_text(result.get("artist")),
            album_id=_optional_identifier(result.get("albumId")),
            album_title=_optional_text(result.get("albumTitle")),
            version=_optional_text(result.get("version")),
            author_id=_optional_identifier(result.get("authorId")),
        )

    def clear_observed_ids(self) -> None:
        if self._script is not None:
            try:
                self._script.exports_sync.clearseen()
            except Exception as exc:
                raise FridaBridgeError(f"无法重置监听队列: {exc}") from exc
        while True:
            try:
                self._messages.get_nowait()
            except queue.Empty:
                return

    def collect_book_ids(
        self,
        timeout_seconds: float,
        *,
        settle_seconds: float = 2.0,
        maximum: int = 20,
    ) -> list[str]:
        deadline = time.monotonic() + timeout_seconds
        try:
            first = self._messages.get(timeout=timeout_seconds)
        except queue.Empty as exc:
            if not self._errors.empty():
                raise FridaBridgeError(
                    f"Frida 监听报错: {self._errors.get_nowait()}"
                ) from exc
            raise FridaBridgeError("点击结果后未监听到任何 book_id 请求") from exc
        values = [first]
        quiet_deadline = min(deadline, time.monotonic() + settle_seconds)
        while len(values) < maximum:
            remaining = quiet_deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                value = self._messages.get(timeout=remaining)
            except queue.Empty:
                break
            if value not in values:
                values.append(value)
                quiet_deadline = min(deadline, time.monotonic() + settle_seconds)
        if not self._errors.empty():
            raise FridaBridgeError(f"Frida 监听报错: {self._errors.get_nowait()}")
        return values

    def close(self) -> None:
        if self._script is not None:
            with suppress(Exception):
                self._script.unload()
            self._script = None
        if self._session is not None:
            with suppress(Exception):
                self._session.detach()
            self._session = None

    def _on_message(self, message: dict[str, Any], _data: bytes | None) -> None:
        if message.get("type") == "error":
            self._errors.put(str(message.get("description", "unknown script error")))
            return
        payload = message.get("payload")
        if not isinstance(payload, dict):
            return
        if payload.get("type") == "hook_error":
            self._errors.put(
                f"{payload.get('stage', 'hook')}: {payload.get('detail', 'unknown error')}"
            )
            return
        if payload.get("type") != "book_id":
            return
        value = payload.get("value")
        if isinstance(value, str) and value.isdecimal():
            self._messages.put(value)

    def __enter__(self) -> FridaBridge:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


def _load_frida() -> ModuleType:
    try:
        return importlib.import_module("frida")
    except ModuleNotFoundError as exc:
        raise FridaBridgeError(
            '未安装 frida Python 包，请运行 `pip install "fanqie-ingestor[android]"`'
        ) from exc


def _get_device(frida: ModuleType, device_id: str | None, timeout_seconds: float) -> Any:
    if device_id and (device_id.startswith("socket@") or ":" in device_id):
        address = device_id.removeprefix("socket@")
        return frida.get_device_manager().add_remote_device(address)
    if device_id:
        return frida.get_device(device_id, timeout=timeout_seconds)
    return frida.get_usb_device(timeout=timeout_seconds)


def probe_frida_device(device_id: str | None, timeout_seconds: float = 5.0) -> str:
    """Resolve and enumerate one Frida device without attaching to any process."""
    frida = _load_frida()
    try:
        device = _get_device(frida, device_id, timeout_seconds)
        device.enumerate_applications()
    except Exception as exc:
        raise FridaBridgeError(f"无法连接 Frida 设备: {exc}") from exc
    return str(getattr(device, "name", None) or device_id or "usb-device")


def _application_pid(device: Any, package_name: str) -> int | None:
    for application in device.enumerate_applications():
        if application.identifier == package_name and application.pid:
            return int(application.pid)
    return None


def _optional_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _optional_identifier(value: object) -> str | None:
    normalized = _optional_text(value)
    if normalized is None:
        return None
    if not normalized.isdecimal():
        raise FridaBridgeError(f"App 返回了无效 ID: {normalized}")
    return normalized
