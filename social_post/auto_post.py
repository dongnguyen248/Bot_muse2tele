# -*- coding: utf-8 -*-
"""
Tu dong dang bai cho cac profile FoxProfile da tick "Tu dong dang len fanpage / TikTok / kenh YouTube" tren dashboard.

Moi profile co 1 thu muc hang doi:  <SOCIAL_QUEUE_DIR>\\<ten profile>\\
(mac dinh SOCIAL_QUEUE_DIR = Muse2Tele\\Videos\\downloads\\social_queue, nam trong FOXPROFILE_UPLOAD_DIRS).
Bo file vao do la xong:
  - video (.mp4 .mov .webm .mkv .m4v): dang len TikTok, fanpage, kenh YouTube (theo o tick)
  - anh cover YouTube: <ten video>.cover1.jpg .. .cover3.jpg (png / webp cung duoc) canh video: 1 anh = thumbnail,
    2-3 anh = YouTube "Thu nghiem va so sanh". Anh cover khong dang thanh bai anh len fanpage.
  - YouTube: dong dau caption = tieu de, phan con lai = mo ta; kenh = handle trong Bang dang bai
  - anh (.jpg .jpeg .png .webp): dang bai anh len fanpage (TikTok bo qua)
  - caption: file .txt cung ten (vd clip1.mp4 + clip1.txt); khong co thi dung ten file
  - Trang / tai khoan dang: theo "Bang dang bai" tren dashboard (social_post\\data\\post_map.json, post_routes.py):
    video trong hang doi cua 1 profile len cac kenh "routes" cua profile do (kenh cua profile bat ky; khong co route =
    kenh chinh no giu). Moi kenh dang trong trinh duyet cua profile GIU kenh (proxy cua profile do). Chua map thi KHONG
    dang (cho 30 phut roi xem lai); tai khoan dang nhap o profile giu kenh khong khop (Trang khong thuoc tai khoan,
    TikTok khac @) thi bo dich do ngay, khong thu lai.
  - Bang dang bai con co: so bai toi da / ngay va khung gio dang (vd 11-13, 19-23) cua profile giu kenh, dem theo
    tung kenh (2 nguon cung do vao 1 kenh dung chung gioi han); chua toi luot thi hen lai. Cung 1 video (dau van tay noi dung, doi ten van nhan ra) khong dang 2 lan len cung Trang / tai khoan
    TikTok (lich su: data\\posted_history.json, giu 90 ngay).
  - pages.txt (tuy chon): moi dong 1 ten Trang hoac Page ID de chi dang len mot phan cac Trang da map
Dang xong file chuyen sang done\\, loi qua nhieu lan thi sang failed\\. Trang thai: social_post\\data\\auto_post_state.json.

Chay:  python auto_post.py            (vong lap, quet moi 60s)
       python auto_post.py --once     (quet 1 lan roi thoat)
       python auto_post.py --dry-run  (chay het cac buoc nhung KHONG bam Dang)
"""

import argparse
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

import fanpage_jobs
import fb_personal_post
import fb_safety
import net_slot
import post_kit
import post_routes
import queue_dirs
import video_names
from fanpage_jobs import BASE_DIR, DATA_DIR, LOG_DIR, ROOT_DIR

fanpage_jobs.load_env()

FOX_URL = os.environ.get("FOXPROFILE_URL", "http://127.0.0.1:8090").rstrip("/")
FOX_TOKEN = os.environ.get("FOXPROFILE_API_TOKEN", "")
# o chinh / o du phong (queue_dirs.py): doc 1 lan luc khoi dong, doi o thi bot khoi dong lai app (2026-11-23)
QUEUE_DIR = queue_dirs.active()
STATE_FILE = DATA_DIR / "auto_post_state.json"
JOBS_DIR = DATA_DIR / "jobs"

VIDEO_EXT = {".mp4", ".mov", ".webm", ".mkv", ".m4v"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
STABLE_SECONDS = 30          # file phai dung yen bay nhieu giay (chep xong) moi dang
MAX_ATTEMPTS = 3             # so lan loi toi da moi dich (tiktok / fanpage) truoc khi bo
RUN_TIMEOUT = 3600           # 1 lan chay script dang bai toi da bay nhieu giay
EXIT_NOT_LOGGED_IN = 3
EXIT_FOX = (4, 5)            # FoxProfile chua san sang: thu lai sau, khong tinh lan loi
EXIT_WRONG_ACCOUNT = 6       # Trang / tai khoan TikTok dang nhap khong khop bang dang bai: bo ngay
EXIT_COOLDOWN = fb_safety.EXIT_COOLDOWN  # 6: profile dang trong cooldown Facebook (checkpoint/han che)
EXIT_UNCERTAIN = fb_safety.EXIT_UNCERTAIN  # 8: da bam Dang nhung chua xac minh duoc (KHONG retry)
EXIT_DRYRUN_REQUIRED = fb_safety.EXIT_DRYRUN_REQUIRED  # 10: chua co dry-run dat gan day cho cau hinh hien tai
EXIT_DAILY_LIMIT = 7         # YouTube: kenh dat gioi han tai len hang ngay -> hen lai sau 24h, khong tinh lan loi
VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
# De trong = giu gio may OS cho cac nen tang cu; rieng fb_personal luon dung Asia/Ho_Chi_Minh
AUTO_POST_TZ = os.environ.get("AUTO_POST_TZ", "").strip()
DAILY_LIMIT_WAIT_HOURS = 24
EXIT_DUPLICATE = 100         # (noi bo) dich da dang video nay truoc day: coi nhu xong, khong bao "da dang"
MAP_FILE = DATA_DIR / "post_map.json"
GAP_FILE = DATA_DIR / "post_gaps.json"
UNMAPPED_WAIT_MIN = 30
HISTORY_FILE = DATA_DIR / "posted_history.json"  # [{fp, profile, platform, key, at}]: chong trung + dem moi ngay
HISTORY_KEEP_DAYS = 90
# Quy tac dat ten theo tieu de (video_names.py): lich su ghi them "name" (khoa ten) + "ver" (ban). Cung ten cung ban da
# len kenh -> khong dang lai; ban sua (-v2...) -> cho chu xac nhan da xoa bai ban cu tren kenh do (removed_posts.json).
REMOVED_FILE = DATA_DIR / "removed_posts.json"
REPLACE_RECHECK_MIN = 5
REPLACE_WAIT = "ban sua: cho xoa bai ban cu"  # dau loi cua dich dang giu ban sua
# Dieu khien tu bot Telegram (/dang): {"paused": [profile | "*"], "retry": [profile]}. retry: dua video trong failed\
# ve hang doi va dang lai ngay cac dich dang cho; doc xong thi xoa khoi danh sach.
CONTROL_FILE = DATA_DIR / "auto_post_control.json"
# Bot doc: {"pid", "at" (lan quet cuoi), "current": "<profile>/<file> -> <dich>" | ""}
STATUS_FILE = DATA_DIR / "auto_post_status.json"
# Moi ket qua 1 dich (dang xong / loi / bo) 1 dong JSON; bot gui ve topic cua profile
EVENTS_FILE = DATA_DIR / "auto_post_events.jsonl"
DAILY_UPLOAD_FILE = DATA_DIR / "daily_upload_schedule.json"
DAILY_SLOT_FILE = DATA_DIR / "daily_upload_slot.json"


def daily_random_wait(now: datetime) -> tuple[datetime | None, str]:
    """Neu bat daily_upload_schedule.json: moi ngay (gio host) random gio:phut:giay trong danh sach gio (vd [8, 9, 10])."""
    try:
        cfg = json.loads(DAILY_UPLOAD_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, ""
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        return None, ""
    hours = sorted({int(h) for h in (cfg.get("hours") or []) if 0 <= int(h) <= 23})
    if not hours:
        return None, ""
    day = now.strftime("%Y-%m-%d")
    slot = {}
    try:
        slot = json.loads(DAILY_SLOT_FILE.read_text(encoding="utf-8"))
        if not isinstance(slot, dict):
            slot = {}
    except (OSError, ValueError):
        slot = {}
    chosen = slot.get("hour")
    minute = slot.get("minute")
    second = slot.get("second")
    if (
        slot.get("day") != day
        or chosen not in hours
        or not isinstance(minute, int)
        or not isinstance(second, int)
        or not (0 <= minute <= 59 and 0 <= second <= 59)
    ):
        chosen = random.choice(hours)
        minute = random.randint(0, 59)
        second = random.randint(0, 59)
        fb_safety.atomic_write_json(DAILY_SLOT_FILE, {"day": day, "hour": chosen, "minute": minute, "second": second})
        log(f"Gio upload random hom nay ({day}, gio host): {chosen:02d}:{minute:02d}:{second:02d} (tu {hours})")
    slot_dt = now.replace(hour=chosen, minute=minute, second=second, microsecond=0)
    window_end = slot_dt + timedelta(hours=1)
    if slot_dt <= now < window_end:
        return None, ""
    if now < slot_dt:
        return slot_dt, f"cho gio upload random hom nay {chosen:02d}:{minute:02d}:{second:02d} (gio host)"
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
    return tomorrow, f"da qua gio upload random hom nay {chosen:02d}:{minute:02d}:{second:02d} (gio host)"
EVENTS_MAX_BYTES = 512 << 10


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with (LOG_DIR / "auto_post.log").open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ---------- FoxProfile ----------

def fb_personal_enabled(profile_name: str) -> bool:
    """Doc co auto_post_fb_personal tu post_map.json (mac dinh TAT)."""
    return bool(fb_personal_post.load_fb_personal_config(profile_name).get("enabled"))


def enabled_profiles() -> list[dict]:
    """Profile co it nhat 1 o tick tu dong dang (hoac bat auto_post_fb_personal trong post_map.json)."""
    headers = {"Authorization": f"Bearer {FOX_TOKEN}"} if FOX_TOKEN else {}
    r = requests.get(f"{FOX_URL}/api/v1/profiles", headers=headers, timeout=15,
                     proxies={"http": None, "https": None})
    r.raise_for_status()
    every = r.json()["profiles"]
    HOLDER_TICKS.clear()
    HOLDER_TICKS.update({p["name"]: {k: bool(p.get(f"auto_post_{k}")) for k in ("fanpage", "tiktok", "youtube")}
                         for p in every if p.get("name")})
    return [p for p in every
            if p.get("auto_post_fanpage") or p.get("auto_post_tiktok") or p.get("auto_post_youtube")
            or fb_personal_enabled(p.get("name") or "")]


# o tick tu dong dang cua MOI profile (doc cung enabled_profiles): kenh cua profile khac chi nhan video khi profile giu
# kenh van tick nen tang do (2026-11-25: bo tick TikTok chet / Fanpage bi checkpoint thi video profile khac cung khong
# dang vao nua)
HOLDER_TICKS: dict[str, dict[str, bool]] = {}


def upload_roots() -> list[Path]:
    """FOXPROFILE_UPLOAD_DIRS (duong dan tuong doi tinh tu foxprofile\\data, nhu FoxProfile)."""
    base = ROOT_DIR / "foxprofile" / "data"
    out = []
    for d in os.environ.get("FOXPROFILE_UPLOAD_DIRS", "").split(os.pathsep):
        if d.strip():
            p = Path(d.strip()).expanduser()
            out.append((p if p.is_absolute() else base / p).resolve())
    return out


# ---------- Trang thai ----------

def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


DRY_RUN = False  # --dry-run: khong ghi trang thai, chay lai bao nhieu lan cung duoc


def save_state(state: dict) -> None:
    if DRY_RUN:
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def _write_json(path: Path, data) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def load_control() -> dict:
    try:
        data = json.loads(CONTROL_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def is_paused(profile: str, control: dict) -> bool:
    paused = control.get("paused") or []
    return "*" in paused or profile in paused


def take_retries(control: dict) -> list[str]:
    """Profile bot yeu cau dang lai ngay (xoa khoi file dieu khien sau khi doc)."""
    wanted = [p for p in control.get("retry") or [] if isinstance(p, str)]
    if wanted and not DRY_RUN:
        fresh = load_control()
        fresh["retry"] = [p for p in fresh.get("retry") or [] if p not in wanted]
        _write_json(CONTROL_FILE, fresh)
    return wanted


BUSY_MAX_SECONDS = 30 * 60


def browser_busy(profile: str) -> bool:
    """drive_fetch.py dang dung trinh duyet cua profile (mo / dong tab): luot nay khong dang de khong lech so tab."""
    path = DATA_DIR / f"browser_busy_{profile}.json"
    try:
        at = float(json.loads(path.read_text(encoding="utf-8")).get("at") or 0)
    except (OSError, ValueError, AttributeError, TypeError):
        return False
    if time.time() - at > BUSY_MAX_SECONDS:  # script chet giua chung
        path.unlink(missing_ok=True)
        return False
    return True


def write_status(current: str = "", *, standby: bool = False) -> None:
    if DRY_RUN:
        return
    extra = {}
    if standby:
        extra["mode"] = "standby"
    if NET["pause_until"] > time.time():  # dang nghi vi mang nghen ("current" rong: khong co gi dang tai len)
        extra["net_pause_until"] = datetime.fromtimestamp(NET["pause_until"]).isoformat(timespec="minutes")
    try:
        _write_json(STATUS_FILE, {"pid": os.getpid(), "at": datetime.now().isoformat(timespec="seconds"),
                                  "current": current, **extra})
    except OSError as exc:
        log(f"CANH BAO: khong ghi duoc heartbeat auto_post ({exc})")


def add_event(profile: str, item: Path, target: str, result: str, detail: str = "", caption: str = "",
              holder: str = "") -> None:
    """result: done / retry / failed / skipped / wrong_account. caption: noi dung da dang (bot /tuongtac dung de nho
    Muse cua profile khac viet binh luan). target: id dich (post_routes); holder: profile giu kenh neu khac profile."""
    if DRY_RUN:
        return
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if EVENTS_FILE.is_file() and EVENTS_FILE.stat().st_size > EVENTS_MAX_BYTES:
            lines = EVENTS_FILE.read_text(encoding="utf-8").splitlines()[-200:]
            EVENTS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with EVENTS_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "profile": profile,
                                "file": item.name, "target": target, "result": result, "detail": detail,
                                "platform": post_routes.platform_of(target),
                                **({"holder": holder} if holder and holder != profile else {}),
                                **({"caption": caption[:2000]} if caption else {})},
                               ensure_ascii=False) + "\n")
    except OSError:
        pass


