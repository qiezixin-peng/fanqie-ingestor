from __future__ import annotations

import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import httpx
import pytest

from fanqie_ingestor.android.adb import AdbClient, AdbError
from fanqie_ingestor.android.share_locator import (
    ShareLinkAndroidLocator,
    resolve_share_url_to_book_id,
)
from fanqie_ingestor.android.share_recovery import (
    dismiss_foreign_overlay,
    ensure_app_running,
    is_app_error_dialog,
    is_foreign_window,
)
from fanqie_ingestor.android.ui_xml import (
    detect_search_ui_error,
    extract_share_hint,
    extract_share_url,
    find_node_by_id_suffix,
    find_player_share_target,
    find_song_node,
    parse_dumpsys_view_hierarchy,
    parse_ui_nodes,
)
from fanqie_ingestor.cli import run_doctor
from fanqie_ingestor.config import AndroidConfig, IngestorConfig
from fanqie_ingestor.engine import FanqieIngestor
from fanqie_ingestor.links import extract_book_id
from fanqie_ingestor.models import IngestorError, SongQuery


def _xml_doc(*nodes: tuple[str, str, str, str, str]) -> str:
    root = ET.Element("hierarchy", rotation="0")
    for text, desc, res_id, cls_name, bounds in nodes:
        ET.SubElement(
            root,
            "node",
            text=text,
            attrib={
                "content-desc": desc,
                "resource-id": res_id,
                "class": cls_name,
                "bounds": bounds,
                "clickable": "true",
                "selected": "false",
                "focused": "false",
            },
        )
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")


class _FakeShareAdb:
    def __init__(self, xml_sequence: list[str], *, focused_window: str = "") -> None:
        self._xml_sequence = list(xml_sequence)
        self._focused_window = focused_window
        self.opened_uris: list[str] = []
        self.taps: list[tuple[int, int]] = []
        self.swipes: list[tuple[int, int, int, int]] = []
        self.pressed: list[int] = []
        self.cache_cleared: list[str] = []

    def start_app(self, _pkg: str, _act: str) -> bool:
        return False

    def display_size(self) -> tuple[int, int]:
        return (720, 1280)

    def open_uri(self, uri: str, _pkg: str) -> None:
        self.opened_uris.append(uri)

    def tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, *, duration_ms: int = 300) -> None:
        self.swipes.append((x1, y1, x2, y2))

    def press(self, code: int) -> None:
        self.pressed.append(code)

    def focused_window(self) -> str:
        return self._focused_window

    def dump_ui_xml(
        self, *, remote_path: str = "/sdcard/fq_ingestor_ui.xml", retries: int = 2
    ) -> str:
        if self._xml_sequence:
            return self._xml_sequence.pop(0)
        return _xml_doc()

    def clear_app_cache(self, package_name: str) -> None:
        self.cache_cleared.append(package_name)


def _share_config(
    *, search_results_seconds: float = 0.05, app_restart_every: int = 40
) -> AndroidConfig:
    return AndroidConfig(
        extract_mode="share_link",
        app_start_seconds=0.01,
        search_results_seconds=search_results_seconds,
        fallback_search_seconds=0.05,
        result_open_seconds=0.01,
        share_timeout_seconds=1.0,
        poll_interval_seconds=0.01,
        cache_clean_every=0,
        app_restart_every=app_restart_every,
    )


def test_parse_ui_nodes_and_song_ranking() -> None:
    assert parse_ui_nodes("not-xml") == []
    xml = "UI hierchary dumped to: /sdcard/ui.xml\n" + _xml_doc(
        (
            "底线 桃之幺幺",
            "",
            "com.xs.fm.lite:id/fp3",
            "android.widget.EditText",
            "[152,88][564,160]",
        ),
        ("底线", "", "", "android.widget.TextView", "[100,220][300,260]"),
        ("8.8分", "", "", "android.widget.TextView", "[100,270][180,300]"),
        ("阅读", "", "", "android.widget.TextView", "[190,270][260,300]"),
        ("底线", "", "", "android.widget.TextView", "[100,420][300,460]"),
        ("桃之幺幺 · 热度9.9万", "", "", "android.widget.TextView", "[100,470][420,505]"),
        ("底线", "", "", "android.widget.TextView", "[100,1150][300,1190]"),
        ("桃之幺幺 · 播放中", "", "", "android.widget.TextView", "[100,1195][400,1230]"),
    )
    nodes = parse_ui_nodes(xml)
    assert find_song_node(nodes, "底线", "桃之幺幺", display_size=(720, 1280)) == (200, 440)
    book_only = parse_ui_nodes(
        _xml_doc(
            ("底线", "", "", "android.widget.TextView", "[100,220][300,260]"),
            ("9.1分", "", "", "android.widget.TextView", "[100,270][180,300]"),
            ("完结", "", "", "android.widget.TextView", "[190,270][260,300]"),
        )
    )
    assert find_song_node(book_only, "底线", "桃之幺幺", display_size=(720, 1280)) is None


def test_detect_search_ui_error_ignores_edittext() -> None:
    edit_only = parse_ui_nodes(
        _xml_doc(
            ("加载失败 测试", "", "", "android.widget.EditText", "[100,200][500,260]"),
        )
    )
    assert detect_search_ui_error(edit_only, display_size=(720, 1280)) is None

    net_err = parse_ui_nodes(
        _xml_doc(
            ("网络出错，请确认网络后重试", "", "", "android.widget.TextView", "[152,764][568,812]"),
        )
    )
    detected = detect_search_ui_error(net_err, display_size=(720, 1280))
    assert detected is not None
    assert detected[0] == "search_network_error" and detected[2] is True

    captcha = parse_ui_nodes(
        _xml_doc(
            ("请完成验证后继续", "", "", "android.widget.TextView", "[152,764][568,812]"),
        )
    )
    ver_detected = detect_search_ui_error(captcha, display_size=(720, 1280))
    assert ver_detected is not None
    assert ver_detected[0] == "search_verification_required" and ver_detected[2] is False


def test_share_clipboard_parsing_and_redirect_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clip = (
        "【音乐《别怕我伤心（DJ烟嗓版）》—烟嗓青叔】点击链接免费听👉"
        "https://m.novelfm.com/s/et2kDoM5-og/ €cff9i€d8ASb9€ 复制此条消息"
    )
    assert extract_share_url(clip) == "https://m.novelfm.com/s/et2kDoM5-og/"
    assert extract_share_hint(clip) == ("别怕我伤心（DJ烟嗓版）", "烟嗓青叔")
    target = "https://m.changdunovel.com/ug-lite-ssr/pages/music-share?book_id=7709337678893812761&app_id=8661"
    assert extract_book_id(target) == "7709337678893812761"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "m.novelfm.com" and request.method == "HEAD":
            return httpx.Response(405)
        if request.url.host == "m.novelfm.com" and request.method == "GET":
            return httpx.Response(302, headers={"Location": target})
        return httpx.Response(404)

    real_client = httpx.Client
    monkeypatch.setattr(
        "fanqie_ingestor.android.share_locator.httpx.Client",
        lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(handler)),
    )
    resolved_id = resolve_share_url_to_book_id("https://m.novelfm.com/s/et2kDoM5-og/")
    assert resolved_id == "7709337678893812761"

    with pytest.raises(IngestorError) as bad_host:
        resolve_share_url_to_book_id("https://evil.example.com/s/abc")
    assert bad_host.value.error_code == "share_link_resolve_failed"
    assert bad_host.value.retryable is False


