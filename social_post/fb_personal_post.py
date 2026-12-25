# -*- coding: utf-8 -*-
"""Tu dong dang 1 video len trang ca nhan Facebook (Reels hoac Feed) qua profile FoxProfile.

Tai su dung ha tang FoxProfile (fox_common.py, create_channels.py, fb_safety.py) va khung AutoPost.
Cau hinh doc tu social_post/data/fb_personal.json (xem fb_personal.example.json), mac dinh TAT va fail-closed.

Chay:
    python fb_personal_post.py --profile "Lieu Nhu Yen" --video "clip.mp4" --caption "Noi dung #tag" --dry-run
    python fb_personal_post.py --profile "Lieu Nhu Yen" --video "clip.mp4" --mode reels --privacy only_me

Ma thoat:
    0  = OK
    1  = Loi (co save_shot)
    2  = Thieu file video
    3  = Chua dang nhap / checkpoint / captcha / tai khoan bi han che (dat cooldown)
    5  = FoxProfile chua san sang
    6  = Profile dang trong thoi gian cooldown Facebook hoac bat cong tac STOP
    8  = Da bam Dang nhung chua xac minh duoc ket qua (uncertain, KHONG retry)
    10 = Chua co dry-run dat gan day cho cau hinh hien tai (require_dryrun=true)
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any

import fb_safety
from fanpage_jobs import DATA_DIR, LOG_DIR
from fb_safety import (
    COOLDOWN_FILE,
    EVENTS_FILE,
    EXIT_COOLDOWN,
    EXIT_DRYRUN_REQUIRED,
    EXIT_UNCERTAIN,
    atomic_write_json,
    emit_alert,
    is_in_cooldown,
    set_cooldown,
)
from fox_common import (
    EXIT_ERROR,
    EXIT_FOX_UNAVAILABLE,
    EXIT_NO_FILE,
    EXIT_NOT_LOGGED_IN,
    EXIT_OK,
    FoxError,
    FoxSession,
    FoxUnavailable,
    NotLoggedIn,
    close_work_tab,
    eval_retry,
    log,
    open_work_tab,
    renew_work_tab,
    save_shot,
    wait_for,
)

MAP_FILE = DATA_DIR / "post_map.json"
CONFIG_FILE = DATA_DIR / "fb_personal.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "account": "",              # ten trang ca nhan de bo qua buoc do o "Trang cua ban"
    "mode": "reels",            # reels | feed
    "privacy": "only_me",       # only_me | friends | public
    "max_per_day": 1,           # mac dinh 1 bai/ngay, toi da 2
    "max_per_day_hard_cap": 2,
    "hours": "",                # vi du "11-13, 19-22" (hieu theo gio VN Asia/Ho_Chi_Minh)
    "min_gap_hours": 3.0,       # cach lan dang Facebook gan nhat (ke ca Fanpage) >= 3h
    "jitter_minutes": 15,       # jitter ngau nhien 0..15 phut
    "cooldown_hours": 48.0,     # 24-72h khi gap checkpoint / login / han che
    "require_dryrun": True,     # bat buoc co dry-run dat gan day cho dung mode+privacy truoc khi dang that
    "dryrun_max_age_hours": 48.0,
}

URLS = {
    "home": "https://www.facebook.com/",
    "reels_create": "https://www.facebook.com/reels/create",
}

# Tap trung toan bo selector song ngu EN/VI theo role / aria-label / text (khong dung CSS class tu sinh).
SELECTORS = {
    "file_input": "input[type='file']",
    "feed_open_btn": "role=button[name=/What's on your mind|Bạn đang nghĩ gì/i]",
    "caption_box": (
        "[role='dialog'] [role='textbox'][contenteditable='true'], "
        "[role='textbox'][aria-label*='Describe' i], "
        "[role='textbox'][aria-label*='Mô tả' i], "
        "[role='textbox'][aria-label*='mind' i], "
        "[role='textbox'][aria-label*='nghĩ gì' i], "
        "textarea[placeholder*='Describe' i], "
        "textarea[placeholder*='Mô tả' i], "
        "[role='textbox'][contenteditable='true']"
    ),
    "next_btn_dialog": "role=dialog >> role=button[name=/^\\s*(Next|Tiếp)\\s*$/i] >> visible=true >> nth=-1",
    "next_btn": "role=button[name=/^\\s*(Next|Tiếp)\\s*$/i]",
    "post_btn_dialog": "role=dialog >> role=button[name=/^\\s*(Post|Đăng|Share|Chia sẻ|Publish|Xuất bản)\\s*$/i] >> visible=true >> nth=-1",
    "post_btn": "role=button[name=/^\\s*(Post|Đăng|Share|Chia sẻ|Publish|Xuất bản)\\s*$/i]",
    "privacy_trigger": (
        "role=button[name=/Edit privacy|Chỉnh sửa quyền riêng tư|Audience|Đối tượng|"
        "Public|Công khai|Friends|Bạn bè|Only me|Chỉ mình tôi/i]"
    ),
    "privacy_options": {
        "only_me": "role=radio[name=/Only me|Chỉ mình tôi/i], role=menuitem[name=/Only me|Chỉ mình tôi/i], text=/^\\s*(Only me|Chỉ mình tôi)\\s*$/i",
        "friends": "role=radio[name=/Friends|Bạn bè/i], role=menuitem[name=/Friends|Bạn bè/i], text=/^\\s*(Friends|Bạn bè)\\s*$/i",
        "public": "role=radio[name=/Public|Công khai/i], role=menuitem[name=/Public|Công khai/i], text=/^\\s*(Public|Công khai)\\s*$/i",
    },
    "privacy_confirm_regex": {
        "only_me": r"(Only me|Chỉ mình tôi)",
        "friends": r"(Friends|Bạn bè)",
        "public": r"(Public|Công khai)",
    },
    "done_btn": "role=button[name=/^\\s*(Done|Xong|Save|Lưu)\\s*$/i]",
    "video_processing_text": r"(Processing|Đang xử lý|Uploading|Đang tải lên|\b\d{1,2}%\b)",
    "video_ready_text": r"(Your reel is ready|Thước phim của bạn đã sẵn sàng|100%|Ready to share|Sẵn sàng chia sẻ)",
    "post_success_text": r"(Your reel is being processed|Thước phim của bạn đang được xử lý|Your post has been shared|Đã chia sẻ bài viết|Post published)",
    "discard_dialog_regex": r"(Discard post|Bỏ bài viết|Bỏ thay đổi|Discard changes)",
    "page_mode_regex": r"(Switch back to|Chuyển về trang cá nhân|Manage Page|Quản lý Trang)",
    "login_url_parts": ("/login", "/login.php", "accounts.facebook.com"),
    "checkpoint_url_parts": ("/checkpoint", "/recover", "two_step_verification", "/confirmed_identity"),
    "danger_body_regex": (
        r"(Log in to Facebook|Đăng nhập vào Facebook|"
        r"confirm (?:that )?you'?re (?:a )?human|xác nhận bạn là người thật|"
        r"verify your identity|xác minh danh tính|"
        r"account (?:has been )?(?:restricted|locked|suspended|disabled)|"
        r"tài khoản (?:của bạn )?(?:bị hạn chế|tạm khóa|đã bị vô hiệu hóa)|"
        r"Enter the characters you see|Nhập các ký tự bạn thấy|security check|kiểm tra bảo mật)"
    ),
}


class SafetyStop(NotLoggedIn):
    """Dung ngay khi phat hien checkpoint, captcha, han che tai khoan hoac mat dang nhap."""


def _squash(s: str) -> str:
    return unicodedata.normalize("NFC", re.sub(r"\s+", " ", s or "")).strip()


def human_delay(lo: float = 0.8, hi: float = 3.0) -> None:
    """Nghi ngau nhien giong thao tac nguoi dung."""
    time.sleep(random.uniform(lo, hi))


def load_fb_personal_config(profile: str) -> dict[str, Any]:
    """Doc cau hinh fb_personal tu data/fb_personal.json (uu tien) va post_map.json (fallback), luon an toan."""
    cfg = dict(DEFAULT_CONFIG)

    try:
        raw_map = json.loads(MAP_FILE.read_text(encoding="utf-8"))
        if isinstance(raw_map, dict):
            top_fb = raw_map.get("fb_personal")
            if isinstance(top_fb, dict):
                cfg.update(top_fb)
            prof_entry = (raw_map.get("profiles") or {}).get(profile) or {}
            if isinstance(prof_entry, dict):
                if "auto_post_fb_personal" in prof_entry:
                    cfg["enabled"] = bool(prof_entry["auto_post_fb_personal"])
                if isinstance(prof_entry.get("fb_personal"), dict):
                    cfg.update(prof_entry["fb_personal"])
                if prof_entry.get("hours") and not cfg.get("hours"):
                    cfg["hours"] = prof_entry["hours"]
    except (OSError, ValueError):
        pass

    if CONFIG_FILE.is_file():
        try:
            raw_cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log(f"Canh bao: khong doc duoc {CONFIG_FILE.name} ({exc}) -> dung mac dinh an toan (TAT)")
            return dict(DEFAULT_CONFIG)
        if not isinstance(raw_cfg, dict):
            log(f"Canh bao: {CONFIG_FILE.name} sai dinh dang -> dung mac dinh an toan (TAT)")
            return dict(DEFAULT_CONFIG)
        if isinstance(raw_cfg.get("_default"), dict):
            cfg.update(raw_cfg["_default"])
        if isinstance(raw_cfg.get(profile), dict):
            cfg.update(raw_cfg[profile])

    cfg["enabled"] = bool(cfg.get("enabled", False))
    cfg["account"] = str(cfg.get("account") or "").strip()
    cfg["require_dryrun"] = bool(cfg.get("require_dryrun", True))
    cfg["mode"] = str(cfg.get("mode") or "reels").lower()
    if cfg["mode"] not in ("reels", "feed"):
        cfg["mode"] = "reels"
    cfg["privacy"] = str(cfg.get("privacy") or "only_me").lower()
    if cfg["privacy"] not in ("only_me", "friends", "public"):
        cfg["privacy"] = "only_me"
    try:
        cfg["max_per_day"] = max(1, min(int(cfg.get("max_per_day") or 1), int(cfg["max_per_day_hard_cap"])))
    except (TypeError, ValueError):
        cfg["max_per_day"] = 1
    try:
        cfg["min_gap_hours"] = max(3.0, float(cfg.get("min_gap_hours") or 3.0))
    except (TypeError, ValueError):
        cfg["min_gap_hours"] = 3.0
    try:
        cfg["cooldown_hours"] = min(72.0, max(24.0, float(cfg.get("cooldown_hours") or 48.0)))
    except (TypeError, ValueError):
        cfg["cooldown_hours"] = 48.0
    try:
        cfg["dryrun_max_age_hours"] = max(1.0, float(cfg.get("dryrun_max_age_hours") or 48.0))
    except (TypeError, ValueError):
        cfg["dryrun_max_age_hours"] = 48.0
    return cfg


def check_safety(fb: Any, profile: str, cooldown_hours: float, video_name: str = "") -> None:
    """Dung ngay neu phat hien login, checkpoint, captcha hoac tai khoan bi han che."""
    cur = (fb.url() or "").lower()
    if any(p in cur for p in SELECTORS["login_url_parts"] + SELECTORS["checkpoint_url_parts"]):
        reason = f"Phat hien URL an toan/dang nhap: {cur[:120]}"
        until = set_cooldown(profile, reason, cooldown_hours)
        emit_alert(profile, video_name, "checkpoint", f"{reason} (cooldown toi {until or '?'})")
        raise SafetyStop(reason)
    body = eval_retry(fb, "() => document.body ? document.body.innerText.slice(0, 4000) : ''") or ""
    m = re.search(SELECTORS["danger_body_regex"], str(body), re.I)
    if m:
        reason = f"Phat hien canh bao an toan Facebook: {m.group(0)}"
        until = set_cooldown(profile, reason, cooldown_hours)
        emit_alert(profile, video_name, "checkpoint", f"{reason} (cooldown toi {until or '?'})")
        raise SafetyStop(reason)


CLEAR_PAGE_ACTOR_JS = """() => {
  const m = document.cookie.match(/(?:^|; )i_user=([^;]*)/);
  if (!m) return "";
  for (const d of ["", "; domain=.facebook.com", "; domain=" + location.hostname])
    document.cookie = "i_user=; Max-Age=0; path=/" + d;
  return m[1] || "?";
}"""


def _ensure_personal_actor(fb: Any) -> None:
    """Neu phien dang o tu cach Trang (co i_user), xoa cookie i_user va tai lai trang chu Facebook."""
    actor = eval_retry(fb, CLEAR_PAGE_ACTOR_JS)
    if actor:
        log(f"Facebook dang o tu cach Trang (i_user={actor}) -> xoa i_user va tai lai trang chu")
        _navigate_safe(fb, URLS["home"])
        human_delay(1.5, 3.0)


def _read_fb_cookies(fb: Any) -> dict[str, str] | None:
    """Doc cookie Facebook (uu tien context/client neu co .cookies(), khong thi document.cookie). Tra None neu loi."""
    try:
        if hasattr(fb, "cookies"):
            items = fb.cookies()
            if isinstance(items, dict):
                return {str(k): str(v) for k, v in items.items()}
            if isinstance(items, list):
                return {str(c.get("name")): str(c.get("value", "")) for c in items if isinstance(c, dict) and c.get("name")}
        raw = eval_retry(fb, "() => (typeof document !== 'undefined' && document.cookie) ? document.cookie : ''")
        if raw is None:
            return None
        out: dict[str, str] = {}
        for part in str(raw).split(";"):
            k, sep, v = part.strip().partition("=")
            if sep and k:
                out[k] = v
        return out
    except Exception as exc:
        log(f"Loi doc cookie Facebook: {exc}")
        return None


def _confirm_personal_mode(fb: Any, personal_name: str = "", expected_account: str = "") -> tuple[bool, str]:
    """Xac nhan tu cach trang ca nhan fail-closed qua cookie (co c_user, KHONG co i_user) va kiem tra giao dien Trang."""
    cookies = _read_fb_cookies(fb)
    if cookies is None:
        return False, "khong doc duoc cookie Facebook (fail-closed)"

    i_user = (cookies.get("i_user") or "").strip()
    if i_user:
        return False, f"dang o tu cach Trang (co cookie i_user={i_user})"

    c_user = (cookies.get("c_user") or "").strip()
    if not c_user:
        return False, "khong thay cookie dang nhap c_user (chua dang nhap hoac khong doc duoc)"

    body = str(eval_retry(fb, "() => document.body ? document.body.innerText.slice(0, 2500) : ''") or "")
    if re.search(SELECTORS["page_mode_regex"], body, re.I):
        return False, "dang o tu cach Trang (giao dien Quan ly Trang / Chuyen ve trang ca nhan)"

    return True, f"xac nhan trang ca nhan (c_user={c_user[:4]}***, khong co i_user)"


def _has_autocomplete_popup(fb: Any) -> bool:
    return bool(
        eval_retry(
            fb,
            "() => !![...document.querySelectorAll('[role=listbox],[role=option]')].find(e => e.offsetParent !== null)",
        )
    )


def _has_discard_dialog(fb: Any) -> bool:
    body = str(eval_retry(fb, "() => [...document.querySelectorAll('[role=dialog]')].map(d => d.innerText||'').join(' ')") or "")
    return bool(re.search(SELECTORS["discard_dialog_regex"], body, re.I))


def _has_composer_dialog(fb: Any) -> bool:
    """True neu van con hop thoai soan bai (role=dialog chua textbox)."""
    return bool(
        eval_retry(
            fb,
            "() => !![...document.querySelectorAll('[role=dialog]')].find(d => d.querySelector('[role=textbox]'))",
        )
    )


def type_human(fb: Any, selector: str, text: str, mode: str = "reels") -> None:
    """Go caption tung doan ngan; chi Escape khi that su thay popup goi y, va kiem tra lai noi dung sau khi go."""
    fb.click(selector, timeout=15_000)
    human_delay(0.5, 1.2)
    fb.press("Control+A")
    fb.press("Backspace")
    human_delay(0.3, 0.8)
    lines = text.strip().split("\n")
    for idx, line in enumerate(lines):
        pos = 0
        while pos < len(line):
            step = random.randint(4, 12)
            chunk = line[pos : pos + step]
            fb.keyboard_type(chunk)
            pos += step
            time.sleep(random.uniform(0.05, 0.18))
        if re.search(r"[#@]\S+$", line):
            fb.keyboard_type(" ")
            time.sleep(0.15)
            if _has_autocomplete_popup(fb):
                fb.keyboard_type(" ")
                time.sleep(0.15)
        if idx < len(lines) - 1:
            if _has_autocomplete_popup(fb):
                fb.press("Escape")
                time.sleep(0.1)
            fb.press("Enter")
            time.sleep(random.uniform(0.2, 0.6))

    if _has_discard_dialog(fb):
        raise RuntimeError("Xuat hien hop thoai Bo bai viet khi nhap caption -> DUNG, KHONG dang")
    if mode == "feed" and not _has_composer_dialog(fb):
        raise RuntimeError("Hop thoai soan bai bi dong ngoai y muon khi nhap caption -> DUNG, KHONG dang")
    actual = _squash(str(fb.text_of(selector) or ""))
    expected = _squash(text)
    if expected and (not actual or expected[:30] not in actual):
        raise RuntimeError(f"Caption trong o nhap khong khop mong doi ({actual[:40]!r}) -> DUNG, KHONG dang")


def _navigate_safe(fb: Any, url: str) -> None:
    """Dieu huong co thu lai toi da 1 lan cho loi mang tam thoi (CHI dung truoc buoc bam Dang)."""
    for attempt in range(2):
        try:
            fb.navigate(url, wait_until="domcontentloaded")
            return
        except FoxError as exc:
            if attempt == 0 and (exc.is_timeout or exc.status in (502, 504)):
                log(f"Loi mang tam thoi khi mo {url} ({exc}), thu lai 1 lan...")
                time.sleep(3)
                continue
            raise


def _pick_visible_btn(fb: Any, *selectors: str, timeout_s: float = 5.0) -> str | None:
    """Tra ve selector dau tien dang hien thi trong cac selector uu tien (uu tien nut trong dialog)."""
    deadline = time.time() + timeout_s
    while True:
        for sel in selectors:
            if fb.wait_visible(sel, 0.5):
                return sel
        if time.time() >= deadline:
            return None
        time.sleep(0.4)


def _wait_upload_ready(
    fb: Any,
    profile: str,
    cooldown_hours: float,
    media_name: str,
    timeout_s: float,
    media_label: str = "video",
) -> None:
    """Cho media tai len va xu ly xong: het trang thai dang tai/xu ly hoac co thong bao san sang, kem nut bat."""
    deadline = time.time() + timeout_s
    proc_re = SELECTORS["video_processing_text"]
    ready_re = SELECTORS["video_ready_text"]
    while time.time() < deadline:
        check_safety(fb, profile, cooldown_hours, media_name)
        state = eval_retry(
            fb,
            f"""() => {{
                const body = document.body ? document.body.innerText : '';
                const btns = [...document.querySelectorAll('button,[role=button]')];
                const act = btns.find(b => /^\\s*(Next|Tiếp|Post|Đăng|Share|Chia sẻ)\\s*$/i.test((b.innerText||'').trim()));
                const disabled = act ? (act.disabled || act.getAttribute('aria-disabled') === 'true') : true;
                const processing = new RegExp({json.dumps(proc_re)}, 'i').test(body);
                const readyText = new RegExp({json.dumps(ready_re)}, 'i').test(body);
                return {{hasBtn: !!act, disabled, processing, readyText}};
            }}""",
        ) or {}
        if state.get("hasBtn") and not state.get("disabled"):
            if state.get("readyText") or not state.get("processing"):
                return
        time.sleep(3)
    raise TimeoutError(f"Qua {timeout_s:g}s ma {media_label} chua xu ly xong")


def _read_privacy_label(fb: Any) -> str:
    """Doc nhan quyen rieng tu hien tai tren giao dien."""
    btn_text = ""
    try:
        btn_text = str(fb.text_of(SELECTORS["privacy_trigger"]) or "").strip()
    except Exception:
        btn_text = ""
    if not btn_text:
        btn_text = str(
            eval_retry(
                fb,
                "() => { const b = [...document.querySelectorAll('button,[role=button]')]"
                ".find(e => /Edit privacy|Chỉnh sửa quyền riêng tư|Audience|Đối tượng|"
                "Public|Công khai|Friends|Bạn bè|Only me|Chỉ mình tôi/i"
                ".test((e.getAttribute('aria-label')||'') + ' ' + (e.innerText||'')));"
                "return b ? ((b.innerText||'') + ' ' + (b.getAttribute('aria-label')||'')).trim() : ''; }",
            )
            or ""
        ).strip()
    return btn_text


def _verify_privacy_label(fb: Any, privacy: str) -> tuple[bool, str]:
    """Xac nhan nhan quyen rieng tu tren giao dien khop voi `privacy`."""
    confirm_re = SELECTORS["privacy_confirm_regex"].get(privacy, "")
    if not confirm_re:
        return False, ""
    btn_text = _read_privacy_label(fb)
    if not btn_text or not re.search(confirm_re, btn_text, re.I):
        return False, btn_text
    return True, btn_text


def _select_privacy(fb: Any, privacy: str) -> bool:
    """Chon quyen rieng tu fail-closed: chi tra True khi da bam dung lua chon VA doc lai xac nhan dung nhan."""
    opt_sel = SELECTORS["privacy_options"].get(privacy)
    if not opt_sel or not SELECTORS["privacy_confirm_regex"].get(privacy):
        return False
    if not fb.wait_visible(SELECTORS["privacy_trigger"], 5):
        log(f"Khong thay nut chon quyen rieng tu cho '{privacy}'")
        return False
    fb.click(SELECTORS["privacy_trigger"], timeout=10_000)
    human_delay(0.8, 1.5)
    for part in [s.strip() for s in opt_sel.split(",")]:
        if fb.wait_visible(part, 3):
            fb.click(part, timeout=10_000)
            human_delay(0.6, 1.2)
            if fb.wait_visible(SELECTORS["done_btn"], 3):
                fb.click(SELECTORS["done_btn"], timeout=10_000)
                human_delay(0.5, 1.0)
            ok, btn_text = _verify_privacy_label(fb, privacy)
            if not ok:
                log(f"Khong xac nhan duoc quyen rieng tu '{privacy}' tren giao dien (doc duoc: {btn_text!r})")
                return False
            log(f"Da chon va xac nhan quyen rieng tu: {privacy} ({btn_text!r})")
            return True
    log(f"Khong tim thay lua chon quyen rieng tu '{privacy}' trong hop thoai")
    return False


def _bring_work_tab_front(fb: Any) -> None:
    if getattr(fb, "tab", None) is not None and hasattr(fb, "tab_select"):
        try:
            fb.tab_select(fb.tab)
        except Exception:
            pass


def _has_file_input(fb: Any, timeout_s: float = 15.0) -> bool:
    """True neu input[type='file'] hien thi hoac da co trong DOM (Reels thuong an input file)."""
    return wait_for(
        lambda: bool(
            fb.wait_visible(SELECTORS["file_input"], 0.4)
            or eval_retry(fb, "() => document.querySelectorAll(\"input[type='file']\").length > 0")
        ),
        timeout_s=timeout_s,
        interval=1.0,
    )


def _open_composer_and_wait_input(
    fb: Any,
    profile: str,
    cooldown_hours: float,
    video_name: str,
    mode: str,
    t0: float,
) -> None:
    """Mo giao dien tao bai/Reels va cho input[type='file']; neu ket man hinh logo thi lam moi tab toi da 1 lan."""
    for attempt in range(2):
        if mode == "reels":
            log(f"[{time.time()-t0:.1f}s] Mo trang tao Reels ca nhan" + (" (thu lai tab moi)" if attempt else ""))
            _navigate_safe(fb, URLS["reels_create"])
        else:
            if attempt:
                _navigate_safe(fb, URLS["home"])
                human_delay(1.5, 3.0)
            log(f"[{time.time()-t0:.1f}s] Mo hop tao bai viet tren trang chu" + (" (thu lai tab moi)" if attempt else ""))
            if not fb.wait_visible(SELECTORS["feed_open_btn"], 20):
                if attempt == 0:
                    _bring_work_tab_front(fb)
                    renew_work_tab(fb)
                    check_safety(fb, profile, cooldown_hours, video_name)
                    ok_m, msg_m = _confirm_personal_mode(fb)
                    if not ok_m:
                        raise RuntimeError(f"Mat tu cach trang ca nhan sau khi lam moi tab ({msg_m}) -> KHONG dang")
                    continue
                raise RuntimeError("Khong thay nut mo hop tao bai viet tren trang chu")
            fb.click(SELECTORS["feed_open_btn"], timeout=15_000)

        human_delay(1.0, 2.2)
        check_safety(fb, profile, cooldown_hours, video_name)
        _bring_work_tab_front(fb)
        if _has_file_input(fb, timeout_s=15.0):
            return
        if attempt == 0:
            log(f"[{time.time()-t0:.1f}s] Chua thay input[type='file'] (co the ket man hinh logo) -> tab_select + renew_work_tab (1/1)")
            _bring_work_tab_front(fb)
            if _has_file_input(fb, timeout_s=5.0):
                return
            renew_work_tab(fb)
            _navigate_safe(fb, URLS["home"])
            human_delay(1.5, 2.5)
            check_safety(fb, profile, cooldown_hours, video_name)
            ok_m, msg_m = _confirm_personal_mode(fb)
            if not ok_m:
                raise RuntimeError(f"Mat tu cach trang ca nhan sau khi lam moi tab ({msg_m}) -> KHONG dang")
    raise TimeoutError("Khong thay input[type='file'] sau khi lam moi tab (co the ket man hinh logo) -> KHONG dang")


def _advance_to_reels_settings(fb: Any, t0: float) -> None:
    """O mode reels, bam nut 'Tiep'/'Next' (toi da 2 lan, chi nut Next/Tiep) de sang buoc Cai dat."""
    for step in range(2):
        if _pick_visible_btn(
            fb, SELECTORS["privacy_trigger"], SELECTORS["post_btn_dialog"], SELECTORS["post_btn"], timeout_s=2
        ):
            return
        nxt = _pick_visible_btn(fb, SELECTORS["next_btn_dialog"], SELECTORS["next_btn"], timeout_s=10)
        if not nxt:
            break
        log(f"[{time.time()-t0:.1f}s] Bam Tiep sang buoc Cai dat Reels (lan {step + 1}/2)")
        fb.click(nxt, timeout=15_000)
        human_delay(1.2, 2.5)
    if not _pick_visible_btn(
        fb, SELECTORS["privacy_trigger"], SELECTORS["post_btn_dialog"], SELECTORS["post_btn"], timeout_s=10
    ):
        raise RuntimeError("Khong toi duoc buoc Cai dat cua Reels -> KHONG dang")


def _verify_posted(
    fb: Any,
    profile: str,
    cooldown_hours: float,
    video_name: str,
    mode: str,
    timeout_s: float = 60.0,
) -> bool:
    """Xac minh sau khi bam Dang: luon check_safety truoc khi ket luan thanh cong."""
    def _done() -> bool:
        check_safety(fb, profile, cooldown_hours, video_name)
        body = str(eval_retry(fb, "() => document.body ? document.body.innerText : ''") or "")
        if re.search(SELECTORS["post_success_text"], body, re.I):
            return True
        cur = (fb.url() or "").lower()
        if mode == "reels":
            return bool(cur.startswith("http") and "/reels/create" not in cur)
        return not _has_composer_dialog(fb)

    return wait_for(_done, timeout_s=timeout_s, interval=2.0)


def _extract_post_url(fb: Any) -> str:
    """Lay URL bai vua dang neu trinh duyet da dieu huong hoac hien link."""
    cur = fb.url() or ""
    if any(k in cur for k in ("/reel/", "/posts/", "/videos/", "story_fbid=")):
        return cur
    found = eval_retry(
        fb,
        """() => {
            const a = [...document.querySelectorAll('a[href]')].find(x =>
                /\\/(reel|posts|videos)\\//.test(x.href)
            );
            return a ? a.href : '';
        }""",
    )
    return str(found or "")


def run(
    profile: str,
    video_path: Path | None = None,
    caption: str = "",
    mode: str = "reels",
    privacy: str = "only_me",
    dry_run: bool = False,
    keep_open: bool = False,
    upload_wait: float = 600.0,
    skip_dryrun_check: bool = False,
    image_path: Path | None = None,
    topic: str = "",
    post_map_path: Path | str | None = None,
) -> int:
    """Chay luong dang video hoac anh+chu len trang ca nhan Facebook (fail-closed)."""
    t0 = time.time()
    # Phase 2.2+: Enforce PublishingPolicyGuard at run() boundary so direct Python imports cannot bypass.
    if not dry_run:
        root_dir = Path(__file__).resolve().parent.parent
        sys.path.insert(0, str(root_dir))
        from social_manager.publishing_guard import EXIT_POLICY_BLOCKED, enforce_cli_policy_guard
        verdict = enforce_cli_policy_guard(
            platform="fb_personal",
            channel_id=profile,
            topic=topic,
            media_path=video_path or image_path,
            post_map_path=post_map_path,
            source="func:fb_personal_post.run",
        )
        if not verdict["allowed"]:
            log(f"POLICY_BLOCKED ({verdict['reason_code']}): {verdict['detail']}")
            return EXIT_POLICY_BLOCKED
    if fb_safety.is_emergency_stopped():
        log("DUNG KHAN CAP: phat hien file data/fb_personal.STOP -> ngung moi tac vu fb_personal")
        return EXIT_COOLDOWN

    if (video_path is None) == (image_path is None):
        log("LOI: phai chi dinh dung 1 trong --video hoac --image")
        return EXIT_ERROR

    is_image = image_path is not None
    if is_image and mode != "feed":
        log("LOI: bai anh+chu chi ho tro --mode feed")
        return EXIT_ERROR

    media_path = image_path if is_image else video_path
    assert media_path is not None
    media_type = "image" if is_image else "video"
    media_label = "anh" if is_image else "video"

    if not media_path.is_file():
        log(f"Khong tim thay file {media_label}: {media_path}")
        return EXIT_NO_FILE

    cfg = load_fb_personal_config(profile)
    in_cd, cd_msg = is_in_cooldown(profile)
    if in_cd:
        log(f"Profile '{profile}' dang trong {cd_msg} -> bo qua")
        return EXIT_COOLDOWN

    sig = fb_safety.config_signature(mode, privacy, SELECTORS, media_type=media_type)
    max_age = 0.0 if is_image else cfg["dryrun_max_age_hours"]
    if not dry_run and cfg.get("require_dryrun", True) and not skip_dryrun_check:
        ok_dr, why_dr = fb_safety.check_dryrun_marker(
            profile, mode, privacy, sig, max_age, media_type=media_type
        )
        if not ok_dr:
            log(f"KHONG dang that: {why_dr} (hay chay --dry-run truoc hoac dung --skip-dryrun-check)")
            return EXIT_DRYRUN_REQUIRED

    session: FoxSession | None = None
    fb: Any = None
    try:
        session = FoxSession(profile, keep_open=keep_open)
        fb = session.__enter__()
    except FoxUnavailable as exc:
        log(f"LOI FoxProfile: {exc}")
        return EXIT_FOX_UNAVAILABLE
    except Exception as exc:
        log(f"LOI mo FoxSession: {exc}")
        if session is not None:
            session.__exit__()
        return EXIT_ERROR

    clicked = False
    try:
        open_work_tab(fb)
        log(f"[{time.time()-t0:.1f}s] Mo Facebook va kiem tra dang nhap/tu cach trang ca nhan")
        _navigate_safe(fb, URLS["home"])
        human_delay(1.5, 3.0)
        check_safety(fb, profile, cfg["cooldown_hours"], media_path.name)

        _ensure_personal_actor(fb)
        check_safety(fb, profile, cfg["cooldown_hours"], media_path.name)
        ok_mode, mode_msg = _confirm_personal_mode(fb)
        log(f"[{time.time()-t0:.1f}s] Kiem tra tu cach trang ca nhan: {mode_msg}")
        if not ok_mode:
            raise RuntimeError(f"Khong xac nhan duoc tu cach trang ca nhan ({mode_msg}) -> KHONG dang")

        human_delay(2.0, 4.0)

        _open_composer_and_wait_input(fb, profile, cfg["cooldown_hours"], media_path.name, mode, t0)

        log(f"[{time.time()-t0:.1f}s] Upload {media_label}: {media_path}")
        fb.upload([media_path], input_selector=SELECTORS["file_input"], timeout=30_000)
        human_delay(1.5, 3.0)

        wait_s = min(upload_wait, 120.0) if is_image else upload_wait
        log(f"[{time.time()-t0:.1f}s] Cho tai {media_label} (toi da {wait_s:g}s)")
        _wait_upload_ready(fb, profile, cfg["cooldown_hours"], media_path.name, wait_s, media_label=media_label)
        human_delay(0.8, 1.8)

        if mode == "reels" and not fb.wait_visible(SELECTORS["caption_box"], 4):
            nxt = _pick_visible_btn(fb, SELECTORS["next_btn_dialog"], SELECTORS["next_btn"], timeout_s=10)
            if nxt:
                fb.click(nxt, timeout=15_000)
                human_delay(1.2, 2.5)
                if not fb.wait_visible(SELECTORS["caption_box"], 2):
                    nxt2 = _pick_visible_btn(fb, SELECTORS["next_btn_dialog"], SELECTORS["next_btn"], timeout_s=4)
                    if nxt2:
                        fb.click(nxt2, timeout=15_000)
                        human_delay(1.2, 2.5)

        if caption.strip():
            if not fb.wait_visible(SELECTORS["caption_box"], 20):
                raise TimeoutError("Khong thay o nhap caption")
            log(f"[{time.time()-t0:.1f}s] Nhap caption ({len(caption)} ky tu)")
            type_human(fb, SELECTORS["caption_box"], caption, mode=mode)
            human_delay(0.8, 1.8)

        if mode == "reels":
            _advance_to_reels_settings(fb, t0)

        if not _select_privacy(fb, privacy):
            msg = f"khong dat/xac nhan duoc privacy {privacy}"
            if dry_run:
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                shot_path = LOG_DIR / f"dryrun_fb_personal_{media_path.stem}_privacy_fail.png"
                save_shot(fb, shot_path)
                log(f"--dry-run: {msg} (anh: {shot_path})")
            raise RuntimeError(msg)

        human_delay(0.8, 1.5)

        if dry_run:
            post_seen = _pick_visible_btn(fb, SELECTORS["post_btn_dialog"], SELECTORS["post_btn"], timeout_s=5)
            log(f"[{time.time()-t0:.1f}s] --dry-run: nut Dang {'DA THAY (' + post_seen + ')' if post_seen else 'KHONG THAY'} (KHONG bam)")
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            prefix = "dryrun_fb_personal_img_" if is_image else "dryrun_fb_personal_"
            shot_path = LOG_DIR / f"{prefix}{media_path.stem}.png"
            save_shot(fb, shot_path)
            fb_safety.record_dryrun_ok(profile, mode, privacy, sig, media_type=media_type)
            log(f"[{time.time()-t0:.1f}s] --dry-run: dat ({mode_msg}), da luu marker dryrun ({media_type}), chup {shot_path}, KHONG bam Dang")
            return EXIT_OK

        for _ in range(2):
            if _pick_visible_btn(fb, SELECTORS["post_btn_dialog"], SELECTORS["post_btn"], timeout_s=4):
                break
            nxt = _pick_visible_btn(fb, SELECTORS["next_btn_dialog"], SELECTORS["next_btn"], timeout_s=3)
            if nxt:
                fb.click(nxt, timeout=15_000)
                human_delay(1.0, 2.0)

        post_sel = _pick_visible_btn(fb, SELECTORS["post_btn_dialog"], SELECTORS["post_btn"], timeout_s=20)
        if not post_sel:
            raise TimeoutError("Khong thay nut Dang/Post/Share")
        ok_pre_post, pre_post_msg = _confirm_personal_mode(fb)
        if not ok_pre_post:
            raise RuntimeError(f"Mat xac nhan trang ca nhan ngay truoc khi bam Dang ({pre_post_msg}) -> KHONG dang")
        ok_priv_pre, priv_pre_txt = _verify_privacy_label(fb, privacy)
        if not ok_priv_pre:
            raise RuntimeError(
                f"Quyen rieng tu ngay truoc khi bam Dang khong khop '{privacy}' ({priv_pre_txt!r}) -> KHONG dang"
            )
        log(f"[{time.time()-t0:.1f}s] Bam nut Dang ({media_type}, {mode}, {privacy})")
        fb.click(post_sel, timeout=15_000)
        clicked = True  # Tu day tro di KHONG duoc retry: moi loi tra EXIT_UNCERTAIN

        check_safety(fb, profile, cfg["cooldown_hours"], media_path.name)
        ok = _verify_posted(fb, profile, cfg["cooldown_hours"], media_path.name, mode, timeout_s=60.0)
        if not ok:
            msg = "Da bam Dang nhung khong xac minh duoc bai da len -> can kiem tra tay"
            log(f"KHONG CHAC CHAN: {msg}")
            emit_alert(profile, media_path.name, "uncertain", msg)
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            save_shot(fb, LOG_DIR / f"uncertain_fb_personal_{media_path.stem}.png")
            return EXIT_UNCERTAIN

        post_url = _extract_post_url(fb)
        if post_url:
            print(f"FB_PERSONAL_URL: {post_url}", flush=True)
        log(f"[{time.time()-t0:.1f}s] Hoan tat dang trang ca nhan (xac_minh=True)")
        return EXIT_OK
    except SafetyStop as exc:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        save_shot(fb, LOG_DIR / f"safety_fb_personal_{media_path.stem}.png")
        if clicked:
            msg = f"Canh bao an toan SAU khi bam Dang (bai co the da len): {exc}"
            log(f"KHONG CHAC CHAN: {msg}")
            emit_alert(profile, media_path.name, "uncertain", msg)
            return EXIT_UNCERTAIN
        log(f"DUNG AN TOAN: {exc}")
        return EXIT_NOT_LOGGED_IN
    except Exception as exc:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        save_shot(fb, LOG_DIR / f"error_fb_personal_{media_path.stem}.png")
        if clicked:
            msg = f"Loi SAU khi bam Dang (bai co the da len): {exc}"
            log(f"KHONG CHAC CHAN: {msg}")
            emit_alert(profile, media_path.name, "uncertain", msg)
            return EXIT_UNCERTAIN
        log(f"LOI: {exc}")
        return EXIT_ERROR
    finally:
        if fb is not None:
            close_work_tab(fb)
        if session is not None:
            session.__exit__()


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Tu dong dang video hoac anh+chu len trang ca nhan Facebook qua FoxProfile")
    ap.add_argument("--profile", required=True, help="Ten profile FoxProfile")
    media_grp = ap.add_mutually_exclusive_group(required=True)
    media_grp.add_argument("--video", default="", help="Duong dan file video")
    media_grp.add_argument("--image", default="", help="Duong dan file anh (anh + chu, mac dinh --mode feed)")
    ap.add_argument("--caption", default="", help="Noi dung caption + hashtag")
    ap.add_argument("--caption-file", default="", help="Doc caption tu file .txt (UTF-8)")
    ap.add_argument("--mode", choices=("reels", "feed"), default=None, help="Che do dang: reels (video) hoac feed (video/anh)")
    ap.add_argument(
        "--privacy",
        choices=("only_me", "friends", "public"),
        default=None,
        help="Quyen rieng tu (mac dinh lay tu config, lan dau only_me)",
    )
    ap.add_argument("--upload-wait", type=float, default=600.0, help="So giay cho media xu ly xong")
    ap.add_argument("--dry-run", "--no-post", dest="dry_run", action="store_true", help="Chay thu, KHONG bam Dang")
    ap.add_argument("--skip-dryrun-check", action="store_true", help="Bo qua kiem tra marker dry-run (chi dung thu cong)")
    ap.add_argument("--keep-open", action="store_true", help="Khong dong profile sau khi xong")
    ap.add_argument("--topic", default="", help="Chu de noi dung de kiem tra PublishingPolicyGuard")
    a = ap.parse_args()

    cfg = load_fb_personal_config(a.profile)
    image_path = Path(a.image) if a.image else None
    video_path = Path(a.video) if a.video else None
    if not a.dry_run:
        root_dir = Path(__file__).resolve().parent.parent
        sys.path.insert(0, str(root_dir))
        from social_manager.publishing_guard import EXIT_POLICY_BLOCKED, enforce_cli_policy_guard
        verdict = enforce_cli_policy_guard(
            platform="fb_personal",
            channel_id=a.profile,
            topic=a.topic,
            media_path=video_path or image_path,
            source="cli:fb_personal_post",
        )
        if not verdict["allowed"]:
            print(f"POLICY_BLOCKED ({verdict['reason_code']}): {verdict['detail']}", file=sys.stderr)
            sys.exit(EXIT_POLICY_BLOCKED)
    mode = a.mode or ("feed" if image_path is not None else cfg["mode"])
    privacy = a.privacy or cfg["privacy"]
    caption = a.caption
    if a.caption_file:
        caption = Path(a.caption_file).read_text(encoding="utf-8")

    sys.exit(
        run(
            profile=a.profile,
            video_path=video_path,
            image_path=image_path,
            caption=caption,
            mode=mode,
            privacy=privacy,
            dry_run=a.dry_run,
            keep_open=a.keep_open,
            upload_wait=a.upload_wait,
            skip_dryrun_check=a.skip_dryrun_check,
        )
    )


if __name__ == "__main__":
    main()
