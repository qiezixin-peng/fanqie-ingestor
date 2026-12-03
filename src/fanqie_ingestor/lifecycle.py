from __future__ import annotations

import contextlib
import os
import shlex
import subprocess
import threading
from collections.abc import Callable

from .models import IngestorError


def _default_run(argv: list[str], timeout_seconds: float) -> None:
    completed = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_seconds,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise RuntimeError(f"命令返回状态码 {completed.returncode}: {detail[:300]}")


class OnDemandRuntimeManager:
    """Thread-safe start/idle-stop controller for an external Android/redroid runtime."""

    def __init__(
        self,
        *,
        start_cmd: str | None = None,
        stop_cmd: str | None = None,
        idle_stop_seconds: float = 0.0,
        stop_on_close: bool = False,
        command_timeout_seconds: float = 180.0,
        android_lock: threading.Lock | None = None,
        on_before_stop: Callable[[], object] | None = None,
        runner: Callable[[list[str], float], None] | None = None,
    ) -> None:
        self.start_cmd = (start_cmd or "").strip() or None
        self.stop_cmd = (stop_cmd or "").strip() or None
        self.idle_stop_seconds = max(0.0, idle_stop_seconds)
        self.stop_on_close = stop_on_close
        self.command_timeout_seconds = max(1.0, command_timeout_seconds)
        self._android_lock = android_lock
        self._on_before_stop = on_before_stop
        self._runner = runner or _default_run
        self._lock = threading.RLock()
        self._active = False
        self._timer: threading.Timer | None = None

    @property
    def configured(self) -> bool:
        return bool(self.start_cmd)

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active

    def ensure_started(self) -> None:
        with self._lock:
            self._cancel_timer_locked()
            if not self.start_cmd or self._active:
                return
            argv = shlex.split(self.start_cmd, posix=(os.name != "nt"))
            try:
                self._runner(argv, self.command_timeout_seconds)
            except Exception as exc:
                raise IngestorError(
                    f"按需启动运行时失败: {exc}",
                    error_code="runtime_start_failed",
                    retryable=True,
                ) from exc
            self._active = True

    def mark_activity(self) -> None:
        with self._lock:
            self._cancel_timer_locked()
            if not (self._active and self.stop_cmd and self.idle_stop_seconds > 0):
                return
            timer = threading.Timer(self.idle_stop_seconds, self._on_idle_timeout)
            timer.daemon = True
            timer.start()
            self._timer = timer

    def stop_now(self, *, raise_on_error: bool = True) -> None:
        with self._lock:
            self._cancel_timer_locked()
            if not self._active or not self.stop_cmd:
                self._active = False
                return
            if self._on_before_stop is not None:
                with contextlib.suppress(Exception):
                    self._on_before_stop()
            argv = shlex.split(self.stop_cmd, posix=(os.name != "nt"))
            try:
                self._runner(argv, self.command_timeout_seconds)
            except Exception as exc:
                if raise_on_error:
                    raise IngestorError(
                        f"按需停止运行时失败: {exc}",
                        error_code="runtime_stop_failed",
                        retryable=True,
                    ) from exc
            finally:
                self._active = False

    def close(self) -> None:
        with self._lock:
            self._cancel_timer_locked()
            if self.stop_on_close and self._active and self.stop_cmd:
                self.stop_now(raise_on_error=False)

    def _on_idle_timeout(self) -> None:
        if self._android_lock is not None:
            if not self._android_lock.acquire(blocking=False):
                return
            try:
                with contextlib.suppress(Exception):
                    self.stop_now(raise_on_error=False)
            finally:
                self._android_lock.release()
            return
        with contextlib.suppress(Exception):
            self.stop_now(raise_on_error=False)

    def _cancel_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