def test_share_locator_happy_path_and_fallback() -> None:
    search_ok = _xml_doc(
        ("底线", "", "", "android.widget.TextView", "[100,260][300,300]"),
        ("桃之幺幺 · 热度8.2万", "", "", "android.widget.TextView", "[100,310][420,340]"),
    )
    player_ui = _xml_doc(
        ("分享", "分享", "", "android.widget.TextView", "[250,920][330,990]"),
    )
    sheet_page1 = _xml_doc(
        ("微信", "", "", "android.widget.TextView", "[40,960][160,1040]"),
        ("朋友圈", "", "", "android.widget.TextView", "[200,960][320,1040]"),
    )
    sheet_page2 = _xml_doc(
        ("复制链接", "", "", "android.widget.TextView", "[420,960][560,1040]"),
    )
    pasted_ui = _xml_doc(
        (
            "【音乐《底线》—桃之幺幺】👉https://m.novelfm.com/s/xyz123/",
            "",
            "com.xs.fm.lite:id/fp3",
            "android.widget.EditText",
            "[152,88][564,160]",
        ),
    )
    adb = _FakeShareAdb([search_ok, player_ui, sheet_page1, sheet_page2, pasted_ui])
    locator = ShareLinkAndroidLocator(
        _share_config(),
        adb=adb,  # type: ignore[arg-type]
        resolve_url=lambda _url: "7709337678893812761",
        sleep=lambda _secs: None,
    )
    cands = locator.locate(SongQuery(title="底线", artist="桃之幺幺"))
    assert len(cands) == 1
    assert cands[0].book_id == "7709337678893812761"
    assert cands[0].source == "android_share_link"
    assert adb.taps[0] == (200, 280)
    assert len(adb.swipes) == 1
    assert (490, 1000) in adb.taps
    assert 279 in adb.pressed

    # Parenthetical fallback with virtual clock so primary poll exits cleanly
    now = 0.0

    def fake_clock() -> float:
        return now

    def fake_sleep(secs: float) -> None:
        nonlocal now
        now += secs

    mini_ui = _xml_doc(
        ("迷你播放栏", "", "com.xs.fm.lite:id/bwy", "android.view.ViewGroup", "[32,1088][688,1184]")
    )
    fallback_adb = _FakeShareAdb(
        [_xml_doc(), search_ok, mini_ui, player_ui, sheet_page2, pasted_ui],
        focused_window="mCurrentFocus=Window{SearchActivity}",
    )
    locator_fb = ShareLinkAndroidLocator(
        _share_config(search_results_seconds=0.05),
        adb=fallback_adb,  # type: ignore[arg-type]
        resolve_url=lambda _url: "7709337678893812761",
        sleep=fake_sleep,
        clock=fake_clock,
    )
    fb_cands = locator_fb.locate(SongQuery(title="底线 (Live)", artist="桃之幺幺"))
    assert fb_cands[0].evidence["method"] == "fallback-stripped-search"
    expected_cue = "search_cue=%E5%BA%95%E7%BA%BF%20%E6%A1%83%E4%B9%8B%E5%B9%BA%E5%B9%BA"
    assert any(expected_cue in u for u in fallback_adb.opened_uris)


def test_share_locator_errors_config_and_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    net_xml = _xml_doc(
        ("网络出错，请确认网络后重试", "", "", "android.widget.TextView", "[152,764][568,812]"),
    )
    t = 0.0

    def fake_clock() -> float:
        nonlocal t
        t += 1.2
        return t

    err_locator = ShareLinkAndroidLocator(
        _share_config(search_results_seconds=5.0),
        adb=_FakeShareAdb([net_xml, net_xml]),  # type: ignore[arg-type]
        sleep=lambda _secs: None,
        clock=fake_clock,
    )
    with pytest.raises(IngestorError) as net_exc:
        err_locator.locate(SongQuery(title="歌1", artist="人1"))
    assert net_exc.value.error_code == "search_network_error"

    ver_xml = _xml_doc(
        ("安全验证", "", "", "android.widget.TextView", "[152,764][568,812]"),
    )
    ver_locator = ShareLinkAndroidLocator(
        _share_config(search_results_seconds=5.0),
        adb=_FakeShareAdb([ver_xml]),  # type: ignore[arg-type]
        sleep=lambda _secs: None,
    )
    with pytest.raises(IngestorError) as ver_exc:
        ver_locator.locate(SongQuery(title="歌1", artist="人1"))
    assert ver_exc.value.error_code == "search_verification_required"
    assert ver_exc.value.retryable is False

    monkeypatch.setenv("FANQIE_INGEST_DB_PATH", str(tmp_path / "doc.sqlite3"))
    monkeypatch.setenv("FANQIE_INGEST_LOCATOR_MODE", "local_android")
    monkeypatch.setenv("FANQIE_ANDROID_EXTRACT_MODE", "share_link")
    cfg = IngestorConfig.from_env()
    assert cfg.android.extract_mode == "share_link"
    with FanqieIngestor(cfg) as ing:
        assert isinstance(ing.locator, ShareLinkAndroidLocator)

    monkeypatch.setattr(
        "fanqie_ingestor.cli.AdbClient.device_state", lambda _self: "device"
    )
    checks: list[dict[str, Any]] = run_doctor(cfg)
    codes = {c["code"] for c in checks}
    assert "extract_mode" in codes
    assert "adb_device" in codes
    assert "frida_python" not in codes
    assert "frida_device" not in codes

    monkeypatch.setenv("FANQIE_ANDROID_EXTRACT_MODE", "invalid_mode")
    with pytest.raises(ValueError, match="不支持的 Android 提取模式"):
        IngestorConfig.from_env()


