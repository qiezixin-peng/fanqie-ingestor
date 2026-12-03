from __future__ import annotations

import contextlib
import os
import re
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass


class AdbError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class AndroidPackageInfo:
    version_name: str
    version_code: str


class AdbClient:
    """Thin ADB command wrapper with mDNS disabled for stable cross-platform execution."""

    def __init__(
        self,
        executable: str = "adb",
        serial: str | None = None,
        timeout_seconds: float = 20.0,
    ) -> None:
        self.executable = executable
        self.serial = serial
        self.timeout_seconds = timeout_seconds

    def run(self, arguments: Sequence[str], *, timeout_seconds: float | None = None) -> str:
        return self._run(arguments, timeout_seconds=timeout_seconds)

    def _run(
        self,
        arguments: Sequence[str],
        *,
        timeout_seconds: float | None = None,
        accepted_return_codes: tuple[int, ...] = (0,),
        include_stderr: bool = False,
    ) -> str:
        command = [self.executable]
        if self.serial:
            command.extend(("-s", self.serial))
        command.extend(arguments)
        env = dict(os.environ)
        env.setdefault("ADB_MDNS", "0")
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=timeout_seconds or self.timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AdbError(f"ADB 命令执行失败: {exc}") from exc
        if completed.returncode not in accepted_return_codes:
            detail = completed.stderr.strip() or completed.stdout.strip()
            raise AdbError(f"ADB 返回非零状态码 {completed.returncode}: {detail[:500]}")
        if include_stderr and completed.stderr:
            return "\n".join(part for part in (completed.stdout, completed.stderr) if part)
        return completed.stdout

    def start_app(self, package_name: str, activity_name: str) -> bool:
        pid = self._run(
            ("shell", "pidof", package_name),
            accepted_return_codes=(0, 1),
        ).strip()
        if pid:
            return False
        self.run(
            ("shell", "am", "start", "-n", f"{package_name}/{activity_name}"),
            timeout_seconds=max(45.0, self.timeout_seconds),
        )
        return True

    def device_state(self) -> str:
        return self.run(("get-state",), timeout_seconds=5).strip()

    def package_info(self, package_name: str) -> AndroidPackageInfo | None:
        if not self.run(("shell", "pm", "path", package_name), timeout_seconds=5).strip():
            return None
        output = self.run(("shell", "dumpsys", "package", package_name), timeout_seconds=5)
        version_name = re.search(r"^\s*versionName=(\S+)\s*$", output, re.MULTILINE)
        version_code = re.search(r"^\s*versionCode=(\d+)\b", output, re.MULTILINE)
        if version_name is None or version_code is None:
            raise AdbError("无法解析 Android 应用版本号")
        return AndroidPackageInfo(version_name.group(1), version_code.group(1))

    def process_id(self, package_name: str) -> int | None:
        output = self._run(
            ("shell", "pidof", package_name),
            timeout_seconds=5,
            accepted_return_codes=(0, 1),
        ).strip()
        if not output:
            return None
        first = output.split()[0]
        if not first.isdecimal():
            raise AdbError(f"无法解析 Android 进程 ID: {output[:100]}")
        return int(first)

    def tap(self, x: int, y: int) -> None:
        self.run(("shell", "input", "tap", str(x), str(y)))

    def open_uri(self, uri: str, package_name: str) -> None:
        remote_shell_uri = uri.replace("&", r"\&")
        self.run(
            (
                "shell",
                "am",
                "start",
                "-W",
                "-a",
                "android.intent.action.VIEW",
                "-d",
                remote_shell_uri,
                package_name,
            ),
            timeout_seconds=max(30.0, self.timeout_seconds),
        )

    def press(self, keycode: int) -> None:
        self.run(("shell", "input", "keyevent", str(keycode)))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, *, duration_ms: int = 300) -> None:
        self.run(
            ("shell", "input", "swipe", str(x1), str(y1), str(x2), str(y2), str(duration_ms))
        )

    def disable_animations(self) -> None:
        for key in (
            "window_animation_scale",
            "transition_animation_scale",
            "animator_duration_scale",
        ):
            with contextlib.suppress(AdbError):
                self._run(
                    ("shell", "settings", "put", "global", key, "0"),
                    timeout_seconds=5.0,
                    accepted_return_codes=(0, 1),
                )

    def focused_window(self) -> str:
        for attempt in range(2):
            try:
                output = self._run(
                    ("shell", "dumpsys", "window"),
                    timeout_seconds=12.0,
                    accepted_return_codes=(0, 1),
                )
                return "\n".join(
                    line
                    for line in output.splitlines()
                    if "mCurrentFocus" in line or "mFocusedApp" in line
                )
            except AdbError:
                if attempt >= 1:
                    raise
                time.sleep(0.3)
        return ""

    def dumpsys_activity(self, component: str | None = None) -> str:
        target = component.strip() if component and component.strip() else "top"
        return self._run(
            ("shell", "dumpsys", "activity", target),
            timeout_seconds=15.0,
            accepted_return_codes=(0, 1),
        )

    def _read_dumped_xml(self, remote_path: str) -> str:
        for attempt in range(2):
            try:
                return self._run(
                    ("shell", "cat", remote_path),
                    timeout_seconds=15.0,
                    accepted_return_codes=(0, 1),
                )
            except AdbError:
                if attempt >= 1:
                    raise
                time.sleep(0.3)
        return ""

    def dump_ui_xml(
        self,
        *,
        remote_path: str = "/sdcard/fq_ingestor_ui.xml",
        retries: int = 2,
    ) -> str:
        if not re.fullmatch(r"/sdcard/[A-Za-z0-9._/-]+", remote_path):
            raise AdbError(f"无效的 UI dump 路径: {remote_path}")
        last_output = ""
        try:
            for attempt in range(retries + 1):
                with contextlib.suppress(AdbError):
                    self._run(
                        ("shell", "rm", "-f", remote_path),
                        timeout_seconds=5.0,
                        accepted_return_codes=(0, 1),
                    )
                output = self._run(
                    ("shell", "uiautomator", "dump", "--compressed", remote_path),
                    timeout_seconds=20.0,
                    accepted_return_codes=(0, 1, 134, 135, 139, 255),
                    include_stderr=True,
                )
                last_output = output.strip()
                if "ERROR:" not in output and (
                    "UI hierchary dumped to:" in output or ".xml" in output
                ):
                    try:
                        xml_text = self._read_dumped_xml(remote_path)
                    except AdbError as exc:
                        last_output = str(exc)
                        if attempt >= retries:
                            raise
                    else:
                        if "</hierarchy>" in xml_text:
                            return xml_text
                if attempt < retries:
                    lowered = last_output.lower()
                    if "could not get idle state" in lowered:
                        with contextlib.suppress(AdbError):
                            self.press(127)
                        self.disable_animations()
                        time.sleep(0.3)
                    elif "null root node" in lowered:
                        time.sleep(1.0)
                    else:
                        time.sleep(0.3)
        finally:
            with contextlib.suppress(AdbError):
                self._run(
                    ("shell", "rm", "-f", remote_path),
                    timeout_seconds=5.0,
                    accepted_return_codes=(0, 1),
                )
        raise AdbError(f"uiautomator dump 失败: {last_output[:300]}")

    def display_size(self) -> tuple[int, int]:
        output = self.run(("shell", "wm", "size"))
        matches = re.findall(r"(\d+)x(\d+)", output)
        if not matches:
            raise AdbError(f"无法解析 Android 屏幕尺寸: {output[:200]}")
        width, height = matches[-1]
        return int(width), int(height)

    def force_stop(self, package_name: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.]+", package_name):
            raise AdbError(f"无效的包名: {package_name}")
        self._run(
            ("shell", "am", "force-stop", package_name),
            timeout_seconds=10.0,
            accepted_return_codes=(0, 1),
        )

    def clear_app_cache(self, package_name: str) -> None:
        """Delete only disposable cache folders while preserving prefs/databases."""
        if not re.fullmatch(r"[A-Za-z0-9_.]+", package_name):
            raise AdbError(f"无效的包名: {package_name}")
        cmd = (
            f"rm -rf /sdcard/Android/data/{package_name}/cache/* 2>/dev/null || true; "
            f"su 0 sh -c 'rm -rf /data/data/{package_name}/cache/* 2>/dev/null || true' "
            f"2>/dev/null || rm -rf /data/data/{package_name}/cache/* 2>/dev/null || true"
        )
        self._run(("shell", "sh", "-c", cmd), timeout_seconds=10.0, accepted_return_codes=(0, 1))
