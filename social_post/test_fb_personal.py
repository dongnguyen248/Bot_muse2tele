"""Unit & integration tests cho fb_personal_post, fb_safety, fanpage_post cooldown, post_control va auto_post."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import auto_post
import fanpage_post
import fb_personal_post as fp
import fb_safety
import post_control


class FakeBrowser:
    """Gia lap FoxProfileBrowser cho cac test khong can trinh duyet that."""

    def __init__(self, url: str = "https://www.facebook.com/", body: str = "", visible: dict[str, bool] | None = None):
        self.profile = "TestProfile"
        self.tab = 0
        self._url = url
        self._body = body
        self._visible = visible or {}
        self.clicks: list[str] = []
        self.uploads: list[list[Path]] = []
        self.typed: list[str] = []
        self.pressed: list[str] = []
        self.navigated: list[str] = []
        self.has_dialog = False
        self.has_popup = False
        self.has_discard = False
        self.c_user = "100000123456"
        self.i_user = ""
        self.cookie_error = False
        self.eval_hook = None

    def url(self) -> str:
        return self._url

    def navigate(self, url: str, wait_until: str = "domcontentloaded"):
        if "/checkpoint" not in self._url and "/login" not in self._url:
            self._url = url
        self.navigated.append(url)
        return {"url": self._url}

    def visible(self, selector: str, timeout: float = 5.0) -> bool:
        return bool(self._visible.get(selector, False))

    def wait_visible(self, selector: str, timeout: float = 5.0) -> bool:
        return bool(self._visible.get(selector, False))

    def click(self, selector: str, timeout: int = 10_000):
        self.clicks.append(selector)

    def tab_select(self, tab):
        pass

    def press(self, key: str):
        self.pressed.append(key)

    def keyboard_type(self, text: str):
        self.typed.append(text)

    def text_of(self, selector: str, *args, **kwargs) -> str:
        if f"text:{selector}" in self._visible:
            return str(self._visible[f"text:{selector}"])
        if selector == fp.SELECTORS["caption_box"]:
            return "".join(self.typed)
        if selector == fp.SELECTORS["privacy_trigger"] and any(
            k in self.clicks for k in fp.SELECTORS["privacy_options"]["only_me"].split(",")
        ):
            return "Chỉ mình tôi"
        return ""

    def upload(self, files, input_selector: str = "input[type='file']", timeout: int = 30_000):
        self.uploads.append(list(files))

    def evaluate(self, script: str):
        if self.eval_hook:
            res = self.eval_hook(script)
            if res is not None:
                return res
        if "i_user=;" in script and "Max-Age=0" in script:
            old = self.i_user
            if old and not getattr(self, "sticky_i_user", False):
                self.i_user = ""
            return old
        if "document.cookie" in script:
            if self.cookie_error:
                raise RuntimeError("cookie read failed")
            parts = []
            if self.c_user:
                parts.append(f"c_user={self.c_user}")
            if self.i_user:
                parts.append(f"i_user={self.i_user}")
            return "; ".join(parts)
        if "[role=listbox],[role=option]" in script:
            return self.has_popup
        if "querySelectorAll('[role=dialog]')].map" in script:
            return "Bỏ bài viết?" if self.has_discard else ""
        if "querySelectorAll('[role=dialog]')" in script:
            return self.has_dialog
        if "document.body" in script:
            return self._body
        return None


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(fb_safety, "COOLDOWN_FILE", tmp_path / "fb_cooldown.json")
    monkeypatch.setattr(fb_safety, "EVENTS_FILE", tmp_path / "auto_post_events.jsonl")
    monkeypatch.setattr(fb_safety, "CONFIG_FILE", tmp_path / "fb_personal.json")
    monkeypatch.setattr(fb_safety, "DRYRUN_MARKER_FILE", tmp_path / "fb_personal_dryrun_ok.json")
    monkeypatch.setattr(fb_safety, "STOP_FILE", tmp_path / "fb_personal.STOP")
    monkeypatch.setattr(fp, "COOLDOWN_FILE", tmp_path / "fb_cooldown.json")
    monkeypatch.setattr(fp, "EVENTS_FILE", tmp_path / "auto_post_events.jsonl")
    monkeypatch.setattr(fp, "CONFIG_FILE", tmp_path / "fb_personal.json")
    monkeypatch.setattr(fp, "MAP_FILE", tmp_path / "post_map.json")
    monkeypatch.setattr(fp, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(fp, "save_shot", lambda *a, **k: None)
    monkeypatch.setattr(fp, "open_work_tab", lambda *a, **k: None)
    monkeypatch.setattr(fp, "renew_work_tab", lambda *a, **k: None)
    monkeypatch.setattr(fp, "close_work_tab", lambda *a, **k: None)
    monkeypatch.setattr(fp, "human_delay", lambda *a, **k: None)
    monkeypatch.setattr(auto_post, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auto_post, "QUEUE_DIR", tmp_path / "queue")
    monkeypatch.setattr(auto_post, "STATE_FILE", tmp_path / "auto_post_state.json")
    monkeypatch.setattr(auto_post, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(auto_post, "MAP_FILE", tmp_path / "post_map.json")
    monkeypatch.setattr(auto_post, "HISTORY_FILE", tmp_path / "posted_history.json")
    monkeypatch.setattr(auto_post, "STATUS_FILE", tmp_path / "auto_post_status.json")
    monkeypatch.setattr(auto_post, "EVENTS_FILE", tmp_path / "auto_post_events.jsonl")
    monkeypatch.setattr(auto_post, "CONTROL_FILE", tmp_path / "auto_post_control.json")
    monkeypatch.setattr(auto_post, "GAP_FILE", tmp_path / "post_gaps.json")
    monkeypatch.setattr(auto_post, "DAILY_UPLOAD_FILE", tmp_path / "daily_upload_schedule.json")
    monkeypatch.setattr(auto_post, "DAILY_SLOT_FILE", tmp_path / "daily_upload_slot.json")
    monkeypatch.setattr(auto_post, "log", lambda *a, **k: None)


def _patch_session(monkeypatch, fb: FakeBrowser):
    class _Sess:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return fb

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(fp, "FoxSession", _Sess)


# 1. check_safety voi page gia
@pytest.mark.parametrize(
    "url,body",
    [
        ("https://www.facebook.com/checkpoint/?next", "ok"),
        ("https://www.facebook.com/login/", "ok"),
        ("https://www.facebook.com/", "Please verify your identity to continue"),
        ("https://www.facebook.com/", "Nhập các ký tự bạn thấy bên dưới"),
    ],
)
def test_1_check_safety_triggers_cooldown_and_exit_3(tmp_path, monkeypatch, url, body):
    fb = FakeBrowser(url=url, body=body)
    with pytest.raises(fp.SafetyStop):
        fp.check_safety(fb, "MuseTest", 48.0, "v.mp4")
    in_cd, msg = fb_safety.is_in_cooldown("MuseTest")
    assert in_cd and "cooldown" in msg

    fb_safety.COOLDOWN_FILE.unlink(missing_ok=True)
    vid = tmp_path / "v.mp4"
    vid.write_bytes(b"ftypmp42" * 10)
    _patch_session(monkeypatch, fb)
    code = fp.run("MuseTest", vid, "cap", mode="reels", privacy="only_me", skip_dryrun_check=True)
    assert code == fp.EXIT_NOT_LOGGED_IN


def test_1b_check_safety_normal_page_ok():
    fb = FakeBrowser(url="https://www.facebook.com/", body="Trang chủ Facebook bình thường")
    fp.check_safety(fb, "MuseTest", 48.0, "v.mp4")
    assert fb_safety.is_in_cooldown("MuseTest") == (False, "")


# 2. _select_privacy fail-closed
def test_2_select_privacy_fail_closed(tmp_path, monkeypatch):
    fb = FakeBrowser(
        url="https://www.facebook.com/reels/create",
        visible={
            fp.SELECTORS["file_input"]: True,
            fp.SELECTORS["caption_box"]: True,
            fp.SELECTORS["post_btn"]: True,
        },
    )
    assert fp._select_privacy(fb, "only_me") is False

    vid = tmp_path / "v.mp4"
    vid.write_bytes(b"0000ftypmp42")
    _patch_session(monkeypatch, fb)
    monkeypatch.setattr(fp, "_wait_upload_ready", lambda *a, **k: None)

    code = fp.run("MuseTest", vid, "caption", mode="reels", privacy="only_me", dry_run=False, skip_dryrun_check=True)
    assert code == fp.EXIT_ERROR
    assert fp.SELECTORS["post_btn"] not in fb.clicks

    code_dry = fp.run("MuseTest", vid, "caption", mode="reels", privacy="only_me", dry_run=True)
    assert code_dry == fp.EXIT_ERROR
    assert fp.SELECTORS["post_btn"] not in fb.clicks


# 3 + G. Sau khi clicked=True, loi o buoc xac minh -> exit 8, emit_alert uncertain, auto_post ghi history & khong retry
def test_3_uncertain_after_click_no_retry_real_history(tmp_path, monkeypatch):
    fb = FakeBrowser(
        url="https://www.facebook.com/reels/create",
        visible={
            fp.SELECTORS["file_input"]: True,
            fp.SELECTORS["caption_box"]: True,
            fp.SELECTORS["post_btn"]: True,
        },
    )
    vid = tmp_path / "v.mp4"
    vid.write_bytes(b"0000ftypmp42")
    _patch_session(monkeypatch, fb)
    monkeypatch.setattr(fp, "_wait_upload_ready", lambda *a, **k: None)
    monkeypatch.setattr(fp, "_select_privacy", lambda f, p: True)
    monkeypatch.setattr(fp, "_has_file_input", lambda f, timeout_s=15.0: True)
    monkeypatch.setattr(fp, "_wait_upload_ready", lambda *a, **k: None)
    monkeypatch.setattr(fp, "type_human", lambda *a, **k: None)
    monkeypatch.setattr(fp, "_verify_privacy_label", lambda f, p: (True, "Chỉ mình tôi"))
    monkeypatch.setattr(fp, "_verify_posted", MagicMock(side_effect=RuntimeError("network drop")))

    code = fp.run("MuseTest", vid, "caption", mode="reels", privacy="only_me", skip_dryrun_check=True)
    assert code == fb_safety.EXIT_UNCERTAIN == 8
    events = [json.loads(ln) for ln in fb_safety.EVENTS_FILE.read_text(encoding="utf-8").splitlines()]
    assert any(ev["result"] == "uncertain" for ev in events)

    # Chay qua auto_post that (KHONG mock record_posts)
    qdir = auto_post.QUEUE_DIR / "MuseTest"
    qdir.mkdir(parents=True)
    qvid = qdir / "clip1.mp4"
    qvid.write_bytes(b"\x00\x00\x00\x00ftyp" + b"a" * 1024)
    expected_fp = auto_post.fingerprint(qvid)
    fb_safety.CONFIG_FILE.write_text(
        json.dumps({"MuseTest": {"enabled": True, "require_dryrun": False}}), encoding="utf-8"
    )
    calls = []
    monkeypatch.setattr(auto_post, "enabled_profiles", lambda: [{"name": "MuseTest"}])
    monkeypatch.setattr(auto_post, "run_script", lambda args: calls.append(args) or fb_safety.EXIT_UNCERTAIN)
    monkeypatch.setattr(auto_post, "take_net_slot", lambda who: "tok")
    monkeypatch.setattr(auto_post.net_slot, "release", lambda tok: None)
    monkeypatch.setattr(auto_post, "REQUIRE_KIT", False)
    monkeypatch.setattr(auto_post, "STABLE_SECONDS", 0)
    monkeypatch.setattr(auto_post, "DRY_RUN", False)

    state = {}
    auto_post.process_profile({"name": "MuseTest"}, state, dry=False)
    hist = auto_post.load_history()
    assert len(hist) == 1
    assert hist[0]["note"] == "uncertain"
    assert hist[0]["key"] == "fb_personal:musetest"
    assert auto_post.last_posted(["fb_personal:musetest"]) is not None
    assert auto_post.posted_today(["fb_personal:musetest"], datetime.now()) == 1
    assert "fb_personal:musetest" in auto_post.posted_keys(expected_fp)
    assert len(calls) == 1
    assert any(p.name.endswith("_clip1.mp4") for p in (qdir / "done").iterdir())
    assert not (qdir / "failed").exists()
    ev_rows = [json.loads(ln) for ln in auto_post.EVENTS_FILE.read_text(encoding="utf-8").splitlines()]
    uncertain_evs = [r for r in ev_rows if r["result"] == "uncertain"]
    assert uncertain_evs
    rendered = post_control.event_text(uncertain_evs[-1])
    assert "kiểm tra tay" in rendered


# 4. Feed mode: khong coi URL trang chu la thanh cong khi dialog con mo
def test_4_feed_verify_not_tricked_by_home_url(monkeypatch):
    fb = FakeBrowser(url="https://www.facebook.com/", body="Bình thường")
    fb.has_dialog = True
    monkeypatch.setattr(fp, "wait_for", lambda cond, timeout_s, interval=2.0: bool(cond()))
    assert fp._verify_posted(fb, "MuseTest", 48.0, "v.mp4", "feed", timeout_s=1.0) is False

    fb.has_dialog = False
    assert fp._verify_posted(fb, "MuseTest", 48.0, "v.mp4", "feed", timeout_s=1.0) is True


# 5. _ensure_personal_actor xoa i_user + reload; neu van con i_user hoac thieu c_user -> dung, khong upload
def test_5_ensure_personal_actor_and_sticky_i_user_stops(tmp_path, monkeypatch):
    vid = tmp_path / "v.mp4"
    vid.write_bytes(b"0000ftypmp42")

    # Truong hop i_user duoc xoa thanh cong va reload trang chu -> qua duoc buoc kiem tra
    fb_cleared = FakeBrowser(
        url="https://www.facebook.com/",
        body="Trang chu",
        visible={
            fp.SELECTORS["file_input"]: True,
            fp.SELECTORS["caption_box"]: True,
            fp.SELECTORS["privacy_trigger"]: True,
            fp.SELECTORS["privacy_options"]["only_me"].split(",")[0].strip(): True,
            fp.SELECTORS["post_btn"]: True,
        },
    )
    fb_cleared.i_user = "999888"
    _patch_session(monkeypatch, fb_cleared)
    monkeypatch.setattr(fp, "_wait_upload_ready", lambda *a, **k: None)
    assert fp.run("MuseTest", vid, "cap", mode="reels", privacy="only_me", dry_run=True) == fp.EXIT_OK
    assert fb_cleared.i_user == ""
    assert fb_cleared.navigated.count(fp.URLS["home"]) == 2  # mo trang chu + reload sau khi xoa i_user
    assert fp.SELECTORS["post_btn"] not in fb_cleared.clicks  # dry-run KHONG bao gio bam nut Dang

    # Truong hop i_user van con sau khi xoa -> dung fail-closed, khong upload
    fb_sticky = FakeBrowser(url="https://www.facebook.com/", body="OK")
    fb_sticky.i_user = "999888"
    fb_sticky.sticky_i_user = True
    _patch_session(monkeypatch, fb_sticky)
    code = fp.run("MuseTest", vid, "cap", mode="reels", privacy="only_me", skip_dryrun_check=True)
    assert code == fp.EXIT_ERROR
    assert fb_sticky.uploads == []


# 6 + F. Mui gio quanh nua dem VN (16:59 UTC = 23:59 VN, 17:00 UTC = 00:00 VN, 17:01 UTC = 00:01 VN) & khung qua dem 22-2
def test_6_timezone_vn_and_midnight_boundary(monkeypatch):
    def _set_utc(dt_utc: datetime):
        class _FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                if tz is not None:
                    return dt_utc.astimezone(tz)
                return dt_utc.replace(tzinfo=None)

        monkeypatch.setattr(auto_post, "datetime", _FakeDateTime)

    # 04:30 UTC == 11:30 VN -> trong khung 11-13
    _set_utc(datetime(2026, 12, 16, 4, 30, tzinfo=timezone.utc))
    vn_now = auto_post.now_vn()
    assert vn_now.hour == 11 and vn_now.minute == 30
    wins = auto_post.windows("11-13, 19-22")
    assert auto_post.in_window(wins, vn_now) is True
    assert auto_post.in_window(wins, datetime(2026, 12, 16, 4, 30)) is False

    # 16:59 UTC == 23:59 VN ngay 16/12; 17:00 UTC == 00:00 VN ngay 17/12
    _set_utc(datetime(2026, 12, 16, 16, 59, tzinfo=timezone.utc))
    assert auto_post.now_vn().strftime("%Y-%m-%d %H:%M") == "2026-12-16 23:59"
    _set_utc(datetime(2026, 12, 16, 17, 0, tzinfo=timezone.utc))
    assert auto_post.now_vn().strftime("%Y-%m-%d %H:%M") == "2026-12-17 00:00"
    _set_utc(datetime(2026, 12, 16, 17, 1, tzinfo=timezone.utc))
    assert auto_post.now_vn().strftime("%Y-%m-%d %H:%M") == "2026-12-17 00:01"

    # Khung qua nua dem 22-2
    overnight = auto_post.windows("22-2")
    assert auto_post.in_window(overnight, datetime(2026, 12, 16, 23, 30)) is True
    assert auto_post.in_window(overnight, datetime(2026, 12, 17, 1, 30)) is True
    assert auto_post.in_window(overnight, datetime(2026, 12, 17, 2, 0)) is False
    nxt = auto_post.next_window(overnight, datetime(2026, 12, 17, 10, 0))
    assert nxt == datetime(2026, 12, 17, 22, 0)

    # posted_today(..., as_vn=True) chuyen dung moc lich su theo gio VN
    monkeypatch.setattr(auto_post, "_to_vn", lambda dt: dt + timedelta(hours=7))
    auto_post.HISTORY_FILE.write_text(
        json.dumps([{"fp": "f1", "key": "fb_personal:m", "at": "2026-12-16T16:59"}]),  # 23:59 VN ngay 16/12
        encoding="utf-8",
    )
    assert auto_post.posted_today(["fb_personal:m"], datetime(2026, 12, 16, 23, 59), as_vn=True) == 1
    assert auto_post.posted_today(["fb_personal:m"], datetime(2026, 12, 17, 0, 1), as_vn=True) == 0


# 7. Cau hinh data/fb_personal.json: kep gioi han cung, mac dinh TAT, file hong -> TAT an toan
def test_7_config_loading_and_clamping(tmp_path):
    assert fp.load_fb_personal_config("Any")["enabled"] is False

    fp.CONFIG_FILE.write_text(
        json.dumps(
            {
                "_default": {"enabled": False, "max_per_day": 1},
                "MuseTest": {"enabled": True, "max_per_day": 99, "min_gap_hours": 0.5, "cooldown_hours": 200},
            }
        ),
        encoding="utf-8",
    )
    cfg = fp.load_fb_personal_config("MuseTest")
    assert cfg["enabled"] is True
    assert cfg["max_per_day"] == 2
    assert cfg["min_gap_hours"] == 3.0
    assert cfg["cooldown_hours"] == 72.0

    fp.CONFIG_FILE.write_text("{bad json", encoding="utf-8")
    bad = fp.load_fb_personal_config("MuseTest")
    assert bad["enabled"] is False


# 8. Cooldown dat boi fanpage_post chan ca fb_personal; ma 6 hoan ma khong chuyen sang failed/
def test_8_fanpage_checkpoint_cooldown_blocks_fb_personal_and_defers(tmp_path, monkeypatch):
    fb = FakeBrowser(url="https://www.facebook.com/checkpoint/", body="xác nhận bạn là người thật")
    monkeypatch.setattr(fanpage_post, "fb", fb)
    assert fanpage_post.logged_in() is False
    assert fb_safety.is_in_cooldown("TestProfile")[0] is True

    qdir = auto_post.QUEUE_DIR / "TestProfile"
    qdir.mkdir(parents=True)
    qvid = qdir / "clip2.mp4"
    qvid.write_bytes(b"\x00\x00\x00\x00ftyp" + b"a" * 1024)
    fb_safety.CONFIG_FILE.write_text(json.dumps({"TestProfile": {"enabled": True}}), encoding="utf-8")
    monkeypatch.setattr(auto_post, "REQUIRE_KIT", False)
    monkeypatch.setattr(auto_post, "STABLE_SECONDS", 0)

    state = {}
    auto_post.process_profile({"name": "TestProfile"}, state, dry=False)
    assert qvid.exists()
    assert not (qdir / "failed" / "clip2.mp4").exists()
    assert state["TestProfile"]["clip2.mp4"]["fb_personal"]["status"] == "pending"


# 9. Dry-run end-to-end qua auto_post.scan(dry=True): khong ghi history, khong tao moc gap
def test_9_dry_run_no_history_or_gap(tmp_path, monkeypatch):
    qdir = auto_post.QUEUE_DIR / "MuseDry"
    qdir.mkdir(parents=True)
    qvid = qdir / "clip3.mp4"
    qvid.write_bytes(b"\x00\x00\x00\x00ftyp" + b"a" * 1024)
    fb_safety.CONFIG_FILE.write_text(json.dumps({"MuseDry": {"enabled": True}}), encoding="utf-8")
    monkeypatch.setattr(auto_post, "DRY_RUN", True)
    monkeypatch.setattr(auto_post, "enabled_profiles", lambda: [{"name": "MuseDry"}])
    monkeypatch.setattr(auto_post, "load_control", lambda: {"paused": [], "retry": []})
    monkeypatch.setattr(auto_post, "browser_busy", lambda name: False)
    monkeypatch.setattr(auto_post, "REQUIRE_KIT", False)
    monkeypatch.setattr(auto_post, "STABLE_SECONDS", 0)
    monkeypatch.setattr(auto_post, "run_script", lambda args: 0)

    auto_post.scan(dry=True)
    assert auto_post.load_history() == []
    assert auto_post.last_posted(["fb_personal:musedry"]) is None
    assert qvid.exists()


# A. EXIT_UNCERTAIN = 8 khong trung EXIT_DAILY_LIMIT = 7
def test_A_exit_uncertain_distinct_from_youtube():
    assert fb_safety.EXIT_UNCERTAIN == 8
    assert auto_post.EXIT_UNCERTAIN == 8
    assert fp.EXIT_UNCERTAIN == 8
    assert auto_post.EXIT_DAILY_LIMIT == 7


# B. type_human khong bam Escape mu, bao ve hop thoai Bo bai viet va kiem tra caption
def test_B_type_human_escape_and_discard_guard():
    fb = FakeBrowser()
    fb.has_popup = False
    fp.type_human(fb, fp.SELECTORS["caption_box"], "Dong 1 #tag\nDong 2")
    assert "Escape" not in fb.pressed

    fb2 = FakeBrowser()
    fb2.has_popup = True
    fp.type_human(fb2, fp.SELECTORS["caption_box"], "Dong 1 #tag\nDong 2")
    assert "Escape" in fb2.pressed

    fb3 = FakeBrowser()
    fb3.has_discard = True
    with pytest.raises(RuntimeError, match="Bo bai viet"):
        fp.type_human(fb3, fp.SELECTORS["caption_box"], "Test")


# C. fb_safety: stale lock, lock timeout fallback, corrupt cooldown fail-closed, unwritable dir
def test_C_fb_safety_lock_corrupt_and_readonly(monkeypatch):
    lock = fb_safety.COOLDOWN_FILE.with_name(fb_safety.COOLDOWN_FILE.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("999999", encoding="utf-8")  # PID chet -> stale lock phai bi go
    until = fb_safety.set_cooldown("LockProf", "test_stale", 24)
    assert until and not lock.exists()
    assert fb_safety.is_in_cooldown("LockProf")[0] is True

    # Lock bi giu boi tien trinh khac -> timeout van ghi du phong
    monkeypatch.setattr(fb_safety, "LOCK_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(fb_safety, "_acquire_lockfile", lambda *a, **k: False)
    until2 = fb_safety.set_cooldown("LockProf2", "fallback", 24)
    assert until2 and fb_safety.is_in_cooldown("LockProf2")[0] is True

    # File hong -> is_in_cooldown fail-closed (True)
    fb_safety.COOLDOWN_FILE.write_text("{corrupt", encoding="utf-8")
    in_cd, msg = fb_safety.is_in_cooldown("AnyProf")
    assert in_cd is True and "fail-closed" in msg

    # Khong ghi duoc file -> set_cooldown tra "" khong crash
    monkeypatch.setattr(fb_safety, "atomic_write_json", MagicMock(side_effect=OSError("read-only")))
    assert fb_safety.set_cooldown("ROProf", "err", 24) == ""


# D. _confirm_personal_mode qua cookie (co c_user, khong co i_user, fail-closed khi loi doc cookie)
def test_D_confirm_personal_mode_signals():
    fb_page_cookie = FakeBrowser()
    fb_page_cookie.i_user = "123456"
    ok, msg = fp._confirm_personal_mode(fb_page_cookie, "Lieu Nhu Yen")
    assert ok is False and "i_user" in msg

    fb_no_c_user = FakeBrowser()
    fb_no_c_user.c_user = ""
    ok, msg = fp._confirm_personal_mode(fb_no_c_user, "Lieu Nhu Yen")
    assert ok is False and "c_user" in msg

    fb_cookie_err = FakeBrowser()
    fb_cookie_err.cookie_error = True
    ok, msg = fp._confirm_personal_mode(fb_cookie_err, "Lieu Nhu Yen")
    assert ok is False and "khong doc duoc cookie" in msg

    fb_page_ui = FakeBrowser(body="Chuyển về trang cá nhân để thao tác")
    ok, msg = fp._confirm_personal_mode(fb_page_ui, "Lieu Nhu Yen")
    assert ok is False and "Trang" in msg

    fb_ok = FakeBrowser(body="Trang chu")
    ok, msg = fp._confirm_personal_mode(fb_ok, "Lieu Nhu Yen", "Lieu Nhu Yen")
    assert ok is True and "khong co i_user" in msg


# E. _verify_posted kiem tra safety truoc khi ket luan roi /reels/create la thanh cong
def test_E_verify_posted_reels_redirect_to_checkpoint_raises(monkeypatch):
    fb = FakeBrowser(url="https://www.facebook.com/checkpoint/", body="confirm that you're a human")
    monkeypatch.setattr(fp, "wait_for", lambda cond, timeout_s, interval=2.0: bool(cond()))
    with pytest.raises(fp.SafetyStop):
        fp._verify_posted(fb, "MuseTest", 48.0, "v.mp4", "reels", timeout_s=1.0)


# I. Marker dry-run & cong tac khan cap fb_personal.STOP
def test_I_dryrun_guard_and_emergency_stop(tmp_path, monkeypatch):
    fb = FakeBrowser(
        url="https://www.facebook.com/reels/create",
        visible={
            fp.SELECTORS["file_input"]: True,
            fp.SELECTORS["caption_box"]: True,
            fp.SELECTORS["privacy_trigger"]: True,
            fp.SELECTORS["post_btn"]: True,
        },
    )
    vid = tmp_path / "v.mp4"
    vid.write_bytes(b"0000ftypmp42")
    _patch_session(monkeypatch, fb)
    monkeypatch.setattr(fp, "_wait_upload_ready", lambda *a, **k: None)
    monkeypatch.setattr(fp, "_select_privacy", lambda f, p: True)
    monkeypatch.setattr(fp, "_has_file_input", lambda f, timeout_s=15.0: True)
    monkeypatch.setattr(fp, "_wait_upload_ready", lambda *a, **k: None)
    monkeypatch.setattr(fp, "type_human", lambda *a, **k: None)
    monkeypatch.setattr(fp, "_verify_privacy_label", lambda f, p: (True, "Chỉ mình tôi"))
    monkeypatch.setattr(fp, "_verify_posted", lambda *a, **k: True)

    # Chua co marker dry-run -> chan EXIT_DRYRUN_REQUIRED (10)
    assert fp.run("MuseTest", vid, "caption", mode="reels", privacy="only_me", dry_run=False) == fb_safety.EXIT_DRYRUN_REQUIRED

    # Chay dry-run -> ghi marker -> sau do dang that duoc
    assert fp.run("MuseTest", vid, "caption", mode="reels", privacy="only_me", dry_run=True) == fp.EXIT_OK
    assert fp.SELECTORS["post_btn"] not in fb.clicks
    assert fp.run("MuseTest", vid, "caption", mode="reels", privacy="only_me", dry_run=False) == fp.EXIT_OK

    # Doi mode -> marker cu khong khop -> chan lai
    assert fp.run("MuseTest", vid, "caption", mode="feed", privacy="only_me", dry_run=False) == fb_safety.EXIT_DRYRUN_REQUIRED

    # Cong tac khan cap STOP -> dung ngay
    fb_safety.STOP_FILE.write_text("stop", encoding="utf-8")
    assert fp.run("MuseTest", vid, "caption", mode="reels", privacy="only_me", dry_run=False) == fb_safety.EXIT_COOLDOWN


def test_J_reels_settings_step_and_privacy_mismatch_stop(tmp_path, monkeypatch):
    vid = tmp_path / "v.mp4"
    vid.write_bytes(b"0000ftypmp42")

    # 1. Khong toi duoc buoc Cai dat sau khi bam Tiep -> dung, khong dang
    fb_stuck = FakeBrowser(
        url="https://www.facebook.com/reels/create",
        visible={
            fp.SELECTORS["file_input"]: True,
            fp.SELECTORS["caption_box"]: True,
            fp.SELECTORS["next_btn"]: True,
            # privacy_trigger va post_btn deu KHONG hien thi
        },
    )
    _patch_session(monkeypatch, fb_stuck)
    monkeypatch.setattr(fp, "_wait_upload_ready", lambda *a, **k: None)
    assert fp.run("MuseTest", vid, "cap", mode="reels", privacy="only_me", dry_run=True) == fp.EXIT_ERROR
    assert fb_stuck.clicks.count(fp.SELECTORS["next_btn"]) == 2
    assert fp.SELECTORS["post_btn"] not in fb_stuck.clicks

    # 2. Privacy tren UI khong khop "Chi minh toi" -> _select_privacy tra False, run() dung
    fb_mismatch = FakeBrowser(
        url="https://www.facebook.com/reels/create",
        visible={
            fp.SELECTORS["file_input"]: True,
            fp.SELECTORS["caption_box"]: True,
            fp.SELECTORS["privacy_trigger"]: True,
            fp.SELECTORS["privacy_options"]["only_me"].split(",")[0].strip(): True,
            f"text:{fp.SELECTORS['privacy_trigger']}": "Công khai",
            fp.SELECTORS["post_btn"]: True,
        },
    )
    _patch_session(monkeypatch, fb_mismatch)
    assert fp._select_privacy(fb_mismatch, "only_me") is False
    assert fp.run("MuseTest", vid, "cap", mode="reels", privacy="only_me", dry_run=True) == fp.EXIT_ERROR
    assert fp.SELECTORS["post_btn"] not in fb_mismatch.clicks


def test_K_splash_recovery_and_pre_post_privacy_recheck(tmp_path, monkeypatch):
    vid = tmp_path / "v.mp4"
    vid.write_bytes(b"0000ftypmp42")

    # 1. Lan dau thieu input[type='file'] (ket man hinh logo) -> renew_work_tab 1 lan roi thanh cong
    fb_splash = FakeBrowser(
        url="https://www.facebook.com/reels/create",
        visible={
            fp.SELECTORS["caption_box"]: True,
            fp.SELECTORS["privacy_trigger"]: True,
            fp.SELECTORS["privacy_options"]["only_me"].split(",")[0].strip(): True,
            fp.SELECTORS["post_btn"]: True,
        },
    )
    renewed = []
    def _fake_renew(f):
        renewed.append(1)
        f._visible[fp.SELECTORS["file_input"]] = True

    _patch_session(monkeypatch, fb_splash)
    monkeypatch.setattr(fp, "renew_work_tab", _fake_renew)
    monkeypatch.setattr(fp, "_has_file_input", lambda f, timeout_s=15.0: bool(f._visible.get(fp.SELECTORS["file_input"])))
    monkeypatch.setattr(fp, "_wait_upload_ready", lambda *a, **k: None)
    assert fp.run("MuseTest", vid, "cap", mode="reels", privacy="only_me", dry_run=True) == fp.EXIT_OK
    assert len(renewed) == 1

    # 2. Van thieu input[type='file'] sau khi renew_work_tab -> dung, khong lap vo han
    fb_stuck = FakeBrowser(url="https://www.facebook.com/reels/create", visible={})
    renewed2 = []
    _patch_session(monkeypatch, fb_stuck)
    monkeypatch.setattr(fp, "renew_work_tab", lambda f: renewed2.append(1))
    monkeypatch.setattr(fp, "_has_file_input", lambda f, timeout_s=15.0: False)
    assert fp.run("MuseTest", vid, "cap", mode="reels", privacy="only_me", dry_run=True) == fp.EXIT_ERROR
    assert len(renewed2) == 1

    # 3. Ngay truoc khi bam Dang, privacy doi thanh Cong khai -> dung, KHONG bam nut Dang
    fb_drift = FakeBrowser(
        url="https://www.facebook.com/reels/create",
        visible={
            fp.SELECTORS["file_input"]: True,
            fp.SELECTORS["caption_box"]: True,
            fp.SELECTORS["privacy_trigger"]: True,
            fp.SELECTORS["post_btn"]: True,
        },
    )
    _patch_session(monkeypatch, fb_drift)
    monkeypatch.setattr(fp, "_select_privacy", lambda f, p: True)
    monkeypatch.setattr(fp, "_verify_privacy_label", lambda f, p: (False, "Công khai"))
    assert fp.run("MuseTest", vid, "cap", mode="reels", privacy="only_me", skip_dryrun_check=True) == fp.EXIT_ERROR
    assert fp.SELECTORS["post_btn"] not in fb_drift.clicks


def test_L_fanpage_first_then_fb_personal_and_no_repost(tmp_path, monkeypatch):
    qdir = auto_post.QUEUE_DIR / "MuseBoth"
    qdir.mkdir(parents=True)
    qvid = qdir / "clip_both.mp4"
    qvid.write_bytes(b"\x00\x00\x00\x00ftyp" + b"a" * 1024)
    fp_hash = auto_post.fingerprint(qvid)

    fb_safety.CONFIG_FILE.write_text(
        json.dumps({"MuseBoth": {"enabled": True, "require_dryrun": False, "hours": "0-24"}}),
        encoding="utf-8",
    )
    auto_post.MAP_FILE.write_text(
        json.dumps({"profiles": {"MuseBoth": {"fanpages": [{"id": "111", "name": "Page1"}]}}}),
        encoding="utf-8",
    )
    calls = []

    def _fake_run(args):
        calls.append(args[0])
        return 0

    monkeypatch.setattr(auto_post, "run_script", _fake_run)
    monkeypatch.setattr(auto_post, "take_net_slot", lambda who: "tok")
    monkeypatch.setattr(auto_post.net_slot, "release", lambda tok: None)
    monkeypatch.setattr(auto_post, "REQUIRE_KIT", False)
    monkeypatch.setattr(auto_post, "STABLE_SECONDS", 0)
    monkeypatch.setattr(auto_post, "DRY_RUN", False)
    monkeypatch.setattr(auto_post, "fanpage_pages", lambda h, k, f: [{"id": "111", "name": "Page1"}])
    monkeypatch.setattr(auto_post, "now_vn", lambda: datetime(2026, 12, 16, 12, 0))
    monkeypatch.setattr(auto_post, "_to_vn", lambda dt: dt + timedelta(hours=7))

    # 1. Fanpage chua xong (dang hoan) -> fb_personal phai cho, khong chay truoc, video con nguyen
    state = {
        "MuseBoth": {
            "clip_both.mp4": {
                "fanpage": {"status": "pending", "attempts": 0, "next_at": "2099-01-01T00:00"},
                "fb_personal": {"status": "pending", "attempts": 0},
            }
        }
    }
    auto_post.process_profile({"name": "MuseBoth", "auto_post_fanpage": True}, state, dry=False)
    assert calls == []
    assert qvid.exists()
    assert state["MuseBoth"]["clip_both.mp4"]["fb_personal"]["error"] == "cho Fanpage dang truoc"

    # 2. Fanpage da done (khong vuong min_gap: gia lap last_posted cach >3h) -> fb_personal dang duoc du Fanpage da dang video nay
    auto_post.HISTORY_FILE.write_text(
        json.dumps([{"fp": fp_hash, "profile": "MuseBoth", "platform": "fanpage", "key": "fb:111", "at": "2026-12-16T01:00"}]),
        encoding="utf-8",
    )
    state["MuseBoth"]["clip_both.mp4"]["fanpage"]["status"] = "done"
    state["MuseBoth"]["clip_both.mp4"]["fb_personal"].pop("next_at", None)
    auto_post.process_profile({"name": "MuseBoth", "auto_post_fanpage": True}, state, dry=False)
    assert calls == ["fb_personal_post.py"]
    assert not qvid.exists()  # ca hai dich da xong -> finish() moi di chuyen video

    # 3. Khong dang lai lan hai len fb_personal (cung noi dung/fingerprint)
    qvid2 = qdir / "clip_both_copy.mp4"
    qvid2.write_bytes(b"\x00\x00\x00\x00ftyp" + b"a" * 1024)
    assert auto_post.post_fb_personal("MuseBoth", "MuseBoth", ["MuseBoth"], qvid2, "cap", dry=False) == auto_post.EXIT_DUPLICATE


def test_M_image_dryrun_and_separate_nonexpiring_marker(tmp_path, monkeypatch):
    img = tmp_path / "photo.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 512)
    fb_safety.CONFIG_FILE.write_text(
        json.dumps({"MuseTest": {"enabled": True, "require_dryrun": True, "privacy": "only_me"}}),
        encoding="utf-8",
    )
    fb = FakeBrowser(
        visible={
            fp.SELECTORS["feed_open_btn"]: True,
            fp.SELECTORS["file_input"]: True,
            fp.SELECTORS["caption_box"]: True,
            fp.SELECTORS["privacy_trigger"]: True,
            fp.SELECTORS["post_btn_dialog"]: True,
        },
    )
    _patch_session(monkeypatch, fb)
    monkeypatch.setattr(fp, "_has_file_input", lambda f, timeout_s=15.0: True)
    monkeypatch.setattr(fp, "_wait_upload_ready", lambda *a, **k: None)
    monkeypatch.setattr(fp, "type_human", lambda *a, **k: None)
    monkeypatch.setattr(fp, "_select_privacy", lambda f, p: True)

    # Dry-run anh thanh cong, KHONG bam Dang
    assert fp.run("MuseTest", image_path=img, caption="Bai anh #fit", mode="feed", privacy="only_me", dry_run=True) == fp.EXIT_OK
    assert fp.SELECTORS["post_btn_dialog"] not in fb.clicks
    assert fb.uploads == [[img]]

    # Marker anh tach rieng khoi marker video
    vid_sig = fb_safety.config_signature("reels", "only_me", fp.SELECTORS, media_type="video")
    fb_safety.record_dryrun_ok("MuseTest", "reels", "only_me", vid_sig, media_type="video")
    raw = json.loads(fb_safety.DRYRUN_MARKER_FILE.read_text(encoding="utf-8"))
    assert "MuseTest" in raw and "MuseTest|image" in raw

    # Qua 200h: marker video het han sau 48h, marker anh VAN con hieu luc
    old_at = (datetime.now() - timedelta(hours=200)).isoformat(timespec="minutes")
    raw["MuseTest"]["at"] = old_at
    raw["MuseTest|image"]["at"] = old_at
    fb_safety.atomic_write_json(fb_safety.DRYRUN_MARKER_FILE, raw)

    assert fb_safety.check_dryrun_marker("MuseTest", "reels", "only_me", vid_sig, 48.0, media_type="video")[0] is False
    img_sig = fb_safety.config_signature("feed", "only_me", fp.SELECTORS, media_type="image")
    assert fb_safety.check_dryrun_marker("MuseTest", "feed", "only_me", img_sig, 0.0, media_type="image")[0] is True

    # Doi privacy hoac selector -> marker anh mat hieu luc (EXIT_DRYRUN_REQUIRED)
    assert fp.run("MuseTest", image_path=img, caption="x", mode="feed", privacy="public", dry_run=False) == fp.EXIT_DRYRUN_REQUIRED
    monkeypatch.setitem(fp.SELECTORS, "feed_open_btn", "changed-selector")
    assert fp.run("MuseTest", image_path=img, caption="x", mode="feed", privacy="only_me", dry_run=False) == fp.EXIT_DRYRUN_REQUIRED


def test_M2_image_safety_rejects_reels_and_uncertain(tmp_path, monkeypatch):
    img = tmp_path / "photo2.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 512)
    fb_safety.CONFIG_FILE.write_text(
        json.dumps({"MuseTest": {"enabled": True, "require_dryrun": False, "privacy": "only_me"}}),
        encoding="utf-8",
    )

    # Bai anh khong ho tro mode reels
    assert fp.run("MuseTest", image_path=img, caption="x", mode="reels", dry_run=True) == fp.EXIT_ERROR

    # Ton trong STOP va cooldown
    fb_safety.STOP_FILE.write_text("1", encoding="utf-8")
    assert fp.run("MuseTest", image_path=img, caption="x", mode="feed", dry_run=False) == fp.EXIT_COOLDOWN
    fb_safety.STOP_FILE.unlink()

    fb_safety.set_cooldown("MuseTest", "checkpoint", 24.0)
    assert fp.run("MuseTest", image_path=img, caption="x", mode="feed", dry_run=False) == fp.EXIT_COOLDOWN
    fb_safety.COOLDOWN_FILE.unlink()

    # Sau khi bam Dang ma khong xac minh duoc -> EXIT_UNCERTAIN (8)
    fb = FakeBrowser(
        visible={
            fp.SELECTORS["feed_open_btn"]: True,
            fp.SELECTORS["file_input"]: True,
            fp.SELECTORS["caption_box"]: True,
            fp.SELECTORS["privacy_trigger"]: True,
            fp.SELECTORS["post_btn_dialog"]: True,
        },
    )
    _patch_session(monkeypatch, fb)
    monkeypatch.setattr(fp, "_select_privacy", lambda f, p: True)
    monkeypatch.setattr(fp, "_has_file_input", lambda f, timeout_s=15.0: True)
    monkeypatch.setattr(fp, "_wait_upload_ready", lambda *a, **k: None)
    monkeypatch.setattr(fp, "type_human", lambda *a, **k: None)
    monkeypatch.setattr(fp, "_verify_privacy_label", lambda f, p: (True, "Chỉ mình tôi"))
    monkeypatch.setattr(fp, "_verify_posted", lambda *a, **kw: False)
    assert fp.run("MuseTest", image_path=img, caption="Bai anh #fit", mode="feed", privacy="only_me", dry_run=False) == fp.EXIT_UNCERTAIN
    assert fp.SELECTORS["post_btn_dialog"] in fb.clicks


def test_N_deferred_item_does_not_starve_next_video_in_queue(tmp_path, monkeypatch):
    qdir = auto_post.QUEUE_DIR / "MuseQueue"
    qdir.mkdir(parents=True)
    v1 = qdir / "01_first.mp4"
    v2 = qdir / "02_second.mp4"
    v1.write_bytes(b"\x00\x00\x00\x00ftyp" + b"1" * 512)
    v2.write_bytes(b"\x00\x00\x00\x00ftyp" + b"2" * 512)

    fb_safety.CONFIG_FILE.write_text(
        json.dumps({"MuseQueue": {"enabled": True, "require_dryrun": False, "hours": "11-13"}}),
        encoding="utf-8",
    )
    auto_post.MAP_FILE.write_text(
        json.dumps({"profiles": {"MuseQueue": {"fanpages": [{"id": "111", "name": "Page1"}]}}}),
        encoding="utf-8",
    )
    calls = []
    monkeypatch.setattr(auto_post, "run_script", lambda args: (calls.append((args[0], args)), 0)[1])
    monkeypatch.setattr(auto_post, "take_net_slot", lambda who: "tok")
    monkeypatch.setattr(auto_post.net_slot, "release", lambda tok: None)
    monkeypatch.setattr(auto_post, "REQUIRE_KIT", False)
    monkeypatch.setattr(auto_post, "STABLE_SECONDS", 0)
    monkeypatch.setattr(auto_post, "DRY_RUN", False)
    monkeypatch.setattr(auto_post, "fanpage_pages", lambda h, k, f: [{"id": "111", "name": "Page1"}])

    state = {
        "MuseQueue": {
            "01_first.mp4": {
                "fanpage": {"status": "done", "attempts": 0},
                "fb_personal": {"status": "pending", "attempts": 0, "next_at": "2099-01-01T00:00"},
            }
        }
    }
    auto_post.process_profile({"name": "MuseQueue", "auto_post_fanpage": True}, state, dry=False)
    assert len(calls) == 1
    assert calls[0][0] == "fanpage_post.py"
    assert "02_second" in str(calls[0][1])


def test_O_daily_random_upload_hour_host_time(tmp_path, monkeypatch):
    sched = tmp_path / "daily_upload_schedule.json"
    slot = tmp_path / "daily_upload_slot.json"
    monkeypatch.setattr(auto_post, "DAILY_UPLOAD_FILE", sched)
    monkeypatch.setattr(auto_post, "DAILY_SLOT_FILE", slot)
    sched.write_text(json.dumps({"enabled": True, "hours": [8, 9, 10]}), encoding="utf-8")

    # Random gio trong {8, 9, 10} + phut/giay ngau nhien, giu co dinh trong cung 1 ngay
    w1, msg1 = auto_post.daily_random_wait(datetime(2026, 12, 20, 6, 30, 0))
    data = json.loads(slot.read_text(encoding="utf-8"))
    chosen, minute, second = data["hour"], data["minute"], data["second"]
    assert chosen in (8, 9, 10) and 0 <= minute <= 59 and 0 <= second <= 59
    slot_dt = datetime(2026, 12, 20, chosen, minute, second)
    assert w1 == slot_dt
    assert f"{chosen:02d}:{minute:02d}:{second:02d}" in msg1

    # Truoc dung giay -> van cho
    assert auto_post.daily_random_wait(slot_dt - timedelta(seconds=1))[0] == slot_dt

    # Trong dung cua so 1h tu slot_dt -> cho phep dang (None)
    assert auto_post.daily_random_wait(slot_dt + timedelta(seconds=10)) == (None, "")
    assert json.loads(slot.read_text(encoding="utf-8")) == data

    # Sau cua so 1h -> hoan sang ngay hom sau de random lai
    w2, _ = auto_post.daily_random_wait(slot_dt + timedelta(hours=1, seconds=5))
    assert w2 == datetime(2026, 12, 21, 0, 1)