def test_share_locator_audio_play_single_activity_regression() -> None:
    search_ok = _xml_doc(
        ("底线", "", "", "android.widget.TextView", "[100,260][300,300]"),
        ("桃之幺幺 · 热度8.2万", "", "", "android.widget.TextView", "[100,310][420,340]"),
    )
    mini_bar = _xml_doc(
        ("迷你栏", "", "com.xs.fm.lite:id/bwy", "android.view.ViewGroup", "[32,1088][688,1184]")
    )
    player_single = _xml_doc(
        ("", "", "", "android.view.ViewGroup", "[20,888][108,952]"),
        ("", "", "", "android.view.ViewGroup", "[132,888][220,952]"),
        ("", "", "", "android.view.ViewGroup", "[244,888][332,952]"),
        ("", "", "com.xs.fm.lite:id/g43", "android.view.ViewGroup", "[467,888][628,952]"),
        ("喜欢", "", "com.xs.fm.lite:id/g4a", "android.widget.TextView", "[560,900][610,940]"),
        ("", "", "com.xs.fm.lite:id/d67", "android.widget.ImageView", "[652,896][700,944]"),
    )
    sheet_copy = _xml_doc(
        (
            "复制链接",
            "",
            "com.xs.fm.lite:id/h4h",
            "android.widget.TextView",
            "[551,1000][647,1035]",
        ),
    )
    pasted = _xml_doc(
        (
            "【音乐《底线》—桃之幺幺】👉https://m.novelfm.com/s/XUjcCinULcY/",
            "",
            "com.xs.fm.lite:id/fp3",
            "android.widget.EditText",
            "[152,88][564,160]",
        ),
    )

    class _SplitFocusAdb(_FakeShareAdb):
        def focused_window(self) -> str:
            return "mCurrentFocus=Window{SearchActivity}" if len(self.taps) < 2 else ""

    adb = _SplitFocusAdb([search_ok, mini_bar, player_single, sheet_copy, pasted])
    locator = ShareLinkAndroidLocator(
        _share_config(),
        adb=adb,  # type: ignore[arg-type]
        resolve_url=lambda _url: "7709337678893812761",
        sleep=lambda _secs: None,
    )
    cands = locator.locate(SongQuery(title="底线", artist="桃之幺幺"))
    assert len(cands) == 1
    assert cands[0].book_id == "7709337678893812761"
    assert adb.taps[0] == (200, 280)
    assert adb.taps[1] == (360, 1136)
    assert adb.taps[2] == (288, 920)
    assert adb.taps[3] == (599, 1017)


def test_adb_dump_ui_xml_accepts_teardown_signal_and_rejects_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    xml_ok = _xml_doc(("底线", "", "", "android.widget.TextView", "[10,20][50,60]"))
    cat_payloads = [xml_ok, "<?xml version='1.0'?><hierarchy><node "]

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "dump" in cmd:
            return subprocess.CompletedProcess(
                cmd, 139, stdout="UI hierchary dumped to: /sdcard/fq_ingestor_ui.xml\n", stderr=""
            )
        if "cat" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=cat_payloads.pop(0), stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("fanqie_ingestor.android.adb.subprocess.run", fake_run)
    monkeypatch.setattr("fanqie_ingestor.android.adb.time.sleep", lambda _s: None)
    client = AdbClient("adb", "127.0.0.1:16384")
    assert "</hierarchy>" in client.dump_ui_xml(retries=0)
    with pytest.raises(AdbError, match="uiautomator dump 失败"):
        client.dump_ui_xml(retries=0)


def test_parse_dumpsys_view_hierarchy_and_mumu_share_locator() -> None:
    dumpsys_sample = "\n".join(
        [
            "  TASK 21 id=21 userId=0",
            "    ACTIVITY com.xs.fm.lite/.AudioPlaySingleActivity 123 pid=1981",
            "      View Hierarchy:",
            "        DecorView{1 V.E...... R....... 0,0-900,1600}",
            "          LinearLayout{2 V.E...... ........ 0,0-900,1600}",
            "            MusicPlayerMenuAndSubscribeView{3 V.E...... ........ "
            "0,1378-900,1426 #7f101798 app:id/edj}",
            "              PlayerMenuView{4 V.E...... ........ 15,0-249,48 #7f10179b app:id/edm}",
            "                PlayerMenuItemView{5 VFE...C.. ........ 0,0-66,48}",
            "                PlayerMenuItemView{6 VFE...C.. ........ 84,0-150,48}",
            "                PlayerMenuItemView{7 VFE...C.. ........ 168,0-234,48}",
            "              ConstraintLayout{8 VFE...C.. ........ "
            "714,0-831,48 #7f1024fb app:id/g43}",
            "              ScaleImageView{9 VFED..C.. ........ 849,6-885,42 #7f10153d app:id/d67}",
            "            PlayerControllerView{a V.E...... ........ "
            "0,1501-900,1576 #7f101ee1 app:id/eye}",
            "              ScaleImageView{b VFED..C.. ........ 413,0-488,75 #7f101e98 app:id/ewx}",
            "            FrameLayout{c G.E...... ........ 0,1000-900,1200 #7f109999 app:id/hidden}",
            "              View{d VFE...C.. ........ "
            "100,100-200,200 #7f10999a app:id/inside_hidden}",
            "            PlayerMenuItemView{e VFE...C.. ........ 183,2978-249,3026}",
            "      Looper (main, tid 2)",
        ]
    )
    parsed = parse_dumpsys_view_hierarchy(dumpsys_sample)
    assert find_node_by_id_suffix(parsed, ":id/inside_hidden") is None
    assert find_player_share_target(parsed, (900, 1600), attempt=0) == (216, 1402)
    ewx = find_node_by_id_suffix(parsed, ":id/ewx", display_size=(900, 1600))
    assert ewx is not None and (ewx.cx, ewx.cy) == (450, 1538)

    search_ok = _xml_doc(
        ("底线", "", "", "android.widget.TextView", "[120,289][174,328]"),
        ("桃之幺幺", "", "", "android.widget.TextView", "[120,334][204,366]"),
        ("3.5万热度", "", "", "android.widget.TextView", "[276,334][369,366]"),
    )
    sheet_copy = _xml_doc(
        ("复制链接", "", "com.xs.fm.lite:id/h4h", "android.widget.TextView", "[551,1000][647,1035]")
    )
    pasted = _xml_doc(
        (
            "【音乐《底线》—桃之幺幺】👉https://m.novelfm.com/s/XUjcCinULcY/",
            "",
            "com.xs.fm.lite:id/fp3",
            "android.widget.EditText",
            "[114,66][783,120]",
        ),
    )

    class _DumpsysAdb(_FakeShareAdb):
        def __init__(self) -> None:
            super().__init__([search_ok, sheet_copy, pasted])
            self.dumpsys_calls: list[str | None] = []

        def display_size(self) -> tuple[int, int]:
            return (900, 1600)

        def focused_window(self) -> str:
            return (
                "mCurrentFocus=Window{784 u0 com.xs.fm.lite/"
                "com.dragon.read.reader.speech.page.AudioPlaySingleActivity}"
            )

        def dumpsys_activity(self, component: str | None = None) -> str:
            self.dumpsys_calls.append(component)
            return dumpsys_sample

        def dump_ui_xml(
            self, *, remote_path: str = "/sdcard/fq_ingestor_ui.xml", retries: int = 2
        ) -> str:
            return self._xml_sequence.pop(0)

    adb = _DumpsysAdb()
    locator = ShareLinkAndroidLocator(
        _share_config(),
        adb=adb,  # type: ignore[arg-type]
        resolve_url=lambda _url: "7709337678893812761",
        sleep=lambda _secs: None,
    )
    cands = locator.locate(SongQuery(title="底线", artist="桃之幺幺"))
    assert len(cands) == 1
    assert cands[0].book_id == "7709337678893812761"
    expected_comp = (
        "com.xs.fm.lite/com.dragon.read.reader.speech.page.AudioPlaySingleActivity"
    )
    assert adb.dumpsys_calls == [expected_comp]
    assert adb.taps[:4] == [(147, 308), (450, 1538), (216, 1402), (599, 1017)]