def restore_failed(folder: Path) -> list[str]:
    """Dua video (va file di kem) trong failed\\ ve hang doi, bo tien to thoi gian finish() da gan."""
    failed = folder / "failed"
    if not failed.is_dir():
        return []
    back = []
    for f in sorted(failed.iterdir()):
        if not f.is_file():
            continue
        name = f.name[16:] if len(f.name) > 16 and f.name[:15].replace("-", "").isdigit() and f.name[15] == "_" \
            else f.name
        dest = folder / name
        if dest.exists():
            continue
        try:
            shutil.move(str(f), str(dest))
            os.utime(dest)  # moi nhat -> dang sau cac bai dang cho; STABLE_SECONDS van ap dung
        except OSError as e:
            log(f"Khong dua duoc {f.name} ve hang doi: {e}")
            continue
        if dest.suffix.lower() in VIDEO_EXT | IMAGE_EXT and not post_kit.is_side_file(dest):
            back.append(name)
    return back


def apply_retry(name: str, folder: Path, pstate: dict) -> None:
    back = restore_failed(folder)
    for entry in pstate.values():
        for target in entry.values():
            if target["status"] == "failed":
                target.update(status="pending", attempts=0)
            if target["status"] == "pending":
                target["attempts"] = 0  # dang lai ngay = luot moi (vd file da tai lai sau loi o dia)
                target["next_at"] = ""
                target["error"] = ""
    log(f"'{name}': bot yeu cau dang lai ngay" + (f" (dua ve tu failed\\: {', '.join(back)})" if back else ""))


def due(target: dict, now: datetime) -> bool:
    return target["status"] == "pending" and (
        not target.get("next_at") or datetime.fromisoformat(target["next_at"]) <= now)


# ---------- Hang doi ----------

covers_of = post_kit.covers  # <stem>.coverN.<anh> canh video, toi da 3 anh
# Video phai co bo dang bai do Muse lam (tieu de, mo ta, hashtag, caption tung nen tang, 3 cover thu nghiem) moi
# dang: chua co thi ghi yeu cau cho bot Telegram nho Muse lam (post_kit.py). AUTO_POST_REQUIRE_KIT=0 de tat.
REQUIRE_KIT = os.environ.get("AUTO_POST_REQUIRE_KIT", "1").strip() != "0"
TOPIC_RECHECK_MIN = 2      # chu de moi cho chu chon kenh (bot hoi tren Telegram): xem lai sau bay nhieu phut
TOPIC_SKIP_DIR = "khong_dang"  # video thuoc chu de chu chon khong dang
KIT_RECHECK_MIN = 3        # chua co bo dang bai: xem lai sau bay nhieu phut
REVIEW_RECHECK_MIN = 2     # video cho chu duyet (<stem>.review.json, bot ghi): xem lai sau bay nhieu phut
# Cach toi thieu giua 2 bai cua 1 profile tren cung nen tang (2026-11-15: Muse10 dang 4 TikTok trong 11 phut -> bai sau
# 0-1 luot xem). 0 = tat.
try:
    MIN_GAP_MIN = max(0, int(os.environ.get("AUTO_POST_MIN_GAP_MIN", "90")))
except ValueError:
    MIN_GAP_MIN = 90


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


# Chong nghen mang (2026-11-25: ca buoi sang moi lan tai len deu treo roi loi). Moi luc chi 1 lan tai len tren MOI
# kenh / profile (net_slot: stats.py, drive_fetch.py cung xin kenh nay), giua 2 lan tai len nghi GLOBAL_GAP giay, moi
# vong quet moi profile chi 1 lan tai len (xoay vong cac profile, khong don 1 video len 7 kenh lien tiep). Lien tiep
# NET_STALL_LIMIT lan tai len bi treo (loi sau >= STALL_SECONDS) -> nghi dang tat ca NET_BACKOFF_MIN phut.
GLOBAL_GAP_SEC = _env_int("AUTO_POST_GLOBAL_GAP_SEC", 120)
SLOT_WAIT_SEC = _env_int("AUTO_POST_SLOT_WAIT_SEC", 600)
SLOT_RETRY_MIN = 5
STALL_SECONDS = _env_int("AUTO_POST_STALL_SECONDS", 240)
NET_STALL_LIMIT = max(1, _env_int("AUTO_POST_STALL_LIMIT", 3))
NET_BACKOFF_MIN = _env_int("AUTO_POST_NET_BACKOFF_MIN", 20)
NET = {"stalls": 0, "pause_until": 0.0, "told": 0.0}  # trang thai chong nghen trong tien trinh nay
CURRENT_SLOT = ""  # token net_slot dang giu (run_script ghi pid script con vao)
# Lan tai len gan nhat cua tung profile (trong tien trinh nay). Vong quet di tu profile lau chua duoc dang nhat:
# 2026-11-25 moi lan dang Fanpage treo ~40 phut + vong bi cat giua chung vi nghen mang -> Muse10/Muse5 o cuoi danh
# sach FoxProfile 5 tieng khong toi luot.
LAST_TURN: dict[str, float] = {}


def turn_order(profiles: list[dict]) -> list[dict]:
    """Profile chua tai len lan nao / lau nhat dung truoc (sort on dinh: hoa thi giu thu tu FoxProfile)."""
    return sorted(profiles, key=lambda p: LAST_TURN.get(p.get("name", ""), 0.0))


def queue_items(folder: Path) -> list[Path]:
    """File anh/video da chep xong, cu nhat truoc (anh cover YouTube di kem video, khong la 1 bai)."""
    now = time.time()
    items = []
    for f in folder.iterdir():
        if f.name.lower().startswith("error_"):  # anh chup loi cua script dang (ban cu luu canh video)
            continue
        if f.is_file() and f.suffix.lower() in VIDEO_EXT | IMAGE_EXT and not post_kit.is_side_file(f):
            try:
                if now - f.stat().st_mtime >= STABLE_SECONDS:
                    items.append(f)
            except OSError:
                continue
    return sorted(items, key=lambda f: f.stat().st_mtime)


def caption_of(item: Path) -> str:
    txt = item.with_suffix(".txt")
    if txt.is_file():
        try:
            text = txt.read_text(encoding="utf-8-sig").strip()
            if text:
                return text
        except OSError:
            pass
    return item.stem