def test_share_link_and_adb_transient_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    target = "https://m.changdunovel.com/ug-lite-ssr/pages/music-share?book_id=7709337678893812761"
    attempts = 0

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(302, headers={"Location": target})

    real_client = httpx.Client
    monkeypatch.setattr(
        "fanqie_ingestor.android.share_locator.httpx.Client",
        lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(flaky_handler)),
    )
    monkeypatch.setattr("fanqie_ingestor.android.share_locator.time.sleep", lambda _s: None)
    resolved = resolve_share_url_to_book_id("https://m.novelfm.com/s/retry123/")
    assert resolved == "7709337678893812761"
    assert attempts == 2

    xml_ok = _xml_doc(("底线", "", "", "android.widget.TextView", "[10,20][50,60]"))
    focus_calls = 0
    cat_calls = 0

    def fake_adb_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal focus_calls, cat_calls
        if "window" in cmd:
            focus_calls += 1
            if focus_calls == 1:
                raise subprocess.TimeoutExpired(cmd, 12.0)
            return subprocess.CompletedProcess(
                cmd, 0, stdout="  mCurrentFocus=Window{1 u0 SearchActivity}\n", stderr=""
            )
        if "dump" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="UI hierchary dumped to: /sdcard/fq_ingestor_ui.xml\n", stderr=""
            )
        if "cat" in cmd:
            cat_calls += 1
            if cat_calls == 1:
                raise subprocess.TimeoutExpired(cmd, 15.0)
            return subprocess.CompletedProcess(cmd, 0, stdout=xml_ok, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("fanqie_ingestor.android.adb.subprocess.run", fake_adb_run)
    monkeypatch.setattr("fanqie_ingestor.android.adb.time.sleep", lambda _s: None)
    client = AdbClient("adb", "emulator-5554")
    assert "SearchActivity" in client.focused_window()
    assert focus_calls == 2
    assert "</hierarchy>" in client.dump_ui_xml(retries=0)
    assert cat_calls == 2


def test_share_locator_disables_animations_and_recovers_from_player_error() -> None:
    class _RecoveryAdb(_FakeShareAdb):
        def __init__(self) -> None:
            super().__init__([])
            self.animations_disabled = 0

        def disable_animations(self) -> None:
            self.animations_disabled += 1

        def focused_window(self) -> str:
            return (
                "mCurrentFocus=Window{9 u0 com.xs.fm.lite/"
                "com.dragon.read.reader.speech.page.AudioPlaySingleActivity}"
            )

        def dump_ui_xml(
            self, *, remote_path: str = "/sdcard/fq_ingestor_ui.xml", retries: int = 2
        ) -> str:
            raise AdbError("uiautomator dump 失败: ERROR: could not get idle state.")

    adb = _RecoveryAdb()
    locator = ShareLinkAndroidLocator(
        _share_config(),
        adb=adb,  # type: ignore[arg-type]
        sleep=lambda _s: None,
    )
    with pytest.raises(IngestorError, match="could not get idle state"):
        locator.locate(SongQuery(title="底线", artist="桃之幺幺"))
    assert adb.animations_disabled == 1
    assert adb.pressed == [127, 4]


def test_find_player_share_target_avoids_c9a_widget_button_on_1080x2400() -> None:
    dumpsys_avd = "\n".join(
        [
            "  TASK 8 id=8 userId=0",
            "    ACTIVITY com.xs.fm.lite/.AudioPlaySingleActivity 123 pid=4833",
            "      View Hierarchy:",
            "        DecorView{1 V.E...... R....... 0,0-1080,2400}",
            "          MusicPlayerMenuAndSubscribeView{2 V.E...... ........ "
            "0,1917-1080,2001 #7f101798 app:id/edj}",
            "            PlayerMenuView{3 V.E...... ........ 26,0-511,84 #7f10179b app:id/edm}",
            "              PlayerMenuItemView{4 VFE...C.. ........ 0,0-116,84}",
            "              PlayerMenuItemView{5 VFE...C.. ........ 185,0-301,84}",
            "              PlayerMenuItemView{6 VFE...C.. ........ 369,0-485,84}",
            "            AppCompatImageView{7 VFE...C.. ........ "
            "696,0-780,84 #7f101234 app:id/c9a}",
            "            ConstraintLayout{8 VFE...C.. ........ 812,0-1028,84 #7f1024fb app:id/g43}",
            "      Looper (main, tid 2)",
        ]
    )
    assert find_player_share_target(
        parse_dumpsys_view_hierarchy(dumpsys_avd), (1080, 2400), attempt=0
    ) == (453, 1959)

    xml_avd = parse_ui_nodes(
        _xml_doc(
            ("", "", "", "android.view.ViewGroup", "[26,1917][142,2001]"),
            ("", "", "", "android.view.ViewGroup", "[211,1917][327,2001]"),
            ("", "", "", "android.view.ViewGroup", "[395,1917][511,2001]"),
            ("", "", "com.xs.fm.lite:id/c9a", "android.widget.ImageView", "[696,1917][780,2001]"),
            ("", "", "com.xs.fm.lite:id/g43", "android.view.ViewGroup", "[812,1917][1028,2001]"),
        )
    )
    assert find_player_share_target(xml_avd, (1080, 2400), attempt=0) == (453, 1959)


def test_adb_dump_ui_xml_accepts_255_and_force_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    xml_ok = _xml_doc(("底线", "", "", "android.widget.TextView", "[10,20][50,60]"))
    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        if "dump" in cmd:
            return subprocess.CompletedProcess(
                cmd, 255, stdout="UI hierchary dumped to: /sdcard/fq_ingestor_ui.xml\n", stderr=""
            )
        if "cat" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=xml_ok, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("fanqie_ingestor.android.adb.subprocess.run", fake_run)
    monkeypatch.setattr("fanqie_ingestor.android.adb.time.sleep", lambda _s: None)
    client = AdbClient("adb", "emulator-5554")
    assert "</hierarchy>" in client.dump_ui_xml(retries=0)
    client.force_stop("com.xs.fm.lite")
    assert any(cmd[-3:] == ["am", "force-stop", "com.xs.fm.lite"] for cmd in seen_cmds)
    with pytest.raises(AdbError, match="无效的包名"):
        client.force_stop("bad pkg")


def test_open_share_sheet_recovers_from_foreign_launcher_overlay() -> None:
    search_ok = _xml_doc(
        ("底线", "", "", "android.widget.TextView", "[100,260][300,300]"),
        ("桃之幺幺 · 热度8.2万", "", "", "android.widget.TextView", "[100,310][420,340]"),
    )
    player_single = _xml_doc(
        ("", "", "", "android.view.ViewGroup", "[20,888][108,952]"),
        ("", "", "", "android.view.ViewGroup", "[244,888][332,952]"),
        ("", "", "com.xs.fm.lite:id/g43", "android.view.ViewGroup", "[467,888][628,952]"),
    )
    sheet_copy = _xml_doc(("复制链接", "", "", "android.widget.TextView", "[551,1000][647,1035]"))
    pasted = _xml_doc(
        (
            "【音乐《底线》—桃之幺幺】👉https://m.novelfm.com/s/XUjcCinULcY/",
            "", "com.xs.fm.lite:id/fp3", "android.widget.EditText", "[152,88][564,160]",
        ),
    )

    class _OverlayPlayerAdb(_FakeShareAdb):
        def __init__(self) -> None:
            super().__init__([search_ok, player_single, sheet_copy, pasted])
            self.overlay = False

        def tap(self, x: int, y: int) -> None:
            super().tap(x, y)
            if len(self.taps) == 1:
                self.overlay = True

        def press(self, code: int) -> None:
            super().press(code)
            if code == 4:
                self.overlay = False

        def focused_window(self) -> str:
            if self.overlay:
                return (
                    "mCurrentFocus=Window{b10 u0 com.google.android.apps.nexuslauncher/"
                    "com.android.launcher3.dragndrop.AddItemActivity}"
                )
            return "mCurrentFocus=Window{e3 u0 com.xs.fm.lite/.AudioPlaySingleActivity}"

    adb = _OverlayPlayerAdb()
    locator = ShareLinkAndroidLocator(
        _share_config(), adb=adb,  # type: ignore[arg-type]
        resolve_url=lambda _u: "7709337678893812761", sleep=lambda _s: None,
    )
    cands = locator.locate(SongQuery(title="底线", artist="桃之幺幺"))
    assert len(cands) == 1 and cands[0].book_id == "7709337678893812761"
    assert adb.overlay is False and 4 in adb.pressed


def test_search_overlay_retry_consecutive_not_found_and_restart() -> None:
    overlay_xml = _xml_doc(("Cancel", "", "", "android.widget.Button", "[372,1100][603,1200]"))
    search_ok = _xml_doc(
        ("底线", "", "", "android.widget.TextView", "[100,260][300,300]"),
        ("桃之幺幺 · 热度8.2万", "", "", "android.widget.TextView", "[100,310][420,340]"),
    )
    player_ui = _xml_doc(("分享", "", "", "android.widget.TextView", "[250,920][330,990]"))
    sheet_copy = _xml_doc(("复制链接", "", "", "android.widget.TextView", "[551,1000][647,1035]"))
    pasted = _xml_doc(
        ("https://m.novelfm.com/s/XUjcCinULcY/", "", "com.xs.fm.lite:id/fp3",
         "android.widget.EditText", "[152,88][564,160]"),
    )

    class _CancelTapOverlayAdb(_FakeShareAdb):
        def __init__(self) -> None:
            super().__init__([overlay_xml, overlay_xml, search_ok, player_ui, sheet_copy, pasted])
            self.overlay = False
            self.force_stopped: list[str] = []

        def open_uri(self, uri: str, pkg: str) -> None:
            super().open_uri(uri, pkg)
            if len(self.opened_uris) == 1 and "search_cue=" in uri:
                self.overlay = True

        def tap(self, x: int, y: int) -> None:
            super().tap(x, y)
            if 372 <= x <= 603 and 1100 <= y <= 1200:
                self.overlay = False

        def focused_window(self) -> str:
            if self.overlay:
                return (
                    "mCurrentFocus=Window{b10 u0 com.google.android.apps.nexuslauncher/"
                    "com.android.launcher3.dragndrop.AddItemActivity}"
                )
            return ""

        def force_stop(self, pkg: str) -> None:
            self.force_stopped.append(pkg)

    t = 0.0

    def fake_clock() -> float:
        nonlocal t
        t += 0.1
        return t

    adb1 = _CancelTapOverlayAdb()
    loc1 = ShareLinkAndroidLocator(
        _share_config(search_results_seconds=0.05), adb=adb1,  # type: ignore[arg-type]
        resolve_url=lambda _u: "7709337678893812761", sleep=lambda _s: None, clock=fake_clock,
    )
    res = loc1.locate(SongQuery(title="底线", artist="桃之幺幺"))
    assert len(res) == 1 and res[0].book_id == "7709337678893812761"
    assert (487, 1150) in adb1.taps and not adb1.overlay

    class _EmptyMissAdb(_FakeShareAdb):
        def __init__(self) -> None:
            super().__init__([])
            self.force_stopped: list[str] = []

        def force_stop(self, pkg: str) -> None:
            self.force_stopped.append(pkg)

    adb2 = _EmptyMissAdb()
    loc2 = ShareLinkAndroidLocator(
        _share_config(search_results_seconds=0.01, app_restart_every=2),
        adb=adb2,  # type: ignore[arg-type]
        sleep=lambda _s: None, clock=fake_clock,
    )
    for idx in range(3):
        assert loc2.locate(SongQuery(title=f"缺失{idx}", artist="歌手")) == []
    # locate #2 triggers app_restart_every=2, locate #3 triggers 3-consecutive not_found reset
    assert adb2.force_stopped == ["com.xs.fm.lite", "com.xs.fm.lite"]
    assert loc2._consecutive_not_found == 0


def test_share_locator_share_error_triggers_ui_recovery() -> None:
    search_ok = _xml_doc(
        ("底线", "", "", "android.widget.TextView", "[100,260][300,300]"),
        ("桃之幺幺 · 热度8.2万", "", "", "android.widget.TextView", "[100,310][420,340]"),
    )

    class _FailShareAdb(_FakeShareAdb):
        def focused_window(self) -> str:
            return (
                "mCurrentFocus=Window{e3 u0 com.xs.fm.lite/"
                "com.dragon.read.reader.speech.page.AudioPlaySingleActivity}"
            )

    adb = _FailShareAdb([search_ok])
    locator = ShareLinkAndroidLocator(
        _share_config(), adb=adb, sleep=lambda _s: None,  # type: ignore[arg-type]
    )
    with pytest.raises(IngestorError, match="未能打开歌曲分享面板"):
        locator.locate(SongQuery(title="底线", artist="桃之幺幺"))
    assert adb.pressed[-2:] == [127, 4]


def test_share_locator_recovers_from_android_anr_dialog() -> None:
    anr_focused = (
        "mCurrentFocus=Window{5625eaf u0 Application Not Responding: com.xs.fm.lite}\n"
        "mFocusedApp=ActivityRecord{35648bd u0 com.xs.fm.lite/"
        "com.dragon.read.pages.main.MainFragmentActivity t8}"
    )
    assert is_app_error_dialog(anr_focused) is True
    assert is_foreign_window(anr_focused, "com.xs.fm.lite") is True

    anr_xml = _xml_doc(
        ("番茄音乐（原畅听音乐） isn't responding", "", "android:id/alertTitle",
         "android.widget.TextView", "[133,1037][947,1163]"),
        ("Close app", "", "android:id/aerr_close",
         "android.widget.Button", "[70,1202][1010,1328]"),
        ("Wait", "", "android:id/aerr_wait",
         "android.widget.Button", "[70,1328][1010,1454]"),
    )
    search_ok = _xml_doc(
        ("底线", "", "", "android.widget.TextView", "[100,260][300,300]"),
        ("桃之幺幺 · 热度8.2万", "", "", "android.widget.TextView", "[100,310][420,340]"),
    )
    player_ui = _xml_doc(("分享", "", "", "android.widget.TextView", "[250,920][330,990]"))
    sheet_copy = _xml_doc(("复制链接", "", "", "android.widget.TextView", "[551,1000][647,1035]"))
    pasted = _xml_doc(
        ("https://m.novelfm.com/s/XUjcCinULcY/", "", "com.xs.fm.lite:id/fp3",
         "android.widget.EditText", "[152,88][564,160]"),
    )

    class _AnrAdb(_FakeShareAdb):
        def __init__(self) -> None:
            super().__init__([anr_xml, search_ok, player_ui, sheet_copy, pasted])
            self.anr = True
            self.start_calls: list[bool] = []
            self.force_stopped: list[str] = []

        def start_app(self, _pkg: str, _act: str) -> bool:
            launched = not self.anr
            self.start_calls.append(launched)
            return launched

        def force_stop(self, pkg: str) -> None:
            self.force_stopped.append(pkg)
            self.anr = False

        def focused_window(self) -> str:
            if self.anr:
                return anr_focused
            return "mCurrentFocus=Window{8f u0 com.xs.fm.lite/.AudioPlaySingleActivity}"

    adb = _AnrAdb()
    locator = ShareLinkAndroidLocator(
        _share_config(), adb=adb,  # type: ignore[arg-type]
        resolve_url=lambda _u: "7709337678893812761", sleep=lambda _s: None,
    )
    res = locator.locate(SongQuery(title="底线", artist="桃之幺幺"))
    assert len(res) == 1 and res[0].book_id == "7709337678893812761"
    assert (540, 1265) in adb.taps
    assert adb.force_stopped == ["com.xs.fm.lite"]
    assert adb.start_calls == [False, True]


def test_adb_dump_ui_xml_skips_keyevent_on_null_root_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    xml_ok = _xml_doc(("底线", "", "", "android.widget.TextView", "[10,20][50,60]"))
    seen_cmds: list[list[str]] = []
    dump_outputs = [
        "ERROR: null root node returned by UiTestAutomationBridge.\n",
        "UI hierchary dumped to: /sdcard/fq_ingestor_ui.xml\n",
        "ERROR: could not get idle state.\n",
        "UI hierchary dumped to: /sdcard/fq_ingestor_ui.xml\n",
    ]

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        if "dump" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=dump_outputs.pop(0), stderr="")
        if "cat" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=xml_ok, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("fanqie_ingestor.android.adb.subprocess.run", fake_run)
    monkeypatch.setattr("fanqie_ingestor.android.adb.time.sleep", lambda _s: None)
    client = AdbClient("adb", "emulator-5554")

    assert "</hierarchy>" in client.dump_ui_xml(retries=1)
    assert not any("127" in cmd for cmd in seen_cmds)

    seen_cmds.clear()
    assert "</hierarchy>" in client.dump_ui_xml(retries=1)
    assert any(cmd[-2:] == ["keyevent", "127"] for cmd in seen_cmds)
    assert any("window_animation_scale" in cmd for cmd in seen_cmds)


def test_share_locator_waits_for_cold_app_focus_before_searching() -> None:
    search_ok = _xml_doc(
        ("底线", "", "", "android.widget.TextView", "[100,260][300,300]"),
        ("桃之幺幺 · 热度8.2万", "", "", "android.widget.TextView", "[100,310][420,340]"),
    )
    player_ui = _xml_doc(("分享", "", "", "android.widget.TextView", "[250,920][330,990]"))
    sheet_copy = _xml_doc(("复制链接", "", "", "android.widget.TextView", "[551,1000][647,1035]"))
    pasted = _xml_doc(
        ("https://m.novelfm.com/s/XUjcCinULcY/", "", "com.xs.fm.lite:id/fp3",
         "android.widget.EditText", "[152,88][564,160]"),
    )
    focus_seq = [
        "mCurrentFocus=Window{1 u0 com.google.android.apps.nexuslauncher/.NexusLauncherActivity}",
        "mCurrentFocus=Window{2 u0 com.xs.fm.lite/com.dragon.read.pages.splash.SplashActivity}",
        "mCurrentFocus=null\nmFocusedApp=ActivityRecord{3 u0 com.xs.fm.lite/.MainFragmentActivity}",
        "mCurrentFocus=Window{4 u0 com.xs.fm.lite/com.dragon.read.pages.main.MainFragmentActivity}",
    ]

    class _ColdBootAdb(_FakeShareAdb):
        def __init__(self) -> None:
            super().__init__([search_ok, player_ui, sheet_copy, pasted])
            self.events: list[str] = []

        def start_app(self, _pkg: str, _act: str) -> bool:
            return True

        def focused_window(self) -> str:
            val = focus_seq.pop(0) if focus_seq else (
                "mCurrentFocus=Window{5 u0 com.xs.fm.lite/.AudioPlaySingleActivity}"
            )
            self.events.append(f"focus:{val.splitlines()[0]}")
            return val

        def open_uri(self, uri: str, pkg: str) -> None:
            self.events.append(f"open:{uri}")
            super().open_uri(uri, pkg)

    now = [0.0]
    adb = _ColdBootAdb()
    cfg = AndroidConfig(
        extract_mode="share_link",
        app_start_seconds=2.0,
        search_results_seconds=0.5,
        result_open_seconds=0.05,
        share_timeout_seconds=1.0,
        poll_interval_seconds=0.05,
        cache_clean_every=0,
    )
    locator = ShareLinkAndroidLocator(
        cfg, adb=adb,  # type: ignore[arg-type]
        resolve_url=lambda _u: "7709337678893812761",
        sleep=lambda secs: now.__setitem__(0, now[0] + secs),
        clock=lambda: now[0],
    )
    res = locator.locate(SongQuery(title="底线", artist="桃之幺幺"))
    assert len(res) == 1 and res[0].book_id == "7709337678893812761"
    main_idx = next(i for i, e in enumerate(adb.events) if "MainFragmentActivity" in e)
    first_open_idx = next(i for i, e in enumerate(adb.events) if e.startswith("open:"))
    assert main_idx < first_open_idx