def platforms_for(item: Path, profile: dict) -> list[str]:
    """Nen tang profile nguon tick tu dong dang ma file nay dang duoc (anh chi len Fanpage)."""
    is_video = item.suffix.lower() in VIDEO_EXT
    out = []
    if profile.get("auto_post_tiktok") and is_video:
        out.append("tiktok")
    if profile.get("auto_post_fanpage"):
        out.append("fanpage")
    if profile.get("auto_post_youtube") and is_video:
        out.append("youtube")
    if is_video and fb_personal_enabled(profile["name"]):
        out.append("fb_personal")
    return out


def topic_of(item: Path) -> str:
    """Chu de (topic) Muse ghi trong bo dang bai cua video ("" = khong co / chua co bo dang bai)."""
    if item.suffix.lower() not in VIDEO_EXT:
        return ""
    return str((post_kit.load_kit(item, partial=True) or {}).get("topic") or "")


def targets_for(item: Path, profile: dict) -> dict[str, dict]:
    """Dich cua file: id -> {"platform", "holder", "keys"} theo Bang dang bai (doc lai moi lan). Video co chu de da
    chon kenh: dung kenh cua chu de; chua chon / khong co chu de: theo routes (topic_wait chan dang khi chua chon)."""
    profiles, routes = post_routes.load(MAP_FILE)
    order = {"tiktok": 0, "fanpage": 1, "youtube": 2, "fb_personal": 3}
    platforms = platforms_for(item, profile)
    route_platforms = [p for p in platforms if p != "fb_personal"]
    _, found = post_routes.topic_route(profiles, post_routes.load_tags(MAP_FILE), profile["name"], topic_of(item),
                                       route_platforms)
    if found is None:
        found = post_routes.targets(profiles, routes, profile["name"], route_platforms)
    found = {t: d for t, d in found.items()
             if d["holder"] == profile["name"] or HOLDER_TICKS.get(d["holder"], {}).get(d["platform"], True)}
    if "fb_personal" in platforms:
        found["fb_personal"] = {"platform": "fb_personal", "holder": profile["name"], "keys": [profile["name"]]}
    return dict(sorted(found.items(), key=lambda kv: order.get(kv[1]["platform"], 9)))


def topic_state(item: Path, profile: dict) -> tuple[str, str]:
    """("wait", chu de) = chua kenh nao gan tag chu de nay (bot dang hoi chu); ("skip", chu de) = chu chon KHONG dang
    chu de nay (hoac kenh co tag khong thuoc nen tang profile tick); ("", ...) = dang binh thuong."""
    topic = topic_of(item)
    profiles, _ = post_routes.load(MAP_FILE)
    state, _ = post_routes.topic_route(profiles, post_routes.load_tags(MAP_FILE), profile["name"], topic,
                                       platforms_for(item, profile))
    return (state if state in ("wait", "skip") else ""), topic


def kit_platforms(targets) -> list[str]:
    """Nen tang (cho bo dang bai) tu cac id dich."""
    return list(dict.fromkeys(post_routes.platform_of(t) for t in targets))


def finish(item: Path, ok: bool, folder: str = "") -> None:
    """Chuyen file (va caption .txt) sang done\\ hoac failed\\ (folder: thu muc khac, vd khong_dang\\).
    Dang xong (done\\): xoa anh / video cho do ton o, chi giu file rong 0 byte cung ten (video_names chong trung,
    drive_fetch / bot nhan ra video da dang) + caption / bo dang bai (delete_post lay caption)."""
    dest = item.parent / (folder or ("done" if ok else "failed"))
    dest.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for f in (item, *post_kit.side_files(item)):
        if not f.is_file():
            continue
        try:
            if ok and not folder and (f == item or f.suffix.lower() in IMAGE_EXT):
                if f == item:  # Kho phim (bot gui vao nhom Telegram): giu 1 ban truoc khi xoa, kho chua bat thi thoi
                    queue_dirs.keep_for_kho(item)
                f.unlink()
                if f == item:
                    (dest / f"{stamp}_{f.name}").touch()
            else:
                shutil.move(str(f), str(dest / f"{stamp}_{f.name}"))
        except OSError as e:
            log(f"Khong chuyen duoc {f.name} sang {dest.name}\\: {e}")
    log(f"{'XONG' if ok else 'THAT BAI'}: {item.parent.name}/{item.name} -> {dest.name}\\"
        + (" (da xoa video)" if ok and not folder else ""))


# ---------- Goi script dang bai ----------

LAST_OUTPUT = ""  # output cua lan chay script gan nhat (doc YOUTUBE_URL...)


def _check_policy_before_subprocess(args: list[str], *, post_map_path: Path | None = None) -> tuple[bool, str]:
    """
    Phase 2.2: Final subprocess boundary guard in auto_post.py.
    Skips ONLY read-only/dry-run flags (--list-pages, --check-account, --list-channels, --no-post, --dry-run).
    Blocks any publishing subprocess failing PublishingPolicyGuard (exit code 12).
    """
    if not args:
        return True, ""
    readonly_flags = {"--list-pages", "--check-account", "--list-channels", "--no-post", "--dry-run", "--login"}
    if any(f in readonly_flags for f in args):
        return True, ""
    script = Path(args[0]).name.lower()
    plat_map = {
        "fanpage_post.py": "fanpage",
        "fb_personal_post.py": "fb_personal",
        "tiktok_post.py": "tiktok",
        "youtube_post.py": "youtube",
    }
    if script not in plat_map:
        return True, ""

    def _opt(flag: str) -> str:
        if flag in args:
            i = args.index(flag)
            if i + 1 < len(args):
                return str(args[i + 1])
        return ""

    platform = plat_map[script]
    topic = _opt("--topic")
    folder = _opt("--folder")
    fname = _opt("--file")
    video = _opt("--video") or _opt("--image") or (str(Path(folder) / fname) if folder and fname else "")
    dest_id = _opt("--expect-account") or _opt("--expect-channel") or _opt("--profile")
    if script == "fanpage_post.py":
        plan_file = _opt("--plan")
        sys.path.insert(0, str(ROOT_DIR))
        from social_manager.publishing_guard import enforce_cli_policy_guard

        if not plan_file or not Path(plan_file).is_file():
            return False, "missing_destination:Missing or invalid --plan file for fanpage_post.py"
        try:
            pj = json.loads(Path(plan_file).read_text(encoding="utf-8"))
            jobs = pj.get("jobs") if isinstance(pj, dict) else (pj if isinstance(pj, list) else [])
        except (OSError, ValueError):
            return False, "invalid_plan_json"
        if not jobs:
            return False, "missing_destination:No jobs found in fanpage plan JSON."
        for idx, job in enumerate(jobs):
            if not isinstance(job, dict):
                return False, f"invalid_plan_job:job[{idx}] is not an object"
            j_dest = str(job.get("asset_id") or job.get("page_id") or "")
            j_video = str(job.get("video_file") or job.get("video") or job.get("image") or video or "")
            j_topic = topic or str(job.get("topic") or job.get("category") or "")
            verdict = enforce_cli_policy_guard(
                platform=platform,
                channel_id=j_dest,
                topic=j_topic,
                media_path=j_video or None,
                post_map_path=post_map_path or MAP_FILE,
                source=f"auto_post:{script}",
            )
            if not verdict["allowed"]:
                return False, f"{verdict['reason_code']}:{verdict['detail']}"
        return True, ""

    sys.path.insert(0, str(ROOT_DIR))
    from social_manager.publishing_guard import enforce_cli_policy_guard

    verdict = enforce_cli_policy_guard(
        platform=platform,
        channel_id=dest_id,
        topic=topic,
        media_path=video or None,
        post_map_path=post_map_path or MAP_FILE,
        source=f"auto_post:{script}",
    )
    if not verdict["allowed"]:
        return False, f"{verdict['reason_code']}:{verdict['detail']}"
    return True, ""