def test_wait_for_song_target_retries_transient_null_root_node() -> None:
    search_ok = _xml_doc(
        ("底线", "", "", "android.widget.TextView", "[100,260][300,300]"),
        ("桃之幺幺 · 热度8.2万", "", "", "android.widget.TextView", "[100,310][420,340]"),
    )
    player_ui = _xml_doc(("分享", "", "", "android.widget.TextView", "[250,920][330,990]"))
    sheet_copy = _xml_doc(("复制链接", "", "", "android.widget.TextView", "[551,1000][647,1035]"))
    pasted = _xml_doc(
        ("https://m.novelfm.com/s/XUjcCinULcY/", "", "com.xs.fm.lite:id/fp3",
         "android.widget.EditText", "[152,88][564,160]"),
    )

    class _NullRootOnceAdb(_FakeShareAdb):
        def __init__(self) -> None:
            super().__init__([search_ok, player_ui, sheet_copy, pasted])
            self.dump_calls = 0

        def dump_ui_xml(
            self, *, remote_path: str = "/sdcard/fq_ingestor_ui.xml", retries: int = 2
        ) -> str:
            self.dump_calls += 1
            if self.dump_calls == 1:
                raise AdbError(
                    "uiautomator dump 失败: ERROR: null root node returned by "
                    "UiTestAutomationBridge."
                )
            return super().dump_ui_xml(remote_path=remote_path, retries=retries)

    now = [0.0]
    adb = _NullRootOnceAdb()
    locator = ShareLinkAndroidLocator(
        _share_config(search_results_seconds=2.0), adb=adb,  # type: ignore[arg-type]
        resolve_url=lambda _u: "7709337678893812761",
        sleep=lambda secs: now.__setitem__(0, now[0] + secs),
        clock=lambda: now[0],
    )
    res = locator.locate(SongQuery(title="底线", artist="桃之幺幺"))
    assert len(res) == 1 and res[0].book_id == "7709337678893812761"
    assert adb.dump_calls >= 2


def test_adb_start_app_and_open_uri_extended_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], float]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, float(kwargs["timeout"])))  # type: ignore[arg-type]
        if "pidof" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="Starting: Intent", stderr="")

    monkeypatch.setattr("fanqie_ingestor.android.adb.subprocess.run", fake_run)
    default_client = AdbClient("adb", "emulator-5554")
    assert default_client.start_app("com.xs.fm.lite", ".SplashActivity") is True
    default_client.open_uri("novelfm8661://search", "com.xs.fm.lite")
    assert calls[0][1] == 20.0
    assert calls[1][1] == 45.0
    assert calls[2][1] == 30.0

    calls.clear()
    slow_client = AdbClient("adb", "emulator-5554", timeout_seconds=60.0)
    assert slow_client.start_app("com.xs.fm.lite", ".SplashActivity") is True
    slow_client.open_uri("novelfm8661://search", "com.xs.fm.lite")
    assert calls[1][1] == 60.0
    assert calls[2][1] == 60.0


def test_periodic_restart_applies_cooldown() -> None:
    search_ok = _xml_doc(
        ("底线", "", "", "android.widget.TextView", "[100,260][300,300]"),
        ("桃之幺幺 · 热度8.2万", "", "", "android.widget.TextView", "[100,310][420,340]"),
    )
    player_ui = _xml_doc(("分享", "", "", "android.widget.TextView", "[250,920][330,990]"))
    sheet_copy = _xml_doc(("复制链接", "", "", "android.widget.TextView", "[551,1000][647,1035]"))
    pasted = _xml_doc(
        (
            "https://m.novelfm.com/s/XUjcCinULcY/",
            "",
            "com.xs.fm.lite:id/fp3",
            "android.widget.EditText",
            "[152,88][564,160]",
        ),
    )

    class _RestartLogAdb(_FakeShareAdb):
        def __init__(self) -> None:
            super().__init__([search_ok, player_ui, sheet_copy, pasted] * 2)
            self.events: list[str] = []

        def force_stop(self, pkg: str) -> None:
            self.events.append(f"force_stop:{pkg}")

    adb = _RestartLogAdb()
    cfg = AndroidConfig(
        extract_mode="share_link",
        app_start_seconds=4.0,
        search_results_seconds=0.05,
        fallback_search_seconds=0.05,
        result_open_seconds=0.01,
        share_timeout_seconds=1.0,
        poll_interval_seconds=0.01,
        cache_clean_every=0,
        app_restart_every=2,
    )

    def _sleep(secs: float) -> None:
        adb.events.append(f"sleep:{secs:.2f}")

    locator = ShareLinkAndroidLocator(
        cfg,
        adb=adb,  # type: ignore[arg-type]
        resolve_url=lambda _u: "7709337678893812761",
        sleep=_sleep,
    )
    for idx in range(2):
        res = locator.locate(SongQuery(title="底线", artist="桃之幺幺", request_id=str(idx)))
        assert len(res) == 1 and res[0].book_id == "7709337678893812761"
    stop_idx = adb.events.index("force_stop:com.xs.fm.lite")
    assert adb.events[stop_idx + 1] == "sleep:1.50"