def run_script(args: list[str]) -> int:
    global LAST_OUTPUT
    allowed, reason = _check_policy_before_subprocess(args)
    if not allowed:
        log(f"BLOCKED (policy guard exit 12): {' '.join(args)} -> {reason}")
        LAST_OUTPUT = f"POLICY_BLOCKED: {reason}\n"
        return 12
    cmd = [sys.executable, *args]
    log("Chay: " + " ".join(args))
    log_file = LOG_DIR / "auto_post.log"
    start = log_file.stat().st_size if log_file.is_file() else 0
    try:
        with log_file.open("a", encoding="utf-8") as out:
            proc = subprocess.Popen(cmd, cwd=BASE_DIR, stdout=out, stderr=subprocess.STDOUT,
                                    env={**os.environ, "PYTHONIOENCODING": "utf-8"})
            net_slot.set_child(CURRENT_SLOT, proc.pid)  # AutoPost bi khoi dong lai giua chung: kenh van giu toi khi xong
            try:
                return proc.wait(timeout=RUN_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                log(f"Qua {RUN_TIMEOUT}s, dung script")
                return 1
    finally:
        try:
            with log_file.open("rb") as f:
                f.seek(start)
                LAST_OUTPUT = f.read(1 << 20).decode("utf-8", "replace")
        except OSError:
            LAST_OUTPUT = ""


def take_net_slot(who: str) -> str:
    """Cho du GLOBAL_GAP_SEC tu lan tai len / doc so lieu truoc, roi xin kenh mang (cho toi da SLOT_WAIT_SEC).
    Tra token ("" = viec khac van giu kenh, luot sau thu lai)."""
    if DRY_RUN:
        return "dry"
    rest = GLOBAL_GAP_SEC - (time.time() - net_slot.last_release())
    if rest > 0:
        log(f"Cach lan tai len truoc {GLOBAL_GAP_SEC}s cho do nghen mang: nghi {int(rest)}s")
        time.sleep(rest)

    def waiting(h: dict) -> None:
        log(f"Kenh mang dang ban ({h.get('who') or '?'}) -> cho toi da {SLOT_WAIT_SEC}s")

    return net_slot.acquire(who, SLOT_WAIT_SEC, waiting)


def note_upload(code: int, seconds: float, profile: str, item: Path, target: str, holder: str) -> None:
    """Dem cac lan tai len bi treo lien tiep (loi chung sau >= STALL_SECONDS); du NET_STALL_LIMIT lan -> nghi dang tat
    ca NET_BACKOFF_MIN phut thay vi de cac kenh khac tiep tuc treo va ton luot loi."""
    if code in (0, EXIT_DUPLICATE, EXIT_UNCERTAIN):
        NET["stalls"] = 0
        return
    if code in (EXIT_NOT_LOGGED_IN, EXIT_WRONG_ACCOUNT, EXIT_DAILY_LIMIT, *EXIT_FOX) or seconds < STALL_SECONDS:
        return
    NET["stalls"] += 1
    if NET["stalls"] < NET_STALL_LIMIT or not NET_BACKOFF_MIN:
        return
    NET["stalls"] = 0
    NET["pause_until"] = time.time() + NET_BACKOFF_MIN * 60
    until = datetime.fromtimestamp(NET["pause_until"]).strftime("%H:%M")
    log(f"{NET_STALL_LIMIT} lan tai len lien tiep bi treo -> mang co the dang nghen, nghi dang TAT CA kenh toi {until}")
    add_event(profile, item, target, "retry", f"mạng nghẽn: {NET_STALL_LIMIT} lần tải lên liên tiếp bị treo, tạm "
                                              f"nghỉ đăng tất cả kênh tới {until}", holder=holder)


def output_value(prefix: str) -> str:
    """Gia tri dong '<prefix> ...' cuoi cung trong output cua lan chay script gan nhat."""
    found = [ln.split(prefix, 1)[1].strip() for ln in LAST_OUTPUT.splitlines() if prefix in ln]
    return found[-1] if found else ""


def mapped(profile: str) -> dict:
    """Muc cua profile (giu kenh) trong bang dang bai: {"fanpages": [{"id", "name"}], "tiktok": "handle", ...,
    "max_per_day", "hours", "min_gap"} (doc lai moi lan)."""
    try:
        entry = json.loads(MAP_FILE.read_text(encoding="utf-8")).get("profiles", {}).get(profile) or {}
    except (OSError, ValueError, AttributeError):
        entry = {}
    pages = [p for p in entry.get("fanpages") or [] if isinstance(p, dict) and str(p.get("id", "")).isdigit()]
    try:
        per_day = max(0, int(entry.get("max_per_day") or 0))
    except (TypeError, ValueError):
        per_day = 0
    # Cach toi thieu rieng cua profile: data/post_gaps.json {"Muse2": 60} (FoxProfile chuan hoa post_map.json va bo
    # khoa la nen khong dat o do); khong co thi dung AUTO_POST_MIN_GAP_MIN
    try:
        gap = max(0, int(json.loads(GAP_FILE.read_text(encoding="utf-8"))[profile]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        gap = MIN_GAP_MIN
    return {"fanpages": pages, "tiktok": str(entry.get("tiktok") or "").lstrip("@").lower(),
            "youtube": str(entry.get("youtube") or "").lstrip("@"),
            "max_per_day": per_day, "hours": windows(entry.get("hours")), "min_gap": gap}


# ---------- Khung gio, gioi han moi ngay, chong dang trung ----------

def now_vn() -> datetime:
    """Gio hien tai theo Asia/Ho_Chi_Minh (naive wall-clock de so khung gio / ngay VN)."""
    return datetime.now(VN_TZ).replace(tzinfo=None)


def _to_vn(dt: datetime) -> datetime:
    """Doi datetime naive (gio may OS) sang gio VN (naive)."""
    os_tz = datetime.now().astimezone().tzinfo
    return dt.replace(tzinfo=os_tz).astimezone(VN_TZ).replace(tzinfo=None)


def _vn_to_local(dt_vn: datetime) -> datetime:
    """Doi datetime naive (gio VN) ve gio may OS (naive) de ghi next_at nhat quan voi due()."""
    os_tz = datetime.now().astimezone().tzinfo
    return dt_vn.replace(tzinfo=VN_TZ).astimezone(os_tz).replace(tzinfo=None)


def _now_for_platform(platform: str) -> datetime:
    if platform == "fb_personal":
        return now_vn()
    if AUTO_POST_TZ:
        return datetime.now(ZoneInfo(AUTO_POST_TZ)).replace(tzinfo=None)
    return datetime.now()


def windows(raw) -> list[tuple[int, int]]:
    """'11-13, 19-23' -> [(11, 13), (19, 23)]; [] = luc nao cung dang. 22-2 la qua nua dem."""
    out = []
    for part in str(raw or "").replace(";", ",").split(","):
        a, sep, b = part.strip().partition("-")
        if sep and a.strip().isdigit() and b.strip().isdigit() and int(a) != int(b):
            out.append((int(a) % 24, int(b) % 25))
    return out


def in_window(spans: list[tuple[int, int]], when: datetime) -> bool:
    h = when.hour
    return not spans or any((a <= h < b) if a < b else (h >= a or h < b) for a, b in spans)


def next_window(spans: list[tuple[int, int]], after: datetime) -> datetime:
    """Luc som nhat tu 'after' nam trong khung gio dang (dau gio)."""
    if in_window(spans, after):
        return after
    start = after.replace(minute=0, second=0, microsecond=0)
    for i in range(1, 49):
        t = start + timedelta(hours=i)
        if in_window(spans, t):
            return t
    return after


def fingerprint(item: Path) -> str:
    """Dau van tay file (kich thuoc + 4MB dau + 4MB cuoi): cung video doi ten / chep lai van nhan ra."""
    size = item.stat().st_size
    h = hashlib.sha1(str(size).encode())
    with item.open("rb") as f:
        h.update(f.read(4 << 20))
        if size > 8 << 20:
            f.seek(-(4 << 20), os.SEEK_END)
            h.update(f.read())
    return h.hexdigest()


def load_history() -> list[dict]:
    try:
        return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def record_posts(profile: str, platform: str, fp: str, keys: list[str], item: Path | None = None, url: str = "",
                 caption: str = "", note: str = "") -> None:
    """Ghi lich su dang (de chong trung + dem gioi han moi ngay + ban sua thay ban cu). Giu HISTORY_KEEP_DAYS ngay."""
    if DRY_RUN or not keys:
        return
    now = datetime.now()
    cut = (now - timedelta(days=HISTORY_KEEP_DAYS)).isoformat()
    hist = [h for h in load_history() if h.get("at", "") >= cut]
    name, ver = video_names.parse(item.name) if item else ("", 1)
    extra = {"name": name, "ver": ver, "file": item.name} if name else {}
    hist += [{"fp": fp, "profile": profile, "platform": platform, "key": k, "at": now.isoformat(timespec="minutes"),
              **extra, **({"url": url} if url else {}),
              **({"caption": caption[:500]} if caption else {}),
              **({"note": note} if note else {})} for k in keys]
    _save_history(hist)


def _save_history(hist: list[dict]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = HISTORY_FILE.with_name(HISTORY_FILE.name + ".tmp")
    tmp.write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, HISTORY_FILE)


def backfill_history_names() -> int:
    """Lich su cu (truoc quy tac dat ten) chua co "name": tim file trong done\\ cung dau van tay -> ghi khoa ten + ban.
    Khong tim thay thi ghi name "" (khong do lai). Tra so dong da gan ten."""
    hist = load_history()
    todo = [h for h in hist if "name" not in h and h.get("fp")]
    if not todo or DRY_RUN:
        return 0
    by_fp: dict[str, str] = {}
    wanted = {h["fp"] for h in todo}
    for done in QUEUE_DIR.glob("*/done"):
        for f in done.iterdir():
            if f.is_file() and f.suffix.lower() in VIDEO_EXT:
                try:
                    fp = fingerprint(f)
                except OSError:
                    continue
                if fp in wanted:
                    by_fp.setdefault(fp, f.name)
    named = 0
    for h in todo:
        file = by_fp.get(h["fp"], "")
        h["name"], h["ver"] = video_names.parse(file) if file else ("", 1)
        if file:
            h["file"] = file
            named += 1
    _save_history(hist)
    return named


def name_status(item: Path, keys: list[str]) -> tuple[bool, list[dict]]:
    """(cung ten + cung ban da len 1 trong cac kenh keys, [bai ban cu con tren cac kenh do])."""
    name, ver = video_names.parse(item.name)
    if not name:
        return False, []
    hist = load_history()
    return (video_names.same_posted(hist, name, ver, keys),
            video_names.old_posts(hist, video_names.load_removed(REMOVED_FILE), name, ver, keys))


def superseded(item: Path, items: list[Path]) -> Path | None:
    """Ban moi hon cua cung video (cung khoa ten) dang trong hang doi -> ban nay khong dang nua."""
    key, ver = video_names.parse(item.name)
    if not key:
        return None
    return next((o for o in items if o != item and video_names.parse(o.name)[0] == key
                 and video_names.parse(o.name)[1] > ver), None)


def posted_keys(fp: str) -> set[str]:
    """Cac dich (fb:<page id> / tt:<username>) da dang video nay."""
    return {h["key"] for h in load_history() if h.get("fp") == fp}


def last_posted(keys: list[str]) -> datetime | None:
    """Luc gan nhat co bai len 1 trong cac kenh nay (khoa lich su fb:/tt:/yt:, nguon nao cung tinh)."""
    keys = set(keys)
    times = [h.get("at", "") for h in load_history() if h.get("key") in keys]
    try:
        return datetime.fromisoformat(max(times)) if times else None
    except ValueError:
        return None


def posted_today(keys: list[str], when: datetime, as_vn: bool = False) -> int:
    """So bai (video khac nhau) trong ngay tren kenh nhieu bai nhat trong cac kenh nay."""
    day = when.date().isoformat()
    hist = []
    for h in load_history():
        at_s = h.get("at", "")
        if not at_s:
            continue
        if as_vn:
            try:
                at_s = _to_vn(datetime.fromisoformat(at_s)).isoformat(timespec="minutes")
            except ValueError:
                continue
        if at_s[:10] == day:
            hist.append(h)
    return max([len({h["fp"] for h in hist if h.get("key") == k}) for k in keys] or [0])


def fanpage_pages(holder: str, ids: list[str], folder: Path) -> list[dict]:
    """Cac Trang (Page ID trong ids, do holder giu) [{id, name}]; pages.txt trong hang doi nguon (tuy chon) chi giu
    Trang co ten / ID ghi trong do."""
    names = {p["id"]: p.get("name") or "" for p in mapped(holder)["fanpages"] if p["id"] in ids}
    try:  # ten Trang moi nhat tu lan quet gan day (bang dang bai co the chua co ten)
        for p in json.loads(fanpage_jobs.pages_cache(holder).read_text(encoding="utf-8")):
            if str(p.get("asset_id")) in names and p.get("name"):
                names[str(p["asset_id"])] = p["name"]
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    out = [{"id": i, "name": n or i} for i, n in names.items()]
    wanted = folder / "pages.txt"
    if wanted.is_file():
        keys = {ln.strip().casefold() for ln in wanted.read_text(encoding="utf-8-sig").splitlines()
                if ln.strip() and not ln.strip().startswith("#")}
        out = [p for p in out if p["id"] in keys or p["name"].casefold() in keys]
    return out


def job_name(profile: str, item: Path, tag: str) -> str:
    """Ten file tam trong jobs\\: dich cua chinh nguon giu ten cu, dich khac them id dich."""
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in tag)
    return f"{profile}__{item.stem}" + (f"__{safe}" if tag else "")


def post_tiktok(profile: str, holder: str, keys: list[str], item: Path, caption: str, dry: bool, tag: str = "") -> int:
    handle = keys[0].lstrip("@").lower()
    fp = fingerprint(item)
    if f"tt:{handle}" in posted_keys(fp) or name_status(item, [f"tt:{handle}"])[0]:
        log(f"'{profile}': {item.name} da dang len TikTok @{handle} truoc day (trung video / trung ten) -> bo qua")
        return EXIT_DUPLICATE
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    cap_file = JOBS_DIR / f"{job_name(profile, item, tag)}.caption.txt"
    cap_file.write_text(caption, encoding="utf-8")
    args = ["tiktok_post.py", "--profile", holder, "--folder", str(item.parent), "--file", item.name,
            "--caption-file", str(cap_file), "--expect-account", handle]
    code = run_script(args + (["--no-post"] if dry else []))
    if code == 0 and not dry:
        record_posts(profile, "tiktok", fp, [f"tt:{handle}"], item, caption=caption)
    return code


def plan_done_pages(plan: Path, is_video: bool) -> list[str]:
    """Page ID cac job trong file ke hoach da dang xong (video: video_status, anh: photo_status)."""
    try:
        jobs = json.loads(plan.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    key = "video_status" if is_video else "photo_status"
    return [str(j["page_id"]) for j in jobs if j.get("page_id") and j.get(key) == "done"]


def post_fanpage(profile: str, holder: str, keys: list[str], item: Path, caption: str, dry: bool,
                 tag: str = "") -> int:
    """1 job / Trang trong file ke hoach rieng cua bai nay (+ profile giu Trang); chay lai thi Trang da dang duoc bo
    qua. Trang da dang dung video nay truoc day (lich su) cung bo qua."""
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    plan = JOBS_DIR / f"{job_name(profile, item, tag)}.jobs.json"
    pages = fanpage_pages(holder, keys, item.parent)
    if not pages:
        log(f"'{profile}': khong co Trang nao duoc map (dashboard > Bang dang bai) hoac pages.txt loai het")
        return 1
    fp = fingerprint(item)
    is_video = item.suffix.lower() in VIDEO_EXT
    done_before = posted_keys(fp)
    dup = [p for p in pages if f"fb:{p['id']}" in done_before or name_status(item, [f"fb:{p['id']}"])[0]]
    if dup:
        log(f"'{profile}': {item.name} da dang len {', '.join(p['name'] for p in dup)} truoc day (trung) -> bo qua")
        pages = [p for p in pages if p not in dup]
    if not pages:
        plan.unlink(missing_ok=True)
        return EXIT_DUPLICATE
    code, planned = _post_fanpage_plan(holder, item, caption, dry, plan, pages, is_video)
    if not dry:
        record_posts(profile, "fanpage", fp, [f"fb:{i}" for i in (
            planned if code == 0 else plan_done_pages(plan, is_video))], item, caption=caption)
        if code == 0:
            plan.unlink(missing_ok=True)
    return code


def _job(p: dict, item: Path, caption: str, is_video: bool) -> dict:
    return {
        "page": p["name"],
        "page_id": p["id"],
        "photo_files": [] if is_video else [str(item)],
        "photo_caption": "" if is_video else caption,
        **({"video_file": str(item), "video_caption": caption} if is_video else {}),
    }


def _post_fanpage_plan(profile: str, item: Path, caption: str, dry: bool, plan: Path, pages: list[dict],
                       is_video: bool) -> tuple[int, list[str]]:
    """Chay fanpage_post.py voi file ke hoach (tao moi / loc lai ke hoach cu): (ma thoat, Page ID trong ke hoach)."""
    if plan.is_file():
        # Ke hoach cu (co the tao truoc khi co bang dang bai): chi giu Trang da map, gan Page ID cho tung job
        by_id = {p["id"]: p for p in pages}
        by_name = {p["name"].casefold(): p for p in pages}
        kept = []
        for j in json.loads(plan.read_text(encoding="utf-8")):
            p = by_id.get(str(j.get("page_id") or "")) or (None if j.get("page_id") else by_name.get(j["page"].casefold()))
            if p:
                # Duong dan file luon theo vi tri hien tai: hang doi da doi o (E -> D -> C) thi ke hoach cu tro file
                # khong con ton tai -> fanpage_post bao "Khong tim thay file" va video bi day sang failed\
                fresh = {"photo_files": [] if is_video else [str(item)]}
                if is_video:
                    fresh["video_file"] = str(item)
                kept.append({**j, **fresh, "page": p["name"], "page_id": p["id"]})
            else:
                log(f"'{profile}': bo job cu cho Trang '{j.get('page')}' (khong co trong bang dang bai)")
        have = {j["page_id"] for j in kept}
        kept += [_job(p, item, caption, is_video) for p in pages if p["id"] not in have]  # Trang moi map them
        jobs = kept
    else:
        jobs = [_job(p, item, caption, is_video) for p in pages]
    plan.write_text(json.dumps(jobs, ensure_ascii=False, indent=2), encoding="utf-8")
    planned = [j["page_id"] for j in jobs]
    args = ["fanpage_post.py", "--profile", profile, "--plan", str(plan), "--now"]
    code = run_script(args + (["--no-post"] if dry else []))
    return code, planned


def post_youtube(profile: str, holder: str, keys: list[str], item: Path, caption: str, dry: bool,
                 tag: str = "") -> int:
    handle = keys[0].lstrip("@")
    fp = fingerprint(item)
    if f"yt:{handle.lower()}" in posted_keys(fp) or name_status(item, [f"yt:{handle.lower()}"])[0]:
        log(f"'{profile}': {item.name} da dang len YouTube @{handle} truoc day (trung video / trung ten) -> bo qua")
        return EXIT_DUPLICATE
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    cap_file = JOBS_DIR / f"{job_name(profile, item, tag)}.youtube.txt"
    cap_file.write_text(caption, encoding="utf-8")
    covers = covers_of(item)
    args = ["youtube_post.py", "--profile", holder, "--folder", str(item.parent), "--file", item.name,
            "--caption-file", str(cap_file), "--expect-channel", handle]
    if covers:
        args += ["--thumbs", *[str(c) for c in covers]]
    code = run_script(args + (["--no-post"] if dry else []))
    if code == 0 and not dry:
        record_posts(profile, "youtube", fp, [f"yt:{handle.lower()}"], item, output_value("YOUTUBE_URL:"),
                     caption=caption)
    return code


def all_fb_keys_for(holder: str) -> list[str]:
    """Moi khoa lich su Facebook cua cung 1 phien trinh duyet (ca Fanpage lan trang ca nhan) de gian cach an toan."""
    page_keys = [f"fb:{p['id']}" for p in mapped(holder)["fanpages"]]
    return [f"fb_personal:{holder.lower()}"] + page_keys


def post_fb_personal(profile: str, holder: str, keys: list[str], item: Path, caption: str, dry: bool,
                     tag: str = "") -> int:
    if fb_safety.is_emergency_stopped():
        log(f"'{profile}': phat hien file fb_personal.STOP -> dung dang trang ca nhan")
        return EXIT_COOLDOWN
    in_cd, cd_msg = fb_safety.is_in_cooldown(holder)
    if in_cd:
        log(f"'{profile}': {holder} dang trong {cd_msg} -> hoan dang trang ca nhan")
        return EXIT_COOLDOWN
    fp = fingerprint(item)
    personal_keys = [f"fb_personal:{holder.lower()}"]
    done_before = posted_keys(fp)
    if any(k in done_before for k in personal_keys) or name_status(item, personal_keys)[0]:
        log(f"'{profile}': {item.name} da dang len trang ca nhan ({holder}) truoc day (trung) -> bo qua")
        return EXIT_DUPLICATE
    cfg = fb_personal_post.load_fb_personal_config(holder)
    if not dry and cfg.get("require_dryrun", True):
        sig = fb_safety.config_signature(cfg["mode"], cfg["privacy"], fb_personal_post.SELECTORS)
        ok_dr, why_dr = fb_safety.check_dryrun_marker(holder, cfg["mode"], cfg["privacy"], sig, cfg["dryrun_max_age_hours"])
        if not ok_dr:
            log(f"'{profile}': {why_dr} -> hoan dang that fb_personal")
            return EXIT_DRYRUN_REQUIRED
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    cap_file = JOBS_DIR / f"{job_name(profile, item, tag)}.fb_personal.txt"
    cap_file.write_text(caption, encoding="utf-8")
    args = ["fb_personal_post.py", "--profile", holder, "--video", str(item), "--caption-file", str(cap_file),
            "--mode", cfg["mode"], "--privacy", cfg["privacy"]]
    code = run_script(args + (["--dry-run"] if dry else []))
    if code in (0, EXIT_UNCERTAIN) and not dry:
        record_posts(
            profile,
            "fb_personal",
            fp,
            [f"fb_personal:{holder.lower()}"],
            item,
            output_value("FB_PERSONAL_URL:") if code == 0 else "",
            caption=caption,
            note="uncertain" if code == EXIT_UNCERTAIN else "",
        )
    return code


POSTERS = {"tiktok": post_tiktok, "fanpage": post_fanpage, "youtube": post_youtube, "fb_personal": post_fb_personal}
UNMAPPED = {"fanpage": ("fanpages", "Trang Facebook"), "tiktok": ("tiktok", "tai khoan TikTok"),
            "youtube": ("youtube", "kenh YouTube")}


BROKEN_RECHECK_MIN = 60  # file video hong: xem lai sau bay nhieu phut (bot / chu tai lai thi file moi dang duoc)


def broken_video(item: Path) -> str:
    """Ly do file video hong, "" neu doc duoc. 2026-11-25: SSD D: (SMART Predictive Failure) tra file toan byte 0 ->
    Business Suite dung mai o 'Dang xu ly file phuong tien', moi lan mat ~40 phut + bi tinh la nghen mang."""
    if item.suffix.lower() not in VIDEO_EXT:
        return ""
    try:
        with item.open("rb") as f:
            head = f.read(65536)
            f.seek(max(0, item.stat().st_size - 65536))
            tail = f.read(65536)
    except OSError as e:
        return f"khong doc duoc file ({e})"
    if not head.strip(b"\0") or not tail.strip(b"\0"):
        return "file video hong: toan byte 0 (o dia loi) - can tai lai"
    if item.suffix.lower() in {".mp4", ".mov", ".m4v"} and head[4:8] not in (b"ftyp", b"moov", b"mdat", b"free", b"wide"):
        return "file video hong: khong phai MP4 doc duoc - can tai lai"
    return _zero_run(item)


ZERO_BLOCK = 65536
ZERO_RUN_MAX = 4  # >= 256 KB lien tiep toan byte 0 giua file: video nen khong bao gio nhu vay -> o dia loi
_ZERO_CACHE: dict[tuple, str] = {}


def _zero_run(item: Path) -> str:
    """2026-11-26: T57 (Muse9) copy tu D: hong 84/226 khoi 64 KB o GIUA file, dau/cuoi van tot -> lot kiem tra dau/cuoi,
    Business Suite treo 46 phut cho nut 'Dang'. Quet ca file 1 lan / (kich thuoc, mtime) roi nho ket qua."""
    try:
        st = item.stat()
    except OSError as e:
        return f"khong doc duoc file ({e})"
    key = (str(item), st.st_size, st.st_mtime_ns)
    if key in _ZERO_CACHE:
        return _ZERO_CACHE[key]
    zero = b"\0" * ZERO_BLOCK
    run = 0
    why = ""
    try:
        with item.open("rb") as f:
            while block := f.read(ZERO_BLOCK):
                run = run + 1 if block == zero else 0
                if run >= ZERO_RUN_MAX:
                    why = "file video hong: co doan toan byte 0 giua file (o dia loi) - can tai lai"
                    break
    except OSError as e:
        return f"khong doc duoc file ({e})"
    _ZERO_CACHE[key] = why
    return why


# ---------- Bo dang bai (Muse lam) ----------

def kit_wait(profile: str, item: Path, entry: dict, kit: dict | None, now: datetime) -> str:
    """Ly do chua dang (rong = dang duoc): bo dang bai chua DU (tieu de, mo ta, hashtag, caption tung nen tang, 3 cover;
    post_kit.missing) -> ghi yeu cau cho bot nho Muse lam / bo sung, KHONG dang voi bo thieu."""
    pending = kit_platforms(t for t, v in entry.items() if v["status"] == "pending")
    if not pending:
        return ""
    parts = post_kit.missing(item, pending)
    if not parts:
        return ""
    if not post_kit.request_path(item).exists():
        post_kit.write_request(item, profile, pending)
        log(f"'{profile}': {item.name} bo dang bai chua du (thieu {', '.join(parts)}) -> nho Muse "
            f"{'lam' if not kit else 'bo sung'} (ma {post_kit.kit_id(item)}), CHUA dang")
    return f"cho bo dang bai du (thieu {', '.join(parts)})"


# ---------- Vong quet ----------

def request_kits(name: str, profile: dict, items: list[Path]) -> None:
    """Moi video trong hang doi chua co bo dang bai: ghi yeu cau ngay (khong doi toi luot dang) de Muse lam truoc."""
    if not REQUIRE_KIT or DRY_RUN:
        return
    for item in items:
        if item.suffix.lower() not in VIDEO_EXT or post_kit.request_path(item).exists():
            continue
        targets = kit_platforms(targets_for(item, profile))
        if targets and post_kit.missing(item, targets):
            post_kit.write_request(item, name, targets)
            log(f"'{name}': {item.name} chua co bo dang bai -> nho Muse lam truoc (ma {post_kit.kit_id(item)})")


def process_profile(profile: dict, state: dict, dry: bool, retry: bool = False) -> None:
    global CURRENT_SLOT
    name = profile["name"]
    folder = QUEUE_DIR / name
    folder.mkdir(parents=True, exist_ok=True)
    pstate = state.setdefault(name, {})
    if retry and not dry:
        apply_retry(name, folder, pstate)
        save_state(state)
    items = queue_items(folder)
    for gone in set(pstate) - {i.name for i in items}:  # file da bi xoa / doi ten
        if not (folder / gone).exists():
            del pstate[gone]
    request_kits(name, profile, items)

    now = datetime.now()
    for item in items:
        newer = superseded(item, items)
        if newer and not dry:  # ban sua da vao hang doi: ban cu chua dang thi khong dang nua
            moved = video_names.move_aside(item, post_kit.side_files(item))
            log(f"'{name}': {item.name} co ban moi hon {newer.name} trong hang doi -> bo ban cu"
                + (f" ({moved.parent.name}\\)" if moved else ""))
            pstate.pop(item.name, None)
            save_state(state)
            continue
        topic_do, topic = topic_state(item, profile)
        if topic_do == "skip":  # chu chon khong dang chu de nay
            log(f"'{name}': {item.name} thuoc chu de '{topic}' chu chon KHONG dang -> {TOPIC_SKIP_DIR}/")
            finish(item, ok=False, folder=TOPIC_SKIP_DIR)
            pstate.pop(item.name, None)
            save_state(state)
            continue
        dests = targets_for(item, profile)
        wanted = list(dests)
        entry = pstate.setdefault(item.name, {})
        for t in wanted:
            entry.setdefault(t, {"status": "pending", "attempts": 0})
        for t in [t for t in entry if t not in wanted]:  # o tick vua bi bo / kenh vua bo khoi route: khong dang nua
            del entry[t]
        if not entry:
            log(f"'{name}': {item.name} khong co dich nao phu hop (anh chi dang duoc len fanpage)")
            finish(item, ok=False)
            pstate.pop(item.name, None)
            continue

        broken = broken_video(item)
        if broken:
            pending = [x for x in entry.values() if x["status"] == "pending"]
            if any(x.get("error") != broken for x in pending):  # chi ghi log lan dau
                log(f"'{name}': {item.name} {broken} -> KHONG dang, xem lai sau {BROKEN_RECHECK_MIN} phut")
            for target in pending:
                target["next_at"] = (now + timedelta(minutes=BROKEN_RECHECK_MIN)).isoformat(timespec="minutes")
                target["error"] = broken
            save_state(state)
            continue  # video khac van dang duoc

        caption = caption_of(item)
        kit = None
        if REQUIRE_KIT and item.suffix.lower() in VIDEO_EXT:
            kit = post_kit.load_kit(item)
            wait = kit_wait(name, item, entry, kit, now)
            if wait:
                for target in entry.values():
                    if target["status"] == "pending":
                        target["next_at"] = (now + timedelta(minutes=KIT_RECHECK_MIN)).isoformat(timespec="minutes")
                        target["error"] = wait
                save_state(state)
                continue  # video khac (da co bo dang bai) van dang duoc
        if topic_do == "wait":  # chu de moi: bot hoi chu dang o dau, chua tra loi thi chua dang
            for target in entry.values():
                if target["status"] == "pending":
                    target["next_at"] = (now + timedelta(minutes=TOPIC_RECHECK_MIN)).isoformat(timespec="minutes")
                    target["error"] = f"cho chu chon kenh cho chu de '{topic}'"
            save_state(state)
            continue
        if post_kit.review_path(item).exists():  # bo dang bai xong, cho chu duyet tren Telegram (bot xoa file khi duyet)
            for target in entry.values():
                if target["status"] == "pending":
                    target["next_at"] = (now + timedelta(minutes=REVIEW_RECHECK_MIN)).isoformat(timespec="minutes")
                    target["error"] = "cho chu duyet bo dang bai"
            save_state(state)
            continue
        caps = post_kit.captions(kit) if kit else None
        held = []  # ban sua: bai ban cu con tren kenh -> cho chu xac nhan da xoa
        tried = False
        for t, target in entry.items():
            if not due(target, now):
                continue
            dest = dests[t]
            if dest["keys"]:
                hist_keys = (
                    [f"fb_personal:{dest['holder'].lower()}"]
                    if dest["platform"] == "fb_personal"
                    else post_routes.history_keys(dest["platform"], dest["keys"])
                )
                old = name_status(item, hist_keys)[1]
                if old:
                    held += [{**o, "target": t, "holder": dest["holder"]} for o in old]
                    target["next_at"] = (now + timedelta(minutes=REPLACE_RECHECK_MIN)).isoformat(timespec="minutes")
                    target["error"] = REPLACE_WAIT + " tren kenh (" + ", ".join(
                        f"{o['hkey']} v{o['ver']}" for o in old) + ")"
                    log(f"'{name}' {t}: {item.name} la ban sua, bai ban cu con tren kenh -> cho chu xac nhan da xoa")
                    save_state(state)
                    continue
            tried = True
            platform, holder = dest["platform"], dest["holder"]
            if not dest["keys"]:
                target["next_at"] = (now + timedelta(minutes=UNMAPPED_WAIT_MIN)).isoformat(timespec="minutes")
                target["error"] = "chua map trong Bang dang bai"
                log(f"'{name}' chua map {UNMAPPED[platform][1]} "
                    f"(dashboard > Bang dang bai) -> KHONG dang, xem lai sau {UNMAPPED_WAIT_MIN} phut")
                save_state(state)
                continue
            if holder != name and (browser_busy(holder) or is_paused(holder, load_control())):
                continue  # trinh duyet profile giu kenh dang ban / dang tam dung: luot sau
            if platform == "fb_personal" and any(
                dests[k]["platform"] == "fanpage" and v.get("status") == "pending"
                for k, v in entry.items()
                if k in dests
            ):
                target["next_at"] = (now + timedelta(minutes=5)).isoformat(timespec="minutes")
                target["error"] = "cho Fanpage dang truoc"
                log(f"'{name}' {t}: {item.name} cho Fanpage dang truoc -> hen {target['next_at']}")
                save_state(state)
                continue
            if platform == "fb_personal" and fb_safety.is_emergency_stopped():
                target["next_at"] = (now + timedelta(minutes=60)).isoformat(timespec="minutes")
                target["error"] = "da bat cong tac khan cap fb_personal.STOP"
                log(f"'{name}' {t}: phat hien data/fb_personal.STOP -> hoan")
                save_state(state)
                continue
            if platform in ("fanpage", "fb_personal"):
                in_cd, cd_msg = fb_safety.is_in_cooldown(holder)
                if in_cd:
                    target["next_at"] = (now + timedelta(minutes=60)).isoformat(timespec="minutes")
                    target["error"] = cd_msg
                    log(f"'{name}' {t}: {holder} dang trong {cd_msg} -> hoan")
                    save_state(state)
                    continue
            if platform == "fb_personal" and not dry:
                fb_cfg_dr = fb_personal_post.load_fb_personal_config(holder)
                if fb_cfg_dr.get("require_dryrun", True):
                    sig_dr = fb_safety.config_signature(fb_cfg_dr["mode"], fb_cfg_dr["privacy"], fb_personal_post.SELECTORS)
                    ok_dr, why_dr = fb_safety.check_dryrun_marker(
                        holder, fb_cfg_dr["mode"], fb_cfg_dr["privacy"], sig_dr, fb_cfg_dr["dryrun_max_age_hours"]
                    )
                    if not ok_dr:
                        target["next_at"] = (now + timedelta(minutes=60)).isoformat(timespec="minutes")
                        if target.get("error") != why_dr:
                            target["error"] = why_dr
                            add_event(name, item, t, "dryrun_required", why_dr, holder=holder)
                        log(f"'{name}' {t}: {why_dr} -> hoan toi {target['next_at']}")
                        save_state(state)
                        continue
            entry_map = mapped(holder)  # gioi han, khung gio, cach toi thieu: cua profile giu kenh
            keys = [f"fb_personal:{holder.lower()}"] if platform == "fb_personal" else post_routes.history_keys(platform, dest["keys"])
            # Khung gio dang + gioi han bai moi ngay (Bang dang bai): chua toi luot thi hen lai, khong tinh lan loi
            wait_until, why = daily_random_wait(now)
            if wait_until:
                pass
            elif platform == "fb_personal":
                now_fb = _now_for_platform("fb_personal")
                fb_cfg = fb_personal_post.load_fb_personal_config(holder)
                fb_wins = windows(fb_cfg.get("hours")) or entry_map["hours"]
                fb_all_keys = all_fb_keys_for(holder)
                last_fb = last_posted(fb_all_keys)
                last_fb_vn = _to_vn(last_fb) if last_fb else None
                min_gap_td = timedelta(hours=float(fb_cfg["min_gap_hours"]))
                if not in_window(fb_wins, now_fb):
                    wait_until = _vn_to_local(next_window(fb_wins, now_fb))
                    why = "ngoai khung gio dang fb_personal (gio VN)"
                elif posted_today(keys, now_fb, as_vn=True) >= int(fb_cfg["max_per_day"]):
                    tomorrow_vn = (now_fb + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                    wait_until = _vn_to_local(next_window(fb_wins, tomorrow_vn))
                    why = f"da du {fb_cfg['max_per_day']} bai fb_personal/ngay"
                elif last_fb_vn and now_fb - last_fb_vn < min_gap_td:
                    jitter = random.randint(0, max(0, int(fb_cfg.get("jitter_minutes") or 15)))
                    wait_until = _vn_to_local(next_window(fb_wins, last_fb_vn + min_gap_td + timedelta(minutes=jitter)))
                    why = f"cach bai Facebook truoc chua du {fb_cfg['min_gap_hours']}h"
            elif not in_window(entry_map["hours"], now):
                wait_until, why = next_window(entry_map["hours"], now), "ngoai khung gio dang"
            elif entry_map["max_per_day"] and posted_today(keys, now) >= entry_map["max_per_day"]:
                tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                wait_until = next_window(entry_map["hours"], tomorrow)
                why = f"da du {entry_map['max_per_day']} bai/ngay"
            else:
                if entry_map["min_gap"]:
                    gap = entry_map["min_gap"]
                    last = last_posted(keys)
                    if last and now - last < timedelta(minutes=gap):
                        wait_until = next_window(entry_map["hours"], last + timedelta(minutes=gap))
                        why = f"cach bai truoc chua du {gap} phut"
                # Doi xung voi fb_personal: neu holder bat fb_personal, Fanpage cung phai giu gian cach toi thieu tu bai Facebook gan nhat
                if not wait_until and platform == "fanpage" and fb_personal_enabled(holder):
                    fb_cfg = fb_personal_post.load_fb_personal_config(holder)
                    last_fb = last_posted(all_fb_keys_for(holder))
                    min_gap_td = timedelta(hours=float(fb_cfg["min_gap_hours"]))
                    if last_fb and now - last_fb < min_gap_td:
                        wait_until = next_window(entry_map["hours"], last_fb + min_gap_td)
                        why = f"cach bai Facebook (ca nhan/Fanpage) truoc chua du {fb_cfg['min_gap_hours']}h"
            if wait_until:
                target["next_at"] = wait_until.isoformat(timespec="minutes")
                target["error"] = why
                log(f"'{name}' {t}: {item.name} {why} -> hen {target['next_at']}")
                save_state(state)
                continue
            CURRENT_SLOT = take_net_slot(f"auto_post {name}/{item.name} -> {t}")
            if not CURRENT_SLOT:  # viec khac (doc so lieu, lay video Drive...) giu kenh qua lau: luot sau
                target["next_at"] = (datetime.now() + timedelta(minutes=SLOT_RETRY_MIN)).isoformat(timespec="minutes")
                target["error"] = "cho kenh mang (viec khac dang tai len / tai ve)"
                log(f"'{name}' {t}: kenh mang van ban sau {SLOT_WAIT_SEC}s -> hen {target['next_at']}")
                save_state(state)
                break
            lease_id = ""
            if not dry:
                lease_id = _acquire_legacy_upload_lease(f"{name}/{item.name} -> {t}")
                if not lease_id:
                    net_slot.release(CURRENT_SLOT)
                    CURRENT_SLOT = ""
                    return
            log(f"=== {name}: {item.name} -> {t}" + (f" (trinh duyet {holder})" if holder != name else "") + " ===")
            text = caption
            if caps:  # YouTube: dong dau = tieu de, con lai = mo ta (youtube_post.py)
                text = {"tiktok": caps["tiktok"], "fanpage": caps["facebook"], "fb_personal": caps["facebook"],
                        "youtube": caps["youtube_title"] + "\n" + caps["youtube_description"]}[platform]
            # loi moi dung bot tao anh / video AI (link co ma kenh de biet khach den tu dau): data/promo.json bat / tat
            text = post_kit.with_promo(text, platform, keys[0] if keys else "")
            # dong nhan AI cuoi caption (data/ai_label.json bat / tat / bo qua kenh)
            text = post_kit.with_ai_label(text, platform, keys[0] if keys else "")
            write_status(f"{name}/{item.name} -> {t}")
            started = time.time()
            LAST_TURN[name] = started
            try:
                code = POSTERS[platform](name, holder, dest["keys"], item, text, dry, "" if t == platform else t)
            finally:
                if lease_id:
                    _release_legacy_upload_lease(lease_id)
                if CURRENT_SLOT != "dry":
                    net_slot.release(CURRENT_SLOT)
                CURRENT_SLOT = ""
                write_status()
            note_upload(code, time.time() - started, name, item, t, holder)
            if code in (0, EXIT_DUPLICATE):
                target["status"] = "done"
                url = (
                    output_value("YOUTUBE_URL:") if code == 0 and platform == "youtube"
                    else (output_value("FB_PERSONAL_URL:") if code == 0 and platform == "fb_personal" else "")
                )
                add_event(name, item, t, "done" if code == 0 else "skipped",
                          url, caption=text if code == 0 else "", holder=holder)
            elif code == EXIT_COOLDOWN:
                target["next_at"] = (now + timedelta(minutes=60)).isoformat(timespec="minutes")
                target["error"] = "dang trong cooldown Facebook"
                log(f"'{name}' {t}: dang trong cooldown Facebook -> hoan toi {target['next_at']}")
            elif code == EXIT_UNCERTAIN:
                target["status"] = "done"
                target["error"] = "uncertain: da bam Dang, can kiem tra tay"
                log(f"'{name}' {t}: da bam Dang nhung chua xac minh duoc (ma {EXIT_UNCERTAIN}) -> danh dau done, KHONG retry")
                add_event(name, item, t, "uncertain", "đã bấm Đăng nhưng chưa xác minh được — cần kiểm tra tay",
                          caption=text, holder=holder)
            elif code == EXIT_DRYRUN_REQUIRED:
                why_dr = "chua co dry-run dat gan day cho cau hinh nay"
                target["next_at"] = (now + timedelta(minutes=60)).isoformat(timespec="minutes")
                if target.get("error") != why_dr:
                    target["error"] = why_dr
                    add_event(name, item, t, "dryrun_required", why_dr, holder=holder)
                log(f"'{name}' {t}: {why_dr} -> hoan toi {target['next_at']}")
            elif code == EXIT_WRONG_ACCOUNT:
                target["status"] = "failed"
                target["error"] = "tai khoan dang nhap khong khop Bang dang bai"
                log(f"'{name}' {t}: tai khoan / Trang dang nhap o {holder} KHONG khop Bang dang bai -> bo, khong dang")
                add_event(name, item, t, "wrong_account", holder=holder)
            elif code == EXIT_NOT_LOGGED_IN:
                target["next_at"] = (now + timedelta(minutes=30)).isoformat(timespec="minutes")
                target["error"] = "chua dang nhap"
                log(f"'{holder}' chua dang nhap {platform} -> thu lai sau 30 phut (mo profile va dang nhap)")
                add_event(name, item, t, "retry", f"{holder} chưa đăng nhập, thử lại sau 30 phút", holder=holder)
            elif code == EXIT_DAILY_LIMIT:
                target["next_at"] = (now + timedelta(hours=DAILY_LIMIT_WAIT_HOURS)).isoformat(timespec="minutes")
                target["error"] = "kenh dat gioi han tai len hang ngay (cho 24h)"
                log(f"'{name}' {t}: kenh dat gioi han tai len hang ngay -> hen {target['next_at']} (khong tinh lan loi)")
                add_event(name, item, t, "retry", f"kênh đạt giới hạn tải lên hằng ngày, thử lại lúc "
                                                  f"{target['next_at'][5:16].replace('T', ' ')}", holder=holder)
            elif code in EXIT_FOX:
                target["next_at"] = (now + timedelta(minutes=5)).isoformat(timespec="minutes")
                target["error"] = "FoxProfile chua san sang"
            else:
                target["attempts"] += 1
                target["error"] = f"ma loi {code}"
                if target["attempts"] >= MAX_ATTEMPTS:
                    target["status"] = "failed"
                    add_event(name, item, t, "failed", f"lỗi {MAX_ATTEMPTS} lần", holder=holder)
                else:
                    wait = 10 * target["attempts"]
                    target["next_at"] = (now + timedelta(minutes=wait)).isoformat(timespec="minutes")
                    log(f"'{name}' {t} loi {target['attempts']}/{MAX_ATTEMPTS} -> thu lai sau {wait} phut")
                    add_event(name, item, t, "retry",
                              f"lỗi lần {target['attempts']}/{MAX_ATTEMPTS}, thử lại lúc {target['next_at'][11:16]}",
                              holder=holder)
            save_state(state)
            break  # moi vong 1 lan tai len / profile: profile khac duoc luot, cac kenh khong don dap cung luc

        rpath = video_names.replace_path(item)
        if held and not dry:
            key, ver = video_names.parse(item.name)
            if video_names.write_replace(item, {"key": key, "ver": ver, "video": str(item), "profile": name,
                                                "old": held}):
                log(f"'{name}': {item.name} ghi yeu cau xoa bai cu ({len(held)} bai) cho bot bao chu")
        waiting_old = [x for x in entry.values()
                       if x["status"] == "pending" and (x.get("error") or "").startswith(REPLACE_WAIT)]
        if not held and not waiting_old and rpath.exists() and not dry:
            rpath.unlink(missing_ok=True)  # chu da xac nhan xoa het: bo yeu cau
        if not tried and waiting_old:
            continue  # chi con cho xoa bai cu: video khac van dang duoc
        if dry:
            log(f"--dry-run: {item.name} giu nguyen trong hang doi")
        elif all(t["status"] in ("done", "failed") for t in entry.values()):
            finish(item, ok=all(t["status"] == "done" for t in entry.values()))
            pstate.pop(item.name, None)
            save_state(state)
        elif not tried:
            continue  # cac dich con lai dang hoan -> xet video ke tiep, khong de nghen hang doi
        return  # moi vong chi xu ly 1 bai / profile, de profile khac khong phai cho lau


SOCIAL_MANAGER_DB = BASE_DIR.parent / "social_manager" / "data" / "social_manager.db"


def _acquire_legacy_upload_lease(detail: str, db_path: Path | None = None) -> str:
    """
    Atomically verifies `orchestrator_owner == 'legacy'` AND registers an active lease row
    inside ONE SQLite `BEGIN IMMEDIATE` transaction (R2-H1).
    Returns `lease_id` if allowed, or `""` if ownership switched / DB corrupt (fail-closed).
    """
    p = db_path if db_path is not None else SOCIAL_MANAGER_DB
    if not p.is_file():
        return "no_db_legacy"
    import sqlite3
    import uuid
    lease_id = f"legacy:{os.getpid()}:{uuid.uuid4().hex[:12]}"
    conn = None
    try:
        conn = sqlite3.connect(str(p), timeout=15.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("BEGIN IMMEDIATE;")
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'"
        ).fetchone()
        if has_tbl:
            row = conn.execute("SELECT value FROM settings WHERE key='orchestrator_owner'").fetchone()
            if row:
                val = str(json.loads(row[0]) or "").strip().lower()
                if val != "legacy":
                    conn.execute("ROLLBACK;")
                    log(f"orchestrator_owner='{val}' -> chan upload legacy ({detail})")
                    return ""
        conn.execute(
            """CREATE TABLE IF NOT EXISTS orchestrator_leases (
                   lease_id TEXT PRIMARY KEY,
                   owner TEXT NOT NULL,
                   detail TEXT NOT NULL DEFAULT '',
                   acquired_at TEXT NOT NULL
               )"""
        )
        conn.execute(
            "INSERT INTO orchestrator_leases(lease_id, owner, detail, acquired_at) VALUES(?, 'legacy', ?, ?)",
            (lease_id, detail[:200], datetime.now().isoformat(timespec="seconds")),
        )
        conn.execute("COMMIT;")
        return lease_id
    except Exception as e:
        if conn is not None:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
        log(f"CANH BAO: khong lay duoc lease legacy ({e}) -> fail-closed")
        return ""
    finally:
        if conn is not None:
            conn.close()


def _release_legacy_upload_lease(lease_id: str, db_path: Path | None = None) -> None:
    if not lease_id or lease_id == "no_db_legacy":
        return
    p = db_path if db_path is not None else SOCIAL_MANAGER_DB
    if not p.is_file():
        return
    import sqlite3
    conn = None
    try:
        conn = sqlite3.connect(str(p), timeout=15.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute("DELETE FROM orchestrator_leases WHERE lease_id=?", (lease_id,))
        conn.execute("COMMIT;")
    except Exception as e:
        log(f"CANH BAO: khong xoa duoc lease legacy {lease_id}: {e}")
    finally:
        if conn is not None:
            conn.close()


def _legacy_owns_scheduler(db_path: Path | None = None) -> bool:
    """PR6-H1 shared ownership check: legacy auto_post skips work when owner != 'legacy'.
    Missing DB / missing key preserves legacy ownership; corrupt DB fails closed (False).
    """
    p = db_path if db_path is not None else SOCIAL_MANAGER_DB
    if not p.is_file():
        return True
    try:
        import sqlite3
        conn = sqlite3.connect(str(p), timeout=10.0)
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
                return True
            row = conn.execute("SELECT value FROM settings WHERE key='orchestrator_owner'").fetchone()
            if not row:
                return True
            val = str(json.loads(row[0]) or "").strip().lower()
            if val == "legacy":
                return True
            log(f"orchestrator_owner='{val}' -> legacy auto_post tam nhuong quyen")
            return False
        finally:
            conn.close()
    except Exception as e:
        log(f"CANH BAO: khong doc duoc orchestrator_owner ({e}) -> fail-closed")
        return False


def scan(dry: bool) -> None:
    if not _legacy_owns_scheduler():
        write_status("", standby=True)
        return
    try:
        profiles = enabled_profiles()
    except (requests.RequestException, ValueError, KeyError) as e:
        log(f"Khong doc duoc danh sach profile tu FoxProfile ({FOX_URL}): {e}")
        return
    state = load_state()
    for gone in set(state) - {p["name"] for p in profiles}:  # profile da bo tick / bi xoa
        state.pop(gone, None)
    if NET["pause_until"] > time.time():  # mang nghen (note_upload): nghi dang tat ca, giu yeu cau dang lai cua bot
        if time.time() - NET["told"] > 600:
            NET["told"] = time.time()
            log("Dang nghi dang vi mang nghen toi " + datetime.fromtimestamp(NET["pause_until"]).strftime("%H:%M"))
        save_state(state)
        write_status()
        return
    control = load_control()
    retries = set(take_retries(control))
    for p in turn_order(profiles):
        if NET["pause_until"] > time.time():  # vua nghen giua vong: cac profile con lai cho het luc nghi
            break
        if is_paused(p["name"], control) or browser_busy(p["name"]):
            continue
        try:
            process_profile(p, state, dry, retry=p["name"] in retries)
        except Exception as e:  # 1 profile loi khong lam dung ca vong
            log(f"LOI o profile '{p['name']}': {e}")
    save_state(state)
    write_status()


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Tu dong dang bai cho cac profile da tick tren dashboard FoxProfile")
    ap.add_argument("--once", action="store_true", help="Quet 1 lan roi thoat")
    ap.add_argument("--interval", type=float, default=60, help="So giay giua 2 lan quet")
    ap.add_argument("--dry-run", action="store_true",
                    help="Chay thu 1 vong: KHONG bam Dang, khong chuyen file, khong ghi trang thai")
    a = ap.parse_args()
    global DRY_RUN
    DRY_RUN = a.dry_run
    if a.dry_run:
        a.once = True

    warned = 0.0
    while True:  # o chua hang doi (E: ngoai) rot ket noi: cho o tro lai, khong crash (apps_monitor khoi dong lai lien tuc)
        try:
            QUEUE_DIR.mkdir(parents=True, exist_ok=True)
            break
        except OSError as e:
            if a.once:
                raise
            if time.time() - warned > 600:
                warned = time.time()
                log(f"Hang doi {QUEUE_DIR} chua dung duoc ({type(e).__name__}: {e}) -> cho o dia tro lai, thu lai moi "
                    f"30 giay")
            time.sleep(30)
    roots = upload_roots()
    if not any(QUEUE_DIR == r or QUEUE_DIR.is_relative_to(r) for r in roots):
        log(f"CANH BAO: {QUEUE_DIR} nam ngoai FOXPROFILE_UPLOAD_DIRS {[str(r) for r in roots]} "
            "-> FoxProfile se tu choi file. Sua o dashboard > Thu muc upload, hoac dat SOCIAL_QUEUE_DIR.")
    log(f"Tu dong dang bai: hang doi {QUEUE_DIR} (moi profile 1 thu muc con), FoxProfile {FOX_URL}")
    try:
        named = backfill_history_names()
        if named:
            log(f"Lich su dang: gan ten video cho {named} bai cu (quy tac dat ten theo tieu de)")
    except Exception as e:  # khong duoc chan AutoPost
        log(f"Khong gan duoc ten cho lich su cu: {e}")
    while True:
        try:
            scan(a.dry_run)
        except Exception:  # 1 vong loi khong duoc giet ca AutoPost (2026-11-17/18 tat lang le 2 lan): ghi lai, quet tiep
            if a.once:
                raise
            log("LOI vong quet (bo qua, quet lai sau):" + chr(10) + traceback.format_exc())
        if a.once:
            return
        time.sleep(a.interval)


TITLE = "Muse2tele_AutoPost"  # apps_monitor nhan app qua cua so cung ten (linkgold/app_process.py)


if __name__ == "__main__":
    if os.name == "nt":
        import ctypes
        ctypes.windll.kernel32.SetConsoleTitleW(TITLE)
    try:
        main()
    except KeyboardInterrupt:
        log("Dung (Ctrl+C)")
    except BaseException:
        log("AutoPost dung vi loi:" + chr(10) + traceback.format_exc())
        raise