def test_dismiss_add_item_activity_via_dumpsys_when_uiautomator_empty() -> None:
    add_item_dumpsys = "\n".join(
        [
            "  View Hierarchy:",
            "    DecorView@fede13d[AddItemActivity]{1 V.E...... ........ 0,0-1080,2400}",
            "      LinearLayout{2 V.E...... ........ 0,0-1080,2400}",
            "        FrameLayout{3 V.E...... ........ 0,0-1080,2400 #1020002 android:id/content}",
            "          AddItemDragLayer{4 V.E...... ........ 0,0-1080,2400 #7f0a006d app:id/drag}",
            "            AddItemWidgetsBottomSheet{5 V.E...... ........ 0,0-1080,2400}",
            "              LinearLayout{6 V.E...... ........ 0,1082-1080,2400 "
            "#7f0a006c app:id/add_item_bottom_sheet_content}",
            "                LinearLayout{7 V.E...... ........ 42,1087-1038,1255 "
            "#7f0a0068 app:id/actions_container}",
            "                  android.widget.Button{8 VFED..C.. ........ 330,21-561,147}",
            "                  android.widget.Button{9 VFED..C.. ........ 582,21-996,147}",
            "  Looper (main, tid 2)",
        ]
    )

    class _AddItemDumpsysAdb(_FakeShareAdb):
        def __init__(self) -> None:
            super().__init__([])
            self.overlay = True

        def focused_window(self) -> str:
            if self.overlay:
                return (
                    "mCurrentFocus=Window{b10 u0 com.google.android.apps.nexuslauncher/"
                    "com.android.launcher3.dragndrop.AddItemActivity}"
                )
            return "mCurrentFocus=Window{e3 u0 com.xs.fm.lite/.MainFragmentActivity}"

        def dump_ui_xml(
            self, *, remote_path: str = "/sdcard/fq_ingestor_ui.xml", retries: int = 2
        ) -> str:
            raise AdbError(
                "uiautomator dump 失败: ERROR: null root node returned by "
                "UiTestAutomationBridge."
            )

        def dumpsys_activity(self, _component: str | None = None) -> str:
            return add_item_dumpsys

        def tap(self, x: int, y: int) -> None:
            super().tap(x, y)
            if (x, y) == (487, 2253):
                self.overlay = False

    adb = _AddItemDumpsysAdb()
    cleared = dismiss_foreign_overlay(
        adb, "com.xs.fm.lite", (1080, 2400), lambda _s: None  # type: ignore[arg-type]
    )
    assert cleared is True
    assert adb.overlay is False
    assert (487, 2253) in adb.taps
    assert (831, 2253) not in adb.taps


def test_wait_for_song_target_recovers_after_slow_null_root_exceeds_deadline() -> None:
    search_ok = _xml_doc(
        ("底线", "", "", "android.widget.TextView", "[100,260][300,300]"),
        ("桃之幺幺 · 热度8.2万", "", "", "android.widget.TextView", "[100,310][420,340]"),
    )
    player_ui = _xml_doc(("分享", "", "", "android.widget.TextView", "[250,920][330,990]"))
    sheet_copy = _xml_doc(("复制链接", "", "", "android.widget.TextView", "[551,1000][647,1035]"))
    pasted = _xml_doc(
        (
            "https://m.novelfm.com/s/XUjcCinULcY/",
            "",
            "com.xs.fm.lite:id/fp3",
            "android.widget.EditText",
            "[152,88][564,160]",
        ),
    )
    now = [0.0]

    class _SlowNullRootAdb(_FakeShareAdb):
        def __init__(self) -> None:
            super().__init__([_xml_doc(), search_ok, player_ui, sheet_copy, pasted])
            self.dump_calls = 0

        def dump_ui_xml(
            self, *, remote_path: str = "/sdcard/fq_ingestor_ui.xml", retries: int = 2
        ) -> str:
            self.dump_calls += 1
            if self.dump_calls == 1:
                now[0] += 12.5
                raise AdbError(
                    "uiautomator dump 失败: ERROR: null root node returned by "
                    "UiTestAutomationBridge."
                )
            return super().dump_ui_xml(remote_path=remote_path, retries=retries)

    adb = _SlowNullRootAdb()
    locator = ShareLinkAndroidLocator(
        _share_config(search_results_seconds=10.0),
        adb=adb,  # type: ignore[arg-type]
        resolve_url=lambda _u: "7709337678893812761",
        sleep=lambda secs: now.__setitem__(0, now[0] + secs),
        clock=lambda: now[0],
    )
    res = locator.locate(SongQuery(title="底线", artist="桃之幺幺"))
    assert len(res) == 1 and res[0].book_id == "7709337678893812761"
    assert adb.dump_calls >= 3


def test_wait_for_app_ready_exits_early_on_add_item_activity() -> None:
    now = [0.0]

    class _BootAddItemAdb(_FakeShareAdb):
        def start_app(self, _pkg: str, _act: str) -> bool:
            return True

        def focused_window(self) -> str:
            return (
                "mCurrentFocus=Window{b10 u0 com.google.android.apps.nexuslauncher/"
                "com.android.launcher3.dragndrop.AddItemActivity}"
            )

    adb = _BootAddItemAdb([])
    launched = ensure_app_running(
        adb,  # type: ignore[arg-type]
        "com.xs.fm.lite",
        "com.dragon.read.pages.splash.SplashActivity",
        app_start_seconds=4.0,
        clock=lambda: now[0],
        sleep=lambda secs: now.__setitem__(0, now[0] + secs),
    )
    assert launched is True
    assert now[0] <= 10.0
    assert now[0] == 6.5


def test_search_retries_when_cold_boot_deeplink_redirects_to_main_activity() -> None:
    home_xml = _xml_doc(("听歌", "", "", "android.widget.TextView", "[100,260][300,300]"))
    search_ok = _xml_doc(
        ("底线", "", "", "android.widget.TextView", "[100,260][300,300]"),
        ("桃之幺幺 · 热度8.2万", "", "", "android.widget.TextView", "[100,310][420,340]"),
    )
    player_ui = _xml_doc(("分享", "", "", "android.widget.TextView", "[250,920][330,990]"))
    sheet_copy = _xml_doc(("复制链接", "", "", "android.widget.TextView", "[551,1000][647,1035]"))
    pasted = _xml_doc(
        (
            "https://m.novelfm.com/s/XUjcCinULcY/",
            "",
            "com.xs.fm.lite:id/fp3",
            "android.widget.EditText",
            "[152,88][564,160]",
        ),
    )

    class _MainRedirectAdb(_FakeShareAdb):
        def __init__(self) -> None:
            super().__init__([home_xml, home_xml, search_ok, player_ui, sheet_copy, pasted])

        def focused_window(self) -> str:
            if len(self.opened_uris) == 1:
                return (
                    "mCurrentFocus=Window{a1 u0 com.xs.fm.lite/"
                    "com.dragon.read.pages.main.MainFragmentActivity}"
                )
            return "mCurrentFocus=Window{a2 u0 com.xs.fm.lite/.AudioPlaySingleActivity}"

    now = [0.0]
    adb = _MainRedirectAdb()
    locator = ShareLinkAndroidLocator(
        _share_config(search_results_seconds=10.0),
        adb=adb,  # type: ignore[arg-type]
        resolve_url=lambda _u: "7709337678893812761",
        sleep=lambda secs: now.__setitem__(0, now[0] + secs),
        clock=lambda: now[0],
    )
    res = locator.locate(SongQuery(title="底线", artist="桃之幺幺"))
    assert len(res) == 1 and res[0].book_id == "7709337678893812761"
    assert len(adb.opened_uris) >= 2




