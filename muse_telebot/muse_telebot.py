# -*- coding: utf-8 -*-
"""
Bot Telegram <-> muse.ai qua FoxProfile.

  - Moi doi Muse 1 nhom Telegram bat Chu de (Topics); /setup trong nhom gan nhom voi 1 doi (hoac tao doi moi). Moi
    profile thuoc 1 doi, co 1 topic trong nhom cua doi (ten = ten profile). Doi mac dinh nhan profile chua thuoc doi nao.
  - Profile dang mo va da dang nhap muse.ai ma chua co topic: bot tu tao topic (topics_loop).
  - Telegram -> Muse: tin / anh / video / gif / file / audio trong topic duoc go vao main chat muse.ai cua profile
    (muse_sync.py), nguyen van. Album gom thanh 1 tin. Reply 1 tin thi trich tin goc o dau.
  - Muse -> Telegram: bot doc tra loi cua Muse tren trang (chu + anh/video/file) va gui ve topic (relay ngay sau khi
    gui tin; watch moi WATCH_INTERVAL giay cho tin Muse tu viet / go tren web). Dong "[[nút: A | B]]" cuoi tin thanh
    nut bam; bam nut thi lua chon duoc gui lai vao Muse.
  - /reset (chu bot): bam nut xac nhan -> xoa toan bo du lieu Muse cua profile (Settings -> Data controls -> Reset
    <ten agent>, bot tu doc ten agent), xoa topic cu, tao topic moi cung ten, dat ten agent = ten profile.
    /reset o muc General (Muse chi huy) / "/reset <chi huy>": reset CA DOI -- chon mau ngu canh (lay tu dashboard) hoac
    giu ngu canh dang co; bot luu qua API dashboard (reset_data) roi tu xoa + gui lai ngu canh (ask_team_reset).
  - /tach (chu bot, che do co chi huy): trong topic 1 Muse thanh vien / "/tach <ten>" / o General chon tu danh sach ->
    tach Muse khoi doi (API dashboard /settings/muse-team/detach), chon xoa du lieu Muse hoac giu (bot nhan Muse bo boi
    canh doi). Bot huy moi viec dang mo cua Muse do (team_detach), gioi thieu lai doi cho chi huy.
  - Ten agent: agent con ten mac dinh "Muse" thi khi tao topic / /gan bot gui "Change your name to <profile>".
  - Khoi dong / /start: bot kiem tra tung buoc cau hinh va huong dan nguoi dung; canh bao profile dung IP Viet Nam.

Trang thai (muse_telebot_state.json, bot tu tao):
    {"admin": <user id chu bot>, "teams": {"<ma doi>": {"group": <chat id nhom>, "topics": {"<profile>": <topic id>},
     "tasks": {"T1": viec cua doi Muse}, "task_seq": N, "team_pending": {...}, "team_brief": "..."}} (TEAM_KEYS),
     "delivered": {"<profile>": [id tin Muse da chuyen]}, "watched": ["<profile>"]}
    File ban 1 nhom (khoa doi o ngoai cung) duoc doc la doi "default".
Doi Muse (1 Muse chi huy o muc General giao viec cho cac Muse khac): xem muse_team.py, cai tren dashboard FoxProfile.

.env (thu muc goc Muse2tele): TELEGRAM_BOT_TOKEN, MUSE_UPLOAD_DIR (phai nam trong FOXPROFILE_UPLOAD_DIRS),
    MUSE_SAVE_VIDEOS (1 = mac dinh / 0) + MUSE_SAVE_VIDEO_DIR: luu ban sao moi video Muse gui vao
    <thu muc>/<profile>/ (mac dinh E:/Videos/Downloaded), sua tren dashboard FoxProfile, ap dung ngay.
"""

import contextvars
import ctypes
import functools
import hashlib
import html
import io
import json
import logging
import mimetypes
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from types import SimpleNamespace

import requests
import telebot
from dotenv import dotenv_values, load_dotenv
from telebot import types
from telebot.apihelper import ApiTelegramException

import khach
import media_fetch
import muse_auto
import muse_sync
import muse_team
import studio
import video_sample
from muse_sync import HERE

# Doc .env TRUOC khi import module social_post: post_control / drive_fetch... doc SOCIAL_QUEUE_DIR luc import.
load_dotenv(HERE / ".env")
load_dotenv(HERE.parent / ".env")
sys.path.insert(0, str(HERE.parent / "social_post"))
import post_kit  # noqa: E402  (bo dang bai, dung chung voi social_post/auto_post.py)
import brand_kit  # noqa: E402  (bo nhan dien kenh cho /rebrand, dung chung voi social_post/rebrand.py)
import shopee_link  # noqa: E402  (doi link Shopee -> affiliate qua API local cua executor; doc .env luc import)
import post_control  # noqa: E402  (trang thai / dieu khien AutoPost cho /dang)
import queue_dirs  # noqa: E402  (hang doi dang: o chinh E: / o du phong D:, queue_watch.py)
import queue_watch  # noqa: E402  (canh o hang doi, tu chuyen sang o du phong)
import topic_trial  # noqa: E402  (thu chu de: Muse tu chon chu de, 5 video / ngay, cham sau 1 ngay)
import channel_plan  # noqa: E402  (ke hoach kenh: Muse doc lap de xuat kenh / chu de, bot theo doi tien do)
import reference_sources  # noqa: E402  (nguon video tham khao hang ngay tu YouTube/TikTok/Facebook)
import start_reply  # noqa: E402  (chia nho tin /start <= 3900 ky tu tranh loi Telegram 400)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from social_manager.telegram_ui import SOCIAL_COMMANDS  # noqa: E402
from social_manager.unified_orchestrator import StageDOrchestratorLoop, UnifiedChannelManager  # noqa: E402
from social_manager.muse_dispatch import MuseDispatchAdapter  # noqa: E402
from social_manager.canary_guard import CanaryGuard  # noqa: E402
from social_manager.publishing_manager import FoxProfilePublishingCallback, FoxProfileSubprocessExecutor  # noqa: E402
from social_manager.channel_manager_telegram import (  # noqa: E402
    CHANNEL_MANAGER_COMMANDS,
    PUBLISHING_COMMANDS,
    SOURCE_COMMANDS,
    DailyManagementReportScheduler,
    load_channel_manager_config,
    register_channel_manager_handlers,
)
_CM_CFG_PATH = Path(__file__).resolve().parent.parent / "social_manager" / "data" / "channel_manager.json"
cm_config = load_channel_manager_config(_CM_CFG_PATH)
channel_manager = UnifiedChannelManager()
sm_orch = channel_manager.social
daily_mgmt_scheduler: DailyManagementReportScheduler | None = None
stage_d_loop: StageDOrchestratorLoop | None = None
weekly_script_bank_scheduler = None
import browser_keeper  # noqa: E402  (tat trinh duyet Muse ranh lau, mo lai khi co viec, khoi dong lai dinh ky)
import auto_review  # noqa: E402  (tu duyet dang theo chu de / tag khi diem bot dat nguong, /tuduyet)
import video_names  # noqa: E402  (quy tac dat ten video theo tieu de: chong dang trung, ban sua thay ban cu)
import video_standard  # noqa: E402  (quy chuan san xuat video cua chu: phan chung + phan doi)
import engage_jobs  # noqa: E402  (tuong tac cheo /tuongtac, dung chung voi social_post/engage.py)
import post_routes  # noqa: E402  (Bang dang bai: kenh / dich lien profile, dung chung voi auto_post.py)
import stats_report  # noqa: E402  (bao cao hieu qua kenh 8h / 20h + /thongke, so lieu tu social_post/stats.py)
import channel_score  # noqa: E402  (bang hieu qua kenh /hieuqua: cham tung kenh tu so lieu da luu, khong mo trinh duyet)
import kho_phim  # noqa: E402  (Kho phim: moi video Muse lam -> nhom Telegram Kho phim, /khophim)
import net_slot  # noqa: E402  (kenh mang dung chung voi AutoPost: Kho phim tai len khi kenh trong)

TITLE = "Muse2tele_Bot"
ROOT = HERE.parent
ENV_FILE = ROOT / ".env"
load_dotenv(HERE / ".env")
load_dotenv(ENV_FILE)

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
# Duong dan tuyet doi: FoxProfile chay o thu muc khac (foxprofile\data), duong dan tuong doi se tro sai cho.
UPLOAD_DIR = (HERE / os.environ.get("MUSE_UPLOAD_DIR", str(ROOT / "Videos" / "downloads" / "muse_telebot"))).resolve()
STATE_FILE = HERE / "muse_telebot_state.json"
TG_DOWNLOAD_LIMIT = 20 * 1024 * 1024  # getFile cua Bot API
TG_FETCH_TIMEOUT = (15, 60)  # (ket noi, moi lan doc) khi tai file tu Telegram
TG_FETCH_TOTAL_SECONDS = 300
TG_FETCH_ATTEMPTS = 3
RESEND_DIR = UPLOAD_DIR / "gui_lai"  # ban sao file cua tin cuoi gui vao tung Muse (doi soat gui lai kem file)
TG_UPLOAD_LIMIT = 50 * 1024 * 1024  # gui file qua Bot API
# Tu dong luu video Muse gui (dashboard FoxProfile -> Thu muc upload): .env doc lai moi khi file doi.
VIDEO_SAVE_DEFAULT_DIR = "E:/Videos/Downloaded"
VIDEO_SAVE_LIMIT = 1024 * 1024 * 1024  # dang luu video: tai ca video qua 50 MB (khong gui duoc Telegram) toi muc nay
MEDIA_UPLOAD_TIMEOUT = 300
MEDIA_UPLOAD_ATTEMPTS = 2
ALBUM_WAIT_SECONDS = 2
REPLY_QUOTE_MAX = 150
CONTENT_TYPES = ["text", "photo", "video", "animation", "document", "audio", "voice", "video_note"]
RELAY_INTERVAL = 1.5
RELAY_IDLE_POLLS = 3  # bao nhieu lan lien tiep Muse ranh + khong con tin cho chuyen thi coi la xong luot
RELAY_START_GRACE = 30
RELAY_MAX_SECONDS = 2 * 3600
RELAY_MAX_ERRORS = 15
# Tin "Muse dang lam gi" trong topic (dong trang thai duoi ten agent, xem muse_sync.STATUS_JS): sua tai cho khi trang
# thai doi, toi da 1 lan moi ACTIVITY_EDIT_GAP giay / chat (Telegram gioi han ~20 tin / phut / nhom); het trang thai
# va Muse ranh chung ACTIVITY_CLEAR_SECONDS giay thi xoa (dong trang thai hay tat thoang qua giua 2 buoc).
ACTIVITY_EDIT_GAP = 5
ACTIVITY_CLEAR_SECONDS = 10
APPROVAL_RE = re.compile(r"approv", re.I)  # dong trang thai "Needs approval": Muse cho nguoi bam Allow / Deny
APPROVAL_ALERT_SECONDS = 20  # muse_auto quet moi 5 giay: con cho qua chung nay giay la bot khong tu duyet duoc
WATCH_INTERVAL = 5
AUTOSTART_POLL_SECONDS = 10  # hoi FoxProfile con song khong: vua len (lai) ma chua profile nao chay -> mo cac Muse da gan
# Cua so Facebook / TikTok / YouTube mo coi (script social_post bi tat giua chung, FoxProfile khoi phuc tab cu...):
# moi ORPHAN_SCAN_SECONDS giay quet moi profile dang chay; profile khong co script social_post nao chay o 2 lan quet
# lien tiep thi dong cac tab nay (va tab trang about:blank cua script de lai). Tab Muse khong bao gio bi dong.
ORPHAN_SCAN_SECONDS = 300
ORPHAN_HOSTS = ("facebook.com", "fb.com", "tiktok.com", "youtube.com", "accounts.google.com")
WATCH_WORKERS = 4
WATCH_RETRY_SECONDS = 60
DELIVERED_KEEP = 200
MEDIA_RELOAD_SECONDS = 20
MEDIA_RELOAD_GAP = 90
MEDIA_MISSING_WAIT = 240
# Muse hay hien 1 file o 2 tin (VD tin tra loi nhung video + tin rieng chi co khung dinh kem cung file, Muse8
# 2026-11-10): cung noi dung trong 1 chat trong chung nay giay chi chuyen 1 lan
MEDIA_DEDUP_SECONDS = 1800
MEDIA_DEDUP_KEEP = 50
UNRENDERED_WAIT = 60  # tin Muse chua render (khung rong): cho toi da chung nay giay roi bo qua
TOPICS_CHECK_SECONDS = 30  # quet profile moi dang nhap Muse
IP_CHECK_SECONDS = 6 * 3600  # kiem tra lai IP cac profile
UPDATE_CHECK_SECONDS = 6 * 3600  # hoi FoxProfile co ban Muse2Tele moi tren GitHub khong
STALL_RETRY_SECONDS = 60
STALL_GIVE_UP_SECONDS = 30 * 60
WATCH_HANG_SECONDS = 180
MUSE_DOWN_TEXT = "⏳ Muse đang gặp lỗi, bot sẽ tự gửi lại tin này khi Muse hoạt động trở lại."
CHOSEN_DATA = "muse_bridge_chosen"
RESET_DATA = "muse_reset:"  # + "go:<profile>" / "no"
DETACH_DATA = "tdetach:"  # + "ask:<profile>" (chon tu danh sach) / "w:<profile>" (tach + xoa) / "k:<profile>" / "no"
TEAM_RESET_DATA = "treset:"  # + "t:<mau>" / "keep" / "chief" / "no"; xac nhan: "go:t:<mau>" / "go:keep"
LINK_DATA = "muse_link:"  # + "<profile>" / "" (huy): nut chon profile cua /gan
APPROVE_DATA = "muse_allow:"  # + "<profile>": nut Cho phep tren tin bao Muse cho duyet
BUTTONS_RE = re.compile(r"\[\[\s*(?:nút|nut|buttons?)\s*:\s*(.+?)\s*\]\]", re.IGNORECASE | re.DOTALL)
KIND_LABEL = {"image": "ảnh", "video": "video"}
VN_WARNING = ("🚫 <b>CẢNH BÁO: profile <code>{profile}</code> đang vào Muse bằng IP Việt Nam</b> ({ip}, {country}).\n"
              "Muse có thể chặn hoặc khoá tài khoản khi dùng IP Việt Nam. Hãy mở FoxProfile, sửa profile này, gắn "
              "<b>proxy nước ngoài</b> (Mỹ, Singapore, Nhật...), rồi tắt và mở lại profile.")

LOG_FILE = HERE / "muse_telebot.log"
_root = logging.getLogger("muse")
_root.setLevel(logging.INFO)
# Giu log ~1 tieng gan nhat: moi 10 phut sang file moi (muse_telebot.log.YYYY-mm-dd_HH-MM), giu 6 file cu.
# Chay test (pytest import module nay): KHONG ghi / xoay vong log that cua bot dang chay (2026-11-20 test ghi lan vao).
for _handler in ((() if "pytest" in sys.modules else
                  (TimedRotatingFileHandler(LOG_FILE, when="M", interval=10, backupCount=6, encoding="utf-8"),))
                 + (logging.StreamHandler(),)):
    _handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    _root.addHandler(_handler)
logger = logging.getLogger("muse.telebot")
telebot.logger.setLevel(logging.INFO)  # loi polling (409, mang...) hien ra console / log
for _handler in _root.handlers:
    telebot.logger.addHandler(_handler)

bot = telebot.TeleBot(TOKEN, parse_mode=None, threaded=False) if TOKEN else None
jobs = queue.Queue()
profile_queues = {}
profile_queues_lock = threading.Lock()
busy_keys = set()  # profile dang xu ly 1 lenh (profile_worker): doi soat bo qua
relays = {}
relay_lock = threading.Lock()
activity = {}  # chat key -> tin trang thai dang hien (show_activity)
approvals = {}  # chat key -> Muse dang cho duyet + tin bao (watch_approval); chung activity_lock
activity_lock = threading.Lock()
state_lock = threading.RLock()  # update_state giu khoa trong khi goi load_state / save_state
stalled = {}
stalled_lock = threading.Lock()
chat_seen_at = {}  # profile -> luc chu nhan thang vao topic / bam nut cua Muse (khong phai tin viec doi)
ip_results = {}  # profile -> (ip, quoc gia, la VN)
ip_warned = {}  # profile -> luc canh bao IP VN gan nhat


# ---------- trang thai ----------

# Windows: os.replace / doc file loi "Access is denied" (WinError 5) khi dung luc do 1 luong / chuong trinh khac
# (antivirus, script doc state...) dang mo file (2026-11-07: "Loi xu ly tin: PermissionError ... state.tmp ->
# state.json"). Doc / ghi trong bot di qua state_lock (RLock) nen khong tu dung nhau; voi chuong trinh ngoai: thu lai.
STATE_IO_SECONDS = 10
STATE_IO_PAUSE = 0.03


def _state_io(action):
    deadline = time.time() + STATE_IO_SECONDS
    while True:
        try:
            return action()
        except PermissionError:
            if time.time() >= deadline:
                raise
            time.sleep(STATE_IO_PAUSE)


# Trang thai nhieu doi: state["teams"][<ma doi>] giu cac khoa rieng cua doi (TEAM_KEYS: nhom, topic, viec, video mau...);
# cac khoa con lai (admin, delivered, watched, last_sent, sent_media...) dung chung, theo profile. load_state() tra ve
# trang thai cua doi dang xu ly (muse_team.TEAM) da tron voi khoa chung, save_state() tach lai. File cua ban 1 nhom (khoa
# doi o cap ngoai cung) duoc doc la doi mac dinh, ghi lai theo dang moi o lan luu dau tien.
TEAM_KEYS = ("group", "group_title", "topics", "tasks", "task_seq", "team_pending", "team_pseq", "team_post_seq",
             "team_posts", "team_setup", "team_reset", "team_detached", "team_brief", "scripts", "samples",
             "sample_seq", "team_skill", "pm_told", "pm_notes", "pm_ask", "requests", "req_seq",
             "projects", "project_seq", "studio_asks", "topic_titles")  # 4 khoa cuoi: xuong phim (studio.py)


def _read_raw():
    """File trang thai (dang nhieu doi). Chua co file: {"teams": {}}. File dang bi khoa qua lau: bao loi (KHONG tra
    rong -- update_state se ghi de mat het trang thai)."""
    with state_lock:
        try:
            raw = json.loads(_state_io(lambda: STATE_FILE.read_text(encoding="utf-8")))
        except FileNotFoundError:
            raw = {}
        except ValueError:
            raw = _read_backup()
    if not isinstance(raw, dict):
        raw = {}
    if not isinstance(raw.get("teams"), dict):  # ban 1 nhom: khoa doi o ngoai cung = doi mac dinh
        legacy = {k: raw.pop(k) for k in TEAM_KEYS if k in raw}
        raw["teams"] = {muse_team.DEFAULT_TEAM: legacy} if legacy else {}
    return raw


STATE_BAK = STATE_FILE.with_suffix(".bak")
# Co file nay: sync_topics khong tu tao topic moi (gan lai topic cu bang /gan truoc, xong thi xoa file)
NO_AUTO_TOPICS = HERE / "no_auto_topics"


def _read_backup():
    """File trang thai hong (2026-11-17: may sap BSOD giua luc ghi -> file toan byte 0): doc ban luu lan ghi truoc."""
    try:
        raw = json.loads(_state_io(lambda: STATE_BAK.read_text(encoding="utf-8")))
        logger.error(f"{STATE_FILE.name} hong (khong phai JSON), dung ban luu {STATE_BAK.name}")
        return raw
    except (OSError, ValueError):
        logger.error(f"{STATE_FILE.name} hong (khong phai JSON), khong co ban luu dung duoc, bat dau trang thai moi")
        return {}


def _write_durable(path, text):
    """Ghi + fsync: may sap ngay sau do van con du noi dung (khong fsync: Windows giu trong cache, file thanh byte 0)."""
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def _keep_backup():
    """Ban hien tai -> .bak (hard link, khong chep: noi dung da nam tren dia tu lan ghi truoc). Chi giu ban doc duoc."""
    try:
        json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    try:
        STATE_BAK.unlink(missing_ok=True)
        os.link(STATE_FILE, STATE_BAK)
    except OSError as e:
        logger.warning(f"Khong giu duoc {STATE_BAK.name}: {e}")


def load_state(tid=None):
    """Trang thai cua doi tid (mac dinh: doi dang xu ly) tron voi cac khoa chung."""
    with state_lock:
        raw = _read_raw()
        view = {k: v for k, v in raw.items() if k != "teams"}
        view.update(raw["teams"].get(tid or muse_team.current_team()) or {})
        return view


def save_state(state, tid=None):
    with state_lock:
        raw = _read_raw()
        teams = raw.pop("teams")
        teams[tid or muse_team.current_team()] = {k: v for k, v in state.items() if k in TEAM_KEYS}
        out = {k: v for k, v in state.items() if k not in TEAM_KEYS and k != "teams"}
        out["teams"] = teams
        tmp = STATE_FILE.with_suffix(".tmp")
        _state_io(lambda: _write_durable(tmp, json.dumps(out, indent=1, ensure_ascii=False)))
        _keep_backup()
        _state_io(lambda: os.replace(tmp, STATE_FILE))


def update_state(change, tid=None):
    with state_lock:
        state = load_state(tid)
        result = change(state)
        save_state(state, tid)
        return result


def team_states():
    """{ma doi: trang thai rieng cua doi} (doc thang file, khong tron khoa chung)."""
    return _read_raw()["teams"]


def admin_id():
    return load_state().get("admin")


def group_id():
    return load_state().get("group")


def team_of_group(chat_id):
    """Doi gan voi nhom Telegram chat_id (None neu nhom chua gan doi nao)."""
    ids = muse_team.team_ids()
    return next((tid for tid, st in team_states().items() if tid in ids and st.get("group") == chat_id), None)


def team_of_profile(profile):
    """Doi cua 1 profile: doi co topic cua profile, khong thi doi liet ke / chon profile lam chi huy, khong nua thi doi
    mac dinh."""
    ids = muse_team.team_ids()
    for tid, st in team_states().items():
        if tid in ids and profile in (st.get("topics") or {}):
            return tid
    for t in muse_team.raw_teams():
        if profile in (t.get("profiles") or []) or (profile and str(t.get("chief") or "").strip() == profile):
            return t["id"]
    return muse_team.default_team()


def topics():
    """profile -> topic id (nhom cua doi dang xu ly)."""
    return {p: int(t) for p, t in (load_state().get("topics") or {}).items()}


def chat_of(profile, topic):
    """Chat muse (main chat cua profile) map voi 1 topic. Muse chi huy (doi Muse, muse_team.py): tin cua no ve muc
    General cua nhom ("<nhom>/" = khong co topic)."""
    tg = f"{group_id()}/" if profile == muse_team.chief() else f"{group_id()}/{topic}"
    return {"profile": profile, "url": muse_sync.MUSE_URL, "tg": tg, "key": profile, "team": muse_team.current_team()}


def mapped_chats():
    """Cac chat dang dong bo (moi doi da gan nhom): profile co topic, them Muse chi huy (o muc General) neu no chua co
    topic. Moi profile chi 1 chat (doi dau tien co no)."""
    chats, seen = [], set()
    for tid in muse_team.team_ids():
        with muse_team.in_team(tid):
            if not group_id():
                continue
            mapped, chief = topics(), muse_team.chief()
            mine = [chat_of(p, t) for p, t in mapped.items()]
            if chief and chief not in mapped:
                mine.append(chat_of(chief, None))
        for c in mine:
            if c["key"] not in seen:
                seen.add(c["key"])
                chats.append(c)
    return chats


def topic_of(m):
    return m.message_thread_id if getattr(m, "is_topic_message", False) else None


def target_for(m):
    """Chat muse nhan tin m: topic cua 1 profile trong nhom cua doi dang xu ly (hoac muc General: chi huy)."""
    if m.chat.id != group_id():
        return None
    topic = topic_of(m)
    if topic is None:  # muc General: Muse chi huy (che do doi Muse), khong co thi khong gan Muse nao
        chief = muse_team.chief()
        return chat_of(chief, None) if chief else None
    profile = next((p for p, t in topics().items() if t == topic), None)
    return chat_of(profile, topic) if profile else None


def is_admin(user):
    return bool(user) and user.id == admin_id()


def spawn(target, *args, team=None):
    """Chay target trong luong moi, giu doi dang xu ly (luong moi khong tu thua huong contextvar)."""
    ctx = contextvars.copy_context()

    def run():
        if team:
            with muse_team.in_team(team):
                target(*args)
        else:
            target(*args)
    threading.Thread(target=ctx.run, args=(run,), daemon=True).start()


def put_job(job):
    """Xep viec vao hang doi chung, ghi doi dang xu ly (profile_worker chay viec trong doi do)."""
    key = (job.get("chat") or {}).get("key") or job.get("key") or job.get("profile")
    job.setdefault("team", (job.get("chat") or {}).get("team") or (team_of_profile(key) if key else None))
    jobs.put(job)


class PerTeam:
    """Bien trong bo nho rieng tung doi (vd team_inflight): moi doi 1 ban, theo doi dang xu ly."""

    def __init__(self, factory):
        self._factory, self._items = factory, {}

    def here(self):
        tid = muse_team.current_team()
        if tid not in self._items:
            self._items[tid] = self._factory()
        return self._items[tid]

    def __getattr__(self, name):
        return getattr(self.here(), name)

    def __getitem__(self, key):
        return self.here()[key]

    def __setitem__(self, key, value):
        self.here()[key] = value

    def __contains__(self, key):
        return key in self.here()

    def __and__(self, other):
        return self.here() & set(other)

    def __rand__(self, other):
        return set(other) & self.here()


def team_dir():
    """Thu muc du lieu doi (ket qua viec, video mau, bo nhan vat, luu tru reset): doi mac dinh dung thang UPLOAD_DIR
    (giu duong dan cu), doi khac UPLOAD_DIR/doi/<ma doi>."""
    tid = muse_team.current_team()
    return UPLOAD_DIR if tid == muse_team.DEFAULT_TEAM else UPLOAD_DIR / "doi" / tid


def char_dir():
    """Bo nhan vat khoa cua doi: <Muse>/<ma viec>/ anh bo nhan vat dat + nguon.txt (khong bi don)."""
    return team_dir() / "nhan_vat"


# ---------- Telegram -> Muse ----------

def react(m, emoji):
    if getattr(m, "from_user", None) and m.from_user.is_bot:
        return False
    if not hasattr(m, "message_id"):  # target gia (watch / hoi link): khong co tin de tha reaction
        return False
    try:
        bot.set_message_reaction(m.chat.id, m.message_id, [types.ReactionTypeEmoji(emoji)])
        return True
    except Exception as e:
        logger.debug(f"Khong dat duoc reaction {emoji}: {e}")
        return False


def notify(text, parse_mode=None):
    """Bao cho chu bot (chat rieng)."""
    admin = admin_id()
    if not admin:
        return
    try:
        bot.send_message(admin, text[:4000], parse_mode=parse_mode)
    except Exception as e:
        logger.warning(f"Khong gui duoc thong bao cho chu bot: {e}")


def message_file(m):
    kind = m.content_type
    if kind == "photo":
        return m.photo[-1], f"photo_{m.message_id}.jpg"
    obj = getattr(m, kind, None) if kind in CONTENT_TYPES[1:] else None
    if obj is None:
        return None, ""
    default_ext = {"video": ".mp4", "animation": ".mp4", "voice": ".ogg", "video_note": ".mp4", "audio": ".mp3"}
    name = getattr(obj, "file_name", None) or f"{kind}_{m.message_id}{default_ext.get(kind, '')}"
    return obj, re.sub(r'[\\/:*?"<>|]', "_", name)


def download(m, folder):
    obj, name = message_file(m)
    if obj is None:
        return ""
    size = getattr(obj, "file_size", 0) or 0
    if size > TG_DOWNLOAD_LIMIT:
        raise RuntimeError(f"{name} ({size / 1048576:.1f} MB) vượt giới hạn 20MB của Telegram Bot")
    info = bot.get_file(obj.file_id)
    if "." not in name:
        name += Path(info.file_path).suffix
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    tg_fetch(info.file_path, path)
    return str(path)


def tg_fetch(file_path, dest):
    """Tai file tu Telegram, co gioi han thoi gian va thu lai. bot.download_file cua telebot goi requests KHONG co
    timeout: 2026-11-09 09:01 mang Telegram chap chon, tai video cho Muse8 treo mai, ca hang doi Muse8 dung tu do."""
    url = f"https://api.telegram.org/file/bot{TOKEN}/{file_path}"
    last = None
    for attempt in range(TG_FETCH_ATTEMPTS):
        if attempt:
            time.sleep(3 * attempt)
        tmp = dest.with_name(dest.name + ".part")
        try:
            deadline = time.time() + TG_FETCH_TOTAL_SECONDS
            with requests.get(url, stream=True, timeout=TG_FETCH_TIMEOUT) as r:
                if r.status_code != 200:
                    last = f"HTTP {r.status_code}"
                    continue
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(1 << 16):
                        if time.time() > deadline:
                            raise TimeoutError(f"quá {TG_FETCH_TOTAL_SECONDS}s chưa tải xong")
                        f.write(chunk)
            os.replace(tmp, dest)
            return
        except (requests.RequestException, TimeoutError, OSError) as e:
            last = f"{type(e).__name__}: {(str(e).replace(TOKEN, '***') if TOKEN else str(e))[:200]}"
            logger.warning(f"Tai file Telegram lan {attempt + 1}/{TG_FETCH_ATTEMPTS} loi: {last}")
        finally:
            Path(tmp).unlink(missing_ok=True)
    raise RuntimeError(f"tải từ Telegram lỗi sau {TG_FETCH_ATTEMPTS} lần ({last})")


def with_reply_context(m, text):
    ref = getattr(m, "reply_to_message", None)
    if not ref or (topic_of(m) and ref.message_id == m.message_thread_id):  # tin trong topic "reply" tin mo topic
        return text
    quoted = " ".join((ref.text or ref.caption or "").split())
    if not quoted:
        quoted = {"photo": "[ảnh]", "video": "[video]", "animation": "[gif]"}.get(ref.content_type, "[tệp]")
    if len(quoted) > REPLY_QUOTE_MAX:
        quoted = quoted[:REPLY_QUOTE_MAX].rstrip() + "..."
    return f'(Trả lời tin: "{quoted}") {text}'.strip()


def process(batch, retry=False):
    """Gui 1 tin (album / lan bam nut) vao Muse roi chuyen tra loi ve topic. Tra ve False neu tin con trong hang cho."""
    first, chat, tap = batch[0]["m"], batch[0]["chat"], batch[0]["kind"] == "tap"
    if not retry:
        with stalled_lock:
            s = stalled.get(chat["key"])
            if s:
                s["batches"].append(batch)
        if s:
            hold_notice(batch)
            return False
    text = "\n".join(j["text"] for j in batch if j["text"])
    if not tap:
        text = with_reply_context(first, text)
    folder = UPLOAD_DIR / f"{first.chat.id}_{first.message_id}"
    files, errors, seen, muse_down = [], [], set(), False
    try:
        for j in batch:
            if tap:
                break
            try:
                path = download(j["m"], folder)
                if path:
                    files.append(path)
            except Exception as e:
                errors.append(f"{j['m'].content_type}: {e}")
        if errors:  # thieu file: khong gui rieng phan chu (Muse se tra loi "chua thay video"), bao chu gui lai
            logger.warning(f"Msg {first.message_id} -> {chat['key']}: khong tai duoc file, khong gui: {errors}")
            for j in batch:
                react(j["m"], "👎")
            safe_reply(first, "⚠️ Bot không tải được file từ Telegram nên CHƯA gửi gì cho Muse:\n"
                              + "\n".join(errors) + "\nBạn gửi lại tin này (kèm file) giúp nhé.")
            return True
        if not tap:  # link video (Facebook / TikTok...) / file video gui chi huy: tai ve thanh video mau M<n>
            note, extra = attach_samples(batch, chat, text, files)
            text, files = ((text + "\n\n" + note).strip() if note else text), files + extra
        if files or text.strip():
            base = batch[0].setdefault("base", set())
            ok, result = muse_sync.send(chat, text, files, seen=seen, base=base)
            # ok None = loi file / cau hinh upload: Muse van chay, giu tin lai thu mai chi lam ket ca topic.
            muse_down = ok is False and not errors
            if ok is None:
                notify(f"⚠️ Bot không đưa được file từ Telegram vào Muse ({chat['key']}).\n{result}\n\n"
                       f"Kiểm tra FOXPROFILE_UPLOAD_DIRS / MUSE_UPLOAD_DIR trong .env rồi khởi động lại "
                       f"FoxProfile và bot. Gõ /start để bot tự kiểm tra lại.")
        else:
            ok, result = False, "không có gì để gửi"
        if ok:
            chat_seen_at[chat["key"]] = time.time()  # tin Muse tra loi sau day la tra loi chu (team_route)
            remember_sent(chat, first, text, files, seen)  # truoc khi xoa folder: giu ban sao file de gui lai
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    logger.info(f"Msg {first.message_id} -> {chat['key']}: {result}")
    if muse_down:
        if not retry:
            stall(batch, result)
        return False
    if not tap:
        for j in batch:
            react(j["m"], "👍" if ok else "👎")
    if ok:
        if retry:
            safe_reply(first, "✅ Muse đã hoạt động lại, tin này đã được gửi.")
        relay(chat, first, seen)
        return True
    safe_reply(first, f"⚠️ Chưa gửi được cho Muse: {result}")
    return True


def attach_samples(batch, chat, text, files):
    """Link video trong tin (moi chat) va file video chu gui chi huy: bot tai / chep thanh video mau M<n> (video_sample.py),
    lam anh ghep khung hinh. Tra ve (doan chu noi them vao tin, file dinh kem them). Ket qua giu trong batch: gui lai
    tin (Muse tam loi) khong tai lai."""
    if batch[0].get("samples") is not None:
        return batch[0]["samples"]
    first, is_chief = batch[0]["m"], chat["key"] == muse_team.chief()
    if not muse_team.config()["video"]:  # doi khong dung skill video: khong tai video mau
        batch[0]["samples"] = ("", [])
        return batch[0]["samples"]
    links = video_sample.find_links(text)
    sources = [(url, None) for url in links] + [(None, f) for f in files if is_chief and muse_team.is_video(f)]
    notes, extra = [], []
    for url, video_file in sources:
        def alloc(state):
            state["sample_seq"] = state.get("sample_seq", 0) + 1
            return f"M{state['sample_seq']}"
        sid = update_state(alloc)
        folder = team_dir() / "mau" / sid
        try:
            sample = video_sample.build(sid, folder, url=url or "", video_file=video_file)
        except Exception as e:
            shutil.rmtree(folder, ignore_errors=True)
            reason = str(e) if isinstance(e, video_sample.SampleError) else f"{type(e).__name__}: {e}"
            logger.warning(f"Video mau {sid} ({url or video_file}) loi: {reason}")
            if url:
                notes.append(f"[Bot: không tải được video từ link {url} ({reason}). Đừng đoán nội dung video; "
                             f"nhờ chủ gửi thẳng file video.]")
                safe_reply(first, f"⚠️ Không tải được video từ link: {reason}\n"
                                  f"Gửi thẳng file video (dưới 20 MB) nếu muốn Muse xem video này.")
            continue
        update_state(lambda s, x=sample: video_sample.register(s, x))
        n = len(sample["sheets"])
        logger.info(f"Video mau {sid}: {url or video_file} -> {sample['video']} ({n} anh ghep)")
        notes.append(video_sample.describe(sample, is_chief))
        # file chu gui da nam trong files: chi them anh ghep; link: them ca video
        extra += sample["sheets"] if video_file else video_sample.files(sample, 1 + n)
        meta = sample["meta"]
        if meta.get("no_video"):
            head = (f"🎬 Video mẫu {sid}: video dài"
                    + (f" {video_sample.clock(meta['duration'])}" if meta.get("duration") else "")
                    + " / nặng nên bot không tải cả video, chỉ gửi Muse thông tin"
                    + (f" + {n} ảnh ghép khung hình rải đều cả video" if n else "")
                    + " để Muse tự quyết định.")
        else:
            head = (f"🎬 Video mẫu {sid}: đã tải"
                    + (f", {meta['duration']:.0f} giây" if meta.get("duration") else "")
                    + (f", {n} ảnh ghép khung hình" if n else "") + ". Gửi kèm cho Muse.")
        safe_reply(first, head
                          + (f" Chỉ huy giao việc \"theo video mẫu {sid}\" thì bot gửi kèm cho Muse làm." if is_chief
                             else ""))
    batch[0]["samples"] = ("\n\n".join(notes), extra)
    return batch[0]["samples"]


def remember_sent(chat, m, text, files=(), seen=()):
    """Ghi tin cuoi da gui vao Muse de doi soat (reconcile_loop kiem tra no con tren Muse khong). File tai tu Telegram
    (thu muc tam, xoa ngay sau khi gui) duoc chep vao RESEND_DIR/<profile>/ de doi soat gui lai CA file: 2026-11-09
    tin video cho Muse8 hien roi mat, ban gui lai chi co chu -> Muse8 tra loi "chua thay video dinh kem".
    prior: id cac tin co tren Muse truoc khi gui (tin chi co file, khong co chu: nhan ra bang tin nguoi dung moi)."""
    keep = RESEND_DIR / chat["key"]
    kept = []
    try:
        shutil.rmtree(keep, ignore_errors=True)
        for f in files:
            src = Path(f)
            if team_dir() / "mau" in src.parents or not src.is_file():  # video mau: da luu co dinh, khong chep
                kept.append(str(src))
                continue
            keep.mkdir(parents=True, exist_ok=True)
            dst = keep / src.name
            shutil.copy2(src, dst)
            kept.append(str(dst))
    except OSError as e:
        logger.warning(f"{chat['key']}: khong giu duoc file de doi soat gui lai: {e}")
    entry = {"mid": m.message_id, "chat_id": m.chat.id, "topic": topic_of(m), "text": text, "files": kept,
             "media": muse_sync.has_media(kept), "prior": sorted(seen) if kept else [],
             "at": time.time(), "verified": False, "resends": 0}
    update_state(lambda s: s.setdefault("last_sent", {}).__setitem__(chat["key"], entry))


def safe_reply(m, text):
    if not hasattr(m, "message_id"):  # target gia (watch / hoi link): gui vao topic, khong reply
        try:
            send_text(m, html.escape(text))
        except Exception:
            logger.exception("Khong gui duoc tin vao topic")
        return
    try:
        bot.reply_to(m, text)
    except Exception:
        logger.exception("Khong tra loi duoc tin")


def hold_notice(batch, result=""):
    safe_reply(batch[0]["m"], MUSE_DOWN_TEXT + (f"\n{result}" if result else ""))


def stall(batch, result):
    key = batch[0]["chat"]["key"]
    with stalled_lock:
        new = key not in stalled
        s = stalled.setdefault(key, {"batches": [], "since": time.time()})
        s["batches"].insert(0, batch)
    hold_notice(batch, result)
    if new:
        schedule_stalled(key)


def schedule_stalled(key):
    t = threading.Timer(STALL_RETRY_SECONDS, lambda: jobs.put({"kind": "stalled", "key": key}))
    t.daemon = True
    t.start()


def run_stalled(key):
    while True:
        with stalled_lock:
            s = stalled.get(key)
            if not s or not s["batches"]:
                stalled.pop(key, None)
                return
            batch = s["batches"][0]
        if process(batch, retry=True):
            with stalled_lock:
                s["batches"].pop(0)
            continue
        if time.time() - s["since"] < STALL_GIVE_UP_SECONDS:
            schedule_stalled(key)
            return
        with stalled_lock:
            batches = stalled.pop(key, {"batches": []})["batches"]
        for b in batches:
            safe_reply(b[0]["m"], "❌ Muse vẫn đang lỗi, tin này chưa gửi được. Bạn nhắn lại sau ít phút nhé.")
            if b[0]["kind"] != "tap":
                for j in b:
                    react(j["m"], "👎")
        return


def profile_queue_for(key):
    with profile_queues_lock:
        work = profile_queues.get(key)
        if work is None:
            work = profile_queues[key] = queue.Queue()
            threading.Thread(target=profile_worker, args=(work,), daemon=True).start()
        return work


def worker():
    """Phan phoi cong viec toi hang doi rieng cua tung profile."""
    while True:
        job = jobs.get()
        try:  # viec khong co "chat" (vd trial_reset) dung "key": loi o day lam chet ca luong phan phoi
            key = job["key"] if job["kind"] == "stalled" else (job.get("chat") or {}).get("key") or job["key"]
            profile_queue_for(key).put(job)
        except Exception:
            logger.exception(f"Khong phan phoi duoc viec {job.get('kind')}")


def profile_worker(work):
    """Xu ly tuan tu cong viec cua mot profile; gom cac phan cua album thanh mot tin."""
    pending = None
    while True:
        job, pending = pending or work.get(), None
        batch = [job]
        group = job["m"].media_group_id if job["kind"] == "msg" else None
        while group:
            try:
                nxt = work.get(timeout=ALBUM_WAIT_SECONDS)
            except queue.Empty:
                break
            if nxt["kind"] == "msg" and nxt["m"].media_group_id == group and nxt["m"].chat.id == job["m"].chat.id:
                batch.append(nxt)
            else:
                pending = nxt
                break
        busy_key = (job.get("chat") or {}).get("key") or job.get("key") or job.get("profile")
        busy_keys.add(busy_key)
        # viec chay trong doi da xep no (hoac doi cua profile): trang thai, nhom, cai dat dung doi
        token = muse_team.TEAM.set(job.get("team") or team_of_profile(busy_key))
        try:
            if job["kind"] == "stalled":
                run_stalled(job["key"])
            elif job["kind"] == "reset":
                run_reset(job)
            elif job["kind"] == "name":
                name_agent(job["profile"], job["topic"])
            elif job["kind"] == "team_send":
                run_team_send(job)
            elif job["kind"] == "team_report":
                run_team_report(job)
            elif job["kind"] == "team_brief":
                run_team_brief(job)
            elif job["kind"] == "team_setup":
                run_team_setup(job)
            elif job["kind"] == "team_skill":
                run_team_skill(job)
            elif job["kind"] == "team_pm":
                run_team_pm(job)
            elif job["kind"] == "team_reset":
                run_team_reset(job)
            elif job["kind"] == "link_rule":
                run_link_rule(job)
            elif job["kind"] == "postkit_rule":
                run_postkit_rule(job)
            elif job["kind"] in ("memory_rule", "name_rule"):
                run_memory_rule(job)
            elif job["kind"] == "brandkit":
                run_brandkit(job)
            elif job["kind"] == "trial_reset":
                run_trial_reset(job)
            elif job["kind"] == "trial_send":
                run_trial_send(job)
            elif job["kind"] == "plan_reset":
                run_plan_reset(job)
            elif job["kind"] == "plan_send":
                run_plan_send(job)
            elif job["kind"] == "ref_send":
                run_ref_send(job)
            elif job["kind"] == "post_kit":
                run_post_kit(job)
            elif job["kind"] == "engage_ask":
                run_engage_ask(job)
            elif job["kind"] == "fetch_send":
                run_fetch_send(job)
            elif job["kind"] == "ask":
                seen = set()
                ok, result = muse_sync.send(job["chat"], job["text"], seen=seen)
                logger.info(f"Nho Muse gui link tai {job['chat']['key']}: {result}")
                if ok:
                    relay(job["chat"], job["target"], seen)
            else:
                process(batch)
        except Exception as e:
            logger.exception("Loi xu ly tin")
            if job["kind"] == "stalled":
                schedule_stalled(job["key"])
                continue
            if "m" in job:
                safe_reply(job["m"], f"⚠️ Lỗi xử lý tin: {type(e).__name__}: {e}")
        finally:
            busy_keys.discard(busy_key)
            muse_team.TEAM.reset(token)


def enqueue(m, chat, text, kind="msg"):
    logger.info(f"Nhan TG {m.message_id} ({kind}/{getattr(m, 'content_type', '?')}) -> {chat['key']}: {text[:150]!r}")
    put_job({"kind": kind, "m": m, "chat": chat, "text": text})
    if kind == "msg":
        react(m, "👀")


def choose(c):
    """Bam nut cua Muse: khoa ban phim va gui lua chon vao Muse."""
    m = c.message
    chat = target_for(m)
    if chat is None:
        bot.answer_callback_query(c.id, "Topic này không còn kết nối với Muse.")
        return
    rows = m.reply_markup.keyboard if m.reply_markup else []
    label = next((b.text for row in rows for b in row if b.callback_data == c.data), c.data)
    bot.answer_callback_query(c.id, f"Đã gửi cho Muse: {label}")
    try:
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton(f"✅ {label}", callback_data=CHOSEN_DATA))
        bot.edit_message_reply_markup(m.chat.id, m.message_id, reply_markup=kb)
    except Exception:
        logger.exception("Khong khoa duoc ban phim")
    question = " ".join((m.text or m.caption or "").split())
    if len(question) > REPLY_QUOTE_MAX * 2:
        question = question[:REPLY_QUOTE_MAX * 2].rstrip() + "..."
    enqueue(m, chat, f'Tôi chọn "{label}" (trả lời tin: "{question}")', kind="tap")


# ---------- Muse -> Telegram (relay: ngay sau khi gui tin) ----------

def relay(chat, m, seen):
    with relay_lock:
        r = relays.get(chat["key"])
        if r:
            r["targets"].append(m)
            r["since"] = time.time()
            return
        relays[chat["key"]] = r = {"targets": [m], "seen": set(seen), "since": time.time(), "waiting": {},
                                   "reloaded": 0}
    spawn(relay_loop, chat, r, team=chat.get("team"))


def plain(html_text):
    return html.unescape(re.sub(r"<[^>]+>", "", html_text))


def html_chunks(text):
    chunks, cur = [], ""
    for block in text.split("\n\n"):
        if len(block) > 4000:
            if cur:
                chunks.append(cur)
                cur = ""
            raw = plain(block)
            chunks += [html.escape(raw[i:i + 3500]) for i in range(0, len(raw), 3500)]
        elif cur and len(cur) + 2 + len(block) > 4000:
            chunks.append(cur)
            cur = block
        else:
            cur = f"{cur}\n\n{block}" if cur else block
    return chunks + ([cur] if cur else [])


def send_text(target, text, kb=None, parse_mode="HTML"):
    chunks = html_chunks(text) if parse_mode == "HTML" else [text[i:i + 4000] for i in range(0, len(text), 4000)]
    for i, chunk in enumerate(chunks):
        args = dict(message_thread_id=topic_of(target), reply_markup=kb if i == len(chunks) - 1 else None,
                    link_preview_options=types.LinkPreviewOptions(is_disabled=True))
        try:
            bot.send_message(target.chat.id, chunk, parse_mode=parse_mode, **args)
        except ApiTelegramException as e:
            if parse_mode != "HTML" or e.error_code != 400 or "thread not found" in str(e).lower():
                raise
            logger.info(f"Telegram tu choi HTML ({e}), gui chu thuong")
            bot.send_message(target.chat.id, plain(chunk), **args)


TooLarge = muse_sync.MediaTooLarge  # file qua gioi han 50 MB cua Telegram


# Link tai tam cua Muse toi da 48 gio (2026-11-12): khong doi han dai hon, Muse se loay hoay / tu choi.
ASK_LINK = ("Các file sau không gửi được qua Telegram:\n{lines}\nHãy tạo link tải tạm thời (chọn hạn dài nhất có thể) "
            "cho từng file rồi gửi lại link (dạng https://...), không cần đính kèm lại file.")
# Muse gui lai file (khong phai link) ma van loi -> khong hoi mai: cung 1 file trong 1 chat chi hoi 1 lan / chung nay giay
ASK_LINK_GAP = 6 * 3600
ASK_LINK_KEEP = 100


def media_label(kind, title=""):
    """Ten loai file de bao (anh / video / audio / file); kind "missing" thi doan theo duoi file trong tieu de."""
    if kind == "missing":
        kind = {"image": "image", "video": "video", "audio": "audio"}.get(
            (mimetypes.guess_type(title)[0] or "").split("/")[0], "file")
    return KIND_LABEL.get(kind, "audio" if kind == "audio" else "file")


def ask_link(chat, target, items):
    """Anh / video / file cua Muse khong gui duoc ve Telegram: nho Muse gui link tai tam (toi da 48 gio) cho tung file.
    items: [(loai, tieu de, ly do)]. Xep vao worker cua profile (giu thu tu, khong chan relay). Bo cac file vua hoi
    trong ASK_LINK_GAP. Tra ve so file da nho."""
    now = time.time()

    def pick(state):
        asked = [x for x in state.setdefault("asked_links", {}).get(chat["key"], [])
                 if now - x.get("t", 0) < ASK_LINK_GAP]
        known = {x.get("title") for x in asked}
        fresh = [it for it in items if it[1] not in known]
        asked += [{"title": it[1], "t": now} for it in fresh]
        state["asked_links"][chat["key"]] = asked[-ASK_LINK_KEEP:]
        return fresh
    fresh = update_state(pick)
    if fresh:
        lines = "\n".join(f'- {label.capitalize()} "{title}" ({why})' for label, title, why in fresh)
        put_job({"kind": "ask", "chat": chat, "target": target, "text": ASK_LINK.format(lines=lines)})
    else:
        logger.info(f"{chat['key']}: da nho Muse gui link cac file nay roi, khong hoi lai")
    return len(fresh)


_video_save_cache = {"mtime": None, "dir": None}


def video_save_dir():
    """Thu muc goc luu video Muse (MUSE_SAVE_VIDEOS / MUSE_SAVE_VIDEO_DIR trong .env), None neu dang tat."""
    try:
        mtime = ENV_FILE.stat().st_mtime
    except OSError:
        mtime = 0
    if mtime != _video_save_cache["mtime"]:
        env = {}
        if mtime:
            try:
                env = dotenv_values(ENV_FILE)
            except Exception:
                logger.exception("Khong doc duoc .env (luu video)")
        on = (env.get("MUSE_SAVE_VIDEOS") or "1").strip().lower() not in ("0", "false", "no", "off")
        folder = (env.get("MUSE_SAVE_VIDEO_DIR") or "").strip() or VIDEO_SAVE_DEFAULT_DIR
        _video_save_cache.update(mtime=mtime, dir=Path(folder).expanduser() if on else None)
    return _video_save_cache["dir"]


def save_video(profile, data, name):
    """Luu 1 video Muse vao <thu muc luu video>/<profile>/<ten>. Cung ten cung dung luong (VD gui Telegram loi, thu
    lai) thi khong ghi lai. Tra ve duong dan, None neu tat hoac loi (loi khong chan viec gui Telegram)."""
    base = video_save_dir()
    if base is None:
        return None
    try:
        folder = base / re.sub(r'[\\/:*?"<>|]+', "_", profile).strip(". ")
        folder.mkdir(parents=True, exist_ok=True)
        stem, ext, n = Path(name).stem or "video", Path(name).suffix or ".mp4", 1
        path = folder / f"{stem}{ext}"
        while path.exists():
            if path.stat().st_size == len(data):
                logger.info(f"{profile}: video {path.name} da luu truoc do ({path})")
                return path
            n += 1
            path = folder / f"{stem}_{n}{ext}"
        tmp = path.with_name(path.name + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        logger.info(f"{profile}: da luu video {path} ({len(data) // 1024} KB)")
        return path
    except OSError as e:
        logger.warning(f"{profile}: khong luu duoc video {name} vao {base}: {e}")
        return None


def send_media(target, kind, data, name, caption):
    chat_id, topic = target.chat.id, topic_of(target)
    if len(data) > TG_UPLOAD_LIMIT:
        raise TooLarge(f"{len(data) / 1048576:.0f} MB, vượt giới hạn 50 MB của Telegram")

    def upload(send, **kw):
        for attempt in range(MEDIA_UPLOAD_ATTEMPTS):
            try:
                return send(chat_id, types.InputFile(io.BytesIO(data), file_name=name), caption=caption,
                            message_thread_id=topic, timeout=MEDIA_UPLOAD_TIMEOUT, **kw)
            except requests.exceptions.ConnectionError as e:
                if attempt == MEDIA_UPLOAD_ATTEMPTS - 1:
                    raise
                logger.warning(f"Tai {name} len Telegram loi ({e}), thu lai")
    if kind == "video":
        return upload(bot.send_video, supports_streaming=True)
    if kind in ("image", "audio"):
        try:
            return upload(bot.send_photo) if kind == "image" else upload(bot.send_audio)
        except ApiTelegramException as e:
            logger.info(f"send {kind} {name}: {e}; gui dang file")
    return upload(bot.send_document)


def report_failed(chat, target, key, failed, text=""):
    """Bao cac anh / video / file khong gui duoc ve Telegram (1 tin) va nho Muse gui link tai tam (48 gio). text: chu
    cua tin Muse: file da co link ngay trong tin (quy tac LINK_RULE_TEXT: ten file + link) thi khong hoi lai."""
    linked = [it for it in failed if "http" in text and it[1] and it[1] in text]
    todo = [it for it in failed if it not in linked]
    asked = 0
    if chat and todo:
        try:
            asked = ask_link(chat, target, todo)
        except Exception:
            logger.exception(f"{key}: khong nho duoc Muse gui link")
    lines = "\n".join(f"• {html.escape(label.capitalize())} <b>{html.escape(title)}</b>: {html.escape(why)}"
                      + (" (link tải có trong tin của Muse ở trên)" if (label, title, why) in linked else "")
                      for label, title, why in failed)
    tail = ("" if not todo
            else "Bot đã nhờ Muse gửi link tải tạm (hạn tối đa 48 giờ), link sẽ hiện ở đây." if asked
            else "Bot đã nhờ Muse gửi link cho các file này trước đó." if chat
            else "Nhắn Muse gửi link tải nhé.")
    try:
        send_text(target, f"⚠️ <b>Không gửi được qua Telegram:</b>\n{lines}" + (f"\n{tail}" if tail else ""))
    except Exception:
        logger.exception("Khong bao duoc file gui loi")


def send_reply(fox, msg, target, key, chat=None):
    """Gui 1 tin cua Muse (chu + nut bam + anh/video/file) ve topic."""
    logger.info(f"Gui ve TG {key}: tin Muse {msg['id'][:30]} ({len(msg.get('text') or '')} ky tu, "
                f"{len(msg.get('media') or [])} anh/video/file): {(msg.get('text') or '')[:100]!r}")
    text, kb = msg.get("html") or html.escape(msg["text"]), None
    try:
        postkit_take_text(key, msg.get("text") or "")
    except Exception:
        logger.exception(f"{key}: loi doc bo dang bai")
    try:
        brandkit_take_text(key, msg.get("text") or "")
    except Exception:
        logger.exception(f"{key}: loi doc bo nhan dien kenh")
    try:
        trial_take_text(key, msg.get("text") or "")
    except Exception:
        logger.exception(f"{key}: loi doc chu de (thu chu de)")
    try:
        plan_take_text(key, msg.get("text") or "")
    except Exception:
        logger.exception(f"{key}: loi doc ke hoach kenh")
    try:
        character_take_text(key, msg)
    except Exception:
        logger.exception(f"{key}: loi doc mo ta nhan vat co dinh")
    try:
        engage_take_text(key, msg.get("text") or "")
    except Exception:
        logger.exception(f"{key}: loi doc binh luan tuong tac cheo")
    try:
        if muse_team.parse(msg.get("text") or "", FETCH_VERBS):
            fetch_take_text(key, chat, msg.get("text") or "")
            text = muse_team.strip(text, FETCH_VERBS)
    except Exception:
        logger.exception(f"{key}: loi doc lenh tai link [[tai:]]")
    try:
        if muse_team.parse(msg.get("text") or "", COOKIE_VERBS):
            cookie_take_text(key, chat, msg.get("text") or "")
            text = muse_team.strip(text, COOKIE_VERBS)
    except Exception:
        logger.exception(f"{key}: loi doc lenh xin cookie [[cookie:]]")
    try:
        if muse_team.parse(msg.get("text") or "", SHOPEE_VERBS):
            shopee_take_text(key, chat, msg.get("text") or "")
            text = muse_team.strip(text, SHOPEE_VERBS)
    except Exception:
        logger.exception(f"{key}: loi doc lenh doi link Shopee [[shopee:]]")
    # Doi Muse: lenh [[...]] cua chi huy / Muse dang lam viec duoc thuc hien va an khoi Telegram. Muse lam nhieu viec
    # cung luc (che do PM): tin thuoc viec nao theo ma [T..] o dau tin (team_route).
    (role, route_tid), cmds = team_route(key, msg.get("text") or ""), []
    if role == "worker" and muse_team.is_noise(msg["text"]):  # meo / quang cao tinh nang Muse tu gui: khong la ket qua
        logger.info(f"{key}: tin Muse tu gui (meo / gioi thieu), khong tinh vao bao cao viec")
        role = None
    # Xuong phim: Muse duoc giao CHAM khau cua Muse khac (QA cuoi) ghi [[danhgia]] -- tin cham khong phai ket qua viec
    # cua chinh no; dao dien (chi huy) dang lam khau 1 cua chinh no o General: giu chu + file lam ket qua viec do.
    review_cmds = studio_review_cmds(key, msg.get("text") or "") if role != "chief" else []
    if review_cmds:
        text = muse_team.strip(text, muse_team.REVIEW_VERBS)
        routed = ((load_state().get("tasks") or {}).get(route_tid) or {}) if role == "worker" else {}
        if routed.get("status") != "lam":
            role = None
    studio_self = role == "chief" and studio_chief_working(key)
    req_task = role == "worker" and bool(((load_state().get("tasks") or {}).get(route_tid) or {}).get("req"))
    # Muse dang lam viec cho doi: anh / video chua duoc chi huy duyet thi giu lai (gui chi huy cham), khong len Telegram
    hold = role == "worker" and not muse_team.config()["show_failed_media"]
    held_tid, held_kept, held_dropped = None, 0, {}
    if role:
        verbs = muse_team.CHIEF_VERBS if role == "chief" else muse_team.WORKER_VERBS
        cmds = muse_team.parse(msg["text"], verbs)
        if cmds:
            text = muse_team.strip(text, verbs)
        if role == "worker":
            team_capture_text(key, muse_team.strip(BUTTONS_RE.sub("", msg["text"]), verbs), cmds, route_tid)
        if studio_self:  # [[xong]] / [[vuong]] / [[eta]] cua dao dien cho viec cua chinh no
            wcmds = muse_team.parse(msg["text"], muse_team.WORKER_VERBS)
            text = muse_team.strip(text, muse_team.WORKER_VERBS)
            team_capture_text(key, muse_team.strip(muse_team.strip(BUTTONS_RE.sub("", msg["text"]), verbs),
                                                   muse_team.WORKER_VERBS), wcmds, None)
    found = BUTTONS_RE.search(msg["text"])
    labels = msg.get("choices") or []
    if found:
        labels = [x.strip() for x in found.group(1).split("|") if x.strip()]
        text = BUTTONS_RE.sub("", text).strip()
    if labels:
        text = text or "👇 Bạn chọn:"
        kb = types.InlineKeyboardMarkup()
        for i, label in enumerate(labels[:12]):
            kb.add(types.InlineKeyboardButton(label[:60], callback_data=f"mb:{i}"))
    try:
        if text:
            send_text(target, text, kb)
    finally:
        if role == "chief" and cmds:
            team_chief_commands(cmds)
        if review_cmds:
            studio_review_commands(key, review_cmds)
    try:
        if not req_task:  # viec cua nguoi dung (#task) khong bao gio vao luong dang bai
            review_offer(chat, target, msg)  # link video cua profile tu dong dang: nut Đăng / Từ chối
    except Exception:
        logger.exception(f"{key}: loi tao the duyet video")
    failed = []  # (loai, tieu de, ly do): khong gui duoc ve Telegram -> bao + nho Muse gui link tai tam
    profile = (chat or {}).get("profile") or key
    for a in msg["media"]:
        digest = saved = None
        kind = a["kind"] if a["kind"] in KIND_LABEL or a["kind"] == "audio" else "file"
        title = re.sub(r"^Open (?:generated|animated) (?:image|video)\s*", "", a["title"]).strip()
        base = re.sub(r'[\\/:*?"<>|\s]+', "_", title)[:60] or f"muse_{kind}"
        # Audio Muse khong co src: bot bam Play de Muse nap file (muse_sync.fetch_audio), can vi tri khung (pos)
        grab_audio = kind == "audio" and not a["src"] and a.get("pos") is not None
        if not a["src"] and a["kind"] != "file" and not grab_audio:
            logger.info(f"{key}: khong tai duoc {a['kind']} {title!r} (lost={a.get('lost')})")
            why = ("Muse báo file not found" if a["kind"] == "missing" and a.get("lost")
                   else f"Muse không nạp được file sau {MEDIA_MISSING_WAIT // 60} phút" if a["kind"] == "missing"
                   else "bot không tải được file từ trang Muse")
            failed.append((media_label(a["kind"], title), title or base, why))
            continue
        try:
            if a["kind"] == "file":
                content = muse_sync.fetch_file(fox, msg["id"], a.get("name") or "", a.get("title") or "")
                if content is None:
                    raise ValueError("khung xem file cua Muse khong co noi dung chu")
                data, mime = content.encode("utf-8"), a.get("mime") or "text/plain"
            elif grab_audio:
                data, mime = muse_sync.fetch_audio(fox, msg["id"], a["pos"], a.get("size") or 0,
                                                   a.get("path") or "", a.get("preview") or "")
                mime = mime or a.get("mime") or "audio/mpeg"
            else:
                limit = VIDEO_SAVE_LIMIT if kind == "video" and video_save_dir() else TG_UPLOAD_LIMIT
                data, mime = muse_sync.fetch_media(fox, a["src"], limit)
            if kind == "video" and not mime.startswith("video/"):
                raise ValueError(f"tai ve {mime or 'rong'} ({len(data)} byte), khong phai video")
            name = re.sub(r'[\\/:*?"<>|\s]+', "_", a.get("name") or "")
            if not name:  # tieu de da co duoi dung loai (VD "abc.mp4"): khong them lan nua ("abc.mp4.mp4")
                same = mimetypes.guess_type(base)[0] == (mime or "").split(";")[0].strip()
                name = base if same else base + (mimetypes.guess_extension(mime) or "")
            digest = hashlib.md5(data).hexdigest()
            if not claim_media(key, digest):
                # Da chuyen len TG roi: khong gui lai, nhung viec chua co file nay (Muse gui lai theo yeu cau chi huy)
                # thi van giu cho bao cao. Truoc day bo luon -> bao cao rong mai (R1 2026-11-20).
                got = (team_capture_file(key, data, name, route_tid, digest) if role == "worker" or studio_self
                       else (None, "none"))
                logger.info(f"{key}: {kind} {name} ({len(data) // 1024} KB) trung file vua chuyen, khong gui TG"
                            + (f", giu cho {got[0]}" if got[0] and not got[1] else ""))
                continue
            if kind == "video":
                saved = save_video(profile, data, name)
            if kind == "image":
                try:
                    postkit_take_image(key, name, data)
                except Exception:
                    logger.exception(f"{key}: loi luu cover bo dang bai")
                try:
                    brandkit_take_image(key, name, data)
                except Exception:
                    logger.exception(f"{key}: loi luu anh bo nhan dien kenh")
            if role == "worker" or studio_self:
                tid, why = team_capture_file(key, data, name, route_tid)
                if hold and tid and why != "big":  # qua lon de dua chi huy: van gui len Telegram
                    held_tid = tid
                    if why:
                        held_dropped[why] = held_dropped.get(why, 0) + 1
                    else:
                        held_kept += 1
                    logger.info(f"{key}: giu {kind} {name} cho {tid} ({why or 'gui chi huy cham'}), khong gui TG")
                    continue
            send_media(target, kind, data, name, title[:1000] or None)
            logger.info(f"{key}: da gui {kind} {name} ({len(data) // 1024} KB) ve TG")
            del data
        except Exception as e:
            if digest and not isinstance(e, TooLarge):  # chua toi Telegram: ban trung sau (neu co) van duoc thu gui
                release_media(key, digest)
            linked = (a.get("src") or "").startswith("http")  # co link tai cong khai: gui link, khong can hoi Muse
            fetch_fail = isinstance(e, (muse_sync.FoxError, TimeoutError))
            why = (str(e) if isinstance(e, TooLarge)
                   else "bot tải file qua trình duyệt Muse bị quá thời gian" if fetch_fail
                   else "lỗi mạng khi tải lên Telegram" if isinstance(e, requests.RequestException)
                   else f"Telegram từ chối: {e.description}" if isinstance(e, ApiTelegramException)
                   else f"lỗi {type(e).__name__}")
            if saved:
                why += f" (đã lưu trên máy: {saved})"
            expected = isinstance(e, (TooLarge, requests.RequestException, ApiTelegramException)) or fetch_fail
            logger.warning(f"{key}: {kind} {title or base} khong gui duoc ({type(e).__name__}: {e})",
                           exc_info=not expected)  # loi la: giu traceback de sua
            if linked:
                try:
                    send_text(target, f"⚠️ {media_label(kind).capitalize()} <b>{html.escape(title or base)}</b>: "
                                      f"{html.escape(why)}. Tải tại: <a href=\"{html.escape(a['src'])}\">link</a>")
                except Exception:
                    logger.exception("Khong bao duoc loi gui file")
                continue
            failed.append((media_label(kind), title or base, why))
    if failed:
        report_failed(chat, target, key, failed, msg.get("text") or "")
    if held_tid:
        try:
            send_text(target, held_note(held_tid, held_kept, held_dropped))
        except Exception:
            logger.exception("Khong bao duoc anh / video bot giu lai")


def deliver_new(fox, chat, r, target, busy):
    """Gui ve Telegram cac tin moi cua Muse da viet xong. Tra ve True neu con tin dang viet / dang tai."""
    # Tin da chuyen (ghi trong state) bo qua ngay: sau khi bot khoi dong lai r["seen"] rong, tin cu khong chu luc Muse
    # dang ban se lam vong nay dung cho mai, khong toi duoc tin moi phia sau.
    st_snap = load_state()
    delivered = set((st_snap.get("delivered") or {}).get(chat["key"], []))
    st_unavail = (st_snap.get("media_unavailable") or {}).get(chat["key"], {})
    st_retries = (st_snap.get("media_retries") or {}).get(chat["key"], {})
    msgs = muse_sync.messages(fox)
    for i, msg in enumerate(msgs):
        if msg["role"] != "assistant" or msg["id"] in r["seen"]:
            continue
        if msg["id"] in delivered:
            r["seen"].add(msg["id"])
            continue
        # Muse doi khi bo lai 1 khung "dang viet" khong bao gio xong (Muse2 2026-11-06: khung rong treo 2 tieng, chan
        # moi tin phia sau). Muse da ranh va co tin moi hon phia sau -> khung do da chet, khong cho no nua.
        if msg["streaming"] and (busy or not any(m["role"] == "assistant" for m in msgs[i + 1:])):
            return True
        stuck = [a for a in msg["media"] if not a["src"] and a["kind"] in KIND_LABEL]
        unfound = any(a["kind"] == "missing" and not a.get("lost") for a in msg["media"])
        if (stuck or unfound) and msg["id"] in st_unavail:
            # Da het so lan thu tai lai truoc do (luu trong state, chiu restart) -> khong lap reload vo han nua
            stuck, unfound = [], False
        waited = time.time() - r["waiting"].setdefault(msg["id"], time.time()) if stuck or unfound else 0
        # O luoi chua hien (pending, xem muse_sync.MESSAGES_JS): cho toi MEDIA_MISSING_WAIT roi gui phan da co + bao thieu
        loading = bool(stuck) and not (all(a.get("pending") for a in stuck) and waited >= MEDIA_MISSING_WAIT)
        if loading or unfound and waited < MEDIA_MISSING_WAIT:
            retries_map = r.setdefault("media_retries", {})
            n_retries = max(int(retries_map.get(msg["id"], 0)), int(st_retries.get(msg["id"], 0)))
            max_reloads = 4
            backoff = min(240.0, max(MEDIA_RELOAD_GAP, 30.0 * (2 ** n_retries)))
            if n_retries >= max_reloads or waited >= 600.0:
                titles = ", ".join(a.get("title") or a.get("name") or a["kind"] for a in stuck) or "missing"
                is_draft = any(re.search(r"(?:^|[-_\s.])(draft|preview|wip|ban[\s_-]*nhap)(?:$|[-_\s.])", str(a.get("title") or a.get("name") or ""), re.I) for a in stuck)
                logger.warning(
                    "%s: msg=%s media_unavailable after %d retries (%.0fs), titles=[%s], draft=%s, src=empty",
                    chat["key"], msg["id"], n_retries, waited, titles, is_draft,
                )
                def _mark_unavail(s, _k=chat["key"], _mid=msg["id"], _t=titles, _d=is_draft):
                    bucket = s.setdefault("media_unavailable", {}).setdefault(_k, {})
                    bucket[_mid] = {"at": time.time(), "titles": _t[:300], "draft": bool(_d), "state": "media_unavailable"}
                    (s.get("media_retries") or {}).get(_k, {}).pop(_mid, None)
                update_state(_mark_unavail)
                retries_map.pop(msg["id"], None)
            else:
                if waited > MEDIA_RELOAD_SECONDS and time.time() - r["reloaded"] > backoff:
                    logger.info(f"{chat['key']}: anh/video chua nap sau {waited:.0f}s (retry {n_retries + 1}/{max_reloads}, backoff {backoff:.0f}s), tai lai trang")
                    r["reloaded"] = time.time()
                    new_cnt = n_retries + 1
                    retries_map[msg["id"]] = new_cnt
                    def _save_retry(s, _k=chat["key"], _mid=msg["id"], _n=new_cnt):
                        s.setdefault("media_retries", {}).setdefault(_k, {})[_mid] = _n
                    update_state(_save_retry)
                    muse_sync.reload_chat(fox, chat["url"])
                return True
        if not msg["text"] and not msg["media"] and not msg.get("choices"):
            if busy:
                return True
            # Tin chua render (ao hoa ngoai vung nhin, VD the Space): cuon toi no, vong sau doc lai
            if msg.get("unrendered") and \
                    time.time() - r["waiting"].setdefault(msg["id"], time.time()) < UNRENDERED_WAIT:
                muse_sync.scroll_to(fox, msg["id"])
                return True
            r["seen"].add(msg["id"])
            continue
        # Chu tin phai dung yen qua 2 lan doc moi chuyen: khung markdown co the da tat co "dang viet" ma chu van dang
        # hien tiep (Muse4 2026-12-03: bot doc "...nữa.\n\n[[cookie:" 110/121 ky tu, mat lenh [[cookie: bilibili]],
        # khong gui cookie). Lan dau thay / chu vua doi: ghi lai, vong sau doc lai.
        sig = (msg["text"], len(msg["media"]), tuple(msg.get("choices") or ()))
        texts = r.setdefault("texts", {})
        if texts.get(msg["id"]) != sig:
            texts[msg["id"]] = sig
            return True
        texts.pop(msg["id"], None)
        r["seen"].add(msg["id"])
        if not claim(chat["key"], msg["id"]):
            continue
        try:
            send_reply(fox, msg, target, chat["key"], chat)
            activity_moved(chat["key"])
        except Exception as e:
            if "thread not found" in str(e).lower() and chat["tg"].rpartition("/")[2]:  # da xoa topic: bo map, tao lai
                forget_topic(chat["profile"], int(chat["tg"].rpartition("/")[2]))
                return False
            logger.exception(f"Khong chuyen duoc tin {msg['id']} ve Telegram")
    return False


def relay_loop(chat, r):
    start, since, busy_seen, idle, errors = time.time(), None, False, 0, 0
    fox, error = None, ""
    while True:
        time.sleep(RELAY_INTERVAL)
        now = time.time()
        with relay_lock:
            if r["since"] != since:
                since, busy_seen, idle = r["since"], False, 0
            target = r["targets"][-1]
        try:
            fox = fox or muse_sync.chat_browser(chat)
            st = muse_sync.status(fox)
            busy = st["busy"]
            pending = deliver_new(fox, chat, r, target, busy)
            show_activity(chat, target, st)
            watch_approval(chat, target, st)
            errors = 0
        except Exception as e:
            busy, pending, errors, error = None, True, errors + 1, f"{type(e).__name__}: {e}"
            logger.warning(f"Relay {chat['key']}: {error}")
        if busy:
            busy_seen, idle = True, 0
        elif busy is False and not pending:
            idle += 1
        done = idle >= RELAY_IDLE_POLLS and (busy_seen or now - since >= RELAY_START_GRACE)
        if done or errors >= RELAY_MAX_ERRORS or now - start >= RELAY_MAX_SECONDS:
            with relay_lock:
                if r["since"] != since:
                    continue
                relays.pop(chat["key"], None)
                targets = list(r["targets"])
            break
        send_action(target, st if errors == 0 else None)
    minutes = int((time.time() - start) // 60)
    logger.info(f"{chat['key']}: Muse {'xong' if done else 'chua xong'} sau {time.time() - start:.0f}s")
    # Xong luot: con dong trang thai (Muse lam viec nen, VD tai file len Drive) thi giu tin, watch cap nhat tiep
    if done and not (activity.get(chat["key"]) or {}).get("text_now"):
        clear_activity(chat["key"])
    for m in targets:
        if done:
            react(m, "👌")
        else:
            why = f"không đọc được trả lời của Muse ({error})" if errors else "Muse vẫn đang làm"
            safe_reply(m, f"⏳ {why} sau {minutes} phút, bot ngừng chờ. Câu trả lời đến sau vẫn sẽ được gửi về đây.")


# ---------- Muse dang lam gi: 1 tin trang thai / chat, sua tai cho ----------

def activity_text(st):
    """Noi dung tin trang thai (HTML) tu muse_sync.status, "" neu khong co dong trang thai."""
    line = " ".join(x for x in (st["icon"], st["status"]) if x)
    return f"⚙️ <b>{html.escape(st['name'] or 'Muse')}</b>: {html.escape(line)}" if st["status"] else ""


def _remember_activity(key, where):
    """Ghi (chat_id, message_id) tin trang thai vao state de bot khoi dong lai con xoa duoc (None = bo ghi)."""
    def put(state):
        saved = state.setdefault("activity_msgs", {})
        if where:
            saved[key] = list(where)
        else:
            saved.pop(key, None)
    try:
        update_state(put)
    except Exception:
        logger.exception("Khong ghi duoc tin trang thai vao state")


def _delete_activity_msg(chat_id, mid):
    try:
        bot.delete_message(chat_id, mid)
    except Exception as e:
        logger.debug(f"Khong xoa duoc tin trang thai {mid}: {e}")


def show_activity(chat, target, st):
    """Hien viec Muse dang lam (dong trang thai duoi ten agent tren muse.ai) trong topic cua chat: 1 tin, sua khi
    trang thai doi; Muse ranh va het trang thai thi xoa. Goi moi vong relay / watch (2 vong khong chay cung luc cho 1
    chat). Khong bao loi: tin trang thai chi de xem."""
    key, now, text = chat["key"], time.time(), activity_text(st)
    with activity_lock:
        a = activity.setdefault(key, {"mid": None, "chat_id": None, "topic": None, "text": "", "at": 0,
                                      "moved": False, "quiet": None})
        a["text_now"] = text
    if not text:
        if a["mid"] and not st["busy"]:
            a["quiet"] = a["quiet"] or now
            if now - a["quiet"] >= ACTIVITY_CLEAR_SECONDS:
                clear_activity(key)
        return
    a["quiet"] = None
    here = bool(a["mid"]) and a["chat_id"] == target.chat.id and a["topic"] == topic_of(target)
    if here and not a["moved"] and text == a["text"]:
        return
    if now - a["at"] < ACTIVITY_EDIT_GAP:
        return
    a["at"] = now
    try:
        if here and not a["moved"]:
            bot.edit_message_text(text, a["chat_id"], a["mid"], parse_mode="HTML")
        else:  # chua co tin / Muse vua tra loi (tin cu bi day len tren): gui tin moi o cuoi, xoa tin cu
            m = bot.send_message(target.chat.id, text, parse_mode="HTML", message_thread_id=topic_of(target),
                                 disable_notification=True)
            if a["mid"]:
                _delete_activity_msg(a["chat_id"], a["mid"])
            a.update(mid=m.message_id, chat_id=target.chat.id, topic=topic_of(target), moved=False)
            _remember_activity(key, (target.chat.id, m.message_id))
        a["text"] = text
    except ApiTelegramException as e:
        if "not modified" in str(e).lower():
            a["text"] = text
        elif "not found" in str(e).lower():  # tin trang thai bi xoa tay: lan sau gui lai
            a["mid"] = None
        else:
            logger.debug(f"{key}: khong cap nhat duoc tin trang thai: {e}")
    except Exception as e:
        logger.debug(f"{key}: khong cap nhat duoc tin trang thai: {e}")


# Dong "<bot> is typing..." cua Telegram chi nhan cac hanh dong co san (khong dat chu tuy y): chon hanh dong hop voi
# dong trang thai cua Muse (tieng Anh), khong khop thi "typing". Thu tu: khop truoc thang.
ACTION_RULES = [
    (re.compile(r"\bupload\w*\b.*\b(video|clip)s?\b|\b(video|clip)s?\b.*\bupload", re.I), "upload_video"),
    (re.compile(r"upload|download|drive|file|export|sav(e|ing)|zip", re.I), "upload_document"),
    (re.compile(r"video|clip|animat|scene|film|footage|render|finale|motion", re.I), "record_video"),
    (re.compile(r"image|photo|picture|portrait|thumbnail|illustrat|draw|sketch|poster|frame", re.I), "upload_photo"),
    (re.compile(r"audio|voice|music|song|sound|narrat|speech", re.I), "record_voice"),
]


def chat_action(st):
    """Hanh dong Telegram (sendChatAction) gan nhat voi viec Muse dang lam."""
    text = (st or {}).get("status") or ""
    return next((action for rx, action in ACTION_RULES if rx.search(text)), "typing")


def send_action(target, st):
    """Hien "<bot> is typing / sending photo / recording video..." trong topic (Telegram giu ~5 giay)."""
    try:
        bot.send_chat_action(target.chat.id, chat_action(st), message_thread_id=topic_of(target))
    except Exception as e:
        logger.debug(f"send_chat_action: {e}")


# ---------- Muse cho duyet ma bot khong tu bam Allow duoc: bao (co chuong) + nut Cho phep ----------
# Dong trang thai "Needs approval" thuong chi hien vai giay roi muse_auto tu bam Allow (Muse4 2026-11-10). Con hien
# qua APPROVAL_ALERT_SECONDS (tu duyet dang tat, profile ban qua lau, hoac nut duyet khac mau) thi bao nguoi dung.

def approval_text(a, done=False):
    name, ctx = html.escape(a["name"]), html.escape(a["ctx"] or "")
    if done:
        return f"✅ <b>{name}</b> đã hết chờ duyệt." + (f"\n<i>{ctx}</i>" if ctx else "")
    why = ("Tự bấm Allow đang <b>tắt</b> (gõ /allow_on để bật)." if not muse_auto.enabled()
           else "Bot chưa tự bấm Allow được.")
    return (f"🔐 <b>{name} đang chờ bạn duyệt</b>" + (f"\n<i>{ctx}</i>" if ctx else "")
            + f"\n{why} Bấm <b>Cho phép</b> bên dưới, hoặc duyệt trên web Muse.")


def watch_approval(chat, target, st):
    """Goi moi vong relay / watch: Muse chua het "Needs approval" sau APPROVAL_ALERT_SECONDS thi gui 1 tin co
    chuong + nut Cho phep; het cho duyet thi sua tin do thanh "da het cho duyet"."""
    key, now = chat["key"], time.time()
    waiting = bool(APPROVAL_RE.search(st["status"]))
    with activity_lock:
        a = approvals.get(key)
        if not waiting:
            approvals.pop(key, None)
        elif not a:
            a = approvals[key] = {"since": now, "mid": None, "chat_id": None, "ctx": "", "name": "", "profile": ""}
    if not waiting:
        if a and a["mid"]:
            try:
                bot.edit_message_text(approval_text(a, done=True), a["chat_id"], a["mid"], parse_mode="HTML",
                                      reply_markup=None)
            except Exception as e:
                logger.debug(f"{key}: khong sua duoc tin cho duyet: {e}")
        return
    if a["mid"] or now - a["since"] < APPROVAL_ALERT_SECONDS:
        return
    lock = muse_sync.lock_for(chat["profile"])
    if not lock.acquire(blocking=False):  # profile dang ban (gui tin, reset...): vong sau doc
        return
    try:
        ctx = muse_auto.approve_once(chat["profile"], click=False) or ""
    except Exception as e:
        logger.debug(f"{key}: khong doc duoc yeu cau duyet: {e}")
        ctx = ""
    finally:
        lock.release()
    a.update(ctx=ctx, name=st["name"] or chat["profile"], profile=chat["profile"])
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("✅ Cho phép", callback_data=APPROVE_DATA + chat["profile"]))
    try:
        m = bot.send_message(target.chat.id, approval_text(a), parse_mode="HTML", reply_markup=kb,
                             message_thread_id=topic_of(target))
        a.update(mid=m.message_id, chat_id=target.chat.id)
        logger.info(f"{key}: Muse cho duyet qua {APPROVAL_ALERT_SECONDS}s, da bao Telegram ({ctx[:150]})")
    except Exception as e:
        a["since"] = now  # gui loi: thu lai sau
        logger.warning(f"{key}: khong bao duoc Muse cho duyet: {e}")


def on_approve_button(c):
    """Nut Cho phep tren tin bao cho duyet: bam Allow tren Muse cua profile."""
    m, profile = c.message, c.data[len(APPROVE_DATA):]
    if not (is_admin(c.from_user) or m.chat.id == group_id()):
        bot.answer_callback_query(c.id, "Bạn không có quyền duyệt.")
        return
    bot.answer_callback_query(c.id, f"Đang bấm Allow trên {profile}...")

    def run():
        try:
            with muse_sync.lock_for(profile):
                ctx = muse_auto.approve_once(profile)
        except Exception as e:
            logger.warning(f"Nut Cho phep {profile}: {type(e).__name__}: {e}")
            ctx, error = None, f"{type(e).__name__}"
        else:
            error = ""
        if ctx:
            logger.info(f"Cho phep (Telegram) {profile}: {ctx}")
            with activity_lock:  # tin nay da xong: vong watch khong sua de len, yeu cau sau (neu co) bao tin moi
                for a in approvals.values():
                    if a["mid"] == m.message_id:
                        a.update(mid=None, since=time.time())
            text, kb = f"✅ Đã cho phép trên <b>{html.escape(profile)}</b>.\n<i>{html.escape(ctx)}</i>", None
        else:
            text = (f"⚠️ Không bấm được Allow trên <b>{html.escape(profile)}</b>"
                    + (f" (lỗi {html.escape(error)})" if error else
                       ": không thấy nút Allow (có thể đã được duyệt, hoặc yêu cầu dạng khác)")
                    + ". Mở web Muse để duyệt.")
            kb = m.reply_markup  # giu nut de bam lai
        try:
            bot.edit_message_text(text, m.chat.id, m.message_id, parse_mode="HTML", reply_markup=kb)
        except Exception as e:
            logger.debug(f"Khong sua duoc tin cho duyet: {e}")
    spawn(run)


def activity_moved(key):
    """Bot vua chuyen 1 tin cua Muse vao topic: tin trang thai (neu con) se duoc gui lai o cuoi."""
    with activity_lock:
        if (activity.get(key) or {}).get("mid"):
            activity[key]["moved"] = True


def clear_activity(key):
    """Xoa tin trang thai cua chat key (Muse da xong)."""
    with activity_lock:
        a = activity.pop(key, None)
    if a and a["mid"]:
        _delete_activity_msg(a["chat_id"], a["mid"])
        _remember_activity(key, None)


def clear_stale_activity():
    """Luc khoi dong: xoa cac tin trang thai con sot tu lan chay truoc (bot tat giua chung)."""
    try:
        saved = load_state().get("activity_msgs") or {}
    except Exception:
        logger.exception("Khong doc duoc tin trang thai cu")
        return
    for chat_id, mid in saved.values():
        _delete_activity_msg(chat_id, mid)
    if saved:
        update_state(lambda state: state.pop("activity_msgs", None))


def claim_media(key, digest):
    """Ghi nhan file (md5 noi dung) sap chuyen ve Telegram tu chat key. False neu cung file vua chuyen trong
    MEDIA_DEDUP_SECONDS (Muse hien 1 file o 2 tin; relay va watch dung chung)."""
    def add(state):
        now = time.time()
        recent = [x for x in state.setdefault("sent_media", {}).get(key, [])
                  if now - x.get("t", 0) < MEDIA_DEDUP_SECONDS][-MEDIA_DEDUP_KEEP:]
        state["sent_media"][key] = recent
        if any(x.get("md5") == digest for x in recent):
            return False
        recent.append({"md5": digest, "t": now})
        return True
    return update_state(add)


def release_media(key, digest):
    """Bo ghi nhan claim_media khi gui loi (de ban trung sau do con co the gui)."""
    def drop(state):
        lst = (state.get("sent_media") or {}).get(key) or []
        state.setdefault("sent_media", {})[key] = [x for x in lst if x.get("md5") != digest]
    try:
        update_state(drop)
    except Exception:
        logger.exception("Khong bo duoc ghi nhan file gui loi")


def claim(key, mid):
    """Ghi nhan tin mid da chuyen ve Telegram. False neu da chuyen roi (relay va watch dung chung)."""
    def add(state):
        ids = state.setdefault("delivered", {}).setdefault(key, [])
        if mid in ids:
            return False
        ids.append(mid)
        del ids[:-DELIVERED_KEEP]
        return True
    return update_state(add)


# ---------- Muse -> Telegram (watch: moi topic) ----------

def tg_target(tg):
    chat_id, _, topic = tg.partition("/")
    return SimpleNamespace(chat=SimpleNamespace(id=int(chat_id)), message_thread_id=int(topic) if topic else None,
                           is_topic_message=bool(topic))


def watch_chat(chat, r, tabs):
    profile = chat["profile"]
    fox = muse_sync.FoxProfileBrowser(profile, log=logger.info)
    with muse_sync.lock_for(profile):
        if profile not in tabs:
            tabs[profile] = [t["url"] for t in fox.tabs()] if fox.profile_exists() and fox.is_running() else None
        if tabs[profile] is None:  # profile dang tat: khong tu mo; mo lai thi vong sau gui bu
            clear_activity(chat["key"])
            return
        if not any(muse_sync.same_url(u, chat["url"]) for u in tabs[profile]):
            fox.open_tab(chat["url"])
            tabs[profile].append(chat["url"])
        fox.tab = chat["url"]
    if chat["key"] not in load_state().get("watched", []):  # topic moi: tin dang co coi nhu da chuyen
        ids = [m["id"] for m in muse_sync.messages(fox) if m["role"] == "assistant"]

        def start(state):
            known = state.setdefault("delivered", {}).setdefault(chat["key"], [])
            known += [i for i in ids if i not in known]
            del known[:-DELIVERED_KEEP]
            state.setdefault("watched", []).append(chat["key"])
        update_state(start)
        r["seen"].update(ids)
        logger.info(f"Theo doi {chat['key']} -> topic {chat['tg']}")
        return
    st = muse_sync.status(fox)
    target = tg_target(chat["tg"])
    deliver_new(fox, chat, r, target, st["busy"])
    show_activity(chat, target, st)
    watch_approval(chat, target, st)
    if st["status"] or st["busy"]:  # Muse dang lam (ke ca viec nen, khong qua relay): hien "is ..." trong topic
        send_action(target, st)


def watch_loop():
    runs, errors, hung, active = {}, {}, {}, {}
    with ThreadPoolExecutor(max_workers=WATCH_WORKERS, thread_name_prefix="muse-watch") as pool:
        while True:
            time.sleep(WATCH_INTERVAL)
            for key, (chat, future) in list(active.items()):
                if not future.done():
                    continue
                active.pop(key)
                r = runs[key]
                try:
                    future.result()
                    errors.pop(key, None)
                    hung.pop(chat["profile"], None)
                except Exception as e:
                    r["retry"] = time.time() + WATCH_RETRY_SECONDS
                    error = f"{type(e).__name__}: {e}"
                    if errors.get(key) != error:
                        logger.warning(f"Theo doi {key}: {error}")
                    errors[key] = error
                    if is_hang(e):
                        since = hung.setdefault(chat["profile"], time.time())
                        if time.time() - since >= WATCH_HANG_SECONDS and muse_sync.can_restart(chat["profile"]):
                            hung.pop(chat["profile"], None)
                            recover(chat["profile"], error)

            chats = mapped_chats()
            if not chats:
                continue
            keys = {c["key"] for c in chats}
            if any(k not in keys for k in load_state().get("watched", [])):
                update_state(lambda state: state.__setitem__("watched", [k for k in state["watched"] if k in keys]))
            for chat in chats:
                key = chat["key"]
                with relay_lock:
                    if key in relays:
                        continue
                if key in active:
                    continue
                r = runs.setdefault(key, {"seen": set(), "waiting": {}, "reloaded": 0, "retry": 0})
                if time.time() < r["retry"]:
                    continue
                active[key] = (chat, pool.submit(run_in_team, chat["team"], watch_chat, chat, r, {}))


def autostart_profiles(listed):
    """Mo cac profile Muse da gan Telegram (co topic / la chi huy) ma dang tat. listed = /profiles cua FoxProfile."""
    have = {p["name"].casefold(): p for p in listed}
    wanted = dict.fromkeys(c["profile"] for c in mapped_chats())
    opened, failed = [], []
    for profile in wanted:
        p = have.get(profile.casefold())
        if not p or p.get("is_running"):
            continue
        try:
            with muse_sync.lock_for(profile):
                muse_sync.FoxProfileBrowser(p["name"], log=logger.info).ensure()
            opened.append(p["name"])
        except Exception as e:
            logger.warning(f"Tu mo {profile}: {type(e).__name__}: {e}")
            failed.append(f"{profile} ({type(e).__name__}: {e})")
    if opened:
        logger.info(f"FoxProfile vua khoi dong: da tu mo {', '.join(opened)}")
    if failed:
        notify("⚠️ FoxProfile vừa khởi động nhưng bot không tự mở được: " + "; ".join(failed))


def autostart_loop():
    """FoxProfile vua len (bot moi chay, hoac FoxProfile tat roi bat lai) ma chua profile nao chay: tu mo moi Muse da gan
    Telegram. Chi lam 1 lan moi lan FoxProfile len -- sau do nguoi dung tu tat profile nao thi de yen (watch_chat cung
    khong tu mo)."""
    up = False
    while True:
        try:
            listed = muse_sync.FoxProfileBrowser("", log=logger.debug)._call("GET", "/profiles", timeout=15).json()["profiles"]
        except Exception:
            up = False
        else:
            if not up:
                up = True
                if not any(p.get("is_running") for p in listed):
                    try:
                        autostart_profiles(listed)
                    except Exception:
                        logger.exception("Tu mo profile khi FoxProfile khoi dong loi")
        time.sleep(AUTOSTART_POLL_SECONDS)


def social_busy_profiles():
    """Profile (casefold) dang co script python chay voi '--profile X' (moi script social_post deu nhan tham so nay).
    None neu khong doc duoc danh sach tien trinh (thieu psutil) -> khong dong gi cho an toan."""
    try:
        import psutil
    except ImportError:
        return None
    busy = set()
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            if not (p.info["name"] or "").lower().startswith("python"):
                continue
            cmd = [str(a) for a in (p.info["cmdline"] or [])]
            busy.update(cmd[i + 1].casefold() for i, a in enumerate(cmd[:-1]) if a == "--profile")
        except (psutil.Error, OSError):
            continue
    return busy


def is_orphan_tab(url):
    if (url or "").startswith("about:blank"):
        return True
    host = urllib.parse.urlparse(url or "").hostname or ""
    return any(host == h or host.endswith("." + h) for h in ORPHAN_HOSTS)


def close_orphan_tabs(idle_before):
    """1 lan quet. idle_before = profile ranh o lan quet truoc; tra ve profile ranh lan nay."""
    busy = social_busy_profiles()
    if busy is None:
        return set()
    listed = muse_sync.FoxProfileBrowser("", log=logger.debug)._call("GET", "/profiles", timeout=15).json()["profiles"]
    idle = {p["name"] for p in listed if p.get("is_running") and p["name"].casefold() not in busy}
    for profile in sorted(idle & idle_before):
        try:
            with muse_sync.lock_for(profile):
                fox = muse_sync.FoxProfileBrowser(profile, log=logger.debug)
                tabs = fox.tabs()
                victims = sorted((t for t in tabs if is_orphan_tab(t["url"])), key=lambda t: t["index"], reverse=True)
                if len(victims) == len(tabs):  # chi con tab mo coi: giu 1 tab de khong tat ca trinh duyet
                    victims = victims[:-1]
                if not victims or (social_busy_profiles() or set()) & {profile.casefold()}:  # script vua chay
                    continue
                for t in victims:
                    fox.tab_close(t["index"])
            logger.info(f"Dong {len(victims)} tab mo coi cua {profile}: " + ", ".join(t["url"][:80] for t in victims))
        except Exception as e:
            logger.warning(f"Dong tab mo coi {profile}: {type(e).__name__}: {e}")
    return idle


def orphan_tabs_loop():
    idle = set()
    while True:
        time.sleep(ORPHAN_SCAN_SECONDS)
        try:
            idle = close_orphan_tabs(idle)
        except Exception as e:
            idle = set()
            logger.debug(f"Quet tab mo coi: {type(e).__name__}: {e}")


def run_in_team(tid, fn, *args):
    with muse_team.in_team(tid):
        return fn(*args)


def is_hang(e):
    text = str(e).lower()
    return isinstance(e, muse_sync.FoxError) and (e.status == 504 or "timeout" in text or "timed out" in text)


def recover(profile, why):
    try:
        with muse_sync.lock_for(profile):
            muse_sync.restart_profile(profile, why)
        notify(f"🔄 Trình duyệt của profile {profile} bị treo, bot đã tự khởi động lại.")
    except Exception as e:
        logger.exception(f"Khong khoi dong lai duoc {profile}")
        notify(f"⚠️ Trình duyệt của profile {profile} bị treo, khởi động lại lỗi: {type(e).__name__}: {e}")


# ---------- tu tao topic cho profile + canh bao IP Viet Nam ----------

def forget_topic(profile, topic=None):
    """Bo map profile -> topic. topic: chi bo neu profile van map voi topic nay (luong cu gui vao topic da bi thay
    sau khi reset thi khong duoc xoa map topic moi)."""
    def drop(state):
        mapped = (state.get("topics") or {}).get(profile)
        if mapped is None or (topic is not None and int(mapped) != topic):
            return False
        state["topics"].pop(profile)
        state["watched"] = [k for k in state.get("watched", []) if k != profile]
        return True
    if update_state(drop):
        logger.info(f"Topic cua {profile} khong con, se tao lai")


# ---------- gan topic <-> profile thu cong (/gan) ----------

def topic_name(m):
    """Ten topic chua tin m (lay tu tin he thong "tao topic" ma Telegram gan vao reply_to_message), None neu khong
    biet (tin la reply 1 tin khac, hoac topic da doi ten sau khi tao)."""
    ref = getattr(m, "reply_to_message", None)
    created = getattr(ref, "forum_topic_created", None) if ref else None
    return created.name if created else None


def link_topic(profile, topic):
    """Gan topic cho profile: bo map cu cua profile va cua topic (1 profile - 1 topic). Tin Muse dang co coi nhu da
    chuyen (watch_chat bat dau lai). Tra ve (topic cu cua profile, profile cu cua topic)."""
    def change(state):
        mapped = state.setdefault("topics", {})
        old_topic = mapped.get(profile)
        old_profile = next((p for p, t in mapped.items() if int(t) == topic and p != profile), None)
        if old_profile:
            mapped.pop(old_profile)
        mapped[profile] = topic
        state["watched"] = [k for k in state.get("watched", []) if k not in (profile, old_profile)]
        return old_topic, old_profile
    old = update_state(change)
    logger.info(f"Gan thu cong {profile} -> topic {topic} (topic cu {old[0]}, profile cu cua topic {old[1]})")
    return old


def do_link(chat_id, topic, profile):
    old_topic, old_profile = link_topic(profile, topic)
    p = html.escape(profile)
    notes = []
    if old_topic and old_topic != topic:
        notes.append(f"Topic cũ của {p} không còn nhận tin của Muse.")
    if old_profile:
        notes.append(f"Topic này không còn gắn với profile {html.escape(old_profile)}; bot sẽ tạo topic mới cho "
                     f"{html.escape(old_profile)} khi profile đó mở và đăng nhập Muse.")
    bot.send_message(chat_id, f"🔗 <b>Đã gán topic này với profile {p}.</b>\nNhắn tin vào đây để làm việc với Muse của "
                              f"profile {p}." + ("\n" + "\n".join(notes) if notes else ""),
                     parse_mode="HTML", message_thread_id=topic)
    spawn(check_ip, profile, topic)
    queue_name_agent(profile, topic)


def choose_profile(m, topic, profiles, why):
    mapped = topics()
    kb = types.InlineKeyboardMarkup(row_width=2)
    buttons = []
    for p in profiles:
        if len(f"{LINK_DATA}{p}".encode()) > 64:  # gioi han callback_data
            continue
        mark = "✅ " if mapped.get(p) == topic else "🔗 " if p in mapped else ""
        buttons.append(types.InlineKeyboardButton(f"{mark}{p}", callback_data=f"{LINK_DATA}{p}"))
    kb.add(*buttons)
    kb.add(types.InlineKeyboardButton("Huỷ", callback_data=LINK_DATA))
    bot.send_message(m.chat.id, f"{why}\nChọn profile để gán với topic này:\n<i>✅ đang gán với topic này · 🔗 đã có "
                                f"topic khác (chọn thì chuyển sang topic này)</i>",
                     parse_mode="HTML", reply_markup=kb, message_thread_id=topic)


def on_link_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới gán được topic.")
        return
    try:
        bot.edit_message_reply_markup(m.chat.id, m.message_id, reply_markup=None)
    except Exception:
        logger.debug("Khong go duoc nut gan topic", exc_info=True)
    profile, topic = c.data[len(LINK_DATA):], topic_of(m)
    if not profile:
        bot.answer_callback_query(c.id, "Đã huỷ.")
        return
    if m.chat.id != group_id() or topic is None:
        bot.answer_callback_query(c.id, "Nhóm này không còn gắn với bot.")
        return
    if profile not in muse_sync.fox_profiles():
        bot.answer_callback_query(c.id, f"Profile {profile} không còn trong FoxProfile.")
        return
    bot.answer_callback_query(c.id, f"Đã gán {profile}")
    do_link(m.chat.id, topic, profile)


# ---------- /tach: tach 1 Muse thanh vien khoi doi ----------
# Bot luu qua API dashboard (POST /settings/muse-team/detach): Muse vao "excluded", bo vai tro + thiet lap doi, ghi
# "detached" -> team_detach huy viec dang mo + nhan Muse bo boi canh doi; wipe thi xoa du lieu Muse (reset_targets).

def detach_check(profile):
    """Loi (HTML) neu khong tach duoc profile khoi doi, None neu duoc."""
    chief, workers = team_reset_people()
    p = html.escape(profile)
    if not chief:
        return "Đội Muse đang ở chế độ Độc lập, không có đội để tách Muse ra."
    if profile == chief:
        return (f"<b>{p}</b> là chỉ huy, không tách được. Đổi chỉ huy trên dashboard FoxProfile → Đội Muse trước, "
                f"hoặc chuyển đội sang Độc lập.")
    if profile not in workers:
        return f"<b>{p}</b> không ở trong đội. Thành viên: {html.escape(', '.join(workers)) or '—'}."
    if len(workers) == 1:
        return (f"<b>{p}</b> là thành viên cuối cùng của đội. Muốn bỏ đội thì chuyển sang <b>Độc lập</b> trên "
                f"dashboard FoxProfile → Đội Muse.")
    if len(f"{DETACH_DATA}ask:{profile}".encode()) > 64:  # gioi han callback_data cua Telegram
        return "Tên profile quá dài, bot không tạo được nút xác nhận. Tách Muse này trên dashboard FoxProfile."
    return None


def ask_detach(m, profile):
    """Buoc 1: canh bao + chon tach co xoa du lieu Muse hay giu."""
    chief, _ = team_reset_people()
    p = html.escape(profile)
    tasks = [t["id"] for t in (load_state().get("tasks") or {}).values()
             if t["to"] == profile and t["status"] in muse_team.OPEN_STATUSES]
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton("✂️ Tách + xoá dữ liệu Muse", callback_data=f"{DETACH_DATA}w:{profile}"),
           types.InlineKeyboardButton("✂️ Tách, giữ dữ liệu Muse", callback_data=f"{DETACH_DATA}k:{profile}"),
           types.InlineKeyboardButton("Huỷ", callback_data=f"{DETACH_DATA}no"))
    bot.send_message(m.chat.id,
                     f"✂️ <b>Tách {p} khỏi đội Muse?</b>\n\nChỉ huy <b>{html.escape(chief)}</b> không giao việc cho "
                     f"{p} nữa (bot giới thiệu lại đội cho chỉ huy); vai trò và ngữ cảnh đội của {p} bị bỏ"
                     + (f"; <b>huỷ các việc đang mở</b>: {', '.join(tasks)}" if tasks else "") + ".\n\n"
                     f"• <b>Tách + xoá dữ liệu Muse</b>: xoá vĩnh viễn chat, file, artifact của {p} và tin trong topic "
                     f"(bot tạo lại topic), để Muse không còn nhớ gì của đội. <b>Không hoàn tác.</b>\n"
                     f"• <b>Tách, giữ dữ liệu</b>: bot nhắn {p} bỏ bối cảnh đội khỏi bộ nhớ dài hạn.\n\n"
                     f"Cho vào đội lại: dashboard FoxProfile → Đội Muse → tick lại {p}.",
                     parse_mode="HTML", reply_markup=kb, message_thread_id=topic_of(m))


def on_detach_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới tách được Muse khỏi đội.")
        return
    action, _, profile = c.data[len(DETACH_DATA):].partition(":")
    if profile and m.chat.type == "private":
        muse_team.TEAM.set(team_of_profile(profile))  # chi trong lan bam nay (teamed dat lai sau)

    def done(text):
        try:
            bot.edit_message_text(text, m.chat.id, m.message_id, parse_mode="HTML", reply_markup=None)
        except Exception:
            logger.debug("Khong sua duoc tin tach Muse", exc_info=True)
    if action == "no":
        bot.answer_callback_query(c.id, "Đã huỷ.")
        done("Đã huỷ tách Muse khỏi đội.")
        return
    err = detach_check(profile)
    if err:
        bot.answer_callback_query(c.id, "Không tách được.")
        done("⚠️ " + err)
        return
    if action == "ask":
        bot.answer_callback_query(c.id)
        done(f"✂️ Tách {html.escape(profile)}:")
        ask_detach(m, profile)
        return
    wipe = action == "w"
    try:
        fox_api("POST", "/settings/muse-team/detach", json={"profile": profile, "wipe": wipe}, params=team_param())
    except Exception as e:
        logger.exception("Doi Muse: loi tach Muse tu Telegram")
        bot.answer_callback_query(c.id, "Lỗi, chưa tách.")
        done(f"❌ Chưa tách {html.escape(profile)}: {html.escape(str(e))}")
        return
    logger.warning(f"Doi Muse: tach {profile} tu Telegram (xoa du lieu: {wipe})")
    bot.answer_callback_query(c.id, "Đã tách.")
    done(f"✂️ <b>Đã lệnh tách {html.escape(profile)} khỏi đội.</b> Trong ~{TEAM_LOOP_SECONDS}s bot huỷ các việc đang "
         f"mở của Muse này" + (", xoá dữ liệu Muse (tạo lại topic)" if wipe else ", nhắn Muse bỏ bối cảnh đội")
         + " và giới thiệu lại đội cho chỉ huy (báo ở General).")


# ---------- reset Muse cua 1 profile ----------

def ask_reset(m, profile):
    """Buoc 1: canh bao + nut Tiep tuc / Huy."""
    data = f"{RESET_DATA}go:{profile}"
    if len(data.encode()) > 64:  # gioi han callback_data cua Telegram
        bot.reply_to(m, "Tên profile quá dài, bot không tạo được nút xác nhận. Đổi tên profile ngắn hơn rồi thử lại.")
        return
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(f"🗑 Xoá Muse của {profile}", callback_data=data),
           types.InlineKeyboardButton("Huỷ", callback_data=f"{RESET_DATA}no"))
    p = html.escape(profile)
    bot.send_message(m.chat.id, f"⚠️ <b>Reset Muse của profile {p}?</b>\n\nThao tác này <b>xoá vĩnh viễn toàn bộ dữ liệu "
                                f"Muse</b> của profile: lịch sử chat, file, artifact và các task đang chạy. Toàn bộ tin "
                                f"nhắn trong topic <b>{p}</b> cũng bị xoá (bot tạo lại topic mới cùng tên). Xong bot đặt "
                                f"tên agent Muse là <b>{p}</b>.\n\n<b>Không thể hoàn tác.</b>",
                     parse_mode="HTML", reply_markup=kb, message_thread_id=topic_of(m))


def on_reset_button(c):
    """Buoc 2: bam nut xac nhan -> xep viec reset vao hang doi cua profile (bot tu doc ten agent tren Muse)."""
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới reset được Muse.")
        return
    try:
        bot.edit_message_reply_markup(m.chat.id, m.message_id, reply_markup=None)
    except Exception:
        logger.debug("Khong go duoc nut reset", exc_info=True)
    action = c.data[len(RESET_DATA):]
    if action == "no":
        bot.answer_callback_query(c.id, "Đã huỷ.")
        bot.send_message(m.chat.id, "Đã huỷ reset.", message_thread_id=topic_of(m))
        return
    profile = action.removeprefix("go:")
    if profile not in muse_sync.fox_profiles():
        bot.answer_callback_query(c.id, f"Profile {profile} không còn trong FoxProfile.")
        return
    bot.answer_callback_query(c.id, f"Đang reset Muse của {profile}...")
    bot.send_message(m.chat.id, f"⏳ Đang reset Muse của profile {html.escape(profile)}... (có thể mất vài phút)",
                     parse_mode="HTML", message_thread_id=topic_of(m))
    put_job({"kind": "reset", "m": m, "chat": {"key": profile, "profile": profile}, "profile": profile})


# ---------- /reset o muc General (chi huy): reset ca doi roi thiet lap lai theo mau ngu canh chu chon ----------
# Mau ngu canh nam o dashboard FoxProfile (foxprofile/repo/src/core/muse_team.py TEMPLATES). Bot doc / luu qua API
# /settings/muse-team (dung duong dashboard dung) voi reset_data: team_tick thay reset_id moi -> team_start_reset nhu
# khi chu luu tren dashboard: xoa du lieu Muse chi huy + ca doi, xong gui lai ngon ngu + ngu canh moi, gioi thieu doi.

def team_param():
    """?team=<ma doi dang xu ly> cho API /settings/muse-team cua dashboard."""
    return {"team": muse_team.current_team()}


def fox_api(method, path, **kw):
    base = os.environ.get("FOXPROFILE_URL", "http://127.0.0.1:8090").rstrip("/")
    token = os.environ.get("FOXPROFILE_API_TOKEN", "")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        r = requests.request(method, f"{base}/api/v1{path}", headers=headers, timeout=30, **kw)
    except requests.RequestException as e:
        raise RuntimeError(f"không kết nối được FoxProfile ({base}): {type(e).__name__}") from e
    if not r.ok:
        try:
            detail = r.json().get("detail") or r.text
        except ValueError:
            detail = r.text
        raise RuntimeError(f"FoxProfile báo lỗi {r.status_code}: {str(detail)[:300]}")
    return r.json()


def team_templates():
    """(cai dat doi tren dashboard, cac mau ngu canh, id mau chi huy dang dung hoac "")."""
    team = fox_api("GET", "/settings/muse-team", params=team_param())
    tps = [t for t in team.get("templates") or []
           if t.get("id") and len(f"{TEAM_RESET_DATA}go:t:{t['id']}".encode()) <= 64]  # gioi han callback_data
    chief_ctx = ((team.get("setup") or {}).get(team.get("chief")) or {}).get("context", "").strip()
    current = next((t["id"] for t in tps if chief_ctx and chief_ctx == (t.get("chief") or "").strip()), "")
    return team, tps, current


def team_reset_people():
    """(chi huy, thanh vien) theo cai dat doi; khong o che do chi huy: ("", [])."""
    cfg = muse_team.config()
    chief = cfg["chief"] if cfg["led"] else ""
    return chief, (team_workers(chief) if chief else [])


def team_reset_busy():
    """Dot xoa du lieu doi dang chay / chua bat dau (dashboard hoac Telegram)."""
    cfg = muse_team.config()
    return "reset" in team_inflight or bool(cfg["reset_id"] and load_state().get("team_reset") != cfg["reset_id"])


def ask_team_reset(m):
    """Buoc 1: chon mau ngu canh cho doi sau khi xoa (hoac giu ngu canh dang co / chi reset chi huy)."""
    chief, workers = team_reset_people()
    try:
        _, tps, current = team_templates()
    except Exception as e:
        bot.reply_to(m, f"⚠️ Bot không đọc được mẫu ngữ cảnh từ FoxProfile: {e}")
        return
    kb = types.InlineKeyboardMarkup(row_width=1)
    for t in tps:
        kb.add(types.InlineKeyboardButton(("✅ " if t["id"] == current else "✨ ") + t["label"]
                                          + (" (đang dùng)" if t["id"] == current else ""),
                                          callback_data=f"{TEAM_RESET_DATA}t:{t['id']}"))
    kb.add(types.InlineKeyboardButton("📌 Giữ ngữ cảnh đang có", callback_data=f"{TEAM_RESET_DATA}keep"))
    kb.row(types.InlineKeyboardButton(f"Chỉ reset {chief}"[:60], callback_data=f"{TEAM_RESET_DATA}chief"),
           types.InlineKeyboardButton("Huỷ", callback_data=f"{TEAM_RESET_DATA}no"))
    people = html.escape(", ".join(workers)) or "— (chưa có thành viên)"
    bot.send_message(m.chat.id,
                     f"♻️ <b>Reset cả đội Muse?</b>\nChỉ huy <b>{html.escape(chief)}</b> + thành viên: {people}.\n\n"
                     f"Bot xoá dữ liệu Muse (chat, file, artifact, task) của tất cả, rồi tự gửi lại <b>ngữ cảnh</b> "
                     f"(bộ nhớ dài hạn) cho từng Muse và giới thiệu lại đội cho chỉ huy.\n\n"
                     f"<b>Chọn ngữ cảnh</b> cho đội sau khi reset:",
                     parse_mode="HTML", reply_markup=kb, message_thread_id=topic_of(m))


def apply_team_reset(choice):
    """Luu cai dat doi qua API dashboard: mau (choice "t:<id>") dien ngu canh chi huy / thanh vien (+ vai tro con
    trong), dat reset_data cho chi huy + ca doi; doi mau thi reset_team_data (bo viec, video mau, kich ban, cat bo
    nhan vat). "keep": giu ngu canh, chi xoa du lieu Muse. Tra ve ten ngu canh."""
    team, tps, _ = team_templates()
    chief, workers = team_reset_people()
    if not chief or team.get("mode") not in muse_team.LED_MODES or team.get("chief") != chief:
        raise RuntimeError("đội không còn ở chế độ có chỉ huy / PM")
    setup = {p: dict(v) for p, v in (team.get("setup") or {}).items()}
    roles = dict(team.get("roles") or {})
    label, full, skill_id = "ngữ cảnh đang có", False, ""
    if choice.startswith("t:"):
        tp = next((t for t in tps if t["id"] == choice[2:]), None)
        if not tp:
            raise RuntimeError(f"không còn mẫu {choice[2:]} trên dashboard")
        for p, text in [(chief, tp["chief"])] + [(w, tp["member"]) for w in workers]:
            item = setup.setdefault(p, {})
            item["context"], item["lang"] = text, item.get("lang") or "vi"
        for w in workers:
            if tp.get("member_role") and not roles.get(w, "").strip():
                roles[w] = tp["member_role"]
        label, full, skill_id = tp["label"], True, tp["id"]
    fox_api("PUT", "/settings/muse-team", params=team_param(), json={
        "mode": team["mode"], "chief": chief, "approval": team.get("approval") or "manual", "roles": roles,
        "excluded": team.get("excluded") or [], "setup": setup,
        "reset_data": True, "reset_targets": [], "reset_team_data": full, **({"skill": skill_id} if skill_id else {})})
    logger.warning(f"Doi Muse: reset doi tu Telegram ({chief} + {workers}), ngu canh: {label}, full={full}")
    return label, full


def on_team_reset_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới reset được Muse.")
        return
    action = c.data[len(TEAM_RESET_DATA):]
    chief, workers = team_reset_people()

    def done(text, kb=None):
        try:
            bot.edit_message_text(text, m.chat.id, m.message_id, parse_mode="HTML", reply_markup=kb)
        except Exception:
            logger.debug("Khong sua duoc tin reset doi", exc_info=True)
    if action == "no":
        bot.answer_callback_query(c.id, "Đã huỷ.")
        done("Đã huỷ reset đội.")
        return
    if not chief:
        bot.answer_callback_query(c.id, "Đội không còn ở chế độ có chỉ huy.")
        done("⚠️ Đội không còn ở chế độ có chỉ huy, không reset.")
        return
    if action == "chief":
        bot.answer_callback_query(c.id)
        done(f"Chỉ reset chỉ huy {html.escape(chief)}:")
        ask_reset(m, chief)
        return
    if action.startswith("go:"):
        choice = action[3:]
        if team_reset_busy():
            bot.answer_callback_query(c.id, "Đang có đợt xoá dữ liệu đội chưa xong.")
            done("⏳ Đang có đợt xoá dữ liệu đội chưa xong, bot không reset thêm. Đợi báo xong rồi gõ lại /reset.")
            return
        try:
            label, full = apply_team_reset(choice)
        except Exception as e:
            logger.exception("Doi Muse: loi reset doi tu Telegram")
            bot.answer_callback_query(c.id, "Lỗi, chưa reset.")
            done(f"❌ Chưa reset đội: {html.escape(str(e))}")
            return
        bot.answer_callback_query(c.id, "Đang reset cả đội...")
        done(f"♻️ <b>Đã lệnh reset cả đội</b> ({html.escape(', '.join([chief] + workers))}), ngữ cảnh: "
             f"<b>{html.escape(label)}</b>.\nTrong ~{TEAM_LOOP_SECONDS}s bot bắt đầu xoá dữ liệu Muse; xong bot tự gửi "
             f"ngữ cảnh cho từng Muse và giới thiệu lại đội cho chỉ huy (báo ở đây)."
             + ("\nĐổi mẫu: việc, video mẫu, kịch bản chốt bị bỏ; bộ nhân vật khoá cũ cất vào thư mục lưu trữ."
                if full else ""))
        return
    # buoc 2: xac nhan lua chon
    try:
        _, tps, _ = team_templates()
    except Exception as e:
        bot.answer_callback_query(c.id, "Lỗi đọc mẫu ngữ cảnh.")
        done(f"⚠️ Bot không đọc được mẫu ngữ cảnh từ FoxProfile: {html.escape(str(e))}")
        return
    tp = next((t for t in tps if action == f"t:{t['id']}"), None)
    if action != "keep" and not tp:
        bot.answer_callback_query(c.id, "Mẫu này không còn.")
        return
    bot.answer_callback_query(c.id)
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("🗑 Xoá và thiết lập lại", callback_data=f"{TEAM_RESET_DATA}go:{action}"),
           types.InlineKeyboardButton("Huỷ", callback_data=f"{TEAM_RESET_DATA}no"))
    who = html.escape(", ".join([chief] + workers))
    what = (f"Ngữ cảnh mới: <b>{html.escape(tp['label'])}</b> (chỉ huy nhận phần chỉ huy, mỗi thành viên nhận phần "
            f"thành viên). Bot cũng <b>bỏ mọi việc, video mẫu, kịch bản chốt</b> và cất bộ nhân vật khoá cũ vào thư mục "
            f"lưu trữ." if tp else
            "Giữ <b>ngữ cảnh đang có</b> của từng Muse. Việc đang mở bị bỏ; video mẫu, kịch bản chốt, bộ nhân vật khoá "
            "được giữ.")
    done(f"⚠️ <b>Xác nhận reset cả đội</b>\nXoá <b>vĩnh viễn</b> dữ liệu Muse của: {who} (kèm tin trong topic của "
         f"thành viên).\n{what}\n\n<b>Không thể hoàn tác.</b>", kb)


def name_agent(profile, topic, only_default=True):
    """Dat ten agent Muse = ten profile ("Change your name to <profile>"), tra loi cua Muse chuyen vao topic.
    only_default: chi doi khi agent dang mang ten mac dinh (khong ro la agent cua profile nao). Chay trong hang doi
    cua profile (giu thu tu voi tin khac)."""
    try:
        name = muse_sync.agent_name(profile) if only_default else None
    except Exception as e:
        logger.warning(f"Khong doc duoc ten agent {profile}: {type(e).__name__}: {e}")
        return
    if only_default and (name is None or name.casefold() != muse_sync.DEFAULT_AGENT_NAME.casefold()
                         or name == profile):
        logger.info(f"Ten agent {profile}: {name!r} -- khong doi")
        return
    chat = chat_of(profile, topic) if topic else {"profile": profile, "url": muse_sync.MUSE_URL, "key": profile}
    seen = set()
    ok, result = muse_sync.send(chat, muse_sync.rename_agent_text(profile), seen=seen)
    logger.info(f"Doi ten agent {profile} ({name!r} -> {profile}): {result}")
    if ok and topic:
        relay(chat, tg_target(chat["tg"]), seen)


def queue_name_agent(profile, topic):
    """Xep viec dat ten agent (neu dang ten mac dinh) vao hang doi cua profile."""
    put_job({"kind": "name", "chat": {"key": profile, "profile": profile}, "profile": profile, "topic": topic})


def run_reset(job):
    """Reset Muse tren web (muse_sync.reset_muse), xong thi xoa topic cu, tao topic moi cung ten va dat ten agent =
    ten profile."""
    profile, m = job["profile"], job["m"]
    try:
        ok, result = muse_sync.reset_muse(profile)
    except Exception as e:
        ok, result = False, f"lỗi {type(e).__name__}: {e}"
    logger.warning(f"Reset Muse {profile}: ok={ok} {result}")
    if not ok:
        react(m, "👎")
        safe_reply(m, f"❌ Chưa reset Muse của profile {profile}: {result}")
        return
    with stalled_lock:  # tin cu dang cho gui lai: Muse da xoa sach, khong gui nua
        stalled.pop(profile, None)
    old = topics().get(profile)
    new, note = reset_topic(profile)
    text = f"✅ {result}\n{note}"
    if m.chat.id == group_id() and topic_of(m) == old and new != old:  # tin yeu cau nam trong topic da xoa
        notify(f"✅ Reset Muse của profile {profile}: {result}\n{note}")
    else:
        react(m, "👌")
        safe_reply(m, text)
    name_agent(profile, new, only_default=False)  # vua reset: agent ve ten mac dinh, dat luon ten profile


def reset_topic(profile):
    """Xoa topic cua profile (xoa het tin trong do) va tao topic moi cung ten. Tra ve (topic moi, ghi chu)."""
    def clear_delivered(state):  # Muse da reset: tin moi cua Muse (ke ca loi chao) se duoc chuyen vao topic moi
        state.setdefault("delivered", {})[profile] = []
        (state.get("last_sent") or {}).pop(profile, None)  # doi soat khong gui lai tin cu vao Muse vua xoa sach
    shutil.rmtree(RESEND_DIR / profile, ignore_errors=True)
    forget_link_rule(profile)  # bo nho dai han cua Muse da xoa: gui lai quy tac gui link
    forget_postkit_rule(profile)  # va quy tac bo dang bai
    forget_memory_rules(profile)  # va quy tac dat ten video, quy chuan san xuat video
    group, old = group_id(), topics().get(profile)
    if not group or old is None:
        update_state(clear_delivered)
        return None, "Profile này chưa có topic trong nhóm."
    try:
        bot.delete_forum_topic(group, old)
    except ApiTelegramException as e:
        update_state(clear_delivered)
        logger.warning(f"Khong xoa duoc topic {old} cua {profile}: {e}")
        return old, (f"⚠️ Bot không xoá được tin nhắn trong topic ({e.description}). Cấp cho bot quyền "
                     f"Xoá tin nhắn (Delete messages) trong nhóm, hoặc tự xoá topic: bot sẽ tạo lại topic mới.")
    try:
        new = bot.create_forum_topic(group, topic_title(profile)).message_thread_id
    except Exception as e:
        logger.warning(f"Da xoa topic {old} nhung khong tao duoc topic moi cho {profile}: {e}")
        forget_topic(profile, old)  # sync_topics se tao lai
        return None, "Đã xoá topic cũ. Bot sẽ tự tạo lại topic trong vài phút."

    def swap(state):
        state.setdefault("topics", {})[profile] = new
        studio_named(state, profile, new)
        clear_delivered(state)
    update_state(swap)
    logger.info(f"Reset {profile}: topic {old} -> {new}")
    bot.send_message(group, f"♻️ <b>Muse của profile {html.escape(profile)} đã được reset.</b>\nDữ liệu Muse và tin nhắn "
                            f"cũ trong topic đã được xoá. Nhắn tin vào topic này để bắt đầu lại.",
                     parse_mode="HTML", message_thread_id=new)
    return new, "Đã xoá topic cũ (cùng toàn bộ tin nhắn) và tạo topic mới cùng tên."


def check_ip(profile, topic=None, force=False):
    """Kiem tra IP profile dung vao Muse; IP Viet Nam thi canh bao trong topic va cho chu bot."""
    try:
        ip, country, is_vn = muse_sync.ip_check(profile)
    except Exception as e:
        logger.warning(f"Kiem tra IP {profile} loi: {type(e).__name__}: {e}")
        return None
    old = ip_results.get(profile)
    ip_results[profile] = (ip, country, is_vn)
    logger.info(f"IP {profile}: {ip} ({country}){' -- VIET NAM!' if is_vn else ''}")
    recent = time.time() - ip_warned.get(profile, 0) < 300  # tranh canh bao trung (khoi dong + tao topic cung luc)
    if is_vn and not recent and (force or not old or not old[2]):
        ip_warned[profile] = time.time()
        text = VN_WARNING.format(profile=html.escape(profile), ip=html.escape(ip), country=html.escape(country))
        logger.warning(plain(text))
        if topic and group_id():
            try:
                bot.send_message(group_id(), text, parse_mode="HTML", message_thread_id=topic)
            except Exception as e:
                logger.warning(f"Khong gui duoc canh bao IP vao topic {profile}: {e}")
        notify(text, parse_mode="HTML")
    return ip_results[profile]


def sync_topics():
    """Doi dang xu ly: profile thuoc nhom cua doi (muse_team.group_profiles), dang mo + da dang nhap Muse ma chua co
    topic: tao topic ten = ten profile. Profile da chuyen sang doi khac: bo topic o nhom nay (doi kia tao topic moi)."""
    group = group_id()
    if not group:
        return
    existing = muse_sync.fox_profiles()
    mapped = topics()
    for profile in [p for p in mapped if p not in existing]:  # profile da xoa khoi FoxProfile
        forget_topic(profile)
        notify(f"ℹ️ Profile {profile} không còn trong FoxProfile, bot ngừng đồng bộ topic của nó.")
    mine = set(muse_team.group_profiles(existing))
    for profile in [p for p in mapped if p in existing and p not in mine]:  # chu chuyen profile sang doi khac
        try:
            bot.send_message(group, f"➡️ <b>Profile {html.escape(profile)} đã chuyển sang đội khác</b> (dashboard "
                                    f"FoxProfile → Đội Muse). Topic này không còn nhận tin của Muse.",
                             parse_mode="HTML", message_thread_id=mapped[profile])
        except Exception as e:
            logger.debug(f"Khong bao duoc chuyen doi {profile}: {e}")
        forget_topic(profile)
        logger.info(f"Profile {profile} chuyen khoi doi {muse_team.current_team()}")
    mapped = topics()
    here = muse_team.current_team()
    ids = muse_team.team_ids()
    elsewhere = {p for tid, st in team_states().items() if tid != here and tid in ids for p in (st.get("topics") or {})}
    chief = muse_team.chief()
    if NO_AUTO_TOPICS.exists():  # dang gan lai topic cu bang /gan (vd sau khi mat file trang thai): khong tao topic moi
        return
    for profile in existing:
        # Muse chi huy dung muc General, khong can topic rieng; topic o doi cu chua bo: doi vong sau
        if profile in mapped or profile == chief or profile not in mine or profile in elsewhere:
            continue
        try:
            if not muse_sync.muse_ready(profile):
                continue
        except Exception as e:
            logger.debug(f"Kiem tra dang nhap {profile}: {e}")
            continue
        topic = bot.create_forum_topic(group, topic_title(profile)).message_thread_id
        update_state(lambda state: (state.setdefault("topics", {}).__setitem__(profile, topic),
                                    studio_named(state, profile, topic)))
        logger.info(f"Profile {profile} -> topic {topic}")
        bot.send_message(group, f"✅ <b>Profile {html.escape(profile)} đã kết nối Muse.</b>\n"
                                f"Nhắn tin, gửi ảnh / video / file vào topic này để làm việc với Muse của profile này. "
                                f"Câu trả lời của Muse (kể cả khi bạn gõ trên web) sẽ hiện ở đây.",
                         parse_mode="HTML", message_thread_id=topic)
        check_ip(profile, topic, force=True)
        queue_name_agent(profile, topic)


def check_update():
    """Bao chu bot 1 lan cho moi ban moi tren GitHub (FoxProfile kiem tra, xem GET /api/v1/update)."""
    try:
        info = muse_sync.FoxProfileBrowser("", log=logger.debug)._call("GET", "/update", timeout=60).json()
    except Exception as e:
        logger.debug(f"Kiem tra cap nhat loi: {e}")
        return
    remote = info.get("remote") or {}
    sha = remote.get("sha")
    if not info.get("available") or not sha or info.get("busy"):
        return
    if not update_state(lambda s: s.get("update_notified") != sha and s.update(update_notified=sha) is None):
        return
    changes = info.get("changes") or [remote.get("message", "")]
    lines = "\n".join(f"• {html.escape(c)}" for c in changes[:10] if c)
    notify(f"🆕 <b>Đã có phiên bản mới của Muse2Tele</b> ({html.escape(remote.get('date', '')[:10])})\n{lines}\n\n"
           f"Mở dashboard FoxProfile và bấm <b>Xem thay đổi &amp; cập nhật</b>. Dữ liệu (profile, .env, video, "
           f"cài đặt) được giữ nguyên; FoxProfile, bot và AutoPost sẽ tự khởi động lại.", parse_mode="HTML")


# ---------- doi soat dinh ky: tin cuoi tren Muse <-> Telegram ----------

RECONCILE_SECONDS = 30   # moi 30s, profile khong xu ly lenh nao thi doi soat
RECONCILE_GRACE = 45     # tin TG vua gui < 45s thi chua xet (Muse co the chua hien)
RECONCILE_RESEND_MAX = 2


def _idle(key):
    with profile_queues_lock:
        work = profile_queues.get(key)
    with relay_lock:
        relaying = key in relays
    with stalled_lock:
        waiting = key in stalled
    return key not in busy_keys and not (work and work.qsize()) and not relaying and not waiting


# Dong trang thai tren pill Muse (vd "👗 Updating notes") doi khi ket lai sau khi Muse da xong, khong ban ma khong mat
# (Muse10 2026-11-16: ket >20 phut, /rebrand khong bao gio nho duoc Muse lam bo nhan dien). Khong ban + cung 1 dong
# trang thai qua STATUS_STALE_SECONDS thi coi la ranh.
STATUS_STALE_SECONDS = 10 * 60
status_seen = {}  # key -> (dong trang thai, luc thay lan dau)


def muse_free(chat, st):
    """Muse ranh de nhan tin chen cua bot (quy tac, bo nhan dien, post kit...): khong dang tra loi va khong co dong
    trang thai, hoac dong trang thai dung yen qua STATUS_STALE_SECONDS (st: muse_sync.status)."""
    key = chat["key"]
    if not st["status"]:
        status_seen.pop(key, None)
        return not st["busy"]
    text, since = status_seen.get(key, (None, 0.0))
    if text != st["status"]:
        status_seen[key] = (st["status"], time.time())
        logger.info(f"{key}: Muse co dong trang thai {st['status']!r} -> cho tin chen toi khi het (toi da "
                    f"{STATUS_STALE_SECONDS // 60} phut neu khong ban)")
        return False
    return not st["busy"] and time.time() - since >= STATUS_STALE_SECONDS


def _on_muse(msgs, ls):
    """Tin TG cuoi (last_sent) co tren Muse: cung chu, va co anh / video neu tin co. Tin chi co file: tin nguoi dung
    moi (khong co trong prior) kem anh / video."""
    want, media, prior = muse_sync._flat(ls.get("text"))[:60], ls.get("media"), set(ls.get("prior") or ())
    return any(m["role"] == "user" and not m.get("failed") and (m.get("attached") or not media)
               and (want in muse_sync._flat(m.get("text")) if want else m["id"] not in prior)
               for m in msgs)


def reconcile_chat(chat, runs):
    """(trang thai Muse->TG, trang thai TG->Muse) cua 1 profile; gui bu ben thieu."""
    key = chat["key"]
    fox = muse_sync.FoxProfileBrowser(chat["profile"], log=logger.debug)
    if not fox.profile_exists() or not fox.is_running():
        return "tat", "tat"
    fox.tab = chat["url"]
    msgs = muse_sync.messages(fox)
    state = load_state()
    # Muse -> Telegram: tin cuoi cua Muse (co noi dung, viet xong) da chuyen chua
    muse_tg = "-"
    done = [m for m in msgs if m["role"] == "assistant" and (m["text"] or m["media"]) and not m["streaming"]]
    if done:
        last = done[-1]
        if last["id"] in (state.get("delivered") or {}).get(key, []):
            muse_tg = "ok"
        else:
            muse_tg = "THIEU"
            logger.warning(f"Doi soat {key}: tin cuoi Muse {last['id'][:30]} chua co tren TG -> gui bu")
            r = runs.setdefault(key, {"seen": set(), "waiting": {}, "reloaded": 0, "retry": 0})
            deliver_new(fox, chat, r, tg_target(chat["tg"]), muse_sync.is_busy(fox))
    # Telegram -> Muse: tin cuoi ban gui da co tren Muse chua
    ls = (state.get("last_sent") or {}).get(key)
    files = [f for f in (ls or {}).get("files") or [] if Path(f).is_file()]
    # tin chi co file: chi xet duoc khi co anh / video (Muse hien trong bong tin) va biet cac tin co truoc khi gui
    checkable = ls and (ls.get("text") or (ls.get("media") and ls.get("prior")))
    if not checkable or ls.get("verified"):
        return muse_tg, "ok" if ls else "-"
    if time.time() - ls["at"] < RECONCILE_GRACE:
        return muse_tg, "cho"
    found = _on_muse(msgs, ls)
    if not found:  # trang co the dang o tab khac / tin tam: tai lai trang (du lieu that tren server) roi xem lai
        muse_sync.reload_chat(fox, chat["url"])
        found = _on_muse(muse_sync.messages(fox), ls)
    if found:
        update_state(lambda s: s["last_sent"][key].update(verified=True))
        logger.info(f"Doi soat {key}: tin TG {ls['mid']} da co tren Muse")
        return muse_tg, "ok"
    target = SimpleNamespace(chat=SimpleNamespace(id=ls["chat_id"]), message_thread_id=ls["topic"],
                             is_topic_message=bool(ls["topic"]))
    lost = len(ls.get("files") or []) - len(files)
    if ls.get("resends", 0) >= RECONCILE_RESEND_MAX or lost:  # mat file: gui lai chi co chu se sai y
        update_state(lambda s: s["last_sent"][key].update(verified=True))
        logger.error(f"Doi soat {key}: tin TG {ls['mid']} van khong co tren Muse sau {ls.get('resends', 0)} lan gui lai")
        what = f"{len(ls.get('files') or [])} file" if ls.get("files") else ""
        safe_reply(target, f"⚠️ Muse vẫn chưa nhận tin này sau {ls.get('resends', 0)} lần gửi lại, bạn gửi lại giúp"
                           + (f" (kèm {what}; video lớn thì thử nén nhỏ lại hoặc gửi link)" if what else "") + ": "
                           + (ls.get("text") or "")[:300])
        return muse_tg, "BO"
    logger.warning(f"Doi soat {key}: tin TG {ls['mid']} KHONG co tren Muse -> gui lai (lan {ls.get('resends', 0) + 1})"
                   + (f" kem {len(files)} file" if files else ""))
    seen = set()
    ok, result = muse_sync.send(chat, ls.get("text") or "", files, seen=seen)
    logger.info(f"Gui lai TG {ls['mid']} -> {key}: {result}")
    update_state(lambda s: s["last_sent"][key].update(resends=ls.get("resends", 0) + 1, at=time.time(),
                                                      prior=sorted(seen) if files else []))
    if ok:
        safe_reply(target, "🔁 Muse chưa nhận tin trước của bạn" + (f" (kèm {len(files)} file)" if files else "")
                   + ", bot đã gửi lại.")
        relay(chat, target, seen)
    return muse_tg, "GUI LAI" if ok else "LOI"


# ---------- quy tac mac dinh: Muse gui link tai tam sau moi file ----------
# muse.ai khong co cai dat "custom instructions" (Settings chi co General, Connectors, Permissions..., kiem tra
# 2026-11-10) nen bot gui quy tac vao bo nho dai han cua tung Muse: 1 lan khi Muse ranh, gui lai sau khi reset (reset
# xoa bo nho) hoac khi doi LINK_RULE_VERSION. Da gui: state "link_rule" {profile: phien ban}.
LINK_RULE_VERSION = "v3"  # v2 (2026-11-11): bo yeu cau "con han it nhat 3 ngay"; v3 (2026-11-19): trang thong tin
LINK_RULE_TEXT = ("Cập nhật bộ nhớ dài hạn (thiết lập cố định của chủ, áp dụng từ giờ cho mọi việc, thay cho thiết lập "
                  "gửi link tải trước đó): mỗi khi gửi ảnh, video, audio hay file cho chủ, ngay sau file hãy gửi kèm "
                  "link tải tạm thời cho từng file, mỗi link một dòng ghi rõ tên file (dạng https://...). Vẫn đính "
                  "kèm file như bình thường; link là bản dự phòng khi file không tải được qua Telegram. File nào không "
                  "tạo được link thì nói rõ file đó. Riêng video: " + video_standard.INFO_PAGE
                  + "\n\nTrả lời ngắn: xác nhận đã lưu.")
# Profile tick "Tu dong dang" + dashboard de "gui link" (mac dinh): video KHONG dinh kem nua, Muse gui dung 1 link moi
# video (Drive neu Muse da ket noi Google Drive, chua thi link tai tam); bot hien nut Dang / Tu choi (post review).
LINK_RULE_POST_VERSION = "p2"  # p2 (2026-11-19): trang thong tin 48 gio moi video
LINK_RULE_POST_TEXT = (
    "Cập nhật bộ nhớ dài hạn (thiết lập cố định của chủ, áp dụng từ giờ cho mọi việc, thay cho thiết lập gửi link / "
    "gửi file trước đó):\n"
    "1. Video làm xong KHÔNG đính kèm vào tin nữa, chỉ gửi link. Mỗi video đúng 1 link, chỉ 1 trong 2 loại:\n"
    "- Bạn đã kết nối Google Drive: tải video lên Google Drive, chia sẻ \"Bất kỳ ai có đường liên kết\" rồi gửi "
    "link Drive (https://drive.google.com/file/d/...).\n"
    "- Chưa kết nối Google Drive: gửi link tải tạm thời (chọn hạn dài nhất có thể).\n"
    "Mỗi video một dòng riêng, đúng dạng: VIDEO: <tên file .mp4> - <link>\n"
    "2. Ảnh, audio và file khác vẫn đính kèm như bình thường, ngay sau file gửi kèm link tải tạm của từng file "
    "(mỗi link một dòng ghi rõ tên file).\n"
    "3. Chủ duyệt từng video (Đăng / Từ chối). Video bị từ chối thì làm lại bản mới và gửi link mới theo đúng quy định "
    "này. Khi chủ nhờ gửi lại link thì cũng gửi đúng dạng trên.\n"
    "4. " + video_standard.INFO_PAGE + "\n\n"
    "Trả lời ngắn: xác nhận đã lưu.")
link_rule_inflight = set()  # profile da xep viec gui quy tac, chua chay xong


def link_rule_wanted(delivery):
    """(phien ban, noi dung) quy tac gui link theo cach gui video cua profile (autopost_delivery_all)."""
    return (LINK_RULE_POST_VERSION, LINK_RULE_POST_TEXT) if delivery == "link" else (LINK_RULE_VERSION, LINK_RULE_TEXT)


def link_rule_due(profile, version=LINK_RULE_VERSION):
    return (load_state().get("link_rule") or {}).get(profile) != version


def forget_link_rule(profile):
    update_state(lambda s: (s.get("link_rule") or {}).pop(profile, None))


def queue_link_rule(chat, delivery):
    """Goi tu vong doi soat (profile dang ranh): chua gui quy tac (hoac doi cach gui video tren dashboard) thi xep viec
    vao hang doi cua profile."""
    profile = chat["profile"]
    version, text = link_rule_wanted(delivery)
    if profile in link_rule_inflight or not link_rule_due(profile, version):
        return
    link_rule_inflight.add(profile)
    put_job({"kind": "link_rule", "chat": chat, "team": chat.get("team"), "version": version, "text": text})


def run_link_rule(job):
    """Gui quy tac gui link vao Muse neu Muse dang ranh han (khong tra loi, khong viec nen, khong lam viec doi);
    chua ranh thi thoi, vong doi soat sau xep lai. Cau xac nhan cua Muse chuyen vao topic."""
    chat = job["chat"]
    profile = chat["profile"]
    version, text = job.get("version") or LINK_RULE_VERSION, job.get("text") or LINK_RULE_TEXT
    try:
        if not link_rule_due(profile, version):
            return
        if any(t["to"] == profile and t["status"] in ("lam", "bao") for t in (load_state().get("tasks") or {}).values()):
            return  # dang lam viec doi: tin chen vao se lan vao bao cao viec
        st = muse_sync.status(muse_sync.chat_browser(chat))
        if not muse_free(chat, st):
            return
        seen = set()
        ok, result = muse_sync.send(chat, text, seen=seen)
        logger.info(f"Quy tac gui link ({version}) -> {profile}: {result}")
        if ok:
            update_state(lambda s: s.setdefault("link_rule", {}).__setitem__(profile, version))
            relay(chat, tg_target(chat["tg"]), seen)
    finally:
        link_rule_inflight.discard(profile)


# ---------- quy tac bo dang bai trong bo nho dai han cua Muse (post_kit.memory_rule) ----------
# Muse nao se duoc nho lam bo dang bai (tieu de, mo ta, hashtag, 3 cover) thi luu san quy tac + dinh dang POSTKIT vao bo
# nho dai han: Muse cua profile da tick "Tu dong dang" (Fanpage / TikTok / YouTube) va co kenh trong Bang dang bai, va
# Muse lam video cho doi co dang video (khong phai chi huy). Gui khi Muse ranh; gui lai khi doi nen tang / kenh, sau khi
# reset Muse; bo tick het thi nhan Muse bo quy tac. Da gui: state "postkit_rule" {profile: post_kit.memory_sig}.
POST_TARGET_KEYS = (("fanpage", "fanpages"), ("tiktok", "tiktok"), ("youtube", "youtube"))  # cung thu tu auto_post_flags
postkit_rule_inflight = set()


def postkit_rule_sent(profile):
    return (load_state().get("postkit_rule") or {}).get(profile, "")


def forget_postkit_rule(profile):
    update_state(lambda s: (s.get("postkit_rule") or {}).pop(profile, None))


def postkit_channel_lines(entry, targets):
    lang = muse_team.LANG_NAMES.get(entry.get("caption_lang", ""), "")
    tail = f" (chữ: {lang})" if lang else ""
    out = []
    if "fanpage" in targets:
        out += [f"Trang Facebook \"{p.get('name') or p['id']}\"{tail}" for p in entry.get("fanpages") or []]
    if "tiktok" in targets and entry.get("tiktok"):  # profile chi co Fanpage (chua co TikTok / YouTube) thi bo qua
        out.append(f"TikTok @{entry['tiktok']}{tail}")
    if "youtube" in targets and entry.get("youtube"):
        out.append(f"YouTube @{entry['youtube']}{tail}")
    return out


def postkit_rule_wanted(profile, flags):
    """([nen tang], [mo ta kenh]) ma Muse cua profile se phai lam bo dang bai. Goi trong doi cua chat."""
    channels = muse_team.post_channels()
    pick = [profile]
    cfg = muse_team.config()
    if (cfg["mode"] == "chief" and cfg["post_mode"] != "off" and profile != cfg["chief"]
            and profile not in cfg["excluded"]):  # tho cua doi: video dat dua vao hang doi kenh, tho lam bo dang bai
        pick += [cfg["post_profile"]] if cfg["post_profile"] in channels else list(channels)
    targets, lines = set(), []
    for p in dict.fromkeys(pick):
        entry, ticks = channels.get(p), flags.get(p)
        if not entry or not ticks:
            continue
        on = [t for (t, k), tick in zip(POST_TARGET_KEYS, ticks) if tick and entry.get(k)]
        targets.update(on)
        lines += [x for x in postkit_channel_lines(entry, on) if x not in lines]
    return [t for t in post_kit.PLATFORM_ORDER if t in targets], lines


def queue_postkit_rule(chat, flags):
    """Goi tu vong doi soat (trong doi cua chat): quy tac can gui khac quy tac da gui thi xep viec."""
    profile = chat["profile"]
    targets, lines = postkit_rule_wanted(profile, flags)
    sig = post_kit.memory_sig(targets, lines)
    if profile in postkit_rule_inflight or sig == postkit_rule_sent(profile):
        return
    postkit_rule_inflight.add(profile)
    put_job({"kind": "postkit_rule", "chat": chat, "team": chat.get("team"), "sig": sig, "targets": targets,
             "lines": lines})


def run_postkit_rule(job):
    """Gui quy tac bo dang bai (hoac tin bo quy tac) vao bo nho dai han cua Muse khi Muse ranh han."""
    chat, sig = job["chat"], job["sig"]
    profile = chat["profile"]
    try:
        if sig == postkit_rule_sent(profile):
            return
        if any(t["to"] == profile and t["status"] in ("lam", "bao") for t in (load_state().get("tasks") or {}).values()):
            return  # dang lam viec doi: tin chen vao se lan vao bao cao viec
        st = muse_sync.status(muse_sync.chat_browser(chat))
        if not muse_free(chat, st):
            return
        text = post_kit.memory_rule(job["targets"], job["lines"]) if sig else post_kit.memory_off()
        seen = set()
        ok, result = muse_sync.send(chat, text, seen=seen)
        logger.info(f"Quy tac bo dang bai ({', '.join(job['targets']) or 'tat'}) -> {profile}: {result}")
        if ok:
            update_state(lambda s: s.setdefault("postkit_rule", {}).__setitem__(profile, sig))
            relay(chat, tg_target(chat["tg"]), seen)
    finally:
        postkit_rule_inflight.discard(profile)


# ---------- quy tac co dinh trong bo nho dai han cua Muse (dat ten video, quy chuan san xuat video) ----------
# Moi quy tac: gui 1 lan khi Muse ranh han, gui lai sau khi reset (reset_topic -> forget_memory_rules) hoac khi doi
# phien ban. Da gui: state "<kind>" {profile: phien ban}.
#   name_rule : quy tac dat ten video theo tieu de (social_post/video_names.py) -- moi Muse. Muse quen ten da dung cung
#               khong sao: bot kiem tra theo file that (name_gate).
#   video_rule: quy chuan san xuat video cua chu (video_standard.py, phan CHUNG) -- moi Muse tru chi huy / PM cua doi
#               (khong lam video); phan rieng cua doi nam trong loi giao viec (muse_team.py).
def _not_team_lead(chat):
    cfg = muse_team.config()
    return not (cfg.get("led") and chat["profile"] == cfg.get("chief"))


MEMORY_RULES = {
    "name_rule": {"version": video_names.RULE_VERSION, "text": video_names.RULE_TEXT, "label": "Quy tac dat ten video",
                  "applies": lambda chat: True},
    "video_rule": {"version": video_standard.RULE_VERSION, "text": video_standard.RULE_TEXT,
                   "label": "Quy chuan san xuat video", "applies": _not_team_lead},
    # #task = viec cua nguoi dung qua bot: chi tra ket qua qua bot, khong dang bai (khach.py)
    "task_rule": {"version": khach.MEMORY_RULE_VERSION, "text": khach.MEMORY_RULE_TEXT,
                  "label": "Quy tac viec #task", "applies": lambda chat: _not_team_lead(chat) and khach.config()["enabled"]},
    # doi link Shopee -> affiliate (shopee_link.py, 2026-12-03)
    "shopee_rule": {"version": shopee_link.RULE_VERSION, "text": shopee_link.RULE_TEXT,
                    "label": "Lenh doi link Shopee", "applies": _not_team_lead},
}
memory_rule_inflight = set()  # (kind, profile)


def memory_rule_due(kind, profile):
    return (load_state().get(kind) or {}).get(profile) != MEMORY_RULES[kind]["version"]


def forget_memory_rules(profile):
    def drop(s):
        for kind in MEMORY_RULES:
            (s.get(kind) or {}).pop(profile, None)
    update_state(drop)


def queue_memory_rules(chat):
    """Goi tu vong doi soat (trong doi cua chat, Muse ranh): xep viec gui cac quy tac chua gui / doi phien ban."""
    profile = chat["profile"]
    for kind, rule in MEMORY_RULES.items():
        if (kind, profile) in memory_rule_inflight or not memory_rule_due(kind, profile) or not rule["applies"](chat):
            continue
        memory_rule_inflight.add((kind, profile))
        put_job({"kind": "memory_rule", "rule": kind, "chat": chat, "team": chat.get("team")})


def run_memory_rule(job):
    """Gui 1 quy tac vao bo nho dai han cua Muse neu Muse dang ranh han (nhu run_link_rule); chua ranh thi thoi, vong
    doi soat sau xep lai."""
    chat, kind = job["chat"], job.get("rule") or "name_rule"
    profile, rule = chat["profile"], MEMORY_RULES[kind]
    try:
        if not memory_rule_due(kind, profile):
            return
        if any(t["to"] == profile and t["status"] in ("lam", "bao") for t in (load_state().get("tasks") or {}).values()):
            return
        st = muse_sync.status(muse_sync.chat_browser(chat))
        if not muse_free(chat, st):
            return
        seen = set()
        ok, result = muse_sync.send(chat, rule["text"], seen=seen)
        logger.info(f"{rule['label']} ({rule['version']}) -> {profile}: {result}")
        if ok:
            update_state(lambda s: s.setdefault(kind, {}).__setitem__(profile, rule["version"]))
            relay(chat, tg_target(chat["tg"]), seen)
    finally:
        memory_rule_inflight.discard((kind, profile))


def postkit_remembered(profile, targets):
    """Muse da luu quy tac bo dang bai cho du cac nen tang cua yeu cau nay."""
    try:
        saved = json.loads(postkit_rule_sent(profile) or "[]")
    except ValueError:
        return False
    return len(saved) == 3 and saved[0] == post_kit.MEMORY_VERSION and set(targets or []) <= set(saved[1])


# ---------- bo dang bai: nho Muse lam tieu de, mo ta, caption, 3 cover truoc khi dang (social_post/post_kit.py) ----------
# auto_post.py thay video trong hang doi dang chua co bo dang bai thi ghi <stem>.kit_request.json va CHUA dang. Bot quet
# cac yeu cau nay moi vong doi soat, gui Muse (Muse ghi trong yeu cau, mac dinh profile cua hang doi) kem vai khung hinh
# cua video, roi doc tra loi cua Muse (khoi "POSTKIT <ma>" + anh <ma>-a/b/c) va ghi bo dang bai canh video.
# State "post_kits": {ma: {"video", "key", "sent", "sends", "done", "noted"}}.
POSTKIT_FRAMES = 5
POSTKIT_RESEND_SECONDS = 3 * 3600  # Muse chua tra loi gi: nho lai sau bay nhieu giay
POSTKIT_FILL_SECONDS = 15 * 60     # Muse da gui 1 phan (thieu hashtag / caption / cover): nho bo sung sau bay nhieu giay
POSTKIT_MAX_SENDS = 4              # nho toi da bay nhieu lan (ca lan dau) roi bao chu, cho chu bam Nho lai
POSTKIT_LOOSE_COVER_SECONDS = 20 * 60  # anh khong dat dung ten <ma>-a/b/c: nhan lam cover neu toi trong khoang nay
postkit_inflight = set()


def postkit_requests():
    """[(duong dan yeu cau, noi dung)] trong moi thu muc hang doi dang."""
    out = []
    if not SOCIAL_QUEUE_DIR.is_dir():
        return out
    for req in SOCIAL_QUEUE_DIR.glob("*/*" + post_kit.REQUEST_SUFFIX):
        data = post_kit.read_request(req)
        if data:
            out.append((req, data))
    return out


def postkit_targets(video, kid=None):
    """Nen tang bo dang bai phai du caption: theo yeu cau (con file) / lan nho gan nhat / Bang dang bai."""
    data = post_kit.read_request(post_kit.request_path(video)) or {}
    if data.get("targets"):
        return data["targets"]
    info = (load_state().get("post_kits") or {}).get(kid or post_kit.kit_id(video)) or {}
    return info.get("targets") or review_keys(video.parent.name)


def postkit_complete(video, targets=None):
    """Du bo: tieu de + mo ta + hashtag + caption tung nen tang + 3 cover (post_kit.missing)."""
    return not post_kit.missing(video, postkit_targets(video) if targets is None else targets)


def postkit_has_part(video):
    return post_kit.load_kit(video, partial=True) is not None or bool(post_kit.covers(video))


def scan_postkit_requests(chats):
    """Goi tu vong doi soat: xep viec nho Muse lam bo dang bai cho cac yeu cau chua gui / qua lau chua xong; Muse da
    gui 1 phan thi nho bo sung dung phan thieu; nho du POSTKIT_MAX_SENDS lan van thieu thi bao chu (1 lan)."""
    by_profile = {c["profile"]: c for c in chats}
    kits = load_state().get("post_kits") or {}
    now = time.time()
    for req, data in postkit_requests():
        kid, video = data["kit_id"], Path(data["video"])
        targets = data.get("targets") or []
        if not video.is_file() or postkit_complete(video, targets):
            req.unlink(missing_ok=True)
            if video.is_file() and kid in kits and not kits[kid].get("done"):
                postkit_finish_check(kid, video, kits[kid].get("key") or "")
            continue
        muse = data.get("muse") or data.get("profile") or req.parent.name
        chat = by_profile.get(muse)
        info = kits.get(kid) or {}
        if not chat:
            if not info.get("noted"):
                general_send(f"⚠️ Video <b>{html.escape(video.name)}</b> trong hàng đợi đăng của "
                             f"{html.escape(req.parent.name)} chưa có bộ đăng bài (tiêu đề, caption, hashtag, 3 cover) "
                             f"và {html.escape(muse)} không phải Muse có topic nên bot không nhờ làm được. Tự đặt "
                             f"<code>{html.escape(video.stem)}.post.json</code> + cover cạnh video, hoặc ghi "
                             f"\"muse\" trong {html.escape(req.name)}.")
                update_state(lambda s: s.setdefault("post_kits", {}).setdefault(kid, {}).__setitem__("noted", True))
            continue
        sends = info.get("sends", 0)
        if not info.get("sent"):
            due = True
        elif sends >= POSTKIT_MAX_SENDS:
            due = False
            if not info.get("warned") and now - max(info["sent"], info.get("got") or 0) > POSTKIT_FILL_SECONDS:
                postkit_warn_owner(chat, kid, video, targets, sends)
        elif postkit_has_part(video):
            due = now - max(info["sent"], info.get("got") or 0) > POSTKIT_FILL_SECONDS
        else:
            due = now - info["sent"] > POSTKIT_RESEND_SECONDS
        if not due or kid in postkit_inflight or not _idle(chat["key"]):
            continue
        postkit_inflight.add(kid)
        put_job({"kind": "post_kit", "chat": chat, "kit_id": kid, "req": str(req), "team": chat.get("team")})


def postkit_warn_owner(chat, kid, video, targets, sends):
    """Nho Muse POSTKIT_MAX_SENDS lan van thieu: bao chu 1 lan, nut Nho lai (dem lai so lan nho)."""
    update_state(lambda s: s.setdefault("post_kits", {}).setdefault(kid, {}).__setitem__("warned", True))
    lack = post_kit.missing_label(post_kit.missing(video, targets))
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton("📝 Nhờ Muse bổ sung lại", callback_data=f"{REVIEW_DATA}pk:{kid}"))
    review_say({"profile": video.parent.name, "chat": chat},
               f"⚠️ Bộ đăng bài của <b>{html.escape(video.name)}</b> ({kid}) vẫn THIẾU {html.escape(lack)} sau "
               f"{sends} lần nhờ {html.escape(chat['profile'])}. Bài CHƯA gửi duyệt, chưa đăng. Bấm nút để nhờ lại, "
               f"hoặc nhắn {html.escape(chat['profile'])} trực tiếp (ảnh cover đặt tên {kid}-a.jpg, {kid}-b.jpg, "
               f"{kid}-c.jpg).", kb)
    logger.info(f"{chat['key']}: bo dang bai {kid} van thieu {lack} sau {sends} lan nho -> bao chu")


def postkit_retry(c, kid):
    """Nut "Nho Muse bo sung lai": dem lai so lan nho, vong doi soat sau gui ngay."""
    _drop_buttons(c.message)
    update_state(lambda s: s.setdefault("post_kits", {}).setdefault(kid, {}).update(sends=0, sent=0, warned=False))
    bot.answer_callback_query(c.id, "Đã xếp nhờ Muse bổ sung bộ đăng bài.")
    logger.info(f"Chu bam nho lai bo dang bai {kid}")


def postkit_frames(video, kid):
    """POSTKIT_FRAMES khung hinh rai deu trong video (jpg, rong 960) de Muse biet noi dung. Tra ([file], giay)."""
    ffmpeg = video_sample.ffmpeg_exe()
    if not ffmpeg:
        return [], 0
    seconds = video_sample.probe_duration(video, ffmpeg)
    folder = UPLOAD_DIR / "post_kit" / kid
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for i in range(POSTKIT_FRAMES):
        at = seconds * (i + 0.5) / POSTKIT_FRAMES if seconds else i * 5
        dest = folder / f"{kid}-frame{i + 1}.jpg"
        try:
            subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{at:.1f}", "-i", str(video),
                            "-frames:v", "1", "-vf", "scale=960:-2", "-q:v", "3", str(dest)],
                           capture_output=True, timeout=60)
        except Exception as e:
            logger.warning(f"Bo dang bai {kid}: khong trich duoc khung hinh {i + 1}: {e}")
        if dest.is_file():
            out.append(dest)
    return out, seconds


def run_post_kit(job):
    chat, kid, req = job["chat"], job["kit_id"], Path(job["req"])
    try:
        data = post_kit.read_request(req)
        if not data:
            return
        video = Path(data["video"])
        st = muse_sync.status(muse_sync.chat_browser(chat))
        if not muse_free(chat, st):
            return  # Muse dang lam: vong doi soat sau gui
        targets = data.get("targets") or []
        parts = post_kit.missing(video, targets)
        if not parts:
            return
        frames, fill = [], postkit_has_part(video)
        if fill:  # da co 1 phan: chi nho bo sung dung phan thieu (khong lam lai ca bo)
            if {"title", "description"} & set(parts):  # can biet noi dung video: gui kem khung hinh
                frames, _ = postkit_frames(video, kid)
            text = post_kit.prompt_fill(kid, video.name, parts, post_kit.missing_covers(video))
        else:
            frames, seconds = postkit_frames(video, kid)
            duration = f"{int(seconds) // 60}:{int(seconds) % 60:02d}" if seconds else ""
            entry = muse_team.post_channels().get(req.parent.name) or {}
            lang = muse_team.LANG_NAMES.get(entry.get("caption_lang", ""), "")
            note = ""
            txt = video.with_suffix(".txt")
            if txt.is_file():
                note = "Thông tin sẵn có về video: " + " ".join(txt.read_text(encoding="utf-8-sig").split())[:400]
            redo = int(data.get("redo") or 0)
            if redo:
                note = (f"Chủ CHƯA ƯNG bộ đăng bài trước của video này (làm lại lần {redo}): làm bộ MỚI khác hẳn — "
                        f"tiêu đề, mô tả, caption, hashtag và 3 cover mới, hấp dẫn hơn; chủ có nhắn yêu cầu trong cuộc "
                        f"trò chuyện thì làm theo. " + note).strip()
            text = post_kit.prompt(kid, video.name, duration, len(frames), targets, lang, note,
                                   remembered=postkit_remembered(chat["profile"], targets),
                                   topics=topic_labels(req.parent.name))
        seen = set()
        ok, result = muse_sync.send(chat, text, files=[str(f) for f in frames], seen=seen)
        logger.info(f"Nho {chat['key']} {'bo sung' if fill else 'lam'} bo dang bai {kid} ({video.name}, thieu "
                    f"{', '.join(parts)}): {result}")
        if not ok:
            return

        def mark(state):
            k = state.setdefault("post_kits", {}).setdefault(kid, {})
            k.update(video=str(video), key=chat["key"], sent=time.time(), sends=k.get("sends", 0) + 1, done=False,
                     targets=targets)
        update_state(mark)
        relay(chat, tg_target(chat["tg"]), seen)
    finally:
        postkit_inflight.discard(kid)


def _pending_kits(key):
    return {kid: k for kid, k in (load_state().get("post_kits") or {}).items()
            if k.get("key") == key and not k.get("done") and k.get("video")}


def postkit_finish_check(kid, video, key):
    """Du bo thi xoa yeu cau, gui the duyet (video cho duyet) / bao AutoPost se dang. Chua du: cho Muse gui tiep,
    vong doi soat nho bo sung (scan_postkit_requests)."""
    if not postkit_complete(video, postkit_targets(video, kid)):
        return
    post_kit.request_path(video).unlink(missing_ok=True)
    update_state(lambda s: s.setdefault("post_kits", {}).setdefault(kid, {}).__setitem__("done", True))
    kit = post_kit.load_kit(video)
    logger.info(f"Bo dang bai {kid} du: {video}")
    if post_kit.read_review(video) is not None:  # video cho chu duyet: gui the duyet thay cho tin "AutoPost se dang"
        review_card_check(video)
        return
    try:
        general_send(f"✅ Đã nhận đủ bộ đăng bài <b>{html.escape(video.name)}</b> từ {html.escape(key)}: "
                     f"{html.escape(kit['title'])} ({len(kit['titles'])} tiêu đề, {len(kit['hashtags'])} hashtag, "
                     f"{len(post_kit.covers(video))} cover). AutoPost sẽ đăng.")
    except Exception:
        logger.exception("Khong bao duoc bo dang bai")


def _postkit_got(kid):
    update_state(lambda s: s.setdefault("post_kits", {}).setdefault(kid, {}).__setitem__("got", time.time()))


POSTKIT_SPLIT_SECONDS = 5 * 60
_postkit_split = {}  # key -> (luc, ma): tin co "POSTKIT <ma>" ma chua co JSON (Muse tach JSON sang tin sau)


def postkit_take_text(key, text):
    """Tin Muse co khoi POSTKIT: ghi bo dang bai cho video dang cho (theo ma; khong co ma / ma sai thi yeu cau vua
    nho gan nhat cua Muse nay). Khoi chi co vai truong (Muse bo sung phan thieu): gop vao bo dang co. Muse tach dong
    "POSTKIT <ma>" va JSON thanh 2 tin lien nhau: ghep lai."""
    text = text or ""
    if "POSTKIT" not in text.upper():
        when, held = _postkit_split.get(key) or (0, "")
        if not when or time.time() - when > POSTKIT_SPLIT_SECONDS or "{" not in text:
            return
        text = f"{post_kit.MARK} {held}\n{text}"
    pending = _pending_kits(key)
    if not pending:
        return
    kit = post_kit.parse_reply(text, partial=True)
    if not kit:
        m = post_kit.MARK_RE.search(text)
        _postkit_split[key] = (time.time(), (m.group(1) or "").upper() if m else "")
        logger.info(f"{key}: co POSTKIT nhung chua co JSON hop le -> cho tin sau")
        return
    _postkit_split.pop(key, None)
    kid = kit["kit_id"] if kit["kit_id"] in pending else ""
    if not kid:  # Muse khong ghi ma / ghi sai: yeu cau vua nho gan nhat
        kid = max(pending, key=lambda k: pending[k].get("sent") or 0)
        logger.info(f"{key}: POSTKIT {kit['kit_id']!r} khong khop ma nao ({list(pending)}) -> gan cho {kid} (vua nho "
                    f"gan nhat)")
    video = Path(pending[kid]["video"])
    if not video.is_file():
        return
    kit["kit_id"] = kid
    old = post_kit.load_kit(video, partial=True)
    post_kit.save_kit(video, post_kit.merge(old, kit) if old else kit, key)
    _postkit_got(kid)
    lack = post_kit.missing(video, postkit_targets(video, kid))
    logger.info(f"{key}: da ghi bo dang bai {kid} -> {post_kit.kit_path(video)}"
                + (f" (con thieu {', '.join(lack)})" if lack else " (du bo)"))
    postkit_finish_check(kid, video, key)


def postkit_take_image(key, name, data):
    """Anh cover Muse gui (ten <ma>-a/b/c): luu thanh <stem>.cover1..3 canh video. Anh khong dat dung ten (trang
    Muse hay doi ten anh tao ra): nhan vao o cover trong dau tien neu Muse chi dang lam 1 bo dang bai va vua gui khoi
    POSTKIT / vua duoc nho (POSTKIT_LOOSE_COVER_SECONDS)."""
    pending = _pending_kits(key)
    for kid, k in pending.items():
        slot = post_kit.cover_slot(name, kid)
        video = Path(k["video"])
        if slot and 1 <= slot <= post_kit.COVERS_WANTED and video.is_file():
            path = post_kit.save_cover(video, slot, data, Path(name).suffix)
            _postkit_got(kid)
            logger.info(f"{key}: cover {slot} cua bo dang bai {kid} -> {path}")
            postkit_finish_check(kid, video, key)
            return
    now = time.time()
    fresh = [(kid, k) for kid, k in pending.items()
             if Path(k["video"]).is_file() and post_kit.missing_covers(Path(k["video"]))
             and now - max(k.get("sent") or 0, k.get("got") or 0) < POSTKIT_LOOSE_COVER_SECONDS]
    if len(fresh) != 1 or not re.search(r"\.(?:jpe?g|png|webp)$", name or "", re.I):
        return
    if (rebrands().get(key) or {}).get("stage") == "kit":  # Muse dang lam bo nhan dien kenh: anh la cua bo do
        return
    kid, k = fresh[0]
    video = Path(k["video"])
    slot = post_kit.missing_covers(video)[0]
    path = post_kit.save_cover(video, slot, data, Path(name).suffix)
    _postkit_got(kid)
    logger.info(f"{key}: anh {name!r} (khong dat ten theo ma) -> cover {slot} cua bo dang bai {kid}: {path}")
    postkit_finish_check(kid, video, key)


# ---------- /rebrand: doi nhan dien kenh cua 1 profile (social_post/brand_kit.py, rebrand.py, tiktok_manage.py) ----------
# /rebrand [profile] [dinh huong] -> chu xac nhan -> bot (1) tam tat Tu dong dang cua profile, (2) xoa moi video TikTok cu
# (tiktok_manage.py --delete-all, dung tai khoan trong Bang dang bai), (3) nho Muse cua profile lam bo nhan dien
# (khoi "BRANDKIT <ma>" + anh <ma>-avatar/cover/banner). Du bo -> rebrand.py: tao Trang Facebook + kenh YouTube moi, sua
# ho so TikTok, gan Bang dang bai, bat lai Tu dong dang. State "rebrands" {profile: {...}}, "rebrand_ask" {profile: ghi chu}.
REBRAND_DATA = "rebrand:"  # + "go:<profile>" / "no" / "stop:<profile>" / "on:<profile>" (bat lai Tu dong dang)
BRAND_DIR = ROOT / "Videos" / "downloads" / "channels"
SOCIAL_DIR = ROOT / "social_post"
REBRAND_RESEND_SECONDS = 2 * 3600
REBRAND_MAX_SENDS = 2
REBRAND_ACTIVE = ("kit", "apply")
rebrand_inflight = set()
rebrand_lock = threading.Lock()


def rebrand_restore_kb(profile):
    """Nut bat lai Tu dong dang theo co truoc rebrand (None neu khong biet co cu / ten qua dai)."""
    r = rebrands().get(profile) or {}
    data = f"{REBRAND_DATA}on:{profile}"
    if not r.get("old_flags") or not any(r["old_flags"]) or len(data.encode()) > 64:
        return None
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("▶️ Bật lại Tự động đăng", callback_data=data))
    return kb


def rebrand_restore(profile):
    """Bat lai Tu dong dang theo co truoc rebrand. Tra (ok, chu bao)."""
    r = rebrands().get(profile) or {}
    flags = r.get("old_flags")
    if not flags:
        return False, "không biết Tự động đăng trước rebrand gồm những gì: bật lại trên dashboard."
    body = dict(zip(("auto_post_fanpage", "auto_post_tiktok", "auto_post_youtube"), (bool(x) for x in flags)))
    try:
        fox_api("PATCH", f"/profiles/{profile}", json=body)
    except Exception as e:
        return False, f"chưa bật được: {e}"
    set_rebrand(profile, restored=time.time())
    logger.info(f"Rebrand {profile}: bat lai Tu dong dang {body}")
    on = [n for n, k in (("Fanpage", "auto_post_fanpage"), ("TikTok", "auto_post_tiktok"),
                         ("YouTube", "auto_post_youtube")) if body[k]]
    return True, f"đã bật lại Tự động đăng ({', '.join(on)}) trên các kênh hiện có trong Bảng đăng bài."


def rebrands():
    return load_state().get("rebrands") or {}


def set_rebrand(profile, **kw):
    update_state(lambda s: s.setdefault("rebrands", {}).setdefault(profile, {}).update(kw))


def rebrand_say(profile, text, kb=None):
    r = rebrands().get(profile) or {}
    try:
        if r.get("chat_id"):
            bot.send_message(r["chat_id"], text[:4000], parse_mode="HTML", reply_markup=kb,
                             message_thread_id=r.get("thread"),
                             link_preview_options=types.LinkPreviewOptions(is_disabled=True))
            return
    except Exception as e:
        logger.warning(f"Rebrand {profile}: khong gui duoc vao chat lenh: {e}")
    general_send(text, kb) or notify(text, "HTML")


def rebrand_tiktok_account(profile):
    entry = muse_team.host_channels().get(profile) or {}
    if entry.get("tiktok"):
        return entry["tiktok"]
    try:
        return json.loads((SOCIAL_DIR / "data" / f"tt_account_{profile}.json").read_text(encoding="utf-8"))["account"]
    except (OSError, ValueError, KeyError):
        return ""


def social_run(args, timeout):
    """Chay 1 script social_post; tra (ma thoat, output). Ma -1 = het gio."""
    try:
        p = subprocess.run([sys.executable, *args], cwd=SOCIAL_DIR, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    except subprocess.TimeoutExpired:
        return -1, ""
    out = (p.stdout or "") + (p.stderr or "")
    logger.info(f"social_post {args[0]} -> {p.returncode}: {out.strip()[-600:]}")
    return p.returncode, out


def last_log_line(out):
    lines = [x for x in out.strip().splitlines() if "LOI" in x or "DUNG" in x]
    return (lines or out.strip().splitlines() or [""])[-1][-200:]


# ---------- /xoabai: xoa moi bai da dang tren kenh cua 1 profile (social_post/wipe_posts.py) ----------
# /xoabai [profile] [fb|yt|tt ...] -> nut xac nhan -> wipe_posts.py (kenh lay tu Bang dang bai; Facebook giu bai hom nay)
WIPE_DATA = "wipe:"  # + "go:<f|y|t...>:<profile>" / "no"
WIPE_CODES = {"f": "fanpage", "y": "youtube", "t": "tiktok"}
WIPE_ALIASES = {"fb": "f", "facebook": "f", "fanpage": "f", "trang": "f", "yt": "y", "youtube": "y",
                "tt": "t", "tiktok": "t"}
WIPE_SITES = {"fanpage": "Facebook", "youtube": "YouTube", "tiktok": "TikTok"}
wipe_inflight = set()


def wipe_targets(profile):
    entry = muse_team.host_channels().get(profile) or {}
    pages = entry.get("fanpages") or []
    return {"fanpage": ", ".join(p.get("name") or p.get("id") for p in pages),
            "youtube": "@" + entry["youtube"] if entry.get("youtube") else "",
            "tiktok": "@" + entry["tiktok"] if entry.get("tiktok") else ""}


def ask_wipe(m, profile, codes):
    targets = wipe_targets(profile)
    codes = "".join(c for c in (codes or "fyt") if targets[WIPE_CODES[c]])
    p = html.escape(profile)
    if not codes:
        bot.reply_to(m, f"{p} chưa có Trang / kênh YouTube / TikTok nào trong Bảng đăng bài (dashboard FoxProfile) "
                        f"nên bot không biết xoá ở đâu.", parse_mode="HTML")
        return
    data = f"{WIPE_DATA}go:{codes}:{profile}"
    if len(data.encode()) > 64:
        bot.reply_to(m, "Tên profile quá dài, bot không tạo được nút xác nhận.")
        return
    lines = "\n".join(f"• {WIPE_SITES[WIPE_CODES[c]]}: <b>{html.escape(targets[WIPE_CODES[c]])}</b>" for c in codes)
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(f"🗑 Xoá hết bài {profile}", callback_data=data),
           types.InlineKeyboardButton("Huỷ", callback_data=f"{WIPE_DATA}no"))
    bot.send_message(m.chat.id, f"⚠️ <b>Xoá TẤT CẢ bài đã đăng của {p}?</b>\n\n{lines}\n\n"
                                f"<b>Không thể hoàn tác.</b> Facebook giữ lại bài đăng hôm nay (ảnh đại diện / ảnh bìa "
                                f"vừa đổi). Bot mở profile và xoá ngầm, xong sẽ báo ở đây.",
                     parse_mode="HTML", reply_markup=kb, message_thread_id=topic_of(m))


def on_wipe_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới xoá bài được.")
        return
    try:
        bot.edit_message_reply_markup(m.chat.id, m.message_id, reply_markup=None)
    except Exception:
        logger.debug("Khong go duoc nut xoa bai", exc_info=True)
    action = c.data[len(WIPE_DATA):]
    if action == "no":
        bot.answer_callback_query(c.id, "Đã huỷ.")
        return
    codes, _, profile = action.removeprefix("go:").partition(":")
    if profile not in muse_sync.fox_profiles():
        bot.answer_callback_query(c.id, f"Profile {profile} không còn trong FoxProfile.")
        return
    if profile in wipe_inflight:
        bot.answer_callback_query(c.id, "Đang xoá bài của profile này rồi.")
        return
    bot.answer_callback_query(c.id, f"Bắt đầu xoá bài {profile}...")
    wipe_inflight.add(profile)
    spawn(run_wipe, profile, [WIPE_CODES[x] for x in codes if x in WIPE_CODES], m.chat.id, topic_of(m))


def run_wipe(profile, platforms, chat_id, thread):
    try:
        bot.send_message(chat_id, f"🗑 Đang xoá bài {html.escape(profile)}: "
                                  f"{', '.join(WIPE_SITES[p] for p in platforms)}...", parse_mode="HTML",
                         message_thread_id=thread)
        code, out = social_run(["wipe_posts.py", "--profile", profile, "--platforms", ",".join(platforms),
                                "--keep-today"], 5 * 3600)
        found = re.findall(r"WIPE_RESULT=(\{.*\})", out)
        results = json.loads(found[-1]) if found else {}
        lines = []
        for p in platforms:
            r = results.get(p) or {}
            name = f"{WIPE_SITES[p]} {html.escape(r.get('target') or '')}".strip()
            if r.get("status") == "ok":
                kept = f" (giữ {r['kept']} bài hôm nay)" if r.get("kept") else ""
                lines.append(f"✅ {name}: đã xoá {r.get('deleted', 0)} bài{kept}")
            else:
                why = r.get("message") or ("quá 5 giờ chưa xong" if code == -1 else last_log_line(out) or f"mã {code}")
                lines.append(f"⚠️ {name}: {html.escape(why)}")
        bot.send_message(chat_id, f"🗑 <b>Xoá bài {html.escape(profile)}</b>\n" + "\n".join(lines)
                         + ("\nẢnh chụp lỗi trong <code>social_post\\logs</code>." if any("⚠️" in x for x in lines)
                            else ""), parse_mode="HTML", message_thread_id=thread)
    except Exception as e:
        logger.exception(f"Xoa bai {profile} loi")
        notify(f"⚠️ Xoá bài {profile} lỗi: {e}")
    finally:
        wipe_inflight.discard(profile)


def ask_rebrand(m, profile, note):
    data = f"{REBRAND_DATA}go:{profile}"
    if len(data.encode()) > 64:
        bot.reply_to(m, "Tên profile quá dài, bot không tạo được nút xác nhận.")
        return
    r = rebrands().get(profile) or {}
    if r.get("stage") in REBRAND_ACTIVE:
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("⛔ Dừng rebrand", callback_data=f"{REBRAND_DATA}stop:{profile}"))
        what = "tạo kênh mới hằng ngày" if r.get("mode") == "daily" else "rebrand"
        bot.reply_to(m, f"🔁 {html.escape(profile)} đang {what} (mã {r.get('id')}, bước "
                        f"{'chờ Muse gửi bộ nhận diện' if r['stage'] == 'kit' else 'tạo kênh / gắn tự động đăng'}).",
                     parse_mode="HTML", reply_markup=kb)
        return
    if trial_active(profile):
        bot.reply_to(m, f"⚠️ {html.escape(profile)} đang <b>thử chủ đề</b> (đợt thử tự đổi nhận diện kênh khi đổi chủ "
                        f"đề). Muốn đổi nhận diện thì dừng thử chủ đề cho {html.escape(profile)} trước.",
                     parse_mode="HTML")
        return
    update_state(lambda s: s.setdefault("rebrand_ask", {}).__setitem__(profile, note))
    entry = muse_team.host_channels().get(profile) or {}
    now = "\n".join(f"• {html.escape(x)}" for x in postkit_channel_lines(entry, ["fanpage", "tiktok", "youtube"])) \
        or "• (chưa có trong Bảng đăng bài)"
    p = html.escape(profile)
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(f"🔁 Rebrand {profile}", callback_data=data),
           types.InlineKeyboardButton("Huỷ", callback_data=f"{REBRAND_DATA}no"))
    bot.send_message(
        m.chat.id,
        f"🔁 <b>Đổi nhận diện kênh của {p}?</b>\n\nKênh hiện tại:\n{now}\n\n"
        f"Khi xác nhận, bot nhờ Muse {p} làm bộ nhận diện (tên, tiểu sử, mô tả, ảnh đại diện, ảnh bìa, banner"
        + (f"; định hướng: <i>{html.escape(note)}</i>" if note else "") + ") rồi <b>sửa ngay trên các kênh này</b>: "
        "ảnh, tiểu sử, tên YouTube / TikTok nếu đổi được (tên Trang Facebook giữ nguyên).\n"
        "Không tạo kênh mới, không xoá bài, không tắt Tự động đăng.",
        parse_mode="HTML", reply_markup=kb, message_thread_id=topic_of(m))


def on_rebrand_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới rebrand được.")
        return
    try:
        bot.edit_message_reply_markup(m.chat.id, m.message_id, reply_markup=None)
    except Exception:
        logger.debug("Khong go duoc nut rebrand", exc_info=True)
    action = c.data[len(REBRAND_DATA):]
    if action == "no":
        bot.answer_callback_query(c.id, "Đã huỷ.")
        bot.send_message(m.chat.id, "Đã huỷ rebrand.", message_thread_id=topic_of(m))
        return
    if action.startswith("stop:"):
        profile = action[5:]
        set_rebrand(profile, stage="cancelled")
        bot.answer_callback_query(c.id, "Đã dừng.")
        old = (rebrands().get(profile) or {}).get("old_flags") is not None  # rebrand cu (truoc 2026-11-27) da tat
        bot.send_message(m.chat.id, f"⛔ Đã dừng rebrand {html.escape(profile)} (bước đang chạy dở vẫn chạy nốt)."
                         + (" ⚠️ Tự động đăng vẫn đang TẮT: bấm nút dưới để bật lại như trước rebrand." if old else ""),
                         parse_mode="HTML", message_thread_id=topic_of(m),
                         reply_markup=rebrand_restore_kb(profile) if old else None)
        return
    if action.startswith("on:"):
        profile = action[3:]
        ok, text = rebrand_restore(profile)
        bot.answer_callback_query(c.id, "Đã bật lại." if ok else "Chưa bật được.")
        bot.send_message(m.chat.id, f"{'▶️' if ok else '⚠️'} {html.escape(profile)}: {html.escape(text)}",
                         parse_mode="HTML", message_thread_id=topic_of(m))
        return
    profile = action.removeprefix("go:")
    if profile not in muse_sync.fox_profiles():
        bot.answer_callback_query(c.id, f"Profile {profile} không còn trong FoxProfile.")
        return
    if (rebrands().get(profile) or {}).get("stage") in REBRAND_ACTIVE:
        bot.answer_callback_query(c.id, "Đang rebrand rồi.")
        return
    bot.answer_callback_query(c.id, f"Bắt đầu rebrand {profile}...")
    note = (load_state().get("rebrand_ask") or {}).get(profile, "")
    start_rebrand(profile, note, m.chat.id, topic_of(m))


def start_rebrand(profile, note, chat_id, thread, mode="rebrand", keep_name=False, channel=None):
    """mode "daily": dot tao kenh hang ngay (/kenhmoi) -- chi nho Muse lam bo nhan dien roi tao Trang FB + kenh YT
    moi; khong tat Tu dong dang, khong xoa TikTok, khong doi Bang dang bai.
    mode "trial": thu chu de -- sua ngay tren kenh dang co trong Bang dang bai (rebrand.py --in-place; keep_name: giu
    ten / handle, chi doi anh + tieu su); khong xoa TikTok (thu chu de da xoa bai), khong doi Tu dong dang."""
    kid = brand_kit.new_id()
    if mode == "channel":  # nut Rebrand 1 kenh trong Bang dang bai: bai cu da xoa, sua tai cho dung kenh do
        update_state(lambda s: s.setdefault("rebrands", {}).__setitem__(profile, {
            "id": kid, "stage": "kit", "mode": "channel", "keep_name": keep_name, "note": note, "chat_id": chat_id,
            "thread": thread, "at": time.time(), "sent": 0, "sends": 0, "wipe": "skip", "channel": channel}))
        logger.info(f"Rebrand kenh {channel.get('label')} ({profile}): bo nhan dien {kid}")
        return kid
    if mode == "trial":
        update_state(lambda s: s.setdefault("rebrands", {}).__setitem__(profile, {
            "id": kid, "stage": "kit", "mode": "trial", "keep_name": keep_name, "note": note, "chat_id": chat_id,
            "thread": thread, "at": time.time(), "sent": 0, "sends": 0, "wipe": "skip"}))
        logger.info(f"Thu chu de {profile}: bo nhan dien {kid} (giu ten: {keep_name})")
        return kid
    if mode == "daily":
        update_state(lambda s: s.setdefault("rebrands", {}).__setitem__(profile, {
            "id": kid, "stage": "kit", "mode": "daily", "note": note, "chat_id": chat_id, "thread": thread,
            "at": time.time(), "sent": 0, "sends": 0, "wipe": "skip"}))
        logger.info(f"Kenh moi hang ngay {profile} {kid}: bat dau (dinh huong {note!r})")
        return kid
    # /rebrand (2026-11-27): chi doi nhan dien ngay tren cac kenh dang co trong Bang dang bai (rebrand.py --in-place):
    # khong tao Trang / kenh moi, khong xoa video, khong tat Tu dong dang
    update_state(lambda s: s.setdefault("rebrands", {}).__setitem__(profile, {
        "id": kid, "stage": "kit", "mode": "inplace", "note": note, "chat_id": chat_id, "thread": thread,
        "at": time.time(), "sent": 0, "sends": 0, "wipe": "skip"}))
    rebrand_say(profile, f"🔁 <b>Đổi nhận diện kênh {html.escape(profile)}</b> (mã {kid}) bắt đầu: bot sẽ nhờ Muse "
                         f"{html.escape(profile)} làm bộ nhận diện khi Muse rảnh, rồi sửa tên / ảnh / tiểu sử ngay trên "
                         f"các kênh đang có. Kênh vẫn đăng bình thường.")
    logger.info(f"Rebrand tai cho {profile} {kid}: bat dau (dinh huong {note!r})")
    return kid


def rebrand_dir(profile, kid):
    return brand_kit.folder(BRAND_DIR, profile, kid)


def scan_rebrands(chats):
    """Goi tu vong doi soat: nho Muse lam bo nhan dien (gui lai neu qua lau), kiem tra bo da du."""
    by_profile = {c["profile"]: c for c in chats}
    for profile, r in rebrands().items():
        if r.get("stage") != "kit":
            continue
        if rebrand_check(profile):
            continue
        chat = by_profile.get(profile)
        if not chat:
            if not r.get("noted"):
                rebrand_say(profile, f"⚠️ Muse {html.escape(profile)} chưa có topic trong nhóm nên bot không nhờ làm "
                                     f"bộ nhận diện được. Gõ /gan trong topic của {html.escape(profile)}.")
                set_rebrand(profile, noted=True)
            continue
        if r.get("sends", 0) >= REBRAND_MAX_SENDS and time.time() - r.get("sent", 0) > REBRAND_RESEND_SECONDS:
            set_rebrand(profile, stage="failed")
            if r.get("mode") == "channel":
                channel_request_status(r.get("channel") or {}, "failed",
                                       f"Muse chưa gửi đủ bộ nhận diện sau {REBRAND_MAX_SENDS} lần nhờ")
            if r.get("mode") == "daily":
                rebrand_say(profile, f"❌ Kênh mới hằng ngày {html.escape(profile)} ({r['id']}): Muse chưa gửi đủ bộ "
                                     f"nhận diện sau {REBRAND_MAX_SENDS} lần nhờ. Bỏ qua đợt này.")
            elif r.get("old_flags") is not None:  # rebrand cu (truoc 2026-11-27) da tat Tu dong dang
                rebrand_say(profile, f"❌ Rebrand {html.escape(profile)} ({r['id']}): Muse chưa gửi đủ bộ nhận diện "
                                     f"sau {REBRAND_MAX_SENDS} lần nhờ. ⚠️ Tự động đăng vẫn đang TẮT: bấm nút dưới để "
                                     f"bật lại như trước, hoặc gõ lại /rebrand để thử lại.",
                            rebrand_restore_kb(profile))
            else:
                rebrand_say(profile, f"❌ Đổi nhận diện {html.escape(profile)} ({r['id']}): Muse chưa gửi đủ bộ nhận "
                                     f"diện sau {REBRAND_MAX_SENDS} lần nhờ. Kênh giữ nguyên; gõ lại /rebrand (hoặc "
                                     f"bấm Rebrand trong Bảng đăng bài) để thử lại.")
            continue
        due = not r.get("sent") or time.time() - r["sent"] > REBRAND_RESEND_SECONDS
        if due and profile not in rebrand_inflight and _idle(chat["key"]):
            rebrand_inflight.add(profile)
            put_job({"kind": "brandkit", "chat": chat, "team": chat.get("team")})


def run_brandkit(job):
    chat = job["chat"]
    profile = chat["profile"]
    try:
        r = rebrands().get(profile) or {}
        if r.get("stage") != "kit":
            return
        st = muse_sync.status(muse_sync.chat_browser(chat))
        if not muse_free(chat, st):
            return  # Muse dang lam: vong doi soat sau gui
        entry = muse_team.host_channels().get(profile) or {}
        daily = r.get("mode") == "daily"
        current = postkit_channel_lines(entry, ["fanpage", "youtube"] if daily else ["fanpage", "tiktok", "youtube"])
        if daily:
            current += daily_channel_lines(profile)
        one = (r.get("channel") or {}).get("label", "") if r.get("mode") == "channel" else ""
        text = brand_kit.prompt(r["id"], profile, r.get("note", ""), [one] if one else current, daily=daily,
                                trial=r.get("mode") in ("trial", "inplace"), channel=one)
        seen = set()
        ok, result = muse_sync.send(chat, text, seen=seen)
        logger.info(f"Rebrand {profile}: nho Muse lam bo nhan dien {r['id']}: {result}")
        if ok:
            set_rebrand(profile, sent=time.time(), sends=r.get("sends", 0) + 1)
            relay(chat, tg_target(chat["tg"]), seen)
            rebrand_say(profile, f"📨 Đã nhờ Muse {html.escape(profile)} làm bộ nhận diện kênh (lần {r.get('sends', 0) + 1}"
                                 f"). Có đủ chữ + 3 ảnh là bot tự tạo kênh.")
    finally:
        rebrand_inflight.discard(profile)


def brandkit_take_text(key, text):
    """Tin Muse co khoi BRANDKIT: ghi bo nhan dien cho lan rebrand dang cho cua profile."""
    if brand_kit.MARK not in (text or "").upper():
        return
    r = rebrands().get(key) or {}
    if r.get("stage") != "kit":
        return
    found = brand_kit.parse_reply(text)
    if not found:
        logger.warning(f"{key}: co BRANDKIT nhung JSON khong hop le (thieu ten / handle)")
        return
    kid, kit = found
    if kid and kid != r["id"]:
        logger.warning(f"{key}: BRANDKIT {kid} khong khop lan rebrand {r['id']}")
        return
    path = brand_kit.save_kit(rebrand_dir(key, r["id"]), r["id"], kit, key)
    logger.info(f"{key}: da ghi bo nhan dien {r['id']} -> {path}")
    rebrand_check(key)


def brandkit_take_image(key, name, data):
    r = rebrands().get(key) or {}
    if r.get("stage") != "kit":
        return
    slot = brand_kit.image_slot(name, r["id"])
    if not slot:
        m = re.search(r"(avatar|cover|banner)", name or "", re.I)  # Muse quen ma trong ten file
        slot = m.group(1).lower() if m else None
    if slot:
        path = brand_kit.save_image(rebrand_dir(key, r["id"]), slot, data, Path(name).suffix)
        logger.info(f"{key}: anh {slot} cua bo nhan dien {r['id']} -> {path}")
        rebrand_check(key)


def rebrand_check(profile):
    """Bo nhan dien du (chu + 3 anh) va da xoa xong TikTok -> chay rebrand.py. True neu da chuyen sang buoc apply."""
    with rebrand_lock:  # luong xoa TikTok va luong nhan anh cung goi: chi 1 luong chuyen sang apply
        return _rebrand_check(profile)


def _rebrand_check(profile):
    r = rebrands().get(profile) or {}
    if r.get("stage") != "kit" or not brand_kit.complete(rebrand_dir(profile, r["id"])):
        return False
    if r.get("wipe") == "running":
        if not r.get("kit_ready"):
            set_rebrand(profile, kit_ready=True)
            rebrand_say(profile, f"✅ Đã nhận đủ bộ nhận diện từ {html.escape(profile)}; chờ xoá xong video TikTok rồi "
                                 f"tạo kênh.")
        return False
    set_rebrand(profile, stage="apply")
    kit = brand_kit.load(rebrand_dir(profile, r["id"])) or {}
    if r.get("mode") == "channel":
        channel_request_status(r.get("channel") or {}, "apply", "đang áp bộ nhận diện vào kênh")
        rebrand_say(profile, f"✅ Bộ nhận diện <b>{html.escape(kit.get('name', ''))}</b>. Đang áp vào "
                             f"{html.escape((r.get('channel') or {}).get('label', ''))}... (5-20 phút)")
        spawn(run_rebrand_apply, profile)
        return True
    if r.get("mode") == "inplace":
        rebrand_say(profile, f"✅ Bộ nhận diện <b>{html.escape(kit.get('name', ''))}</b>. Đang sửa ngay trên các kênh "
                             f"(ảnh, tiểu sử, tên nếu đổi được)... (10-30 phút)")
        spawn(run_rebrand_apply, profile)
        return True
    rebrand_say(profile, f"✅ Bộ nhận diện <b>{html.escape(kit.get('name', ''))}</b> (YouTube "
                         f"{', '.join('@' + h for h in kit.get('handles', []))}). Đang tạo Trang Facebook + kênh "
                         + ("YouTube mới... (10-20 phút)" if r.get("mode") == "daily" else
                            "YouTube, sửa hồ sơ TikTok... (10-30 phút)"))
    spawn(run_rebrand_apply, profile)
    return True


def run_rebrand_apply(profile):
    r = rebrands().get(profile) or {}
    folder = rebrand_dir(profile, r["id"])
    daily = r.get("mode") == "daily"
    flags = auto_post_flags(profile) or (False, False, False)
    # Kenh hang ngay: profile da chon tu dang (TikTok / YouTube) ma KHONG chon Fanpage -> khong tao Trang Facebook
    # (vd Muse10). Chua tick gi (Muse1 dang qua Muse) thi van tao nhu cu.
    no_fb = daily and not flags[0] and any(flags[1:])
    one = r.get("channel") or {}
    if r.get("mode") in ("trial", "inplace"):  # sua kenh co san; Trang FB khong tick dang thi khong sua
        no_fb = not ((topic_trial_flags(profile) if r.get("mode") == "trial" else None) or flags)[0]
        extra = ["--in-place"] + (["--keep-name"] if r.get("keep_name") else [])
    elif r.get("mode") == "channel":  # 1 kenh: chi buoc cua nen tang do (Trang: dung Page ID)
        no_fb = False
        extra = (["--in-place", "--only", CHANNEL_STEP[one["platform"]]] + (["--keep-name"] if r.get("keep_name") else [])
                 + (["--page-id", one["key"]] if one["platform"] == "fanpage" else [])
                 + (["--yt-handle", one["key"]] if one["platform"] == "youtube" else []))
    else:
        extra = ["--daily"] if daily else []
    args = ["rebrand.py", "--profile", profile, "--kit-dir", str(folder)] + extra + (["--no-facebook"] if no_fb else [])
    if r.get("mode") in ("trial", "channel", "inplace"):
        with trial_browser_lock(profile):  # cho luot xoa bai cu dang chay xong
            code, out = social_run(args, 3 * 3600)
    else:
        code, out = social_run(args, 3 * 3600)
    m = re.findall(r"REBRAND_RESULT=(\{.*\})", out)
    try:
        res = json.loads(m[-1]) if m else {}
    except ValueError:
        res = {}
    steps, errors = res.get("steps") or {}, res.get("errors") or {}
    if code == -1:
        errors["rebrand"] = "quá 3 giờ chưa xong"
    elif not res:
        errors["rebrand"] = last_log_line(out) or f"mã thoát {code}"
    label = {"facebook": "Trang Facebook", "youtube": "Kênh YouTube", "tiktok": "TikTok", "page_id": "Page ID",
             "post_map": "Bảng đăng bài", "auto_post": "Tự động đăng", "rebrand": "rebrand.py"}
    title = "Kênh mới hằng ngày" if daily else f"Rebrand {one.get('label', '')} —" if one else "Rebrand"
    lines = [f"{'🎉' if not errors else '⚠️'} <b>{html.escape(title)} {html.escape(profile)}</b> ({r['id']}) "
             f"{'xong' if not errors else 'xong một phần'}:"]
    for k, v in steps.items():
        if k == "post_map" and isinstance(v, dict):
            v = " · ".join(x for x in (", ".join("FB " + str(p.get("id")) for p in v.get("fanpages") or []),
                                       f"TikTok @{v['tiktok']}" if v.get("tiktok") else "",
                                       f"YouTube @{v['youtube']}" if v.get("youtube") else "") if x)
        elif k == "auto_post" and isinstance(v, dict):
            v = "bật " + (", ".join(n for n, on in v.items() if on) or "—")
        lines.append(f"• {label.get(k, k)}: {html.escape(str(v))}")
    for k, v in errors.items():
        lines.append(f"• ❌ {label.get(k, k)}: {html.escape(str(v))}")
    if errors:
        lines.append(f"Chạy tiếp phần lỗi: <code>python social_post\\rebrand.py --profile {html.escape(profile)} "
                     f"--kit-dir \"{html.escape(str(folder))}\"{' --daily' if daily else ''}"
                     f"{html.escape(' ' + ' '.join(extra)) if one else ''}</code> (bước đã xong không làm lại).")
    set_rebrand(profile, stage="done" if not errors else "failed", result=res)
    kb = None
    if errors and r.get("mode") in (None, "rebrand") and not any(auto_post_flags(profile) or ()):
        lines.append("⚠️ <b>Tự động đăng vẫn đang TẮT</b> (rebrand chưa tới bước bật lại). Muse vẫn làm việc như cũ; "
                     "bấm nút dưới để bật lại như trước rebrand (đăng lên kênh hiện có trong Bảng đăng bài), hoặc làm "
                     "nốt phần lỗi rồi bật.")
        kb = rebrand_restore_kb(profile)
    if one and not errors:
        channel_tag_after_rebrand(one, res.get("channel_key") or one["key"])
    if one:
        channel_request_status(one, "done" if not errors else "failed",
                               "; ".join(f"{label.get(k, k)}: {v}" for k, v in (errors or steps).items())[:400])
    rebrand_say(profile, "\n".join(lines), kb)
    if not errors and not daily:
        forget_postkit_rule(profile)  # kenh moi: gui lai quy tac bo dang bai theo kenh moi


# ---------- Rebrand 1 kenh: nut "Rebrand" cua tung kenh trong Bang dang bai (FoxProfile) ----------
# FoxProfile ghi social_post/data/rebrand_requests/<nen tang>_<kenh>.json {"platform", "key", "holder", "note",
# "keep_name", "status": "queued"}. Bot nho Muse cua profile do lam bo nhan dien (start_rebrand mode "channel") ->
# rebrand.py --in-place --only <buoc> (Trang: --page-id). Tu 2026-11-27 chi doi nhan dien: khong xoa bai, khong tao kenh
# moi, kenh van dang. Ghi "status" (kit, apply, done, failed) + "message" vao chinh file do (FoxProfile hien trong bang).
CHANNEL_REQ_DIR = SOCIAL_DIR / "data" / "rebrand_requests"


def channel_tag_after_rebrand(one, key):
    """Rebrand 1 kenh xong: chu da cho chu de (yeu cau "topic") -> gan tag chu de do vao kenh (kenh van chua map lai
    route: chu tu map). Khong chu de (nhan dien chung nhat): khong gan tag."""
    try:
        req = json.loads((CHANNEL_REQ_DIR / one["request"]).read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError):
        return
    topic = str(req.get("topic") or "").strip()
    if not topic or not key:
        return
    try:
        profiles, _ = post_routes.load(post_routes.MAP_FILE)
        if (one["platform"], post_routes._norm(one["platform"], key)) not in post_routes.holders(profiles):
            logger.info(f"Rebrand {one.get('label')}: kenh {key} chua co trong Bang dang bai, chua gan tag {topic!r}")
            return
        post_routes.pin_topic(req.get("holder") or "", topic, topic, {one["platform"]: [key]})
        logger.info(f"Rebrand {one.get('label')}: gan tag chu de {topic!r} vao {one['platform']} {key}")
    except (OSError, ValueError) as e:
        logger.warning(f"Rebrand {one.get('label')}: khong gan duoc tag chu de: {e}")
CHANNEL_STEP = {"fanpage": "facebook", "tiktok": "tiktok", "youtube": "youtube"}
channel_rebrand_inflight = set()


def channel_requests():
    out = []
    for path in sorted(CHANNEL_REQ_DIR.glob("*.json")) if CHANNEL_REQ_DIR.is_dir() else []:
        try:
            req = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(req, dict) and req.get("platform") in CHANNEL_STEP and req.get("key") and req.get("holder"):
            out.append((path, req))
    return out


def channel_request_status(channel, status, message=""):
    """Ghi trang thai vao file yeu cau (channel: {"request": ten file, ...})."""
    path = CHANNEL_REQ_DIR / str(channel.get("request") or "")
    if not channel.get("request") or not path.is_file():
        return
    try:
        req = json.loads(path.read_text(encoding="utf-8"))
        req.update(status=status, message=message, updated=datetime.now().strftime("%Y-%m-%d %H:%M"))
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(req, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, ValueError) as e:
        logger.warning(f"Rebrand kenh: khong ghi duoc {path.name}: {e}")


def channel_label_of(req):
    if req["platform"] == "fanpage":
        page = next((pg for pg in (muse_team.host_channels().get(req["holder"]) or {}).get("fanpages") or []
                     if str(pg.get("id")) == str(req["key"])), {})
        return f"Trang Facebook \"{page.get('name') or req['key']}\""
    return f"{'YouTube' if req['platform'] == 'youtube' else 'TikTok'} @{req['key']}"


def profile_topic(profile):
    """(chat_id, thread) topic cua profile trong nhom (None, None neu chua gan)."""
    for c in mapped_chats():
        if c["profile"] == profile:
            chat_id, _, topic = c["tg"].partition("/")
            return int(chat_id), int(topic) if topic else None
    return None, None


def channel_say(profile, text):
    chat_id, thread = profile_topic(profile)
    try:
        if chat_id:
            bot.send_message(chat_id, text[:4000], parse_mode="HTML", message_thread_id=thread,
                             link_preview_options=types.LinkPreviewOptions(is_disabled=True))
            return
    except Exception as e:
        logger.warning(f"Rebrand kenh {profile}: khong gui duoc vao topic: {e}")
    general_send(text) or notify(text, "HTML")


def scan_channel_rebrands():
    """Goi tu vong doi soat: bat dau cac yeu cau moi (moi profile giu kenh 1 viec rebrand mot luc)."""
    for path, req in channel_requests():
        if req.get("status") != "queued":
            continue
        holder = req["holder"]
        if holder in channel_rebrand_inflight or (rebrands().get(holder) or {}).get("stage") in REBRAND_ACTIVE:
            continue
        if holder not in muse_sync.fox_profiles():
            channel_request_status({"request": path.name}, "failed", f"profile {holder} không còn trong FoxProfile")
            continue
        channel_rebrand_inflight.add(holder)
        channel_request_status({"request": path.name}, "kit", "chờ Muse làm bộ nhận diện")
        spawn(run_channel_rebrand, path.name, req)


def run_channel_rebrand(name, req):
    """2026-11-27: rebrand 1 kenh CHI doi nhan dien (ten, anh, tieu su) ngay tren kenh: khong xoa bai, khong tao kenh
    moi, kenh van o Bang dang bai va van dang binh thuong."""
    holder, platform, key = req["holder"], req["platform"], req["key"]
    label = channel_label_of(req)
    one = {"request": name, "platform": platform, "key": key, "label": label}
    try:
        chat_id, thread = profile_topic(holder)
        topic = str(req.get("topic") or "").strip()
        aim = (f"Chủ đề của kênh: {topic}. Tên, ảnh, tiểu sử xoay quanh đúng chủ đề này." if topic else
               "Chủ không chọn chủ đề: làm nhận diện hợp với loại video kênh đang / sẽ đăng.")
        note = (aim + " " + (req.get("note") or "")).strip()
        kid = start_rebrand(holder, note, chat_id, thread, mode="channel",
                            keep_name=bool(req.get("keep_name")), channel=one)
        channel_request_status(one, "kit", f"chờ Muse gửi bộ nhận diện ({kid})")
        channel_say(holder, f"🔁 <b>Đổi nhận diện {html.escape(label)}</b> ({html.escape(holder)}): bot sẽ nhờ Muse "
                            f"{html.escape(holder)} làm bộ nhận diện (mã {kid}) khi Muse rảnh, rồi sửa tên / ảnh / tiểu "
                            f"sử ngay trên kênh. Không xoá bài, không tạo kênh mới, kênh vẫn đăng bình thường.")
    except Exception as e:
        logger.exception(f"Rebrand kenh {label} loi")
        channel_request_status(one, "failed", str(e)[:400])
    finally:
        channel_rebrand_inflight.discard(holder)


# ---------- /kenhmoi: lich tao Trang Facebook + kenh YouTube moi cho moi profile ----------
# State chung "daily_channels": {"on", "next_at" (epoch), "note", "profiles" ([] = moi profile FoxProfile), "last"}.
# Den gio: moi profile (co topic, khong dang rebrand / tao kenh do) -> start_rebrand(mode="daily"): Muse lam bo nhan
# dien, rebrand.py --daily tao Trang + kenh (khong doi TikTok / Bang dang bai / Tu dong dang). Dot sau = dot nay + 24h30ph
# (gio chay tu dich 30 phut moi ngay). Bot tat qua lau: bo cac dot da lo, giu nhip 24h30ph tinh tu moc cu.
DAILY_INTERVAL = 24 * 3600 + 30 * 60
CHANNELS_DIR = SOCIAL_DIR / "data" / "channels"


def daily_cfg():
    return load_state().get("daily_channels") or {}


def set_daily(**kw):
    update_state(lambda s: s.setdefault("daily_channels", {}).update(kw))


def daily_channel_lines(profile, limit=30):
    """Cac kenh da tao theo lich cua profile (de Muse dat ten khac)."""
    rows = brand_kit.load_daily(CHANNELS_DIR, profile)[-limit:]
    return [r["name"] + (f" (YouTube @{r['handle']})" if r.get("handle") else "") for r in rows if r.get("name")]


def fmt_at(ts):
    return time.strftime("%H:%M %d/%m", time.localtime(ts))


def daily_next_slot(next_at, now):
    """Moc dau tien sau now theo nhip DAILY_INTERVAL tinh tu next_at."""
    while next_at <= now:
        next_at += DAILY_INTERVAL
    return next_at


def daily_first_at(hhmm):
    """Epoch cua lan toi gio HH:MM (hom nay neu chua qua, khong thi ngay mai); hhmm rong: ngay bay gio."""
    now = time.time()
    if not hhmm:
        return now
    h, mi = (int(x) for x in hhmm.split(":"))
    t = time.localtime(now)
    at = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, h, mi, 0, 0, 0, -1))
    return at if at > now else at + 24 * 3600


def scan_daily_channels(chats):
    """Goi tu vong doi soat: den gio thi bat dau 1 dot tao kenh cho moi profile, hen dot sau +24h30ph."""
    d = daily_cfg()
    now = time.time()
    if not d.get("on") or not d.get("next_at") or now < d["next_at"]:
        return
    nxt = daily_next_slot(d["next_at"], now)
    set_daily(next_at=nxt)
    start_daily_round(chats, d.get("note", ""), d.get("profiles") or [], nxt)


def start_daily_round(chats, note, only, nxt=None):
    by_profile = {c["profile"]: c for c in chats}
    try:
        names = muse_sync.fox_profiles()
    except Exception as e:
        logger.warning(f"Kenh moi hang ngay: khong doc duoc danh sach profile FoxProfile: {e}")
        names = list(by_profile)
    started, skipped = [], []
    for profile in only or names:
        if profile not in names:
            skipped.append(f"{profile}: không còn trong FoxProfile")
            continue
        chat = by_profile.get(profile)
        if not chat:
            skipped.append(f"{profile}: chưa có topic (gõ /gan) nên không nhờ Muse được")
            continue
        r = rebrands().get(profile) or {}
        if r.get("stage") in REBRAND_ACTIVE:
            skipped.append(f"{profile}: đang {'tạo kênh' if r.get('mode') == 'daily' else 'rebrand'} dở "
                           f"(mã {r.get('id')})")
            continue
        target = tg_target(chat["tg"])
        kid = start_rebrand(profile, note, target.chat.id, target.message_thread_id, mode="daily")
        started.append(f"{profile} ({kid})")
    now = time.time()
    set_daily(last={"at": now, "started": started, "skipped": skipped})
    lines = [f"🗓 <b>Đợt tạo kênh mới</b> {fmt_at(now)}: nhờ {len(started)} Muse làm bộ nhận diện, có đủ là bot tạo "
             f"Trang Facebook + kênh YouTube mới (báo trong topic từng profile)."]
    lines += [f"• {html.escape(x)}" for x in started]
    lines += [f"• ⏭ {html.escape(x)}" for x in skipped]
    if nxt:
        lines.append(f"Đợt sau: <b>{fmt_at(nxt)}</b> (+24h30ph).")
    logger.info(f"Kenh moi hang ngay: bat dau {started}, bo qua {skipped}, dot sau {fmt_at(nxt) if nxt else '-'}")
    notify("\n".join(lines), "HTML")
    return started, skipped


def daily_status_text():
    d = daily_cfg()
    lines = ["🗓 <b>Tạo kênh mới hằng ngày</b> (Trang Facebook + kênh YouTube, mỗi đợt cách nhau 24h30ph)",
             f"• Trạng thái: <b>{'BẬT' if d.get('on') else 'TẮT'}</b>"
             + (f", đợt sau <b>{fmt_at(d['next_at'])}</b>" if d.get("on") and d.get("next_at") else ""),
             f"• Profile: {html.escape(', '.join(d.get('profiles') or [])) or 'tất cả'}",
             f"• Định hướng: {html.escape(d.get('note') or '— (Muse tự chọn theo video đang làm)')}"]
    last = d.get("last")
    if last:
        lines.append(f"• Đợt gần nhất {fmt_at(last['at'])}: {len(last.get('started') or [])} profile"
                     + (f", bỏ qua {len(last['skipped'])}" if last.get("skipped") else ""))
    stage_vi = {"kit": "chờ Muse gửi bộ nhận diện", "apply": "đang tạo kênh", "done": "xong", "failed": "lỗi",
                "cancelled": "đã dừng"}
    for profile, r in sorted(rebrands().items()):
        if r.get("mode") != "daily":
            continue
        made = len(brand_kit.load_daily(CHANNELS_DIR, profile))
        lines.append(f"  - {html.escape(profile)}: {r.get('id')} {stage_vi.get(r.get('stage'), r.get('stage'))}"
                     f" · đã tạo {made} bộ kênh")
    lines.append("\nLệnh: <code>/kenhmoi bat [HH:MM]</code> · <code>/kenhmoi tat</code> · <code>/kenhmoi ngay</code> · "
                 "<code>/kenhmoi chon Muse8 Muse9</code> (hoặc <code>tatca</code>) · "
                 "<code>/kenhmoi huong định hướng</code> (<code>-</code> để xoá)")
    return "\n".join(lines)


def kenhmoi_command(m):
    arg = m.text.partition(" ")[2].strip()
    sub, _, rest = arg.partition(" ")
    sub, rest = sub.casefold(), rest.strip()
    reply = lambda text: bot.reply_to(m, text, parse_mode="HTML")  # noqa: E731
    if sub in ("bat", "bật", "on"):
        if rest and not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", rest):
            reply("Giờ dạng HH:MM, vd <code>/kenhmoi bat 08:00</code> (bỏ trống = chạy đợt đầu ngay).")
            return
        first = daily_first_at(rest)
        set_daily(on=True, next_at=first)
        reply(f"✅ Đã bật. Đợt đầu <b>{fmt_at(first)}</b>, sau đó mỗi 24h30ph "
              f"({fmt_at(first + DAILY_INTERVAL)}, {fmt_at(first + 2 * DAILY_INTERVAL)}, ...).")
    elif sub in ("tat", "tắt", "off"):
        set_daily(on=False)
        reply("⏸ Đã tắt lịch tạo kênh mới. Đợt đang chạy dở vẫn chạy nốt.")
    elif sub in ("ngay", "now"):
        d = daily_cfg()
        nxt = time.time() + DAILY_INTERVAL if d.get("on") else None
        if nxt:
            set_daily(next_at=nxt)  # nhip moi tinh tu bay gio
        started, _ = start_daily_round(mapped_chats(), d.get("note", ""), d.get("profiles") or [], nxt)
        reply(f"▶️ Đã bắt đầu 1 đợt cho {len(started)} profile (chi tiết gửi chat riêng)."
              + (f" Đợt sau {fmt_at(nxt)}." if nxt else " Lịch đang tắt: chỉ chạy đợt này."))
    elif sub in ("chon", "chọn"):
        if rest.casefold() in ("", "tatca", "tất cả", "all"):
            set_daily(profiles=[])
            reply("Áp dụng cho <b>tất cả</b> profile FoxProfile.")
            return
        all_names = muse_sync.fox_profiles()
        want = [x for x in re.split(r"[,\s]+", rest) if x]
        names = [next((p for p in all_names if p.casefold() == w.casefold()), None) for w in want]
        bad = [w for w, n in zip(want, names) if not n]
        if bad:
            reply(f"Không có profile: {html.escape(', '.join(bad))}. Các profile: {html.escape(', '.join(all_names))}")
            return
        set_daily(profiles=names)
        reply(f"Chỉ tạo kênh cho: <b>{html.escape(', '.join(names))}</b>.")
    elif sub in ("huong", "hướng"):
        set_daily(note="" if rest in ("", "-") else rest[:300])
        reply("Đã lưu định hướng." if rest not in ("", "-") else "Đã xoá định hướng (Muse tự chọn).")
    else:
        reply(daily_status_text())


# ---------- Thu chu de (topic_trial.py): moi Muse tu chon chu de, 5 video / ngay, cham sau 1 ngay ----------
# File dieu khien muse_telebot/topic_trials.json (profile nao dang thu, nguong); trang thai rieng topic_trials_state.json
# (khong theo doi: cac Muse thu chu de co the nam o nhom khac nhau). Lenh /thuchude: xem / bat / tat.
TRIAL_STATE_FILE = topic_trial.HERE / "topic_trials_state.json"
TRIAL_STATS_WAIT = 30 * 60
trial_lock = threading.RLock()
trial_inflight = set()  # "<profile>:<viec>" dang chay
TRIAL_WIPE_TRIES = 4
TRIAL_WIPE_RETRY_SECONDS = 10 * 60
TRIAL_WIPE_MAX_SECONDS = 3 * 3600  # xoa bai cu chan lam video toi da chung nay ke tu luc reset Muse
WIPE_ALL = ["fanpage", "youtube", "tiktok"]
# Xoa bai: 1 profile 1 luc. 2026-11-16 chay 6 profile cung luc -> trang tai cham, doc khong ra ten Trang, Page.goto het
# gio, evaluate loi: khong xoa duoc gi (khong xoa nham nho kiem tra danh tinh).
trial_wipe_sem = threading.Semaphore(1)
TRIAL_BRAND_RETRIES = 2
_trial_browser_locks = {}
_trial_browser_guard = threading.Lock()


def trial_browser_lock(profile):
    """Xoa bai cu va sua kenh (rebrand.py) cua cung 1 profile khong bao gio chay chong: 2026-11-17 Muse3 chay ca hai
    cung luc -> trinh duyet sap ("Connection closed while reading from the driver"), ca hai deu loi."""
    with _trial_browser_guard:
        return _trial_browser_locks.setdefault(profile, threading.Lock())


def trial_states():
    try:
        return json.loads(TRIAL_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _trial_write(data):
    tmp = TRIAL_STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, TRIAL_STATE_FILE)


def trial_update(profile, fn):
    """fn(ban ghi) sua tai cho; tra ve ket qua fn."""
    with trial_lock:
        data = trial_states()
        rec = data.get(profile)
        if rec is None:
            return None
        out = fn(rec)
        _trial_write(data)
        return out


def trial_put(profile, rec):
    with trial_lock:
        data = trial_states()
        data[profile] = rec
        _trial_write(data)


def trial_log(profile, text):
    """Ghi nhat ky ngan trong ban ghi + bao vao topic cua Muse (HTML)."""
    stamp = datetime.now().strftime("%m-%d %H:%M")

    def add(r):
        r["log"] = (r.get("log") or [])[-59:] + [f"{stamp} {plain(text)[:300]}"]
    trial_update(profile, add)
    logger.info(f"Thu chu de {profile}: {plain(text)[:300]}")
    with muse_team.in_team(team_of_profile(profile)):
        if topics().get(profile):
            topic_send(profile, f"🧪 {text}")
        else:
            general_send(f"🧪 <b>{html.escape(profile)}</b>: {text}")


def topic_trial_flags(profile):
    """Tick Tu dong dang (fanpage, tiktok, youtube) truoc khi thu chu de tat di; None neu khong thu."""
    flags = (trial_states().get(profile) or {}).get("flags")
    return tuple(bool(x) for x in flags) if flags else None


def trial_active(profile):
    rec = trial_states().get(profile)
    return bool(rec) and rec.get("stage") != "stopped" and profile in topic_trial.load_control()["profiles"]


def trial_reviews(profile):
    return load_state(team_of_profile(profile)).get("post_reviews") or {}


def trial_followers(profile):
    """Follower moi nen tang tu lan thu so lieu gan nhat (data/stats/<profile>.jsonl)."""
    try:
        last = stats_report.stats_path(profile).read_text(encoding="utf-8").strip().splitlines()[-1]
        return topic_trial.followers_of(json.loads(last))
    except (OSError, ValueError, IndexError):
        return {}


def trial_events():
    try:
        lines = (SOCIAL_DIR / "data" / "auto_post_events.jsonl").read_text(encoding="utf-8").splitlines()[-3000:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def trial_park_queue(profile, why):
    """Video con trong hang doi dang cua profile (chua dang) -> <hang doi>/<why>_<luc>/ (AutoPost bo qua thu muc con)."""
    folder = SOCIAL_QUEUE_DIR / profile
    if not folder.is_dir():
        return 0
    files = [f for f in folder.iterdir() if f.is_file()]
    if not files:
        return 0
    dest = folder / f"{why}_{datetime.now():%Y%m%d-%H%M}"
    dest.mkdir(exist_ok=True)
    moved = 0
    for f in files:
        try:
            shutil.move(str(f), str(dest / f.name))
            moved += f.suffix.lower() in REVIEW_VIDEO_EXT
        except OSError as e:
            logger.warning(f"Thu chu de {profile}: khong chuyen duoc {f.name}: {e}")
    return moved


def trial_set_post_map(profile, per_day):
    """Bang dang bai: moi kenh dang duoc it nhat per_day bai / ngay."""
    try:
        current = fox_api("GET", "/settings/post-map").get("profiles") or {}
        entry = current.get(profile)
        if entry and 0 < int(entry.get("max_per_day") or 0) < per_day:
            entry["max_per_day"] = per_day
            fox_api("PUT", "/settings/post-map", json={"profiles": current})
            logger.info(f"Thu chu de {profile}: Bang dang bai max_per_day -> {per_day}")
    except Exception as e:
        logger.warning(f"Thu chu de {profile}: chua sua duoc Bang dang bai: {e}")


def trial_flags(profile, on):
    """Bat (lai dung cac tick truoc khi thu) / tat Tu dong dang cua profile."""
    rec = trial_states().get(profile) or {}
    flags = rec.get("flags") or [True, True, True]
    body = dict(zip(("auto_post_fanpage", "auto_post_tiktok", "auto_post_youtube"), [bool(x) and on for x in flags]))
    try:
        fox_api("PATCH", f"/profiles/{profile}", json=body)
        return True
    except Exception as e:
        logger.warning(f"Thu chu de {profile}: chua {'bat' if on else 'tat'} duoc Tu dong dang: {e}")
        return False


# --- setup: reset Muse (+ xoa bai cu lan dau) ---

def trial_start_setup(profile, rec, cfg):
    trial_inflight.add(f"{profile}:setup")
    if rec.get("flags") is None:
        flags = auto_post_flags(profile)
        trial_update(profile, lambda r: r.__setitem__("flags", list(flags) if flags else [True, True, True]))
    trial_flags(profile, False)
    parked = trial_park_queue(profile, "truoc_thu_chu_de" if rec.get("first") else "bo_chu_de")
    trial_log(profile, f"Bắt đầu {'thử chủ đề' if rec.get('first') else 'đổi chủ đề'} (vòng {rec['cycle']}): tạm tắt "
                       f"Tự động đăng" + (f", cất {parked} video chưa đăng khỏi hàng đợi" if parked else "")
              + ", reset Muse" + (", xoá hết bài cũ trên các kênh" if rec.get("wipe") else "") + ".")
    put_job({"kind": "trial_reset", "profile": profile, "key": profile})


def run_trial_reset(job):
    profile = job["profile"]
    try:
        try:
            ok, result = muse_sync.reset_muse(profile)
        except Exception as e:
            ok, result = False, f"lỗi {type(e).__name__}: {e}"
        if not ok:
            def fail(r):
                r["reset_fails"] = r.get("reset_fails", 0) + 1
                r["retry_at"] = time.time() + 15 * 60
                return r["reset_fails"]
            n = trial_update(profile, fail)
            trial_log(profile, f"⚠️ Chưa reset được Muse (lần {n}): {html.escape(str(result))}. Thử lại sau 15 phút.")
            trial_inflight.discard(f"{profile}:setup")
            return
        with stalled_lock:
            stalled.pop(profile, None)
        with muse_team.in_team(team_of_profile(profile)):
            new, note = reset_topic(profile)
            if new:
                name_agent(profile, new, only_default=False)
        def after(r):
            r.update(reset_fails=0, reset_at=time.time(), stage="topic", topic_code="", topic_sends=0, topic_sent=0)
            if r.pop("wipe", False):  # lan dau: xoa bai cu chay nen (lan luot tung profile), brand / dang cho xoa xong
                r.update(wipe_todo=list(WIPE_ALL), wipe_tries=0, wipe_retry_at=0)
        trial_update(profile, after)
        trial_log(profile, f"✅ Đã reset Muse. {html.escape(note or '')}")
        trial_inflight.discard(f"{profile}:setup")
    except Exception:
        logger.exception(f"Thu chu de {profile}: loi reset")
        trial_inflight.discard(f"{profile}:setup")


def trial_wipe_pending(profile, platforms=("youtube", "tiktok")):
    """Con nen tang (trong platforms) chua xoa xong bai cu va chua het luot thu: dang video phai cho (xoa sau se xoa
    luon video moi). Facebook xoa voi --keep-today (ngay bat dau thu khong co bai cu nao dang trong ngay) nen khong
    chan gi: bai anh dai dien / bia moi va bai moi deu duoc giu."""
    rec = trial_states().get(profile) or {}
    return bool(set(rec.get("wipe_todo") or []) & set(platforms)) and rec.get("wipe_tries", 0) < TRIAL_WIPE_TRIES


def trial_wipe(profile):
    key = f"{profile}:wipe"
    try:
        with trial_wipe_sem, trial_browser_lock(profile):
            todo = (trial_states().get(profile) or {}).get("wipe_todo") or []
            if not todo:
                return
            code, out = social_run(["wipe_posts.py", "--profile", profile, "--platforms", ",".join(todo),
                                    "--keep-today"], 5 * 3600)
        found = re.findall(r"WIPE_RESULT=(\{.*\})", out)
        res = json.loads(found[-1]) if found else {}
        failed = [p for p in todo if (res.get(p) or {}).get("status") not in ("ok", "no_target")]
        parts = []
        for p in todo:
            r = res.get(p) or {}
            parts.append(f"{WIPE_SITES[p]}: " + (f"xoá {r.get('deleted', 0)} bài" if r.get("status") == "ok"
                                                 else "không có kênh" if r.get("status") == "no_target"
                                                 else f"⚠️ {(r.get('message') or r.get('status') or f'mã {code}')[:160]}"))

        def upd(r):
            r["wipe_tries"] = r.get("wipe_tries", 0) + 1
            r["wipe_todo"] = failed
            r["wipe_retry_at"] = time.time() + TRIAL_WIPE_RETRY_SECONDS
            r.setdefault("wipe_results", []).append({"at": time.time(), "res": res})
            return r["wipe_tries"]
        n = trial_update(profile, upd)
        tail = ""
        if failed and n >= TRIAL_WIPE_TRIES:
            tail = (f"\n⚠️ Đã thử {n} lần, bỏ qua phần còn lại ({', '.join(WIPE_SITES[p] for p in failed)}): xoá "
                    f"tay bằng /xoabai {profile}. Bot làm tiếp các bước sau.")
        elif failed:
            tail = f"\nThử lại phần lỗi sau {TRIAL_WIPE_RETRY_SECONDS // 60} phút (lần {n + 1}/{TRIAL_WIPE_TRIES})."
        trial_log(profile, "🗑 Xoá bài cũ: " + html.escape("; ".join(parts)) + tail)
    except Exception:
        logger.exception(f"Thu chu de {profile}: loi xoa bai")
        trial_update(profile, lambda r: r.update(wipe_tries=r.get("wipe_tries", 0) + 1,
                                                 wipe_retry_at=time.time() + TRIAL_WIPE_RETRY_SECONDS))
    finally:
        trial_inflight.discard(key)


# --- gui tin cho Muse (hang doi profile) ---

def trial_send_job(chat, profile, what, text):
    trial_inflight.add(f"{profile}:send")
    put_job({"kind": "trial_send", "chat": chat, "profile": profile, "what": what, "text": text,
             "team": chat.get("team")})


def run_trial_send(job):
    chat, profile, what = job["chat"], job["profile"], job["what"]
    try:
        st = muse_sync.status(muse_sync.chat_browser(chat))
        if not muse_free(chat, st):
            return
        seen = set()
        char_files = profile_character_files(profile) if what == "video" else []
        send_kw = {"seen": seen, **({"files": char_files} if char_files else {})}
        ok, result = muse_sync.send(chat, job["text"], **send_kw)
        logger.info(f"Thu chu de {profile}: gui {what}: {result}")
        if not ok:
            return
        relay(chat, tg_target(chat["tg"]), seen)
        now = time.time()
        if what == "topic":
            trial_update(profile, lambda r: r.update(topic_sent=now, topic_sends=r.get("topic_sends", 0) + 1))
        elif what in ("video", "nudge"):
            def upd(r):
                b = topic_trial.current_batch(r)
                if what == "video":
                    b.update(asked=b["asked"] + 1, ask_at=now, nudges=0)
                else:
                    b["nudges"] = b.get("nudges", 0) + 1
            trial_update(profile, upd)
    finally:
        trial_inflight.discard(f"{profile}:send")


def trial_take_text(key, text):
    """Tin Muse co khoi CHUDE: ghi chu de Muse chon."""
    if topic_trial.MARK not in (text or "").upper():
        return
    rec = trial_states().get(key)
    if not rec or rec.get("stage") != "topic" or not rec.get("topic_code"):
        return
    topic = topic_trial.parse_topic(text, rec["topic_code"])
    if not topic:
        logger.warning(f"{key}: co {topic_trial.MARK} nhung khong doc duoc JSON chu de")
        return

    def upd(r):
        r["topic"] = topic
        r["topic_no"] = r.get("topic_no", 0) + 1
        r["stage"] = "brand"
        r["brand_kid"] = ""
        r.setdefault("history", []).append({"no": r["topic_no"], "topic": topic["topic"], "start": time.time(),
                                            "batches": [], "verdict": None})
    trial_update(key, upd)
    ideas = "".join(f"\n• {html.escape(i)}" for i in topic.get("ideas", [])[:5])
    trial_log(key, f"🎯 Chủ đề: <b>{html.escape(topic['topic'])}</b> — {html.escape(topic.get('why', ''))}{ideas}")


# --- tu duyet (thay the duyet) ---

def trial_approve(rid, rec, video):
    """Video cua profile dang thu chu de, bo dang bai du: QC bang ffmpeg roi tu duyet, loi thi nho Muse lam lai."""
    profile = video.parent.name
    label = rec.get("name") or video.name
    # 2026-11-18: sau su co mat state, Muse gui lai ban "-v2" (render lai, khac ma bam) cua video da dang / dang cho
    # -> 13 video trung lot vao hang doi. Trung ten chuan hoa voi video da duyet / da dang cua profile thi bo, khong dang.
    key = topic_trial.norm_name(video.name)
    seen = {topic_trial.norm_name(e.get("file") or "") for e in trial_events()
            if e.get("profile") == profile and e.get("result") == "done"}
    seen |= {topic_trial.norm_name(f.name) for f in video.parent.glob("*.mp4") if f != video}
    seen |= set((trial_states().get(profile) or {}).get("names") or [])
    if key and key in seen:
        folder = video.parent / "trung_ten"
        folder.mkdir(exist_ok=True)
        for f in (video, *post_kit.side_files(video)):
            try:
                shutil.move(str(f), str(folder / f.name))
            except OSError as e:
                logger.warning(f"{profile}: khong chuyen duoc {f.name} sang trung_ten: {e}")
        review_set(rid, status="bo", decided="trung_ten")
        trial_log(profile, f"🚫 Bỏ <b>{html.escape(label)}</b>: trùng video đã duyệt / đã đăng ({html.escape(key)}), "
                           f"không đăng lại.")
        return
    hashes = set((trial_states().get(profile) or {}).get("hashes") or [])
    hard, line, digest = video_sample.check(video, {"shape": "dọc"}, old_hashes=hashes)
    if hard:
        folder = video.parent / "lam_lai"
        folder.mkdir(exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        for f in (video, *post_kit.side_files(video)):
            try:
                shutil.move(str(f), str(folder / f"{stamp}_{f.name}"))
            except OSError as e:
                logger.warning(f"{profile}: khong chuyen duoc {f.name} sang lam_lai: {e}")
        review_set(rid, status="lam_lai", decided="qc")
        chat = review_chat(rec)
        why = "; ".join(hard)
        if chat:
            put_job({"kind": "ask", "chat": chat, "target": tg_target(chat["tg"]),
                     "text": f"Bot kiểm tra video \"{label}\" và trả lại: {why}. Hãy làm lại video này (bản mới, đúng "
                             f"9:16, có tiếng, không khung trống đen / trắng, khác file cũ) rồi gửi link mới đúng dạng "
                             f"VIDEO: <tên>.mp4 - <link>." + redo_name_hint(label)})
        trial_log(profile, f"↩️ Trả lại <b>{html.escape(label)}</b>: {html.escape(why)} ({html.escape(line)})")
        return
    post_kit.review_path(video).unlink(missing_ok=True)
    review_set(rid, status="duyet", decided="trial")
    trial_update(profile, lambda r: r.update(hashes=(r.get("hashes") or [])[-200:] + [digest],
                                             names=(r.get("names") or [])[-300:] + [key]))
    trial_log(profile, f"✅ Tự duyệt <b>{html.escape(label)}</b> ({html.escape(line)}): AutoPost đăng theo lịch.")


# --- cham lo ---

def trial_evaluate(profile, batch_no):
    try:
        if not stats_lock.acquire(timeout=TRIAL_STATS_WAIT):
            return
        try:
            snap, err = stats_collect(profile)
        finally:
            stats_lock.release()
        if not snap:
            trial_log(profile, f"⚠️ Chưa thu được số liệu để chấm lô {batch_no}: {html.escape(err)}. Thử lại sau 1 giờ.")
            trial_update(profile, lambda r: [b.__setitem__("eval_retry", time.time() + 3600)
                                             for b in r["batches"] if b["no"] == batch_no])
            return
        cfg = topic_trial.load_control()
        rec = trial_states().get(profile) or {}
        batch = next(b for b in rec["batches"] if b["no"] == batch_no)
        caps = topic_trial.posted_captions(trial_events(), profile, batch.get("files") or [])
        res = topic_trial.score(batch, snap, cfg["min_views"], caps)
        topic = next((h["topic"] for h in rec.get("history") or [] if h["no"] == batch["topic_no"]), "?")
        current = batch["topic_no"] == rec.get("topic_no")

        def upd(r):
            for b in r["batches"]:
                if b["no"] == batch_no:
                    b["result"] = res
            for h in r.get("history") or []:
                if h["no"] == batch["topic_no"]:
                    h["batches"].append({"no": batch_no, **{k: res[k] for k in ("views", "gained", "passed")}})
                    if not res["passed"] and h.get("verdict") is None:
                        h.update(verdict="fail", end=time.time())
            if not res["passed"] and current and r.get("stage") == "make":
                r.update(stage="setup", cycle=r.get("cycle", 1) + 1, first=False, wipe=False, topic=None,
                         topic_code="", brand_kid="", keep_name=bool(r.get("brand_name")))
        trial_update(profile, upd)
        text = topic_trial.verdict_text(profile, topic, res, cfg["min_views"])
        trial_log(profile, f"📊 Chấm lô {batch_no}:\n" + html.escape(text))
        with muse_team.in_team(team_of_profile(profile)):
            general_send(f"🧪 <b>Thử chủ đề — chấm lô {batch_no}</b>\n" + html.escape(text))
    except Exception:
        logger.exception(f"Thu chu de {profile}: loi cham lo {batch_no}")
    finally:
        trial_inflight.discard(f"{profile}:eval")


# --- vong doi soat ---

TRIAL_RESTART_HOURS = (3, 6)  # khoi dong lai trinh duyet moi ngay 1 lan trong khung gio nay, luc Muse ranh


def trial_restart_browser(profile):
    """2026-11-17: ~90 trinh duyet chay tu hom truoc giu 21 GB commit -> bot MemoryError, vong doi soat chet. Moi ngay
    khoi dong lai trinh duyet Muse thu chu de 1 lan (luc Muse ranh) de tra bo nho."""
    try:
        with trial_browser_lock(profile), muse_sync.lock_for(profile):
            muse_sync.restart_profile(profile, "khoi dong lai hang ngay (thu chu de)")
    except Exception as e:
        logger.warning(f"Thu chu de {profile}: khoi dong lai trinh duyet loi: {type(e).__name__}: {e}")
    finally:
        trial_update(profile, lambda r: r.__setitem__("browser_restart_at", time.time()))
        trial_inflight.discard(f"{profile}:restart")


def trial_tick_profile(profile, rec, cfg, chat):
    now = time.time()
    stage = rec.get("stage")
    if stage == "setup":
        if f"{profile}:setup" not in trial_inflight and now >= rec.get("retry_at", 0):
            trial_start_setup(profile, rec, cfg)
        return
    if (rec.get("wipe_todo") and f"{profile}:wipe" not in trial_inflight
            and (topic_trial.current_batch(rec) or now - rec.get("reset_at", now) > TRIAL_WIPE_MAX_SECONDS)):
        # 2026-11-17: xoa bai cu loi ca dem (nut YouTube doi, TikTok Studio khong doc so bai) -> chan lam video 9 tiep.
        # Bo xoa sau TRIAL_WIPE_MAX_SECONDS; da mo lo thi khong bao gio xoa nua (YouTube / TikTok xoa luon video moi).
        left = rec["wipe_todo"]
        trial_update(profile, lambda r: r.update(wipe_todo=[], wipe_skipped=left))
        trial_log(profile, f"⏭ Bỏ xoá bài cũ còn lại ({', '.join(WIPE_SITES[p] for p in left)}) để không chặn làm "
                           f"video; xoá tay bằng /xoabai {profile} khi rảnh.")
        rec = trial_states()[profile]
    rb = rebrands().get(profile) or {}
    muse_working = rb.get("stage") == "kit" and not brand_kit.complete(rebrand_dir(profile, rb["id"]))
    # Muse dang lam (vd ve bo nhan dien) tren cung trinh duyet: lenh cua wipe_posts roi nham tab (2026-11-16 Muse2:
    # Thu vien noi dung trang, evaluate loi) -> chi xoa khi Muse ranh
    if (rec.get("wipe_todo") and rec.get("wipe_tries", 0) < TRIAL_WIPE_TRIES and f"{profile}:wipe" not in trial_inflight
            and now >= rec.get("wipe_retry_at", 0) and not muse_working and f"{profile}:send" not in trial_inflight):
        trial_inflight.add(f"{profile}:wipe")
        spawn(trial_wipe, profile)
    if chat and (f"{profile}:send" in trial_inflight or not _idle(chat["key"])):
        chat = None  # luot nay khong gui tin cho Muse duoc
    if (chat and TRIAL_RESTART_HOURS[0] <= datetime.now().hour < TRIAL_RESTART_HOURS[1]
            and now - rec.get("browser_restart_at", 0) > 20 * 3600
            and not any(k.startswith(f"{profile}:") for k in trial_inflight)):
        trial_inflight.add(f"{profile}:restart")
        spawn(trial_restart_browser, profile)
        return
    entry = muse_team.host_channels().get(profile) or {}
    if stage == "topic":
        if not chat:
            return
        wait = topic_trial.TOPIC_RESEND_SECONDS * (4 if rec.get("topic_sends", 0) >= topic_trial.TOPIC_MAX_SENDS else 1)
        if rec.get("topic_code") and now - rec.get("topic_sent", 0) < wait:
            return
        if rec.get("topic_sends", 0) == topic_trial.TOPIC_MAX_SENDS and not rec.get("topic_warned"):
            trial_update(profile, lambda r: r.__setitem__("topic_warned", True))
            trial_log(profile, f"⚠️ Đã nhờ {topic_trial.TOPIC_MAX_SENDS} lần mà Muse chưa chọn chủ đề; bot nhờ lại mỗi 2 giờ.")
        code = rec.get("topic_code") or topic_trial.new_code()
        if not rec.get("topic_code"):
            trial_update(profile, lambda r: r.__setitem__("topic_code", code))
        others = {p: (r.get("topic") or {}).get("topic") for p, r in trial_states().items()
                  if p != profile and (r.get("topic") or {}).get("topic")}
        text = topic_trial.topic_prompt(code, profile, postkit_channel_lines(entry, ["fanpage", "tiktok", "youtube"]),
                                        topic_trial.tried_topics(rec), others, rec.get("brand_name", ""),
                                        cfg["videos_per_day"], cfg["min_views"])
        trial_send_job(chat, profile, "topic", text)
        return
    if stage == "brand":
        if not cfg.get("rebrand"):
            trial_update(profile, lambda r: r.__setitem__("stage", "make"))
            return
        r = rebrands().get(profile) or {}
        if not rec.get("brand_kid"):
            if r.get("stage") in REBRAND_ACTIVE:
                return  # rebrand khac dang chay
            with muse_team.in_team(team_of_profile(profile)):
                gid, tid = group_id(), topics().get(profile)
            taken = []  # ten kenh cac Muse khac: da chot + bo nhan dien dang lam
            for p, x in trial_states().items():
                if p == profile:
                    continue
                taken.append(x.get("brand_name") or "")
                if x.get("brand_kid"):
                    taken.append((brand_kit.load(rebrand_dir(p, x["brand_kid"])) or {}).get("name", ""))
            kid = start_rebrand(profile, topic_trial.brand_note(rec["topic"], rec.get("brand_name", ""), taken), gid,
                                tid, mode="trial", keep_name=bool(rec.get("keep_name")))
            trial_update(profile, lambda x: x.__setitem__("brand_kid", kid))
            return
        if (r.get("id") == rec["brand_kid"] and r.get("stage") == "failed" and brand_kit.complete(
                rebrand_dir(profile, rec["brand_kid"])) and rec.get("brand_retries", 0) < TRIAL_BRAND_RETRIES):
            n = rec.get("brand_retries", 0) + 1  # loi tam (trinh duyet sap, trang tai cham): ap lai bo da co
            trial_update(profile, lambda x: x.__setitem__("brand_retries", n))
            errs = "; ".join(f"{k}: {v}" for k, v in ((r.get("result") or {}).get("errors") or {}).items())
            trial_log(profile, f"🎨 Sửa kênh lỗi ({html.escape(errs[:300])}): thử lại lần {n}/{TRIAL_BRAND_RETRIES}.")
            set_rebrand(profile, stage="kit")
            return
        if r.get("id") == rec["brand_kid"] and r.get("stage") in ("done", "failed", "cancelled"):
            kit = brand_kit.load(rebrand_dir(profile, rec["brand_kid"])) or {}
            name = rec.get("brand_name") or (kit.get("name") if r.get("stage") == "done" else "")
            trial_update(profile, lambda x: x.update(stage="make", brand_name=name or x.get("brand_name", "")))
            trial_log(profile, f"🎨 Nhận diện kênh: {html.escape(r['stage'])}"
                               + (f" — tên chung <b>{html.escape(name)}</b>" if name else "") + ". Bắt đầu làm video.")
        return
    if stage != "make":
        return
    per_day = cfg["videos_per_day"]
    batch = topic_trial.current_batch(rec)
    if not batch and trial_wipe_pending(profile):
        return  # chua xoa xong bai cu: chua dang gi (xoa sau se xoa luon bai moi)
    reviews = trial_reviews(profile)
    # Lo du video thi mo lo cho ngay tiep theo, toi da cfg["days_ahead"] ngay truoc (0 = chi lam trong ngay)
    if not batch or batch["topic_no"] != rec.get("topic_no") or (
            len(topic_trial.delivered(reviews, profile, batch["start"])) >= topic_trial.batch_target(batch, per_day)
            and topic_trial.may_open_ahead(rec, cfg["days_ahead"], now)):
        day = topic_trial.next_batch_day(rec, now) if batch and batch["topic_no"] == rec.get("topic_no")             else topic_trial.today(now)
        trial_set_post_map(profile, per_day)
        trial_flags(profile, True)
        followers = trial_followers(profile)
        trial_update(profile, lambda r: topic_trial.open_batch(r, r.get("topic_no", 0), followers, now, day, per_day))
        trial_log(profile, f"📦 Mở lô video mới cho ngày {day[8:10]}/{day[5:7]} ({per_day} video, chủ đề "
                           f"<b>{html.escape(rec['topic']['topic'])}</b>).")
        return
    per_day = topic_trial.batch_target(batch, per_day)
    got = topic_trial.delivered(reviews, profile, batch["start"])
    names = [Path(x.get("dest") or x.get("name") or "").name for x in got]
    if names != batch.get("files"):
        trial_update(profile, lambda r: topic_trial.current_batch(r).__setitem__("files", names))
    if not chat:
        return
    act = topic_trial.next_action(batch, len(got), per_day, True, now)  # Muse ranh: run_trial_send kiem tra lai
    if act == "ask":
        ideas = rec["topic"].get("ideas") or []
        done_titles = [x.get("name", "") for b in rec.get("batches") or [] if b["topic_no"] == batch["topic_no"]
                       for x in topic_trial.delivered(reviews, profile, b["start"])]
        # 2026-11-18: state bot mat (BSOD) -> post_reviews cu mat, Muse4 vua reset lam lai y video 1 da dang. Lay ca
        # ten file da ghi trong cac lo (topic_trials_state con nguyen) de Muse khong lap y.
        for b in rec.get("batches") or []:
            if b["topic_no"] == batch["topic_no"]:
                done_titles += [re.sub(r"^duyet\d+_", "", f) for f in (b.get("files") or []) + (b.get("dropped_dup") or [])]
        done_titles = list(dict.fromkeys(t for t in done_titles if t))
        idea = ideas[len(done_titles) % len(ideas)] if ideas else ""
        char_rec = profile_character(profile)
        char_files = profile_character_files(profile)
        trial_send_job(chat, profile, "video", topic_trial.video_prompt(profile, rec["topic"], len(got) + 1, per_day,
                                                                        done_titles, idea, batch["day"],
                                                                        character=char_rec, has_char_files=bool(char_files)))
    elif act == "nudge":
        trial_send_job(chat, profile, "nudge", topic_trial.nudge_prompt(len(got) + 1, per_day, rec["topic"]))
    elif act == "skip":
        def skip(r):
            b = topic_trial.current_batch(r)
            b.update(skipped=b.get("skipped", 0) + 1, nudges=0)
        trial_update(profile, skip)
        trial_log(profile, f"⏭ Video {len(got) + 1}/{per_day} chờ quá {topic_trial.VIDEO_GIVEUP_SECONDS // 3600} giờ: "
                           f"bỏ qua, nhờ video tiếp.")


def trial_eval_tick(profile, rec, cfg):
    now = time.time()
    events = None
    for b in rec.get("batches") or []:
        if b.get("result") or not b.get("files") or f"{profile}:eval" in trial_inflight:
            continue
        events = events if events is not None else trial_events()
        posted = topic_trial.posted_times(events, profile, b["files"])
        due = topic_trial.eval_due_at(b, posted, topic_trial.batch_target(b, cfg["videos_per_day"]),
                                      cfg["eval_hours"])
        no = b["no"]
        if due and abs(due - b.get("eval_at", 0)) > 60:
            trial_update(profile, lambda r: [x.__setitem__("eval_at", due) for x in r["batches"] if x["no"] == no])
        if not due:
            if now - b["start"] > topic_trial.EVAL_CAP_HOURS * 3600 and not b.get("no_post_warned"):
                trial_update(profile, lambda r: [x.__setitem__("no_post_warned", True) for x in r["batches"]
                                                 if x["no"] == no])
                trial_log(profile, f"⚠️ Lô {no} sau {topic_trial.EVAL_CAP_HOURS} giờ chưa đăng được bài nào: "
                                   f"kiểm tra AutoPost (/dang).")
            continue
        if now >= due and now >= b.get("eval_retry", 0):
            trial_inflight.add(f"{profile}:eval")
            spawn(trial_evaluate, profile, no)
            return


def scan_topic_trials(chats):
    cfg = topic_trial.load_control()
    states = trial_states()
    by_profile = {c["profile"]: c for c in chats}
    for profile in cfg["profiles"]:
        if profile not in states or states[profile].get("stage") == "stopped":
            trial_put(profile, topic_trial.new_record(profile, cfg))
            states = trial_states()
        try:
            trial_eval_tick(profile, states[profile], cfg)
            trial_tick_profile(profile, trial_states()[profile], cfg, by_profile.get(profile))
        except Exception:
            logger.exception(f"Thu chu de {profile}: loi vong doi soat")
    for profile, rec in states.items():  # bo khoi danh sach: dung thu (giu kenh, khong reset)
        if profile not in cfg["profiles"] and rec.get("stage") != "stopped":
            trial_update(profile, lambda r: r.__setitem__("stage", "stopped"))
            trial_log(profile, "⏹ Dừng thử chủ đề (bỏ khỏi danh sách). Kênh và Tự động đăng giữ nguyên.")


# ---------- Ke hoach kenh (channel_plan.py, 2026-11-27): Muse doc lap tu de xuat kenh / chu de, chu duyet, bot theo
# doi tien do tung kenh trong ngay. File dieu khien muse_telebot/channel_plans.json, trang thai channel_plans_state.json
# (khong theo doi). Lenh /kehoach: xem / de xuat lai / tam dung; /tiendo khi doi khong co chi huy cung hien bang nay.
PLAN_DATA = "kplan:"  # + "ok:<profile>" / "redo:<profile>" / "rb:<profile>:<so>" / "rbno:<profile>:<so>"
plan_lock = threading.RLock()
plan_inflight = set()  # "<profile>:<viec>" dang chay
PLAN_REPORT_KEY = "report_day"


def plan_states():
    try:
        data = json.loads(channel_plan.STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _plan_write(data):
    tmp = channel_plan.STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, channel_plan.STATE_FILE)


def plan_update(profile, fn):
    """fn(ban ghi) sua tai cho; tra ve ket qua fn (None neu chua co ban ghi)."""
    with plan_lock:
        data = plan_states()
        rec = data.get(profile)
        if not isinstance(rec, dict):
            return None
        out = fn(rec)
        _plan_write(data)
        return out


def plan_put(profile, rec):
    with plan_lock:
        data = plan_states()
        data[profile] = rec
        _plan_write(data)


def plan_records():
    """{profile: ban ghi} (bo muc chung "_meta")."""
    return {p: r for p, r in plan_states().items() if p != "_meta" and isinstance(r, dict)}


def plan_log(profile, text, kb=None):
    """Ghi nhat ky ngan + bao vao topic cua Muse (HTML); kb: gui vao General kem nut."""
    stamp = datetime.now().strftime("%m-%d %H:%M")
    plan_update(profile, lambda r: r.__setitem__("log", (r.get("log") or [])[-59:] + [f"{stamp} {plain(text)[:300]}"]))
    logger.info(f"Ke hoach kenh {profile}: {plain(text)[:300]}")
    with muse_team.in_team(team_of_profile(profile)):
        if kb is not None or not topics().get(profile):
            general_send(f"📋 <b>{html.escape(profile)}</b>: {text}", kb)
        else:
            topic_send(profile, f"📋 {text}")


def plan_active(profile):
    rec = plan_records().get(profile)
    return bool(rec) and rec.get("stage") != "paused" and profile in channel_plan.load_control()["profiles"]


def plan_channels(profile):
    return channel_plan.channels_of(muse_team.host_channels().get(profile) or {})


def plan_stats(profile):
    """So lieu 10 bai gan nhat tung kenh + ket luan bang hieu qua (/hieuqua) cho Muse doc khi de xuat ke hoach."""
    try:
        last = stats_report.stats_path(profile).read_text(encoding="utf-8").strip().splitlines()[-1]
        out = channel_plan.channel_stats(json.loads(last))
    except (OSError, ValueError, IndexError):
        out = {}
    try:
        for k, row in channel_score.lookup(channel_score.scoreboard(profile=profile)).items():
            out.setdefault(k, {})["verdict"] = channel_score.verdict_line(row)
    except Exception:
        logger.exception(f"Ke hoach kenh {profile}: khong cham duoc hieu qua kenh")
    return out


def plan_posted_today(profile):
    day = datetime.now().strftime("%Y-%m-%d")
    return sum(1 for e in trial_events() if e.get("profile") == profile and e.get("result") == "done"
               and str(e.get("at") or "").startswith(day))


def plan_drop_team_tasks(profile):
    """Muse vao che do doc lap: bo viec doi (chu / PM giao, chi tieu kenh) con mo cua Muse do. Viec cua nguoi dung
    (#task, co "req") giu lai de con tra ket qua."""
    now = time.time()

    def drop(s):
        out = []
        for t in (s.get("tasks") or {}).values():
            if t.get("to") == profile and t["status"] in muse_team.OPEN_STATUSES and not t.get("req"):
                t.update(status="bo", queue=[], updated=now, note="bot bỏ: Muse chuyển sang chế độ độc lập")
                out.append(t["id"])
        return out
    with muse_team.in_team(team_of_profile(profile)):
        return update_state(drop)


# --- reset ---

def plan_start_reset(profile):
    plan_inflight.add(f"{profile}:reset")
    plan_log(profile, "Bắt đầu chế độ độc lập: reset Muse (xoá chat, file, artifact) rồi nhờ Muse đề xuất kế hoạch kênh.")
    put_job({"kind": "plan_reset", "profile": profile, "key": profile})


def run_plan_reset(job):
    profile = job["profile"]
    try:
        try:
            ok, result = muse_sync.reset_muse(profile)
        except Exception as e:
            ok, result = False, f"lỗi {type(e).__name__}: {e}"
        if not ok:
            def fail(r):
                r["reset_fails"] = r.get("reset_fails", 0) + 1
                r["retry_at"] = time.time() + 15 * 60
                return r["reset_fails"]
            n = plan_update(profile, fail)
            plan_log(profile, f"⚠️ Chưa reset được Muse (lần {n}): {html.escape(str(result))}. Thử lại sau 15 phút.")
            return
        with stalled_lock:
            stalled.pop(profile, None)
        with muse_team.in_team(team_of_profile(profile)):
            new, note = reset_topic(profile)
            if new:
                name_agent(profile, new, only_default=False)
        plan_update(profile, lambda r: r.update(reset_fails=0, reset_at=time.time(), stage="propose", code="",
                                                sends=0, sent=0, was_pm=False))
        plan_log(profile, f"✅ Đã reset Muse. {html.escape(note or '')}")
    except Exception:
        logger.exception(f"Ke hoach kenh {profile}: loi reset")
    finally:
        plan_inflight.discard(f"{profile}:reset")


# --- gui tin cho Muse ---

def plan_send_job(chat, profile, what, text, extra=None):
    plan_inflight.add(f"{profile}:send")
    put_job({"kind": "plan_send", "chat": chat, "profile": profile, "what": what, "text": text,
             "extra": extra or {}, "team": chat.get("team")})


def run_plan_send(job):
    chat, profile, what = job["chat"], job["profile"], job["what"]
    try:
        st = muse_sync.status(muse_sync.chat_browser(chat))
        if not muse_free(chat, st):
            return
        seen = set()
        char_files = profile_character_files(profile) if what == "video" else []
        send_kw = {"seen": seen, **({"files": char_files} if char_files else {})}
        ok, result = muse_sync.send(chat, job["text"], **send_kw)
        logger.info(f"Ke hoach kenh {profile}: gui {what}: {result}")
        if not ok:
            return
        relay(chat, tg_target(chat["tg"]), seen)
        now = time.time()
        if what == "propose":
            plan_update(profile, lambda r: r.update(sent=now, sends=r.get("sends", 0) + 1))
        elif what == "video":
            plan_update(profile, lambda r: r.__setitem__("pending", {**job["extra"], "at": now, "nudges": 0}))
        elif what == "nudge":
            def nudged(r):
                if r.get("pending"):
                    r["pending"]["nudges"] = r["pending"].get("nudges", 0) + 1
            plan_update(profile, nudged)
    finally:
        plan_inflight.discard(f"{profile}:send")


# --- nhan vat co dinh theo profile (che do doc lap, dong bo moi ngay) ---

NHANVAT_RE = re.compile(r"(?im)^NHANVAT\s*:\s*(.+)$")


def profile_character(profile):
    return dict((load_state().get("profile_characters") or {}).get(profile) or {})


def _char_profile_dir(profile):
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(profile or "default")).strip("_") or "default"
    return char_dir() / safe


def profile_character_files(profile):
    rec = profile_character(profile)
    out = []
    for f in rec.get("files") or []:
        p = Path(f)
        if p.is_file() and p.suffix.lower() in IMAGE_EXT and str(p) not in out:
            out.append(str(p))
    d = _char_profile_dir(profile)
    if d.is_dir():
        for p in sorted(d.iterdir()):
            if p.is_file() and p.suffix.lower() in IMAGE_EXT and str(p) not in out:
                out.append(str(p))
    return out[:3]


def save_profile_character(profile, description="", files=None):
    def upd(s):
        chars = s.setdefault("profile_characters", {})
        cur = dict(chars.get(profile) or {})
        if description:
            cur["description"] = description.strip()[:800]
        if files is not None:
            cur["files"] = [str(f) for f in files[:3]]
        cur["at"] = time.time()
        chars[profile] = cur
        return cur
    return update_state(upd)


def character_take_text(profile, msg):
    text = (msg or {}).get("text") or ""
    m = NHANVAT_RE.search(text)
    if not m:
        return
    desc = m.group(1).strip()
    if not desc:
        return
    saved_files = []
    for item in (msg or {}).get("media") or []:
        src = Path(item.get("path") or "") if isinstance(item, dict) else Path(str(item))
        if src.is_file() and src.suffix.lower() in IMAGE_EXT:
            d = _char_profile_dir(profile)
            d.mkdir(parents=True, exist_ok=True)
            dst = d / src.name
            if not dst.exists():
                shutil.copy2(src, dst)
            saved_files.append(str(dst))
    existing = profile_character_files(profile)
    merged = list(dict.fromkeys(saved_files + existing))[:3]
    save_profile_character(profile, description=desc, files=merged if merged else None)
    logger.info(f"{profile}: da luu nhan vat co dinh ({len(merged)} anh): {desc[:80]!r}")


# --- doc tin Muse: de xuat ke hoach / de xuat doi nhan dien ---

def plan_take_text(key, text):
    up = (text or "").upper()
    if channel_plan.MARK not in up and channel_plan.REBRAND_MARK not in up:
        return
    rec = plan_records().get(key)
    if not rec or key not in channel_plan.load_control()["profiles"]:
        return
    channels = plan_channels(key)
    if channel_plan.MARK in up and rec.get("stage") in ("propose", "review") and rec.get("code"):
        cfg = channel_plan.load_control()
        prop = channel_plan.parse_plan(text, rec["code"], channels, cfg["fixed"].get(key) or [], cfg["videos_per_day"])
        if prop:
            def upd(r):
                r.update(proposal=prop, stage="review", proposed_at=time.time())
                start = len(r.setdefault("rebrand_props", []))
                r["rebrand_props"] += [{**x, "status": "new", "at": time.time(), "from": "plan"}
                                       for x in prop["rebrand"]]
                return start
            plan_card(key, prop, plan_update(key, upd))
            return
        logger.warning(f"{key}: co {channel_plan.MARK} nhung khong doc duoc ke hoach")
    if channel_plan.REBRAND_MARK in up:
        props = channel_plan.parse_rebrand_block(text, channels)
        if not props:
            logger.warning(f"{key}: co {channel_plan.REBRAND_MARK} nhung khong doc duoc kenh")
            return

        def add(r):
            start = len(r.setdefault("rebrand_props", []))
            r["rebrand_props"] += [{**x, "status": "new", "at": time.time(), "from": "muse"} for x in props]
            return start
        start = plan_update(key, add)
        for i, x in enumerate(props):
            rebrand_prop_card(key, x, start + i)


def plan_buttons(profile, rebrands):
    """Nut duyet / de xuat lai + 1 nut moi de xuat doi nhan dien. rebrands: [(so trong rebrand_props, label)]."""
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton("✅ Duyệt kế hoạch", callback_data=f"{PLAN_DATA}ok:{profile}"),
           types.InlineKeyboardButton("↩️ Đề xuất lại", callback_data=f"{PLAN_DATA}redo:{profile}"))
    for idx, label in rebrands:
        kb.add(types.InlineKeyboardButton(f"🔁 Đổi nhận diện {label}"[:60], callback_data=f"{PLAN_DATA}rb:{profile}:{idx}"))
    return kb


def plan_card(profile, prop, rb_start):
    kb = plan_buttons(profile, [(rb_start + i, x["label"]) for i, x in enumerate(prop.get("rebrand") or [])])
    text = channel_plan.plan_html(profile, prop) + (
        f"\n\nGóp ý rồi nhờ đề xuất lại: <code>/kehoach {html.escape(profile)} lai &lt;góp ý&gt;</code>")
    with muse_team.in_team(team_of_profile(profile)):
        general_send(text, kb)
    plan_log(profile, "📨 Muse đã gửi kế hoạch kênh, chờ anh duyệt (thẻ ở General).")


def rebrand_prop_card(profile, prop, idx):
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton("🔁 Duyệt đổi nhận diện", callback_data=f"{PLAN_DATA}rb:{profile}:{idx}"),
           types.InlineKeyboardButton("Bỏ", callback_data=f"{PLAN_DATA}rbno:{profile}:{idx}"))
    text = (f"🔁 <b>{html.escape(profile)} đề xuất đổi nhận diện {html.escape(prop['label'])}</b>"
            + (f"\nTên mới: «{html.escape(prop['name'])}»" if prop.get("name") else "")
            + (f"\nChủ đề: {html.escape(prop['topic'])}" if prop.get("topic") else "")
            + (f"\nLý do: {html.escape(prop['why'])}" if prop.get("why") else "")
            + "\n\nDuyệt: Muse làm bộ nhận diện, bot đổi tên / ảnh / tiểu sử ngay trên kênh này (không tạo kênh mới, "
              "không xoá bài, kênh vẫn đăng bình thường).")
    with muse_team.in_team(team_of_profile(profile)):
        general_send(text, kb)


def plan_rebrand(profile, idx):
    """Chu duyet de xuat doi nhan dien: tao yeu cau rebrand 1 kenh qua dashboard (bot lam tiep nhu nut Rebrand)."""
    rec = plan_records().get(profile) or {}
    props = rec.get("rebrand_props") or []
    if not 0 <= idx < len(props):
        return "Không còn đề xuất này."
    x = props[idx]
    if x.get("status") == "ok":
        return "Đã duyệt rồi."
    plan = rec.get("plan") or rec.get("proposal") or {}
    topic = x.get("topic") or next((i["topic"] for i in plan.get("channels") or [] if i["channel"] == x["channel"]), "")
    note = " ".join(s for s in ((f"Muse đề xuất tên: {x['name']}." if x.get("name") else ""),
                                (f"Lý do: {x['why']}" if x.get("why") else "")) if s)
    # Ghi thang yeu cau (cung dang FoxProfile core/post_map.start_rebrand ghi): khong phu thuoc ban FoxProfile dang chay
    # (ban truoc 2026-11-27 con go kenh khoi Bang dang bai khi rebrand)
    busy = [r for _, r in channel_requests() if r.get("holder") == profile
            and r.get("status") in ("queued", "wipe", "kit", "apply")]
    if busy:
        return f"{profile} đang đổi nhận diện {busy[0]['platform']} {busy[0]['key']}: chờ xong rồi bấm lại."
    CHANNEL_REQ_DIR.mkdir(parents=True, exist_ok=True)
    req = {"platform": x["platform"], "key": x["key"], "holder": profile, "note": note[:300], "topic": topic[:60],
           "keep_name": False, "at": datetime.now().strftime("%Y-%m-%d %H:%M"), "status": "queued", "message": ""}
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in x["key"].lower())  # = post_map._safe
    path = CHANNEL_REQ_DIR / f"{x['platform']}_{safe}.json"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(req, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    plan_update(profile, lambda r: r["rebrand_props"][idx].update(status="ok", decided=time.time()))
    plan_log(profile, f"🔁 Anh duyệt đổi nhận diện {html.escape(x['label'])}: bot nhờ Muse làm bộ nhận diện rồi sửa "
                      f"ngay trên kênh.")
    return "Đã gửi yêu cầu đổi nhận diện."


def plan_approve(profile):
    """Chu duyet ke hoach: gan chu de vao kenh (Bang dang bai), bat Tu dong dang nen tang dung, max_per_day du."""
    rec = plan_records().get(profile) or {}
    prop = rec.get("proposal")
    if rec.get("stage") != "review" or not prop:
        return False, "Không có kế hoạch nào đang chờ duyệt."
    path = post_routes.MAP_FILE
    raw = json.loads(path.read_text(encoding="utf-8"))
    new = channel_plan.apply_tags(raw, plan_channels(profile), prop, post_routes.topic_key)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(new, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    notes = []
    used = channel_plan.platforms_used(prop)
    try:
        if used:
            fox_api("PATCH", f"/profiles/{profile}", json={f"auto_post_{p}": True for p in used})
            notes.append("bật Tự động đăng " + ", ".join(channel_plan.SITE[p] for p in sorted(used)))
    except Exception as e:
        notes.append(f"chưa bật được Tự động đăng: {e}")
    need = max([i["per_day"] for i in prop["channels"]] or [0])
    try:
        current = fox_api("GET", "/settings/post-map").get("profiles") or {}
        entry = current.get(profile)
        if entry and 0 < int(entry.get("max_per_day") or 0) < need:
            entry["max_per_day"] = need
            fox_api("PUT", "/settings/post-map", json={"profiles": current})
            notes.append(f"Bảng đăng bài tối đa {need} bài/ngày mỗi kênh")
    except Exception as e:
        notes.append(f"chưa sửa được số bài/ngày: {e}")
    plan_update(profile, lambda r: r.update(plan=prop, proposal=None, stage="make", plan_at=time.time(),
                                            pending=None))
    plan_log(profile, "✅ Anh đã duyệt kế hoạch kênh: " + "; ".join(
        f"{html.escape(i['label'])} «{html.escape(i['topic'])}» {i['per_day']}/ngày" for i in prop["channels"])
        + (". " + html.escape("; ".join(notes)) if notes else "") + ". Bot bắt đầu nhờ Muse làm video.")
    return True, "Đã duyệt."


def plan_redo(profile, note=""):
    if plan_update(profile, lambda r: r.update(stage="propose", code="", sends=0, sent=0, note=note,
                                               proposal=None)) is None and profile not in plan_records():
        return False
    plan_log(profile, "↩️ Nhờ Muse đề xuất lại kế hoạch" + (f" (góp ý: {html.escape(note)})" if note else "") + ".")
    return True


def plan_claim_old(profile, chat, rid):
    """Muse gui lai link video bot da nhan (#rid) trong luc bot dang cho video ke hoach (vd video lam xong truoc luc chu
    duyet ke hoach, Muse coi la video 1/N): video nop HOM NAY, chua tinh, chu de bo dang bai khop -> tinh cho video dang
    cho. Khong thi nhac Muse lam video MOI (truoc 2026-11-27 bot im lang bo qua: Muse cho bot, bot cho Muse)."""
    rec = plan_records().get(profile) or {}
    pend = rec.get("pending")
    if rec.get("stage") != "make" or not pend:
        return
    r = trial_reviews(profile).get(str(rid)) or {}
    kit = {}
    if r.get("dest"):
        try:
            kit = post_kit.load_kit(Path(r["dest"]), partial=True) or {}
        except Exception:
            logger.debug("Khong doc duoc bo dang bai", exc_info=True)
    topic = (kit.get("topic") or "").strip()
    now = time.time()
    day = channel_plan.today(now)
    if (channel_plan.today(r.get("t", 0)) == day and str(rid) not in (rec.get("counted") or [])
            and r.get("status") not in channel_plan.DROPPED
            and (not topic or topic.casefold() == (pend.get("topic") or "").casefold())):
        def take(x):
            channel_plan.add_count(x, day, pend["channel"], "got")
            x["counted"] = (x.get("counted") or [])[-500:] + [str(rid)]
            x["names"] = (x.get("names") or [])[-500:] + [{"channel": pend["channel"], "name": r.get("name") or ""}]
            x["pending"] = None
        plan_update(profile, take)
        c = channel_plan.day_counts(plan_records()[profile], day).get(pend["channel"]) or {}
        plan_log(profile, f"📥 Tính video đã nộp trước (#{rid} {html.escape(r.get('name') or '')}) cho "
                          f"{html.escape(pend.get('label', ''))} — hôm nay {c.get('got', 0)}/{pend.get('per_day', '?')}.")
        return
    if str(rid) in (pend.get("old_told") or []) or f"{profile}:send" in plan_inflight:
        return  # da nhac ve link nay trong luot cho nay: khong nhac di nhac lai (Muse lap link cu)

    def told(x):
        if x.get("pending"):
            x["pending"]["old_told"] = (x["pending"].get("old_told") or []) + [str(rid)]
    plan_update(profile, told)
    why = ("đã được tính rồi" if str(rid) in (rec.get("counted") or []) else
           f"bộ đăng bài ghi chủ đề «{topic}», không phải «{pend.get('topic')}»" if topic and r.get("t") else
           "không phải video nộp hôm nay")
    plan_send_job(chat, profile, "nudge",
                  f"[Kế hoạch kênh] Video {r.get('name') or ''} bot đã nhận trước đó (#{rid}) và {why}, nên không tính "
                  f"là video {pend.get('n', 1)}/{pend.get('per_day', '?')} cho {pend.get('label', '')}. Làm 1 video "
                  f"MỚI (chưa từng gửi) đúng chủ đề \"{pend.get('topic', '')}\" rồi gửi dòng VIDEO: <tên file .mp4> - "
                  f"<link>.")


def on_plan_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới duyệt được.")
        return
    action, _, rest = c.data[len(PLAN_DATA):].partition(":")
    profile, _, idx = rest.partition(":")

    def strip_kb():
        try:
            bot.edit_message_reply_markup(m.chat.id, m.message_id, reply_markup=None)
        except Exception:
            logger.debug("Khong go duoc nut ke hoach", exc_info=True)
    try:
        if action == "ok":
            ok, text = plan_approve(profile)
            bot.answer_callback_query(c.id, text)
            if ok:
                strip_kb()
        elif action == "redo":
            plan_redo(profile)
            bot.answer_callback_query(c.id, "Đã nhờ Muse đề xuất lại.")
            strip_kb()
        elif action == "rb":
            bot.answer_callback_query(c.id, plan_rebrand(profile, int(idx) if idx.isdigit() else -1))
        elif action == "rbno" and idx.isdigit():
            def no(r):
                props = r.get("rebrand_props") or []
                if int(idx) < len(props):
                    props[int(idx)].update(status="no", decided=time.time())
            plan_update(profile, no)
            bot.answer_callback_query(c.id, "Đã bỏ đề xuất.")
            strip_kb()
        else:
            bot.answer_callback_query(c.id)
    except Exception as e:
        logger.exception("Ke hoach kenh: loi nut bam")
        bot.answer_callback_query(c.id, f"Lỗi: {str(e)[:150]}")


# --- vong doi soat ---

def plan_sync_map(profile, rec):
    """Ke hoach theo Bang dang bai: kenh chu da doi / go chu de sau khi duyet (FoxProfile, nut chu de) -> bo kenh khoi
    ke hoach, thoi nho Muse lam video chu de cu. Truoc 2026-12-01 ke hoach khong doc lai Bang dang bai: Muse9 TikTok
    doi sang «Nhạc Hoa Hát Mộc» hom 28/11 ma bot van nho «Nhạc AI Ngắn Theo Giờ» moi 4 gio. Tra ve ban ghi moi."""
    tags = post_routes.load_tags(post_routes.MAP_FILE)
    gone = channel_plan.off_map(rec.get("plan") or {}, tags, post_routes.topic_key, post_routes.tag_hit)
    if not gone:
        return rec
    plan_update(profile, lambda r: channel_plan.drop_channels(r, gone, "Bảng đăng bài đã đổi / bỏ chủ đề kênh"))
    plan_log(profile, "✂️ Bảng đăng bài không còn chủ đề của kế hoạch ở " + "; ".join(
        f"{html.escape(i['label'])} «{html.escape(i['topic'])}»" for i in gone)
        + ": bỏ kênh khỏi kế hoạch, bot thôi nhờ Muse làm video chủ đề cũ. Muốn bot nhờ video chủ đề mới cho kênh "
        + f"này: <code>/kehoach {html.escape(profile)} lai &lt;góp ý&gt;</code>.")
    return plan_records().get(profile) or rec


def plan_tick_profile(profile, rec, cfg, chat):
    now = time.time()
    stage = rec.get("stage")
    if stage == "reset":
        if f"{profile}:reset" not in plan_inflight and now >= rec.get("retry_at", 0):
            plan_start_reset(profile)
        return
    if stage not in ("propose", "make"):
        return
    if chat and (f"{profile}:send" in plan_inflight or not _idle(chat["key"])):
        chat = None  # luot nay khong gui tin cho Muse duoc
    if (rebrands().get(profile) or {}).get("stage") == "kit":
        chat = None  # Muse dang lam bo nhan dien kenh: de Muse lam xong
    if stage == "propose":
        if not chat:
            return
        wait = channel_plan.PROPOSE_RESEND_SECONDS * (3 if rec.get("sends", 0) >= channel_plan.PROPOSE_MAX_SENDS else 1)
        if rec.get("code") and now - rec.get("sent", 0) < wait:
            return
        code = rec.get("code") or channel_plan.new_code()
        if not rec.get("code"):
            plan_update(profile, lambda r: r.__setitem__("code", code))
        others = {p: [i["topic"] for i in ((r.get("plan") or r.get("proposal") or {}).get("channels") or [])]
                  for p, r in plan_records().items() if p != profile}
        text = channel_plan.propose_prompt(code, profile, plan_channels(profile), plan_stats(profile),
                                           cfg["fixed"].get(profile) or [], others, cfg["videos_per_day"],
                                           rec.get("note", ""), bool(rec.get("was_pm")))
        plan_send_job(chat, profile, "propose", text + "\n\n" + channel_plan.rebrand_hint())
        return
    rec = plan_sync_map(profile, rec)
    pend = rec.get("pending")
    if pend:
        got = channel_plan.delivered(trial_reviews(profile), profile, pend["at"], rec.get("counted"))
        if got:
            day = channel_plan.today(now)

            def take(r):
                for x in got:
                    channel_plan.add_count(r, day, pend["channel"], "got")
                    r["counted"] = (r.get("counted") or [])[-500:] + [str(x["rid"])]
                    r["names"] = (r.get("names") or [])[-500:] + [{"channel": pend["channel"],
                                                                    "name": x.get("name") or ""}]
                r["pending"] = None
            plan_update(profile, take)
            c = channel_plan.day_counts(plan_records()[profile], day).get(pend["channel"]) or {}
            plan_log(profile, f"📥 Nhận {len(got)} video cho {html.escape(pend.get('label', ''))}: "
                              f"{html.escape(', '.join(x.get('name') or '?' for x in got))} — hôm nay "
                              f"{c.get('got', 0)}/{pend.get('per_day', '?')}.")
            return
    rec = plan_records()[profile]
    act = channel_plan.next_action(rec, bool(chat), now)
    if act == "ask" and chat:
        item, n = channel_plan.pick_item(rec, now)
        done = channel_plan.done_titles(rec, item["channel"])
        ideas = item.get("ideas") or []
        idea = ideas[len(done) % len(ideas)] if ideas else ""
        char_rec = profile_character(profile)
        char_files = profile_character_files(profile)
        plan_send_job(chat, profile, "video", channel_plan.video_prompt(profile, item, n, done, idea,
                                                                        character=char_rec, has_char_files=bool(char_files)),
                      {"channel": item["channel"], "label": item["label"], "topic": item["topic"], "n": n,
                       "per_day": item["per_day"]})
    elif act == "nudge" and chat:
        item = next((i for i in rec["plan"]["channels"] if i["channel"] == pend["channel"]), None)
        if item:
            plan_send_job(chat, profile, "nudge", channel_plan.nudge_prompt(item, pend.get("n", 1)))
    elif act == "skip":
        day = channel_plan.today(now)

        def skip(r):
            if r.get("pending"):
                channel_plan.add_count(r, day, r["pending"]["channel"], "skipped")
            r["pending"] = None
        plan_update(profile, skip)
        plan_log(profile, f"⏭ Video {pend.get('n', '?')}/{pend.get('per_day', '?')} cho "
                          f"{html.escape(pend.get('label', ''))} chờ quá "
                          f"{channel_plan.VIDEO_GIVEUP_SECONDS // 3600} giờ: bỏ qua, nhờ video tiếp.")


ref_inflight = set()


def ref_record(profile):
    return dict((load_state().get("reference_sources") or {}).get(profile) or {})


def ref_update(profile, fn):
    def upd(s):
        rec = dict((s.setdefault("reference_sources", {})).get(profile) or {})
        fn(rec)
        s["reference_sources"][profile] = rec
        return rec
    return update_state(upd)


def ref_auto_publish_active(profile):
    rec = ref_record(profile)
    return bool(rec.get("urls")) and bool(rec.get("auto_publish", True))


def ref_auto_approve(rid, rec, video):
    profile = video.parent.name
    label = rec.get("name") or video.name
    post_kit.review_path(video).unlink(missing_ok=True)
    review_set(rid, status="duyet", decided="auto_ref")
    post_control.request_retry(profile)
    day = reference_sources.today()
    def done(r):
        if r.get("last_day") != day:
            r["last_day"], r["done_today"] = day, 0
        r["done_today"] = int(r.get("done_today") or 0) + 1
        r["pending"] = None
    ref_update(profile, done)
    logger.info(f"Nguon tham khao {profile}: tu duyet dang {label} ({rid})")
    chat = review_chat(rec)
    review_say({"profile": profile, "chat": chat},
               f"🤖 Đã tự duyệt video mới từ nguồn tham khảo: <b>{html.escape(label)}</b> — AutoPost đang đăng lên các kênh.")


def scan_reference_sources(chats):
    now = time.time()
    if not reference_sources.in_work_hours(now):
        return
    day = reference_sources.today(now)
    by_profile = {c["profile"]: c for c in chats}
    all_refs = load_state().get("reference_sources") or {}
    for profile, rec in all_refs.items():
        urls = rec.get("urls") or []
        if not urls or profile not in by_profile or f"{profile}:ref" in ref_inflight:
            continue
        done_today = int(rec.get("done_today") or 0) if rec.get("last_day") == day else 0
        per_day = int(rec.get("per_day") or 1)
        if done_today >= per_day:
            continue
        pend = rec.get("pending")
        if pend and now - float(pend.get("at") or now) < reference_sources.GIVEUP_SECONDS:
            continue
        chat = by_profile[profile]
        ref_inflight.add(f"{profile}:ref")
        put_job({"kind": "ref_send", "chat": chat, "profile": profile, "day": day, "team": chat.get("team")})


def run_ref_send(job):
    chat, profile, day = job["chat"], job["profile"], job["day"]
    try:
        st = muse_sync.status(muse_sync.chat_browser(chat))
        if not muse_free(chat, st):
            return
        rec = ref_record(profile)
        urls = rec.get("urls") or []
        if not urls:
            return
        used_ids = rec.get("used_ids") or []
        cursor = int(rec.get("cursor") or 0)
        cand, next_cursor = reference_sources.pick_next_candidate(
            urls, used_ids, cursor=cursor, limit=10,
            cookie_fn=lambda: media_fetch.cookie_file(refresh=True, log=logger.info),
        )
        if not cand:
            logger.info(f"Nguon tham khao {profile}: chua tim thay video moi chua dung trong {len(urls)} link")
            ref_update(profile, lambda r: r.update(last_day=day, done_today=int(r.get("per_day") or 1)))
            return
        work_dir = UPLOAD_DIR / "ref_samples" / re.sub(r"[^A-Za-z0-9_.-]+", "_", profile)
        cookiefile = None
        if cand.get("platform") in ("tiktok", "facebook"):
            try:
                cookiefile = media_fetch.cookie_file(refresh=False, log=logger.info)
            except Exception:
                cookiefile = None
        brief = reference_sources.fetch_reference_brief(cand, work_dir, cookiefile=cookiefile, download_sample=True)
        topics = source_topics(profile)
        topic = topics[0] if topics else ""
        _, labels = review_targets(profile)
        channels_label = ", ".join(labels) if labels else "các kênh hiện tại"
        char_rec = profile_character(profile)
        char_files = profile_character_files(profile)
        prompt = reference_sources.build_reference_prompt(
            profile, brief, topic=topic, channels_label=channels_label,
            character=char_rec, has_char_files=bool(char_files),
        )
        attach = list(char_files)
        if brief.get("sample_video"):
            attach.append(str(brief["sample_video"]))
        seen = set()
        send_kw = {"seen": seen, **({"files": attach} if attach else {})}
        ok, result = muse_sync.send(chat, prompt, **send_kw)
        logger.info(f"Nguon tham khao {profile}: gui Muse ({cand['ref_id']}): {result}")
        if not ok:
            return
        relay(chat, tg_target(chat["tg"]), seen)
        def mark(r):
            used = list(r.get("used_ids") or []) + [cand["ref_id"]]
            r["used_ids"] = used[-reference_sources.MAX_USED_IDS:]
            r["cursor"] = next_cursor
            r["last_day"] = day
            r["pending"] = {"ref_id": cand["ref_id"], "url": cand["url"], "at": time.time()}
        ref_update(profile, mark)
    finally:
        ref_inflight.discard(f"{profile}:ref")


def scan_channel_plans(chats):
    cfg = channel_plan.load_control()
    states = plan_records()
    by_profile = {c["profile"]: c for c in chats}
    for profile in cfg["profiles"]:
        if profile not in states:
            rec = channel_plan.new_record(profile, cfg)
            with muse_team.in_team(team_of_profile(profile)):
                rec["was_pm"] = profile == muse_team.config()["chief"]
            plan_put(profile, rec)
            dropped = plan_drop_team_tasks(profile)
            plan_log(profile, "▶️ Vào chế độ độc lập (kế hoạch kênh)" + (
                f"; bỏ việc đội đang mở: {', '.join(dropped)}" if dropped else "") + ".")
        elif states[profile].get("stage") == "paused" and states[profile].get("paused_from") == "list":
            plan_update(profile, lambda r: r.update(stage=r.get("resume_stage") or "propose", paused_from=""))
            plan_log(profile, "▶️ Chạy lại kế hoạch kênh (thêm lại vào danh sách).")
        try:
            plan_tick_profile(profile, plan_records()[profile], cfg, by_profile.get(profile))
        except Exception:
            logger.exception(f"Ke hoach kenh {profile}: loi vong doi soat")
    for profile, rec in states.items():  # bo khoi danh sach: dung (giu kenh, giu Muse)
        if profile not in cfg["profiles"] and rec.get("stage") != "paused":
            plan_update(profile, lambda r: r.update(resume_stage=r.get("stage"), stage="paused", paused_from="list"))
            plan_log(profile, "⏹ Dừng kế hoạch kênh (bỏ khỏi danh sách). Kênh, Muse giữ nguyên.")
    plan_report_tick(cfg)


def plan_status_text(only=None):
    cfg = channel_plan.load_control()
    recs = plan_records()
    names = [p for p in (only or cfg["profiles"]) if p in recs]
    if not names:
        return ("📋 <b>Kế hoạch kênh</b>: chưa có Muse nào. Bật: <code>/kehoach bat Muse2 Muse3</code> (Muse tự đề xuất "
                "kênh / chủ đề, anh duyệt, bot nhờ làm video và theo dõi tiến độ).")
    lines = [f"📋 <b>Kế hoạch kênh</b> — chế độ độc lập, mặc định {cfg['videos_per_day']} video/kênh/ngày"]
    lines += [channel_plan.status_html(p, recs[p], plan_posted_today(p)) for p in names]
    return "\n\n".join(lines)


def plan_report_tick(cfg):
    """Bao cao tien do ngay vao General luc REPORT_HOUR (1 lan / ngay)."""
    now = datetime.now()
    day = now.strftime("%Y-%m-%d")
    if now.hour < channel_plan.REPORT_HOUR or not cfg["profiles"]:
        return
    if (plan_states().get("_meta") or {}).get(PLAN_REPORT_KEY) == day:
        return
    with plan_lock:
        data = plan_states()
        data.setdefault("_meta", {})[PLAN_REPORT_KEY] = day
        _plan_write(data)
    with muse_team.in_team(muse_team.default_team()):
        general_send("🗓 <b>Tiến độ hôm nay</b>\n\n" + plan_status_text())


# ---------- Quan ly trinh duyet Muse (browser_keeper.py, 2026-11-27): mo profile dang co viec ma bi tat (vd FoxProfile
# vua khoi dong lai), tat profile ranh lau de giam RAM / commit, khoi dong lai profile chay qua lau. Cau hinh
# muse_telebot/browser_keeper.json; lenh /trinhduyet xem / chinh.
KEEPER_SECONDS = 60
KEEPER_OWNER_MSG_SECONDS = 45 * 60    # chu vua nhan cho Muse: giu trinh duyet mo chung nay de nhan tra loi
KEEPER_PROPOSE_SECONDS = 3 * 3600     # da nho Muse de xuat ke hoach: giu mo chung nay cho Muse tra loi
KEEPER_WARN_SECONDS = 3600
keeper_state = {"last_active": {}, "events": [], "at": 0.0, "warned_at": 0.0, "snapshot": {}}
keeper_inflight = set()


def keeper_event(text):
    keeper_state["events"] = keeper_state["events"][-(browser_keeper.EVENTS_KEEP - 1):] + [
        f"{datetime.now():%m-%d %H:%M} {text}"]
    logger.info(f"Trinh duyet Muse: {text}")


def keeper_runner_started():
    """profile -> luc runner.py FoxProfile Muse2Tele cua no khoi dong (thoi gian trinh duyet chay that)."""
    try:
        import psutil
    except ImportError:
        return {}
    out, root = {}, str(browser_keeper.FOX_DIR).casefold()
    for p in psutil.process_iter(["cmdline", "create_time"]):
        try:
            cmd = p.info["cmdline"] or []
            if len(cmd) >= 3 and cmd[1].casefold().endswith("runner.py") and root in cmd[1].casefold():
                out[cmd[2]] = p.info["create_time"]
        except (psutil.Error, OSError):
            continue
    return out


def keeper_wanted(profile, now):
    """Ly do profile can mo trinh duyet (Muse dang / sap co viec). Goi trong doi cua profile."""
    out = []
    rec = plan_records().get(profile)
    if rec and rec.get("stage") != "paused" and profile in channel_plan.load_control()["profiles"]:
        if rec.get("pending"):
            out.append("chờ video kế hoạch")
        if rec.get("stage") == "reset":
            out.append("đang reset Muse")
        if (rec.get("stage") == "propose" and rec.get("code") and rec.get("sends")
                and now - rec.get("sent", 0) < KEEPER_PROPOSE_SECONDS):
            out.append("chờ Muse đề xuất kế hoạch")
    if (rebrands().get(profile) or {}).get("stage") in REBRAND_ACTIVE:
        out.append("đổi nhận diện kênh")
    if trial_active(profile):
        out.append("thử chủ đề")
    ls = (load_state().get("last_sent") or {}).get(profile) or {}
    try:
        if now - float(ls.get("at") or 0) < KEEPER_OWNER_MSG_SECONDS:
            out.append("vừa có tin nhắn cho Muse")
    except (TypeError, ValueError):
        pass
    cfg = muse_team.config()
    if cfg["led"] and any(t["to"] == profile and t["status"] in ("cho", "lam", "bao")
                          for t in (load_state().get("tasks") or {}).values()):
        out.append("việc của đội")
    return out


def keeper_busy(profile, key, social):
    """Ly do KHONG duoc tat / khoi dong lai trinh duyet luc nay."""
    out = []
    if not _idle(key):
        out.append("bot đang làm việc với Muse")
    if any(k.startswith(f"{profile}:") for k in plan_inflight | trial_inflight) or profile in rebrand_inflight \
            or profile in channel_rebrand_inflight:
        out.append("việc của bot")
    if muse_sync.posting_on(profile):
        out.append("AutoPost đang đăng")
    if social is None:
        out.append("không đọc được danh sách tiến trình")
    elif profile.casefold() in social:
        out.append("script social_post đang chạy")
    if trial_browser_lock(profile).locked():
        out.append("đang xoá bài / sửa kênh")
    if profile in keeper_inflight:
        out.append("đang mở / tắt")
    return out


def keeper_snapshot(chats, now):
    """{profile: {"running", "wanted", "busy", "last_active", "up_since", "chat"}} cho moi Muse da gan Telegram."""
    try:
        listed = muse_sync.FoxProfileBrowser("", log=logger.debug)._call("GET", "/profiles", timeout=15).json()["profiles"]
    except Exception as e:
        logger.debug(f"Trinh duyet Muse: khong doc duoc FoxProfile: {e}")
        return {}
    running = {p["name"].casefold(): bool(p.get("is_running")) for p in listed}
    started = {k.casefold(): v for k, v in keeper_runner_started().items()}
    social = social_busy_profiles()
    out = {}
    for chat in chats:
        profile, key = chat["profile"], chat["key"]
        if profile.casefold() not in running:
            continue
        with muse_team.in_team(chat.get("team")):
            wanted = keeper_wanted(profile, now)
        busy = keeper_busy(profile, key, social)
        on = running[profile.casefold()]
        last = keeper_state["last_active"]
        if on and (wanted or busy or profile not in last):
            last[profile] = now
        elif not on:
            last.pop(profile, None)
        up = started.get(profile.casefold()) if on else None
        if on and up:
            last[profile] = max(last.get(profile, 0), up)  # vua mo: tinh tu luc mo
        out[profile] = {"running": on, "wanted": wanted, "busy": busy, "last_active": last.get(profile),
                        "up_since": up, "chat": chat}
    keeper_state["snapshot"] = out
    return out


def keeper_act(action, profile, why, chat):
    try:
        with trial_browser_lock(profile), muse_sync.lock_for(profile):
            fox = muse_sync.FoxProfileBrowser(profile, log=logger.info)
            fox.profile_exists()
            if action == "open":
                muse_sync.open_chat(fox, chat["url"])
                keeper_state["last_active"][profile] = time.time()
                keeper_event(f"mở {profile} ({why})")
            elif action == "close":
                fox.tab = chat["url"]
                try:
                    st = muse_sync.status(fox)
                except Exception:
                    st = {"busy": False, "status": ""}
                if st.get("busy") or st.get("status") or muse_sync.posting_on(profile):
                    keeper_state["last_active"][profile] = time.time()  # Muse dang lam: de lan sau
                    return
                fox.stop()
                keeper_event(f"tắt {profile} ({why})")
            elif action == "restart":
                if not muse_sync.can_restart(profile):
                    return
                muse_sync.restart_profile(profile, f"định kỳ: {why}")
                keeper_state["last_active"][profile] = time.time()
                keeper_event(f"khởi động lại {profile} ({why})")
    except Exception as e:
        logger.warning(f"Trinh duyet Muse: {action} {profile} loi: {type(e).__name__}: {e}")
        keeper_event(f"lỗi khi {action} {profile}: {type(e).__name__}: {str(e)[:120]}")
    finally:
        keeper_inflight.discard(profile)



# ---------- Tai ho Muse (media_fetch.py, 2026-11-27): Muse khong tai duoc video / mp3 / anh tu link (Douyin, TikTok,
# Facebook...) thi viet [[tai: <link> | video]] (mp3 / anh). Bot tai tren may nay (yt-dlp, Douyin bo watermark, profile
# FoxProfile "Download" cho cookie / trinh duyet) roi DINH KEM file vao dung chat cua Muse da nho (khong gui Telegram,
# topic chi co 1 dong bao). Ma viec D<n>; file o UPLOAD_DIR/tai/D<n>/, giu FETCH_KEEP_DAYS ngay.
# State (doi cua Muse): "fetches": {"D1": {profile, url, kind, status tai|gui|xong|loi, at, files, method, why}}.

FETCH_VERBS = ("tai",)
FETCH_MAX_PER_MSG = 3
FETCH_PARALLEL = 2               # so link tai cung luc (ca may)
FETCH_SEND_TRIES = 30            # Muse dang ban: thu gui lai moi FETCH_RETRY_SECONDS (toi da ~30 phut)
FETCH_RETRY_SECONDS = 60
FETCH_KEEP_DAYS = 7
FETCH_REUSE_SECONDS = 2 * 86400  # cung link + cung loai da tai trong 2 ngay: gui lai file cu, khong tai lai
FETCH_IDLE_CLOSE = 10 * 60       # profile Download mo ma bot khong dung chung nay giay -> tat
FETCHES_KEEP = 200
fetch_slots = threading.Semaphore(FETCH_PARALLEL)
fetch_busy = set()
fetch_idle = {"seen_open": 0.0, "used": 0.0}


def fetch_dir():
    return UPLOAD_DIR / "tai"


def fetch_note(chat, text):
    try:
        send_text(tg_target(chat["tg"]), text)
    except Exception as e:
        logger.warning(f"Tai link: khong bao duoc len topic {chat.get('key')}: {e}")


def fetch_take_text(key, chat, text):
    """Lenh [[tai: <link> | loai]] trong tin Muse: xep viec tai (moi link 1 ma D<n>)."""
    if not chat:
        logger.warning(f"{key}: lenh [[tai:]] nhung khong biet chat Muse, bo qua")
        return
    for _, args in muse_team.parse(text, FETCH_VERBS)[:FETCH_MAX_PER_MSG]:
        url, kind = media_fetch.parse_request(args)
        if not url:  # Muse trich lai MAU lenh ([[tai: <link> | video]]) khi xac nhan quy chuan: khong phai lenh that,
            # khong nhan lai Muse (2026-11-27: nhan lai -> Muse giai thich kem mau -> bot nhan tiep, lap vo han)
            logger.info(f"{key}: [[tai: {' | '.join(args)[:120]}]] khong co link http -> bo qua (mau lenh)")
            continue
        now = time.time()

        def alloc(s, url=url, kind=kind):
            s["fetch_seq"] = s.get("fetch_seq", 0) + 1
            code = f"D{s['fetch_seq']}"
            fx = s.setdefault("fetches", {})
            fx[code] = {"profile": key, "url": url, "kind": kind, "status": "tai", "at": now}
            for old in sorted(fx, key=lambda c: fx[c].get("at", 0))[:-FETCHES_KEEP]:
                fx.pop(old, None)
            return code
        code = update_state(alloc)
        logger.info(f"Tai link {code}: {key} nho tai {url} ({kind or 'tu chon'})")
        fetch_note(chat, f"📥 <b>{code}</b>: {html.escape(key)} nhờ bot tải "
                         f"{html.escape(kind or 'link')}: {html.escape(url)}")
        spawn(fetch_run, code, chat, url, kind, team=chat.get("team"))


def fetch_reuse(url, kind, code):
    """Ket qua cu (cung link + loai, con file) de gui lai khong tai lai. Khong co -> None."""
    now = time.time()
    for c, rec in sorted((load_state().get("fetches") or {}).items(), key=lambda x: -x[1].get("at", 0)):
        if c == code or rec.get("url") != url or rec.get("kind") != kind or rec.get("status") not in ("gui", "xong"):
            continue
        files = rec.get("files") or []
        if now - rec.get("at", 0) < FETCH_REUSE_SECONDS and files and all(Path(f).is_file() for f in files):
            return c, rec
    return None


FETCH_LIST_IN_TEXT = 40          # danh sach trang ca nhan: so bai ghi thang trong tin (du thi xem file dinh kem)


def fetch_list_run(code, chat, url):
    """[[tai: <link trang ca nhan Douyin>]]: lay danh sach video (douyin_fetch.list_user) gui lai cho Muse."""
    import douyin_fetch
    folder = fetch_dir() / code
    with fetch_slots:
        fetch_busy.add(code)
        try:
            res = douyin_fetch.list_user(url, log=lambda m: logger.info(f"Tai {code}: {m}"))
        except Exception as e:
            reason = str(e) if isinstance(e, media_fetch.FetchError) else f"{type(e).__name__}: {e}"
            logger.warning(f"Tai link {code} (danh sach {url}) loi: {reason}")
            update_state(lambda s: (s.get("fetches") or {}).get(code, {}).update(status="loi", why=reason[:300]))
            fetch_note(chat, f"⚠️ <b>{code}</b>: bot không lấy được danh sách video {html.escape(url)}\n"
                             f"{html.escape(reason[:400])}")
            put_job({"kind": "fetch_send", "chat": chat, "code": code, "files": [], "tries": 0,
                     "text": f"[Bot — {code}] Không lấy được danh sách video của trang Douyin: {url}\n"
                             f"Lý do: {reason[:400]}\nĐừng đoán danh sách. Gửi link khác hoặc báo chủ."})
            return
        finally:
            fetch_busy.discard(code)
            fetch_idle["used"] = time.time()
    items = res["items"]
    folder.mkdir(parents=True, exist_ok=True)
    listing = douyin_fetch.format_list(res)
    path = folder / f"danh_sach_douyin_{code}.txt"
    path.write_text(f"Trang Douyin: {res['author']} — {res['url']}\n{res['info']}\n\n{listing}\n", encoding="utf-8")
    more = len(items) > FETCH_LIST_IN_TEXT
    wall = ("\nTrang chỉ hiện chừng này video vì profile tải chưa đăng nhập Douyin (cần xem thêm thì báo chủ)."
            if res["login_wall"] else "")
    update_state(lambda s: (s.get("fetches") or {}).get(code, {}).update(
        status="gui", kind="danhsach", files=[str(path)], method="Douyin/trang cá nhân",
        meta={"title": res["author"], "count": len(items)}))
    logger.info(f"Tai link {code}: danh sach {res['author']} {len(items)} bai (login_wall={res['login_wall']})")
    fetch_note(chat, f"✅ <b>{code}</b>: lấy được {len(items)} video của trang Douyin "
                     f"{html.escape(res['author'])}. Đang gửi danh sách cho {html.escape(chat['key'])}.")
    put_job({"kind": "fetch_send", "chat": chat, "code": code, "files": [str(path)], "tries": 0,
             "text": f"[Bot — {code}] Danh sách video trang Douyin {res['author']} ({url}): {len(items)} bài, "
                     f"mới nhất ở trên (bài [ghim] là bài chủ trang ghim lên đầu).{wall}\n\n"
                     f"{douyin_fetch.format_list(res, FETCH_LIST_IN_TEXT)}"
                     + (f"\n… còn {len(items) - FETCH_LIST_IN_TEXT} bài nữa trong file đính kèm." if more else
                        "\n(Bản đầy đủ trong file đính kèm.)")
                     + "\nCần tải video nào thì viết [[tai: <link video> | video]] cho từng link (tối đa 3 lệnh / tin)."})


# ---------- [[cookie: youtube]] (2026-12-03): Muse xin cookie de tu dung yt-dlp (media_fetch.make_cookies) ----------
# Cookie = phien dang nhap that cua profile Download: chi gui vao chat Muse da xin, khong ghi noi dung vao log / topic.
COOKIE_VERBS = ("cookie", "cookies")
COOKIE_COOLDOWN = 10 * 60   # cung Muse + cung nen tang trong 10 phut: gui lai file vua tao, khong mo trinh duyet lai
cookie_recent = {}          # (profile, site) -> (thoi diem, ket qua)


def cookie_take_text(key, chat, text):
    if not chat:
        logger.warning(f"{key}: lenh [[cookie:]] nhung khong biet chat Muse, bo qua")
        return
    sites = []
    for _, args in muse_team.parse(text, COOKIE_VERBS):
        sites += [s for s in media_fetch.parse_cookie_sites(args) if s not in sites]
    if not sites:  # Muse trich mau lenh ([[cookie: <nền tảng>]]): bo qua, khong nhan lai (tranh lap)
        logger.info(f"{key}: [[cookie:]] khong co nen tang biet -> bo qua")
        return

    def alloc(s):
        s["fetch_seq"] = s.get("fetch_seq", 0) + 1
        code = f"D{s['fetch_seq']}"
        fx = s.setdefault("fetches", {})
        fx[code] = {"profile": key, "url": "", "kind": "cookie", "sites": sites, "status": "tai", "at": time.time()}
        for old in sorted(fx, key=lambda c: fx[c].get("at", 0))[:-FETCHES_KEEP]:
            fx.pop(old, None)
        return code
    code = update_state(alloc)
    logger.info(f"Cookie {code}: {key} xin cookie {', '.join(sites)}")
    fetch_note(chat, f"🍪 <b>{code}</b>: {html.escape(key)} xin cookie {html.escape(', '.join(sites))} "
                     f"(bot gửi file vào chat Muse, không đăng lên đây).")
    spawn(cookie_run, code, chat, sites, team=chat.get("team"))


def cookie_run(code, chat, sites):
    now = time.time()
    folder = fetch_dir() / code
    cached = {s: cookie_recent.get((chat["key"], s)) for s in sites}
    if all(c and now - c[0] < COOKIE_COOLDOWN and Path(c[1]["path"]).is_file() for c in cached.values()):
        result = [cached[s][1] for s in sites]
    else:
        with fetch_slots:
            fetch_busy.add(code)
            try:
                result = media_fetch.make_cookies(sites, folder, log=lambda m: logger.info(f"Cookie {code}: {m}"))
            except Exception as e:
                reason = str(e) if isinstance(e, media_fetch.FetchError) else f"{type(e).__name__}: {e}"
                logger.warning(f"Cookie {code} loi: {reason}")
                update_state(lambda s: (s.get("fetches") or {}).get(code, {}).update(status="loi", why=reason[:300]))
                fetch_note(chat, f"⚠️ <b>{code}</b>: bot không tạo được cookie: {html.escape(reason[:300])}")
                put_job({"kind": "fetch_send", "chat": chat, "code": code, "files": [], "tries": 0,
                         "text": f"[Bot — {code}] Không tạo được cookie {', '.join(sites)}: {reason[:300]}\n"
                                 f"Thử lại sau, hoặc nhờ bot tải thẳng bằng [[tai: <link> | video]]."})
                return
            finally:
                fetch_busy.discard(code)
                fetch_idle["used"] = time.time()
        for r in result:
            if r["path"]:
                cookie_recent[(chat["key"], r["site"])] = (now, r)
    files = [r["path"] for r in result if r["path"]]
    update_state(lambda s: (s.get("fetches") or {}).get(code, {}).update(status="gui", files=files))
    logger.info(f"Cookie {code}: gui {chat['key']} {[(r['site'], r['count'], r['logged_in']) for r in result]}")
    fetch_note(chat, f"✅ <b>{code}</b>: cookie {html.escape(', '.join(sites))} xong, đang gửi cho "
                     f"{html.escape(chat['key'])}.")
    put_job({"kind": "fetch_send", "chat": chat, "code": code, "files": files, "tries": 0,
             "text": cookie_text(code, result, f"[Bot — {code}] Cookie bạn xin")})


def cookie_text(code, result, head):
    """Tin gui Muse kem file cookie: moi nen tang 1 dong (so cookie, da dang nhap chua) + cach dung + canh bao."""
    lines = []
    for r in result:
        if not r["count"]:
            lines.append(f"- {r['site']}: profile tải không có cookie nào của nền tảng này")
            continue
        state_txt = "đã đăng nhập" if r["logged_in"] else "chưa đăng nhập (cookie khách)"
        lines.append(f"- {r['site']}: {Path(r['path']).name} — {r['count']} cookie, {state_txt}"
                     + ("" if r["fresh"] else " (bản xuất trước đó, chưa làm mới được)"))
    return (f"{head} (định dạng Netscape cookies.txt, của profile tải hộ):\n" + "\n".join(lines) +
            "\nCách dùng: yt-dlp --cookies <file> <link> (vd yt-dlp --cookies cookies_youtube.txt "
            "-f \"bv*+ba/b\" <link>). Bilibili nhớ thêm --http-chunk-size 10M.\n"
            "Đây là phiên đăng nhập thật: chỉ dùng để tải video trên máy của bạn, KHÔNG dán nội dung file "
            "vào tin nhắn, trang web hay dịch vụ khác. Cookie hết hạn / vẫn bị chặn thì xin lại bằng "
            "[[cookie: <nền tảng>]] hoặc nhờ bot tải thẳng bằng [[tai: <link> | video]].")


# ---------- Cookie hang ngay (2026-12-03, chu yeu cau): moi ngay COOKIE_DAILY_AT bot xuat cookie 1 lan va gui moi
# Muse co topic. State "cookie_daily": {"next_at" (epoch), "last": {"at", "code", "sent", "error"}}.
COOKIE_DAILY_AT = "06:00"
COOKIE_DAILY_SITES = ("facebook", "tiktok", "youtube", "bilibili")


def scan_cookie_daily(chats):
    """Goi tu vong doi soat: den gio thi xuat cookie 1 lan roi gui cho moi Muse; hen lan sau dung gio ngay mai."""
    now = time.time()
    d = load_state().get("cookie_daily") or {}
    if not d.get("next_at"):
        update_state(lambda s: s.setdefault("cookie_daily", {}).update(next_at=daily_first_at(COOKIE_DAILY_AT)))
        return
    if now < d["next_at"] or not chats:
        return
    update_state(lambda s: s.setdefault("cookie_daily", {}).update(next_at=daily_first_at(COOKIE_DAILY_AT)))
    spawn(cookie_daily_run, [c for c in chats if c.get("tg")])


def cookie_daily_run(chats):
    sites = list(COOKIE_DAILY_SITES)

    def alloc(s):
        s["fetch_seq"] = s.get("fetch_seq", 0) + 1
        code = f"D{s['fetch_seq']}"
        fx = s.setdefault("fetches", {})
        fx[code] = {"profile": "*", "url": "", "kind": "cookie_daily", "sites": sites, "status": "tai",
                    "at": time.time()}
        for old in sorted(fx, key=lambda c: fx[c].get("at", 0))[:-FETCHES_KEEP]:
            fx.pop(old, None)
        return code
    code = update_state(alloc)
    logger.info(f"Cookie hang ngay {code}: xuat {', '.join(sites)} cho {[c['key'] for c in chats]}")
    now = time.time()
    with fetch_slots:
        fetch_busy.add(code)
        try:
            result = media_fetch.make_cookies(sites, fetch_dir() / code,
                                              log=lambda m: logger.info(f"Cookie {code}: {m}"))
        except Exception as e:
            reason = str(e) if isinstance(e, media_fetch.FetchError) else f"{type(e).__name__}: {e}"
            logger.warning(f"Cookie hang ngay {code} loi: {reason}")
            update_state(lambda s: ((s.get("fetches") or {}).get(code, {}).update(status="loi", why=reason[:300]),
                                    s.setdefault("cookie_daily", {}).update(
                                        last={"at": now, "code": code, "sent": [], "error": reason[:300]})))
            return
        finally:
            fetch_busy.discard(code)
            fetch_idle["used"] = time.time()
    files = [r["path"] for r in result if r["path"]]
    keys = []
    for chat in chats:
        for r in result:
            if r["path"]:
                cookie_recent[(chat["key"], r["site"])] = (now, r)
        keys.append(chat["key"])
        put_job({"kind": "fetch_send", "chat": chat, "code": code, "files": files, "tries": 0,
                 "text": cookie_text(code, result, f"[Bot — {code}] Cookie hằng ngày, thay bản hôm qua") +
                 "\nCất file để dùng khi tải video; không cần trả lời tin này."})
        fetch_note(chat, f"🍪 <b>{code}</b>: cookie hằng ngày ({html.escape(', '.join(sites))}) đang gửi cho "
                         f"{html.escape(chat['key'])} (không đăng lên đây).")
    update_state(lambda s: ((s.get("fetches") or {}).get(code, {}).update(status="gui", files=files),
                            s.setdefault("cookie_daily", {}).update(
                                last={"at": now, "code": code, "sent": keys, "error": ""})))
    logger.info(f"Cookie hang ngay {code}: gui {keys} {[(r['site'], r['count'], r['logged_in']) for r in result]}")


def fetch_is_douyin_user(url):
    if media_fetch.platform(url) != "douyin":
        return False
    import douyin_fetch
    return bool(douyin_fetch.user_sec_uid(url))


def fetch_run(code, chat, url, kind):
    try:
        is_list = fetch_is_douyin_user(url)
    except Exception:
        is_list = False
    if is_list:
        return fetch_list_run(code, chat, url)
    folder = fetch_dir() / code
    old = fetch_reuse(url, kind, code)
    with fetch_slots:
        fetch_busy.add(code)
        try:
            if old:
                files, method, meta = old[1]["files"], f"dùng lại {old[0]}", old[1].get("meta") or {}
                result = {"files": files, "meta": meta, "method": method}
            else:
                result = media_fetch.fetch(url, folder, kind, log=lambda m: logger.info(f"Tai {code}: {m}"))
        except Exception as e:
            reason = str(e) if isinstance(e, media_fetch.FetchError) else f"{type(e).__name__}: {e}"
            logger.warning(f"Tai link {code} ({url}) loi: {reason}")
            shutil.rmtree(folder, ignore_errors=True)
            update_state(lambda s: (s.get("fetches") or {}).get(code, {}).update(status="loi", why=reason[:300]))
            fetch_note(chat, f"⚠️ <b>{code}</b>: bot không tải được {html.escape(url)}\n{html.escape(reason[:400])}")
            put_job({"kind": "fetch_send", "chat": chat, "code": code, "files": [], "tries": 0,
                     "text": f"[Bot — {code}] Không tải được link bạn nhờ: {url}\nLý do: {reason[:400]}\n"
                             f"Đừng đoán nội dung video. Chọn video / link khác (có thể nhờ bot tải lại bằng "
                             f"[[tai: <link> | video]]) hoặc báo chủ nếu cần đúng video này."})
            return
        finally:
            fetch_busy.discard(code)
            fetch_idle["used"] = time.time()
    files = result["files"]
    desc = media_fetch.describe(result)
    update_state(lambda s: (s.get("fetches") or {}).get(code, {}).update(
        status="gui", files=files, method=result.get("method") or "", meta=result.get("meta") or {}))
    logger.info(f"Tai link {code}: xong ({result.get('method')}) {desc}")
    fetch_note(chat, f"✅ <b>{code}</b> tải xong ({html.escape(result.get('method') or '')}): "
                     f"{html.escape(desc[:300])}. Đang gửi cho {html.escape(chat['key'])}.")
    put_job({"kind": "fetch_send", "chat": chat, "code": code, "files": files, "tries": 0,
             "text": f"[Bot — {code}] Đã tải xong link bạn nhờ: {url}\n{desc}\n"
                     f"File đính kèm trong tin này (video đã bỏ watermark nếu là Douyin; phụ đề .srt nếu nền tảng "
                     f"có). Ghi link gốc ở trên làm nguồn."})


def run_fetch_send(job):
    """Gui ket qua tai (hoac bao loi) vao chat Muse; Muse dang ban thi hen gui lai."""
    chat, code = job["chat"], job.get("code") or ""
    files = [f for f in job.get("files") or [] if Path(f).is_file()]
    try:
        st = muse_sync.status(muse_sync.chat_browser(chat))
        free = muse_free(chat, st)
    except Exception as e:
        logger.warning(f"Tai link {code}: khong doc duoc trang thai {chat['key']}: {e}")
        free = False
    ok, result, seen = False, "Muse đang bận", set()
    if free:
        ok, result = muse_sync.send(chat, job["text"], files, seen=seen)
        if ok is None and files:  # file khong dua vao Muse duoc (vd qua nang): bao bang chu
            ok, result = muse_sync.send(chat, job["text"] + f"\n(Bot không đính kèm được file: {result}. File nằm "
                                                            f"trên máy chủ: {Path(files[0]).parent})", seen=seen)
    logger.info(f"Tai link {code}: gui {chat['key']} lan {job['tries'] + 1}: {result}")
    if ok:
        if code:
            update_state(lambda s: (s.get("fetches") or {}).get(code, {}).update(status="xong", sent=time.time())
                         if (s.get("fetches") or {}).get(code, {}).get("status") == "gui" else None)
        relay(chat, tg_target(chat["tg"]), seen)
        return
    if job["tries"] + 1 >= FETCH_SEND_TRIES:
        fetch_note(chat, f"⚠️ <b>{code or 'Tải link'}</b>: {html.escape(chat['key'])} bận suốt "
                         f"{FETCH_SEND_TRIES * FETCH_RETRY_SECONDS // 60} phút, bot chưa gửi được kết quả "
                         f"({html.escape(str(result)[:200])}).")
        return
    nxt = {**job, "tries": job["tries"] + 1}
    timer = threading.Timer(FETCH_RETRY_SECONDS, put_job, args=(nxt,))
    timer.daemon = True
    timer.start()


def fetch_close_idle():
    """Profile Download chi mo khi can: dang mo ma khong co viec tai nao trong FETCH_IDLE_CLOSE giay -> tat."""
    now = time.time()
    if now - fetch_idle.get("cleaned", 0) > 3600:
        fetch_idle["cleaned"] = now
        fetch_cleanup()
    running = media_fetch.profile_running()
    if not running:
        fetch_idle["seen_open"] = 0.0
        return
    if not fetch_idle["seen_open"]:
        fetch_idle["seen_open"] = now
    if fetch_busy or media_fetch.browser_busy():
        return
    since = max(fetch_idle["seen_open"], fetch_idle["used"])
    if now - since < FETCH_IDLE_CLOSE:
        return
    logger.info(f"Tai link: tat profile {media_fetch.DOWNLOAD_PROFILE} (ranh {int((now - since) // 60)} phut)")
    media_fetch.stop_profile()
    fetch_idle["seen_open"] = 0.0


def fetch_cleanup():
    """Xoa thu muc ket qua tai cu hon FETCH_KEEP_DAYS ngay."""
    root = fetch_dir()
    if not root.is_dir():
        return
    cutoff = time.time() - FETCH_KEEP_DAYS * 86400
    for d in root.iterdir():
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


# ---------- Doi link Shopee -> affiliate cho Muse (shopee_link.py, 2026-12-03): Muse viet [[shopee: <link> | <chu de>]]
# -> bot goi API local cua executor (profile_queue_api /convert) priority 2 (link mua cua khach priority 1 van chay
# truoc), sub_id1 = ten Muse, sub_id2 = tag khong dau cua chu de, roi gui link vao dung chat Muse (topic Telegram chi
# 1 dong bao). Khong ghi chu de: chu de video Muse dang lam (ke hoach kenh / viec doi), roi chu de dau trong ke hoach.
# State (doi cua Muse): "shopee": {"S1": {profile, urls, topic, sub1, sub2, status doi|gui|loi, at, items, why}}.

SHOPEE_VERBS = ("shopee", "doilink", "aff", "affiliate")
SHOPEE_REUSE_SECONDS = 7 * 86400   # cung link + cung sub_id trong 7 ngay: gui lai link cu, khong chiem profile
SHOPEE_KEEP = 300
shopee_slot = threading.Semaphore(1)  # profile affiliate chi lam 1 viec / luc: khong xep chong nhieu request


def shopee_topic(key):
    """Chu de Muse key dang lam: video ke hoach kenh dang cho, viec doi dang mo (chi tieu), chu de dau ke hoach."""
    rec = plan_records().get(key) or {}
    topic = (rec.get("pending") or {}).get("topic")
    if topic:
        return topic
    try:
        task = _open_task(load_state(), key) or {}
    except Exception:
        task = {}
    if task.get("quota"):
        return task["quota"]
    return next((c.get("topic") for c in ((rec.get("plan") or {}).get("channels") or []) if c.get("topic")), "")


def shopee_take_text(key, chat, text):
    """Lenh [[shopee: <link...> | chu de]] trong tin Muse: moi lenh 1 ma S<n>, doi lan luot tung link."""
    if not chat:
        logger.warning(f"{key}: lenh [[shopee:]] nhung khong biet chat Muse, bo qua")
        return
    for _, args in muse_team.parse(text, SHOPEE_VERBS)[:shopee_link.MAX_LINKS]:
        urls, topic = shopee_link.parse_request(args)
        if not urls:  # Muse trich mau lenh ([[shopee: <link> | chu de]]) hoac link khong phai Shopee: khong nhan lai
            logger.info(f"{key}: [[shopee: {' | '.join(args)[:120]}]] khong co link Shopee -> bo qua")
            continue
        topic = topic or shopee_topic(key)
        sub1, sub2 = shopee_link.sub_id(key), shopee_link.tag(topic)
        now = time.time()

        def alloc(s, urls=urls, topic=topic, sub1=sub1, sub2=sub2):
            s["shopee_seq"] = s.get("shopee_seq", 0) + 1
            code = f"S{s['shopee_seq']}"
            sx = s.setdefault("shopee", {})
            sx[code] = {"profile": key, "urls": urls, "topic": topic, "sub1": sub1, "sub2": sub2,
                        "status": "doi", "at": now}
            for old in sorted(sx, key=lambda c: sx[c].get("at", 0))[:-SHOPEE_KEEP]:
                sx.pop(old, None)
            return code
        code = update_state(alloc)
        logger.info(f"Doi link Shopee {code}: {key} nho doi {len(urls)} link (sub_id1={sub1}, sub_id2={sub2 or '-'})")
        fetch_note(chat, f"🛒 <b>{code}</b>: {html.escape(key)} nhờ đổi {len(urls)} link Shopee "
                         f"(sub_id1 {html.escape(sub1)}, sub_id2 {html.escape(sub2 or '—')}).")
        spawn(shopee_run, code, chat, urls, topic, team=chat.get("team"))


def shopee_run(code, chat, urls, topic):
    key = chat["key"]
    sub1, sub2 = shopee_link.sub_id(key), shopee_link.tag(topic)
    items, errors = [], []
    for url in urls:
        old = shopee_link.reuse(load_state().get("shopee"), url, key, topic, SHOPEE_REUSE_SECONDS)
        if old:
            items.append({**old, "reused": True})
            continue
        try:
            with shopee_slot:
                res = shopee_link.convert(url, key, topic)
            items.append({"url": url, **res})
            logger.info(f"Doi link Shopee {code}: {url} -> {res['link']}")
        except Exception as e:
            reason = str(e) if isinstance(e, shopee_link.ConvertError) else f"{type(e).__name__}: {e}"
            logger.warning(f"Doi link Shopee {code} ({url}) loi: {reason}")
            errors.append((url, reason))
    status = "gui" if items else "loi"
    update_state(lambda s: (s.get("shopee") or {}).get(code, {}).update(
        status=status, items=items, why="; ".join(r for _, r in errors)[:300]))
    lines = [f"[Bot — {code}] Link affiliate Shopee (sub_id1 = {sub1}, sub_id2 = {sub2 or 'trống'}"
             + (f", chủ đề \"{topic}\"" if topic else "") + "):"]
    for it in items:
        extra = ", ".join(x for x in (f"giá {it['price']}" if it.get("price") else "",
                                      f"hoa hồng {it['commission']}" if it.get("commission") else "") if x)
        lines.append(f"- {it['url']}\n  → {it['link']}" + (f" ({extra})" if extra else ""))
    for url, reason in errors:
        lines.append(f"- {url}\n  → KHÔNG đổi được: {reason[:200]}")
    if items:
        lines.append("Dùng đúng link → ở trên khi gắn vào bài / mô tả (link gốc không tính hoa hồng).")
    else:
        lines.append("Chưa có link affiliate: thử lại sau bằng [[shopee: <link> | <chủ đề>]] hoặc báo chủ.")
    note = (f"✅ <b>{code}</b>: đổi xong {len(items)}/{len(urls)} link Shopee cho {html.escape(key)}"
            if items else f"⚠️ <b>{code}</b>: không đổi được link Shopee cho {html.escape(key)}")
    if errors:
        note += f" — lỗi: {html.escape(errors[0][1][:200])}"
    fetch_note(chat, note)
    put_job({"kind": "fetch_send", "chat": chat, "code": code, "files": [], "tries": 0, "text": "\n".join(lines)})


def scan_browsers(chats):
    """Goi tu vong doi soat (moi KEEPER_SECONDS): mo / tat / khoi dong lai trinh duyet Muse theo browser_keeper.plan."""
    now = time.time()
    if now - keeper_state["at"] < KEEPER_SECONDS:
        return
    keeper_state["at"] = now
    cfg = browser_keeper.load_config()
    profiles = keeper_snapshot(chats, now)
    if not profiles or not cfg["on"]:
        return
    mem = browser_keeper.memory_status()
    tight = browser_keeper.pressure(cfg, mem)
    if tight and now - keeper_state["warned_at"] > KEEPER_WARN_SECONDS:
        keeper_state["warned_at"] = now
        with muse_team.in_team(muse_team.default_team()):
            general_send(f"⚠️ <b>Máy sắp hết bộ nhớ</b>: {html.escape(tight)}. Bot tắt bớt trình duyệt Muse đang rảnh "
                         f"(từ {cfg['pressure_idle_minutes']} phút). Xem: /trinhduyet")
    for action, profile, why in browser_keeper.plan(now, {k: v for k, v in profiles.items()}, cfg, mem):
        keeper_inflight.add(profile)
        chat = profiles[profile]["chat"]
        spawn(keeper_act, action, profile, why, chat, team=chat.get("team"))


def browsers_text():
    cfg = browser_keeper.load_config()
    now = time.time()
    profiles = keeper_state.get("snapshot") or {}
    lines = browser_keeper.status_lines(profiles, cfg, browser_keeper.memory_status(), browser_keeper.profile_memory(),
                                        now)
    text = "🖥 <b>Trình duyệt Muse</b>\n" + html.escape("\n".join(lines))
    if keeper_state["events"]:
        text += "\n\n<b>Gần đây</b>\n" + html.escape("\n".join(keeper_state["events"][-10:]))
    return text + ("\n\nChỉnh: <code>/trinhduyet bat|tat</code>, <code>/trinhduyet ranh 35</code> (phút rảnh thì tắt), "
                   "<code>/trinhduyet gio 8</code> (giờ chạy thì khởi động lại), <code>/trinhduyet giu Muse10 Muse1</code> "
                   "(không bao giờ tắt)")


TRIAL_STAGE_VI = {"setup": "reset / xoá bài", "topic": "chờ Muse chọn chủ đề", "brand": "làm nhận diện kênh",
                  "make": "làm video", "stopped": "đã dừng"}


def trial_status_text():
    cfg = topic_trial.load_control()
    states = trial_states()
    lines = [f"🧪 <b>Thử chủ đề</b> — {cfg['videos_per_day']} video/ngày"
             + (f", làm trước {cfg['days_ahead']} ngày" if cfg["days_ahead"] else "") + f"; sau {cfg['eval_hours']} giờ lô đạt khi ≥ "
             f"{cfg['min_views']} view hoặc có follower mới, không đạt thì reset Muse + đổi chủ đề."]
    for p in sorted(set(cfg["profiles"]) | set(states)):
        r = states.get(p)
        if not r:
            lines.append(f"• <b>{html.escape(p)}</b>: chờ bắt đầu")
            continue
        b = topic_trial.current_batch(r)
        t = (r.get("topic") or {}).get("topic") or "—"
        extra = ""
        if b and r.get("stage") == "make":
            got = len(topic_trial.delivered(trial_reviews(p), p, b["start"]))
            extra = (f" · lô {b['no']} (ngày {b['day'][8:10]}/{b['day'][5:7]}): "
                     f"{got}/{topic_trial.batch_target(b, cfg['videos_per_day'])} video")
            if b.get("eval_at"):
                extra += f", chấm {datetime.fromtimestamp(b['eval_at'], STATS_TZ):%d/%m %H:%M}"
        lines.append(f"• <b>{html.escape(p)}</b> [{TRIAL_STAGE_VI.get(r.get('stage'), r.get('stage'))}] "
                     f"{html.escape(t)} (đã thử {len(r.get('history') or [])} chủ đề){extra}")
        res = [x["result"] for x in r.get("batches") or [] if x.get("result")]
        if res:
            last = res[-1]
            lines.append(f"   lô gần nhất: {last['views']} view, +{last['gained']} follower → "
                         f"{'đạt' if last['passed'] else 'không đạt'}")
    return "\n".join(lines)


def reconcile_loop():
    runs = {}
    while True:
        time.sleep(RECONCILE_SECONDS)
        chats = mapped_chats()
        if not chats:
            continue
        summary = []
        flags = rule_flags_all()  # None: khong hoi duoc FoxProfile -> khong doi quy tac bo dang bai luot nay
        deliveries = autopost_delivery_all()  # None: khong hoi duoc -> khong doi quy tac gui link luot nay
        for chat in chats if flags is not None else []:  # truoc yeu cau bo dang bai: Muse luu quy tac truoc
            if _idle(chat["key"]):
                try:
                    run_in_team(chat["team"], queue_postkit_rule, chat, flags)
                except Exception as e:
                    logger.warning(f"Quy tac bo dang bai {chat['key']}: {type(e).__name__}: {e}")
        try:
            scan_postkit_requests(chats)
        except Exception as e:
            logger.warning(f"Bo dang bai: {type(e).__name__}: {e}")
        try:
            scan_review_cards()
        except Exception as e:
            logger.warning(f"The duyet dang: {type(e).__name__}: {e}")
        try:
            scan_review_retries()
        except Exception as e:
            logger.warning(f"Tu tai lai video duyet: {type(e).__name__}: {e}")
        try:
            scan_topic_asks()
        except Exception as e:
            logger.warning(f"Chu de moi: {type(e).__name__}: {e}")
        try:
            scan_daily_channels(chats)
        except Exception as e:
            logger.warning(f"Kenh moi hang ngay: {type(e).__name__}: {e}")
        try:
            scan_cookie_daily(chats)
        except Exception as e:
            logger.warning(f"Cookie hang ngay: {type(e).__name__}: {e}")
        try:
            scan_channel_rebrands()
        except Exception as e:
            logger.warning(f"Rebrand kenh: {type(e).__name__}: {e}")
        try:
            scan_rebrands(chats)
        except Exception as e:
            logger.warning(f"Rebrand: {type(e).__name__}: {e}")
        try:
            scan_topic_trials(chats)
        except Exception as e:
            logger.warning(f"Thu chu de: {type(e).__name__}: {e}")
        try:
            scan_channel_plans(chats)
        except Exception as e:
            logger.warning(f"Ke hoach kenh: {type(e).__name__}: {e}")
        try:
            scan_reference_sources(chats)
        except Exception as e:
            logger.warning(f"Nguon tham khao: {type(e).__name__}: {e}")
        try:
            sm_orch.run_due_tasks(limit=5)
        except Exception as e:
            logger.warning(f"Social Manager: {type(e).__name__}: {e}")
        try:
            scan_browsers(chats)
        except Exception as e:
            logger.warning(f"Trinh duyet Muse: {type(e).__name__}: {e}")
        try:
            fetch_close_idle()
        except Exception as e:
            logger.warning(f"Profile tai link: {type(e).__name__}: {e}")
        try:
            relay_autopost_events()
        except Exception as e:
            logger.warning(f"Su kien AutoPost: {type(e).__name__}: {e}")
        try:
            scan_replace_requests()
        except Exception as e:
            logger.warning(f"Ban sua cho xoa bai cu: {type(e).__name__}: {e}")
        for chat in chats:
            key = chat["key"]
            if not _idle(key):
                summary.append(f"{key}=ban")
                continue
            try:
                if deliveries is not None:
                    run_in_team(chat["team"], queue_link_rule, chat, deliveries.get(chat["profile"]))
            except Exception as e:
                logger.warning(f"Quy tac gui link {key}: {type(e).__name__}: {e}")
            try:
                run_in_team(chat["team"], queue_memory_rules, chat)
            except Exception as e:
                logger.warning(f"Quy tac bo nho dai han {key}: {type(e).__name__}: {e}")
            try:
                a, b = run_in_team(chat["team"], reconcile_chat, chat, runs)
                summary.append(f"{key}={a}/{b}")
            except Exception as e:
                summary.append(f"{key}=loi")
                logger.warning(f"Doi soat {key} loi: {type(e).__name__}: {e}")
        logger.info("Doi soat (Muse->TG / TG->Muse): " + ", ".join(summary))


def topics_loop():
    last_ip = 0
    last_update = time.time() - UPDATE_CHECK_SECONDS + 120  # lan dau: 2 phut sau khi bot chay
    while True:
        for tid in muse_team.team_ids():
            try:
                run_in_team(tid, sync_topics)
            except Exception as e:
                logger.warning(f"Tu tao topic loi (doi {tid}): {type(e).__name__}: {e}")
        if time.time() - last_ip >= IP_CHECK_SECONDS:
            last_ip = time.time()
            for tid in muse_team.team_ids():
                with muse_team.in_team(tid):
                    for profile, topic in topics().items():
                        check_ip(profile, topic)
        if time.time() - last_update >= UPDATE_CHECK_SECONDS:
            last_update = time.time()
            check_update()
        time.sleep(TOPICS_CHECK_SECONDS)


# ---------- doi Muse: 1 Muse chi huy (muc General) giao viec, theo doi tien do, cham ket qua (xem muse_team.py) ----------
# Viec (state "tasks"): duyet (cho chu bam Gui) -> cho (xep hang) -> lam (da gui cho Muse lam) -> bao (bao cao da gui
# chi huy, cho cham) -> dat / lam lai (ve cho) / bo / can_xem / loi. Moi Muse lam 1 viec mot luc; team_loop gui tin
# tiep theo khi Muse ranh. Moi viec di qua hang doi cua profile (giu thu tu voi tin nguoi dung go).
# Viec nhieu video (parts > 1): Muse nop tung video, chi huy cham; dat (>= pass_score) moi lam video tiep.
# Anh / video cua Muse lam viec chua duoc duyet: bot giu lai (gui chi huy cham), khong gui len Telegram; dat moi gui
# vao topic cua Muse do (tru khi dashboard bat show_failed_media). /ketqua T8 xem ngay.
# File ket qua: UPLOAD_DIR/team/<ma viec>/p<video>r<lan lam lai>/; vong chua dat xoa khi viec dong, ca thu muc xoa sau
# TEAM_FILES_KEEP_DAYS ngay (file viec dat dung lam tham chieu cho viec sau).

TEAM_DATA = "team:"  # + "ok:<ma duyet>" / "no:<ma duyet>": nut Gui / Bo khi duyet tay
POST_DATA = "tpost:"  # + "<ma>:<so thu tu kenh>" / "<ma>:x": nut Dang video dat qua 1 kenh (Bang dang bai) / Bo
POST_PENDING_KEEP = 50
# o chinh / o du phong (queue_dirs.py): doc 1 lan luc khoi dong, doi o thi bot khoi dong lai app (2026-11-23)
SOCIAL_QUEUE_DIR = queue_dirs.active()
TEAM_LOOP_SECONDS = 10
TEAM_RETRY_SECONDS = 120
TEAM_FAILS = 3
TEAM_PENDING_KEEP = 50
TEAM_REPORT_KEEP_CHARS = 8000
TEAM_HISTORY_KEEP = 20
TEAM_FILES_KEEP_DAYS = 7
TEAM_CLEANUP_SECONDS = 3600
KIND_TEXT = {"giao": "Chỉ huy giao", "nhan": "Chỉ huy nhắn", "lamlai": "Chỉ huy yêu cầu làm lại",
             "tiep": "Làm tiếp", "nhac": "Bot nhắc", "qc": "Bot trả lại (lỗi kỹ thuật)"}
def kind_text(kind):
    """KIND_TEXT theo che do: doi PM ghi "PM giao" thay cho "Chỉ huy giao"."""
    return KIND_TEXT[kind].replace("Chỉ huy", muse_team.lead_title(muse_team.config()))


FRESH_KINDS = ("giao", "lamlai", "tiep", "qc")  # tin bat dau 1 luot lam moi (xoa ket qua luot truoc)
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
team_inflight = PerTeam(set)  # moi doi 1 bo; viec da xep vao hang doi profile, chua chay xong: "brief", "report", "send:<profile>", "reset"
team_retry_at = PerTeam(dict)  # khoa -> luc duoc thu lai (sau loi)
team_reset_lock = threading.Lock()
team_reset_run = PerTeam(lambda: {"left": set(), "lines": []})  # dot xoa du lieu Muse ca doi dang chay
team_cleaned_at = PerTeam(lambda: [0.0])


def general_send(text, kb=None):
    """Gui tin (HTML) vao muc General cua nhom."""
    group = group_id()
    if not group:
        return None
    try:
        return bot.send_message(group, text[:4000], parse_mode="HTML", reply_markup=kb,
                                link_preview_options=types.LinkPreviewOptions(is_disabled=True))
    except Exception as e:
        logger.warning(f"Khong gui duoc tin vao General: {e}")
        return None


def topic_send(worker, text):
    """Gui tin (HTML) vao topic cua 1 Muse trong doi."""
    topic = topics().get(worker)
    if not topic or not group_id():
        return
    try:
        send_text(tg_target(f"{group_id()}/{topic}"), text)
    except Exception as e:
        logger.warning(f"Khong gui duoc tin vao topic {worker}: {e}")


def team_workers(chief=None):
    """Cac Muse trong doi: profile co topic, tru chi huy va cac Muse bo tick tren dashboard."""
    cfg = muse_team.config()
    chief = chief or cfg["chief"]
    return sorted(p for p in topics() if p != chief and p not in cfg["excluded"])


def _active(state, worker):
    return next((t for t in (state.get("tasks") or {}).values() if t["to"] == worker and t["status"] == "lam"), None)


def _open_task(state, worker):
    """Viec cua Muse dang lam hoac dang cho cham (ket qua chua duoc duyet)."""
    return next((t for t in (state.get("tasks") or {}).values()
                 if t["to"] == worker and t["status"] in ("lam", "bao")), None)


def team_role(key):
    """'chief' (Muse chi huy), 'worker' (Muse dang lam / cho cham 1 viec) hoac None."""
    chief = muse_team.chief()
    if not chief:
        return None
    if key == chief:
        return "chief"
    return "worker" if _open_task(load_state(), key) else None


def team_route(key, text):
    """Tin Muse key vua viet thuoc ve dau: ("chief", None) / ("worker", ma viec) / (None, None) (tin thuong, chuyen
    nguyen ve topic). Muse lam nhieu viec cung luc (che do PM, moi loai 1 viec): ma [T..] o dau tin, khong co thi ma viec
    trong lenh [[xong / vuong]], roi ma viec duy nhat duoc nhac trong tin; khong ghi ma nao thi la viec vua gui gan nhat
    -- tru khi chu vua nhan thang cho Muse sau do (tin la tra loi chu)."""
    chief = muse_team.chief()
    if not chief:
        return None, None
    if key == chief:
        return "chief", None
    tid = muse_team.route_task(load_state().get("tasks") or {}, key, text, chat_seen_at.get(key, 0))
    return ("worker", tid) if tid else (None, None)


def team_files_dir(tid):
    return team_dir() / "team" / tid


def team_round_dir(task):
    return team_files_dir(task["id"]) / f"p{task.get('part', 1)}r{task.get('round', 0)}"


def media_kind(path):
    ext = Path(path).suffix.lower()
    return "video" if muse_team.is_video(path) else "image" if ext in IMAGE_EXT else "file"


def _routed(state, key, tid):
    """Viec tid cua Muse key (team_route), khong co thi viec dang lam dau tien cua Muse (ban 1 viec / Muse)."""
    t = (state.get("tasks") or {}).get(tid) if tid else None
    return t if t and t["to"] == key else (None if tid else _active(state, key))


MEDIA_AFTER_DONE_SECONDS = 90  # viec can anh / video: Muse ghi [[xong]] ma chua co file -> cho them chung nay giay


def task_wants_media(task, state=None):
    """Viec phai nop anh / video: viec cua nguoi dung (anh / sua anh / video / long tieng), buoc tao hinh, viec video."""
    if task.get("req") or task.get("stage") == "hinh":
        return True
    try:
        return bool(muse_team.is_video_task(task))
    except Exception:
        return False


def team_capture_text(key, text, cmds, tid=None):
    """Ghi tin Muse lam viet cho viec tid (bao cao cho chi huy); [[xong]] / [[vuong]] danh dau xong luot cua viec ghi
    trong lenh (Muse lam nhieu viec: lenh co the cho viec khac viec cua tin)."""
    def change(state):
        tasks = state.get("tasks") or {}
        t = _routed(state, key, tid)
        if t and t["status"] == "lam":
            keep = studio.REPORT_KEEP if t.get("project") else TEAM_REPORT_KEEP_CHARS
            if text and sum(len(x) for x in t["report"]) < keep:
                t["report"].append(text)
            t["last_out"] = t["updated"] = time.time()
        etas = []
        for verb, args in cmds:
            named = tasks.get(muse_team.task_id(args[0]) if args else None)
            hit = named if named and named["to"] == key and named["status"] == "lam" else t
            if not hit or hit["status"] != "lam":
                continue
            if verb == "eta":  # thoi gian du kien nop: ghi lai, khong danh dau xong / vuong
                at = muse_team.parse_eta(args[1] if len(args) > 1 else args[0])
                if at:
                    old = hit.get("eta_at") or 0
                    hit.update(eta_at=at, eta_text=(args[1] if len(args) > 1 else "")[:60], eta_nudged=False)
                    etas.append((dict(hit), old))
                continue
            hit["done"] = "xong" if verb == "xong" else "vuong: " + (args[1] if len(args) > 1 else "")
            hit["last_out"] = time.time()
        return etas
    for task, old in update_state(change) or []:
        try:
            team_eta_note(task, old)
        except Exception:
            logger.exception(f"Loi bao thoi gian du kien {task['id']}")


ETA_GRACE_SECONDS = 180          # qua gio du kien chung nay giay ma chua xong -> nhac Muse bao tien do + gio moi
ETA_ASK_SECONDS = 600            # giao viec chung nay giay ma Muse chua bao thoi gian du kien -> nhac 1 lan
ETA_CUSTOMER_CHANGE = 300        # gio du kien doi it nhat chung nay giay moi bao lai khach


def team_eta_check(task, now):
    """Viec dang lam: qua gio du kien ma chua xong -> nhac bao tien do + gio moi (1 lan / moi gio du kien); giao
    ETA_ASK_SECONDS ma chua bao gio du kien -> nhac 1 lan. Tin nhac xep hang, bot gui khi Muse ranh."""
    if task.get("done") or not task.get("sent_at") or task.get("queue"):
        return
    tid, at = task["id"], task.get("eta_at") or 0
    if at and not task.get("eta_nudged") and now > at + ETA_GRACE_SECONDS:
        hhmm = time.strftime("%H:%M", time.localtime(at))
        text = (f"Đã quá thời gian dự kiến ({hhmm}) mà bot chưa thấy kết quả {tid}. Đang làm thì báo tiến độ ngắn + "
                f"thời gian mới bằng [[eta: {tid} | ...]] rồi làm tiếp cho xong (không bỏ dở việc nào); xong thì gửi "
                f"kết quả và ghi [[xong: {tid}]].")
        flag = "eta_nudged"
    elif not at and not task.get("eta_asked") and now - task["sent_at"] > ETA_ASK_SECONDS:
        text = (f"Bạn chưa báo thời gian dự kiến nộp {tid}. Trả lời 1 dòng [[eta: {tid} | số phút / giờ]] rồi làm "
                f"tiếp; xong thì gửi kết quả và ghi [[xong: {tid}]].")
        flag = "eta_asked"
    else:
        return

    def nudge(s):
        t = s["tasks"].get(tid)
        if t and t["status"] == "lam" and not t.get(flag):
            t[flag] = True
            t["queue"].append({"kind": "nhac", "text": text})
    update_state(nudge)
    logger.info(f"Doi Muse: {tid} ({task['to']}) {'qua gio du kien' if flag == 'eta_nudged' else 'chua bao gio du kien'}"
                " -> nhac")


def team_eta_note(task, old):
    """Muse vua bao thoi gian du kien: ghi log; viec cua khach -> bao khach (lan dau / khi doi dang ke)."""
    at = task["eta_at"]
    hhmm = time.strftime("%H:%M", time.localtime(at))
    logger.info(f"Doi Muse: {task['id']} ({task['to']}) du kien nop ~{hhmm} ({task.get('eta_text') or ''})")
    if not task.get("req") or (old and abs(at - old) < ETA_CUSTOMER_CHANGE):
        return
    req = (load_state().get("requests") or {}).get(task["req"])
    if not req or req["status"] not in khach.OPEN_REQ:
        return
    pl = muse_team.part_label(task)
    kh_send(req["user"], f"⏱ <b>{task['req']}</b>{f' ({html.escape(pl)})' if pl else ''}: đội dự kiến xong khoảng "
                         f"<b>{hhmm}</b>" + (" (đã cập nhật)" if old else "") + ".")


def team_capture_file(key, data, name, tid=None, digest=""):
    """Giu anh / video / file ket qua cua viec tid de gui kem bao cao cho chi huy cham.
    Tra ve (ma viec, ly do khong giu): ly do "" = da giu; "late" (viec dang cho cham), "video2" (moi lan chi nop 1
    video), "full" (du file), "big" (qua lon), "none" (khong co viec), "dup" (viec da co file nay).
    File toi SAU [[xong]] (Muse ghi xong roi anh moi hien, 2026-11-20 R1: 4 anh bi bo, bao cao rong, ket "cho cham"):
    viec "bao" con chua co file thi van nhan (ca luot nay), danh dau late_files de team_tick gui bo sung chi huy."""
    one_video = muse_team.config()["one_video"]
    digest = digest or hashlib.md5(data).hexdigest()

    def add(state):
        t = _routed(state, key, tid)
        if t is None and not tid:  # tin anh khong ghi ma viec, Muse khong con viec "lam": viec vua bao xong gan nhat
            t = max((x for x in (state.get("tasks") or {}).values() if x["to"] == key and x["status"] == "bao"),
                    key=lambda x: x.get("updated", 0), default=None)
        if t and t["status"] == "bao" and (not t["files"] or t.get("late_round") == t.get("round", 0)):
            t["late_round"] = t.get("round", 0)
            t["late_files"] = True
        elif not t or t["status"] != "lam":
            t = t or _open_task(state, key)
            return (t["id"], "late") if t else (None, "none")
        if digest in (t.get("file_md5") or []):
            return t["id"], "dup"
        if len(data) > (studio.FILE_MAX_BYTES if t.get("project") else muse_team.REPORT_FILE_MAX_BYTES):
            return t["id"], "big"
        if one_video and muse_team.is_video(name) and any(muse_team.is_video(f) for f in t["files"]):
            return t["id"], "video2"
        cap = (studio.FILE_CAP.get(t.get("pstage"), muse_team.REPORT_MAX_FILES) if t.get("project")
               else muse_team.LOOK_MAX_FILES if t.get("stage") == "hinh" else muse_team.REPORT_MAX_FILES)
        if len(t["files"]) >= cap:
            return t["id"], "full"
        folder = team_round_dir(t)
        folder.mkdir(parents=True, exist_ok=True)
        stem, ext, n = Path(name).stem or "file", Path(name).suffix, 1
        path = folder / name
        while path.exists():
            n += 1
            path = folder / f"{stem}_{n}{ext}"
        path.write_bytes(data)
        t["files"].append(str(path))
        t["file_md5"] = (t.get("file_md5") or [])[-20:] + [digest]
        t["last_out"] = t["updated"] = time.time()
        return t["id"], ""
    try:
        return update_state(add)
    except Exception:
        logger.exception(f"Khong giu duoc file {name} cho bao cao doi Muse")
        return None, "none"


def held_note(tid, kept, dropped):
    """Dong bao trong topic khi bot giu lai anh / video chua duoc duyet."""
    lines = []
    if kept:
        lines.append(f"🔒 Bot giữ {kept} ảnh/video/file để chỉ huy chấm <b>{tid}</b>; đạt mới gửi lên đây. "
                     f"Xem ngay: /ketqua {tid}")
    why = {"late": f"{tid} đang chờ chấm", "video2": "mỗi lần chỉ nộp 1 video", "full": "đã đủ file cho lần nộp này"}
    for reason, n in dropped.items():
        lines.append(f"⏭ Không chuyển {n} ảnh/video ({why.get(reason, reason)}). Xem trên Muse nếu cần.")
    return "\n".join(lines)


def team_send_files(target, files, caption):
    """Gui cac file ket qua (anh / video / file) vao 1 topic Telegram."""
    sent = 0
    for f in files:
        path = Path(f)
        if not path.is_file():
            continue
        try:
            send_media(target, media_kind(path), path.read_bytes(), path.name, caption[:1000] if caption else None)
            sent += 1
            caption = ""  # chu thich chi o file dau
        except Exception as e:
            logger.warning(f"Khong gui duoc {path.name} len Telegram: {e}")
            try:
                send_text(target, f"⚠️ Không gửi được <b>{html.escape(path.name)}</b> lên Telegram: "
                                  f"{html.escape(str(e)[:200])}")
            except Exception:
                pass
    return sent


def team_chief_commands(cmds):
    for verb, args in cmds:
        logger.info(f"Doi Muse: chi huy {verb} {args!r:.300}")
        try:
            {"giao": team_cmd_giao, "nhan": team_cmd_nhan, "lamlai": team_cmd_lamlai,
             "danhgia": team_cmd_danhgia, "kichban": team_cmd_kichban, "tinhtrang": team_cmd_tinhtrang,
             "phim": team_cmd_phim}[verb](args)
        except Exception:
            logger.exception(f"Doi Muse: loi xu ly lenh {verb}")


def team_cmd_giao(args):
    cfg = muse_team.config()
    workers = team_workers()
    if len(args) < 2 or not args[1]:
        general_send(f"⚠️ Chỉ huy viết lệnh giao việc thiếu nội dung: <code>{html.escape(' | '.join(args))}</code>")
        return
    lead = muse_team.lead_title(cfg)
    # PM: "rảnh" = bot chon Muse ranh (viec vao hang cho, team_tick giao cho Muse ranh dau tien)
    pool = cfg["pm"] and muse_team.any_target(args[0])
    names, bad = ([""], []) if pool else muse_team.targets(args[0], workers)
    if bad:
        general_send(f"⚠️ {lead} giao việc cho <b>{html.escape(', '.join(bad))}</b> nhưng đội không có Muse này"
                     + (f" — vẫn giao cho {html.escape(', '.join(names))}" if names else "")
                     + f". Đội: {html.escape(', '.join(workers)) or '—'}")
        if cfg["pm"]:
            pm_note(f"Đội không có Muse {', '.join(bad)}. Đội: {', '.join(workers) or '—'}.")
    if not names:
        return
    text, parts, segment = muse_team.task_parts(args[1])
    if not cfg["video"]:  # doi khong lam video: "| 3 phan" = nop tung phan, khong noi video
        segment = False
    elif not segment and not cfg["one_video"]:  # tat "nop tung video": giu nguyen lenh nhu ban cu
        text, parts = args[1], 1
    # lam video theo video mau da chot kich ban: buoc 1 tao hinh (anh), dat moi lam video
    stage = "hinh" if cfg["video"] and muse_team.wants_look(text, load_state().get("scripts")) else ""
    kind = muse_team.task_kind({"text": text, "parts": parts})

    def create(state):
        tasks = state.setdefault("tasks", {})
        # gioi han viec moi / gio chi tinh viec chu / PM giao (viec cua nguoi dung co han muc rieng)
        room = cfg["max_new_per_hour"] - sum(time.time() - t["created"] < 3600 and not t.get("req")
                                             for t in tasks.values())
        # PM: moi Muse toi da MAX_SLOTS viec, moi loai 1 -- ca viec vua tao trong lenh nay
        load = muse_team.worker_load(tasks) if cfg["pm"] else {}
        made, taken, over = [], [], []
        for to in names:
            block = muse_team.slot_block(load, to, kind) if to and cfg["pm"] else None
            if block:
                taken.append((to, block["id"]))
                continue
            if len(made) >= max(0, room):
                over.append(to or "hàng chờ")
                continue
            state["task_seq"] = state.get("task_seq", 0) + 1
            t = muse_team.new_task(tasks, state["task_seq"], to, text, parts, segment, stage, kind=kind)
            made.append((t["id"], to))
            if to and cfg["pm"]:
                load.setdefault(to, []).append(t)
        return made, taken, over
    made, taken, over = update_state(create)
    if over:
        general_send(f"⚠️ {lead} đã giao {cfg['max_new_per_hour']} việc trong 1 giờ qua, bot tạm không nhận thêm "
                     f"việc cho {html.escape(', '.join(over))}: {html.escape(muse_team.short(text))}")
        if cfg["pm"]:
            pm_note(f"Đã đủ {cfg['max_new_per_hour']} việc / giờ: bot KHÔNG nhận việc \"{muse_team.short(text, 80)}\" "
                    f"cho {', '.join(over)}. Giao lại sau.")
    if taken:
        busy_line = ", ".join(f"{to} (đang giữ {tid})" for to, tid in taken)
        what = muse_team.SLOT_KINDS[kind]
        general_send(f"⛔ PM giao việc {html.escape(what)} cho Muse đã có việc cùng loại / đủ "
                     f"{muse_team.MAX_SLOTS} việc: {html.escape(busy_line)} — bot không giao: "
                     f"{html.escape(muse_team.short(text))}")
        pm_note(f"Bot KHÔNG giao việc {what} \"{muse_team.short(text, 80)}\" cho {busy_line}: mỗi Muse tối đa "
                f"{muse_team.MAX_SLOTS} việc, mỗi loại 1 việc. Giao cho Muse còn nhận loại này (xem TÌNH TRẠNG ĐỘI), "
                f"hoặc [[giao: rảnh | ...]] để bot tự chọn / xếp hàng chờ.")
    queued = [tid for tid, to in made if not to]
    if queued:
        general_send(f"📥 <b>{', '.join(queued)}</b> vào hàng chờ: bot giao cho Muse rảnh đầu tiên"
                     + (f" ({parts} {'đoạn' if segment else 'video'})" if parts > 1 else "")
                     + f"\n{html.escape(muse_team.short(text, 1500))}")
    made = [(tid, to) for tid, to in made if to]
    if len(made) > 1:
        general_send(f"📋 <b>{lead} giao cùng 1 việc cho {len(made)} Muse</b>: "
                     + ", ".join(f"{tid} → {html.escape(to)}" for tid, to in made)
                     + (f" ({parts} {'đoạn' if segment else 'video'})" if parts > 1 else "")
                     + f"\n{html.escape(muse_team.short(text, 1500))}")
    for tid, _ in made:
        team_dispatch(tid, "giao", text, announce=len(made) == 1)


def pm_note(line):
    """PM: ghi 1 dong bot can bao PM (lenh khong thuc hien duoc); team_tick gui kem tinh trang doi."""
    update_state(lambda s: s.setdefault("pm_notes", []).append(line[:400]))


def team_cmd_tinhtrang(args):
    """[[tinhtrang: đội]]: PM hoi tinh trang doi -> team_tick gui ngay khi PM ranh."""
    if muse_team.config()["led"]:
        update_state(lambda s: s.__setitem__("pm_ask", True))


def team_cmd_kichban(args):
    """[[kichban: M1 | ...]]: luu kich ban chot cho video mau (ban v1, v2...); bot tu kem khi giao theo mau do."""
    sid = muse_team.sample_id(args[0]) if args else None
    text = "\n".join((args[1] if len(args) > 1 else "").splitlines()).strip()[:muse_team.SCRIPT_MAX_CHARS]
    samples = load_state().get("samples") or {}
    if not sid or not text:
        general_send("⚠️ Lệnh chốt kịch bản cần dạng <code>[[kichban: M1 | toàn bộ phân kịch]]</code>.")
        return
    if sid not in samples:
        general_send(f"⚠️ Chỉ huy chốt kịch bản cho <b>{sid}</b> nhưng bot không có video mẫu này. Video mẫu đang có: "
                     f"{html.escape(', '.join(sorted(samples))) or '—'}")
        return

    def save(state):
        scripts = state.setdefault("scripts", {})
        old = scripts.get(sid)
        if old and old["text"] == text:
            return old["v"], False
        v = (old or {}).get("v", 0) + 1
        scripts[sid] = {"v": v, "text": text, "at": time.time()}
        return v, True
    v, changed = update_state(save)
    logger.info(f"Doi Muse: kich ban {sid} v{v} ({len(text)} ky tu, {'moi' if changed else 'khong doi'})")
    general_send(f"📝 <b>Kịch bản chốt {sid} — bản v{v}</b>" + ("" if changed else " (giống bản trước)")
                 + f" · {len(text)} ký tự. Giao \"theo video mẫu {sid}\" thì bot tự kèm bản này cho Muse.\n"
                 f"<blockquote expandable>{html.escape(muse_team.short(text, 2500))}</blockquote>")


def _task_from(args, verb):
    tid = muse_team.task_id(args[0]) if args else None
    task = (load_state().get("tasks") or {}).get(tid) if tid else None
    if not task or (verb != "danhgia" and (len(args) < 2 or not args[1])):
        general_send(f"⚠️ Lệnh <b>{verb}</b> của chỉ huy không hợp lệ: không có việc "
                     f"<b>{html.escape(args[0] if args else '?')}</b> hoặc thiếu nội dung.")
        return None
    if task["status"] in muse_team.CLOSED_STATUSES:
        general_send(f"ℹ️ Việc <b>{task['id']}</b> đã {muse_team.STATUS_LABEL[task['status']]}, bot bỏ qua lệnh "
                     f"<b>{verb}</b> của chỉ huy.")
        return None
    if task["status"] == "hang":
        general_send(f"ℹ️ Việc <b>{task['id']}</b> còn trong hàng chờ (chưa giao cho Muse nào), bot bỏ qua lệnh "
                     f"<b>{verb}</b>.")
        pm_note(f"{task['id']} còn trong hàng chờ, chưa có Muse làm: bot bỏ qua lệnh {verb}.")
        return None
    if verb != "danhgia" and task["to"] not in team_workers():
        general_send(f"⚠️ {html.escape(task['to'])} không còn trong đội, bot không chuyển lệnh <b>{verb}</b> "
                     f"của chỉ huy cho việc {task['id']}.")
        return None
    return task


def team_cmd_nhan(args):
    task = _task_from(args, "nhan")
    if task:
        team_dispatch(task["id"], "nhan", args[1])


def team_cmd_lamlai(args):
    task = _task_from(args, "lamlai")
    if task:
        team_fail(task, "", args[1])


def team_cmd_danhgia(args):
    task = _task_from(args, "danhgia")
    if not task:
        return
    if task["status"] not in ("bao", "lam", "can_xem"):  # vd chi huy cham 2 lan cho 1 bao cao
        general_send(f"ℹ️ <b>{task['id']}</b> đang {muse_team.STATUS_LABEL.get(task['status'], task['status'])}, "
                     f"chưa có báo cáo mới để chấm. Bot bỏ qua điểm chỉ huy vừa ghi.")
        return
    raw, note = (args[1] if len(args) > 1 else ""), (args[2] if len(args) > 2 else "")
    score = muse_team.parse_score(raw)
    label = muse_team.score_label(score, raw)
    if score is None:
        logger.warning(f"Doi Muse: khong doc duoc diem {raw!r} cua {task['id']}, coi nhu dat")
    if score is not None and score < studio_pass_score(task):
        team_fail(task, label, note or "Chưa đạt yêu cầu.")
    else:
        team_pass(task, label, note)


KH_INTERIM_MIN_SCORE = 5  # viec nguoi dung: video cham tu muc nay (duoi muc dat) van gui khach ban tam + diem
KH_MOVE_MAX = 2  # viec nguoi dung: Muse khong nop file -> chuyen Muse khac toi da chung nay lan


def khach_pool(task):
    """Nhom Muse nhan viec nguoi dung theo loai (video: nhom video; loai khac: nhom chinh + du phong)."""
    pools = khach.config()["pools"]
    if muse_team.task_kind(task) == "video":
        return list(pools["video"])
    return list(pools["other"]) + list(pools["fallback"])


def khach_other_workers(task):
    """Muse khac (trong doi, trong nhom cua loai viec, chua tung bo viec nay) co the nhan lai viec nguoi dung."""
    skip = set(task.get("avoid") or []) | {task.get("to")}
    workers = set(team_workers())
    return [w for w in khach_pool(task) if w in workers and w not in skip]


def team_fail(task, label, note):
    """Chua dat (diem duoi muc dat / chi huy yeu cau lam lai): luu ket qua luot nay vao lich su, bao Telegram bang chu
    (khong gui anh / video), gui nhan xet cho Muse lam lai; qua max_rounds lan thi dung, bao chu.
    Viec nguoi dung co video cham tu KH_INTERIM_MIN_SCORE: van gui khach (ban tam, kem diem, bao dang lam lai; het
    luot lam lai thi la ban cuoi)."""
    cfg = muse_team.config()
    now = time.time()
    score = muse_team.parse_score(label)
    round_files = [f for f in (load_state().get("tasks") or {}).get(task["id"], {}).get("files") or []
                   if Path(f).is_file()]
    interim = (task.get("req") and score is not None and score >= KH_INTERIM_MIN_SCORE
               and any(muse_team.is_video(f) for f in round_files))
    # viec khach khong co tep ket qua vi THIEU DAU VAO (anh tham chieu, ten san pham...): lam lai khong giup gi ->
    # dung ngay, khach_tick bao khach dung ly do + giu mo ta de khach chi can gui bo sung (R5 2026-11-21)
    missing = bool(task.get("req")) and not round_files and khach.missing_input(note)
    # viec khach ma Muse KHONG nop file (im lang / chi hua "dang dung"): lam lai voi chinh Muse do thuong cung im ->
    # dua ve hang cho cho Muse KHAC trong nhom (R15 2026-11-23, Muse4)
    others = [] if (missing or round_files or not task.get("req")
                    or len(task.get("avoid") or []) >= KH_MOVE_MAX) else khach_other_workers(task)

    def bump(state):
        t = state["tasks"][task["id"]]
        t.setdefault("history", []).append({"part": t.get("part", 1), "round": t.get("round", 0), "score": label,
                                            "note": note, "files": t["files"], "at": now})
        del t["history"][:-TEAM_HISTORY_KEEP]
        t["files"], t["updated"] = [], now
        t["round"] = t.get("round", 0) + 1
        if others:
            t["avoid"] = (t.get("avoid") or []) + [t["to"]]
            t.update(status="hang", to="", queue=[], round=0, done="", report=[], nudged=False, sent_at=0)
        elif missing:
            t["status"], t["queue"], t["missing"] = "can_xem", [], note
            if label:
                t["score"] = label
        elif t["round"] > cfg["max_rounds"]:
            t["status"], t["queue"] = "can_xem", []
            if label:
                t["score"] = label
        else:
            t["status"] = "cho"  # cho gui yeu cau lam lai (duyet tay: cho chu bam Gui)
        return dict(t)
    t = update_state(bump)
    pl = muse_team.part_label(t)
    if interim:  # gui khach ngay (luong rieng), danh dau "dang gui" de khach_tick khong dong yeu cau giua chung
        kh_sending_now.add(t["req"])
        update_state(lambda s: (s.get("requests") or {}).get(t["req"], {}).update(sending=time.time()))
        unit = f"video {t.get('part', 1)}/{t['parts']}" if t.get("parts", 1) > 1 else ""
        last = t["status"] == "can_xem"  # het luot lam lai: ban nay la ban cuoi (van kem diem)
        spawn(functools.partial(khach_deliver, score=label, interim=not last), t["id"], t["req"], round_files,
              " — ".join(x for x in (unit, "bản tốt nhất đội làm được" if last else "") if x))
    line = (f"❌ <b>{t['id']}</b> ({html.escape(task['to'])}){' ' + pl if pl else ''}: chưa đạt"
            + (f" <b>{html.escape(label)}</b>" if label else "") + f" — {html.escape(muse_team.short(note, 600))}")
    if others:
        line += (f"\n{html.escape(task['to'])} không nộp kết quả: bot chuyển việc của người dùng sang Muse khác "
                 f"({html.escape(', '.join(others))} còn trong nhóm).")
        general_send(line)
        topic_send(task["to"], line)
        return
    if missing:
        line += "\nThiếu đầu vào từ người dùng, làm lại không giúp được: bot dừng việc này và nhờ người dùng bổ sung."
        general_send(line)
        topic_send(t["to"], line)
        return
    if t["status"] == "can_xem":
        line += (f"\nĐã chưa đạt {t['round']} lần (tối đa làm lại {cfg['max_rounds']} lần): bot dừng việc này. "
                 f"Bạn xem giúp trong topic {html.escape(t['to'])} · kết quả cuối: /ketqua {t['id']}")
        general_send(line)
        topic_send(t["to"], line)
        return
    line += f"\nChưa đạt lần {t['round']} · Muse làm lại lần {t['round']}/{cfg['max_rounds']}."
    general_send(line)
    topic_send(t["to"], line)
    team_dispatch(t["id"], "lamlai", (f"Điểm {label}. " if label else "") + note, announce=False)


def save_character_lock(task):
    """Bo nhan vat vua dat: chep anh vao CHAR_DIR/<Muse>/<ma viec>/ (giu cac bo khac) de khoa cho cac viec sau."""
    try:
        folder = muse_team.save_lock(char_dir(), task)
    except OSError as e:
        logger.warning(f"Khong luu duoc bo nhan vat {task['id']}: {e}")
        return
    if not folder:
        return
    bound = muse_team.sample_refs(task.get("text"))
    logger.info(f"Doi Muse: luu bo nhan vat {task['id']} cua {task['to']} -> {folder} (mau {bound or 'chung'})")
    general_send(f"🔐 Đã khoá bộ nhân vật <b>{task['id']}</b> của {html.escape(task['to'])}"
                 + (f" cho video mẫu {', '.join(bound)}" if bound else " (bộ chung)")
                 + ": bot tự đính kèm khi giao việc theo video mẫu.")


def team_pass(task, label, note):
    """Dat: viec 1 video thi dong; viec nhieu video thi cho Muse lam video tiep. Anh / video da dat gui vao topic."""
    now = time.time()

    def apply(state):
        t = state["tasks"][task["id"]]
        files = list(t["files"])
        t["passed_files"] = t.get("passed_files", []) + files
        t.setdefault("part_files", {})[str(t.get("part", 1))] = files  # file dat cua tung phan (xuong phim: tung canh)
        t["passed_report"] = list(t["report"])
        vids = [f for f in files if muse_team.is_video(f)]
        if vids:  # video dat cua video / doan nay (noi doan dung)
            t.setdefault("part_videos", {})[str(t.get("part", 1))] = vids[0]
        t.setdefault("scores", []).append(label)
        t.update(score=label, note=note, files=[], updated=now)
        if t.get("stage") == "hinh":  # buoc tao hinh dat: giu anh, cho lam buoc 2 = video
            t["look_files"] = [f for f in files if Path(f).suffix.lower() in IMAGE_EXT]
            t.update(stage="video", round=0, status="cho", nudged=False, qc_returns=0)
            t["queue"] = [{"kind": "tiep", "text": muse_team.look_done_text(t, label, note)}]
        elif t.get("part", 1) < t.get("parts", 1):
            t.update(part=t.get("part", 1) + 1, round=0, status="cho", nudged=False, qc_returns=0)
            t["queue"] = [{"kind": "tiep", "text": (studio.next_part_text(t, label, note) if t.get("project")
                                                    else muse_team.next_part_text(t, label, note))}]
        else:
            t.update(status="dat", queue=[])
        return dict(t), files
    t, files = update_state(apply)
    if t.get("project"):  # xuong phim: cat ket qua dat vao ho so du an (kich ban, anh thiet ke, storyboard...)
        try:
            studio_keep(t, files)
        except Exception:
            logger.exception(f"Xuong phim: loi luu ket qua dat {t['id']}")
    if muse_team.is_character_set(t) and not t.get("req"):
        save_character_lock(t)
    # vua dat buoc tao hinh: con o phan 1 ma chuyen "cho" (dat 1 video / doan thi phan da tang len >= 2)
    look_done = t["status"] == "cho" and t.get("part", 1) == 1
    done = t["part"] - 1 if t["status"] == "cho" else t["part"]
    unit = "đoạn" if t.get("segment") else "video"
    pl = (" bước 1 tạo hình" if look_done else f" {unit} {done}/{t['parts']}" if t.get("parts", 1) > 1 else "")
    line = (f"✅ <b>{t['id']}</b> ({html.escape(t['to'])}){pl} đạt <b>{html.escape(label)}</b>"
            + (f" — {html.escape(muse_team.short(note, 600))}" if note else ""))
    if not look_done and muse_team.is_video_task({**t, "files": files}):
        info = muse_team.video_info({"report": t.get("passed_report")})
        line += "".join(f"\n{name}: {html.escape(info[key])}" for name, key in
                        (("Link tải", "link"), ("Caption", "caption"), ("Hashtag", "hashtag")) if info[key])
    nxt = (f"\nBot giữ {len(t.get('look_files') or [])} ảnh tạo hình, cho {html.escape(t['to'])} làm bước 2 (video) "
           f"từ các ảnh này." if look_done
           else f"\nBot cho {html.escape(t['to'])} làm {unit} {t['part']}/{t['parts']}." if t["status"] == "cho"
           else f"\nĐủ {t['parts']} đoạn: bot đang nối thành 1 video." if t.get("segment") else "\nĐã đóng việc.")
    shown = [f for f in files if Path(f).is_file()]
    general_send(line + nxt + (f" Ảnh/video đã đạt gửi trong topic {html.escape(t['to'])}." if shown else ""))
    videos = [f for f in shown if muse_team.is_video(f)]
    # viec cua nguoi dung: gui ket qua cho nguoi dung (KHONG dang bai), roi gui topic, roi xoa video da gui khach
    kh_args = ((t["id"], t["req"], shown, f"video {done}/{t['parts']}" if t.get("parts", 1) > 1 else "")
               if t.get("req") and not look_done else None)
    if kh_args:  # khach_tick khong dong yeu cau "loi" trong luc dang gui ket qua (R1 2026-11-20: bao loi roi moi giao)
        kh_sending_now.add(t["req"])
        update_state(lambda s, rid=t["req"]: (s.get("requests") or {}).get(rid, {}).update(sending=time.time()))
    if t.get("req"):
        pass
    elif t.get("segment") and t["status"] == "dat":
        spawn(team_stitch, t)
    elif t.get("project") and t["status"] == "dat":  # xuong phim: khau xong -> bot giao khau sau / chu duyet
        spawn(studio_advance, t["id"])
    if t.get("req") or t.get("project"):  # viec du an: chu duyet ban cuoi roi moi hoi dang
        pass
    elif videos and not t.get("segment"):  # dang video dat qua kenh trong Bang dang bai (hoi bang nut / tu dong)
        try:
            team_offer_post(t, done, videos[0], muse_team.video_info({"report": t.get("passed_report")}))
        except Exception:
            logger.exception(f"Loi khi hoi dang video {t['id']}")
    elif not look_done and not t.get("segment"):  # Muse chi gui link video: tai link da giu vao hang doi
        try:
            team_post_links(t)
        except Exception:
            logger.exception(f"Loi khi dang link video {t['id']}")
    topic = topics().get(t["to"])
    if not topic:
        if kh_args:
            spawn(functools.partial(khach_deliver, score=label), *kh_args)
        return
    target = tg_target(f"{group_id()}/{topic}")
    caption = plain(line)

    def publish():
        sent_videos = []
        if kh_args:
            try:
                sent_videos = khach_deliver(*kh_args, drop=False, score=label)
            except Exception:
                logger.exception(f"Loi khi gui ket qua {t['id']} cho nguoi dung")
        try:
            send_text(target, line + nxt)
            if shown and not muse_team.config()["show_failed_media"]:  # bat show_failed_media: da gui luc Muse nop
                team_send_files(target, [f for f in shown if Path(f).is_file()], caption)
        except Exception:
            logger.exception(f"Khong gui duoc ket qua dat {t['id']} vao topic {t['to']}")
        finally:
            if kh_args:
                khach_drop_videos(t["id"], sent_videos)
    spawn(publish)


def team_stitch(t):
    """Viec chia doan vua dat doan cuoi: noi video cac doan (theo thu tu) thanh 1 video, gui topic + hoi dang."""
    parts = [(t.get("part_videos") or {}).get(str(k)) for k in range(1, t.get("parts", 1) + 1)]
    missing = [str(k + 1) for k, f in enumerate(parts) if not f or not Path(f).is_file()]
    if missing:
        general_send(f"⚠️ <b>{t['id']}</b>: thiếu file video đoạn {', '.join(missing)}, bot không nối được. Xem từng "
                     f"đoạn trong topic {html.escape(t['to'])}.")
        return
    out = (studio_dir(t["project"]) / "ban_dung_tho.mp4" if t.get("project")
           else team_files_dir(t["id"]) / f"{t['id']}_full.mp4")
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        final, err = (video_sample.concat(parts, out, crf=18, preset="medium") if t.get("project")
                      else video_sample.concat(parts, out))
    except Exception as e:
        final, err = None, f"{type(e).__name__}: {e}"
    if not final:
        logger.warning(f"Doi Muse: noi doan {t['id']} loi: {err}")
        general_send(f"⚠️ <b>{t['id']}</b>: nối {len(parts)} đoạn bị lỗi ({html.escape(err[:300])}).")
        return
    _, line, _ = video_sample.check(final)
    update_state(lambda s: s["tasks"][t["id"]].update(final=final, updated=time.time()))
    logger.info(f"Doi Muse: noi {len(parts)} doan {t['id']} -> {final} ({line})")
    general_send(f"🎬 <b>{t['id']}</b> ({html.escape(t['to'])}): đã nối {len(parts)} đoạn thành 1 video — "
                 f"{html.escape(line)}. Video gửi trong topic {html.escape(t['to'])}.")
    topic = topics().get(t["to"])
    if topic:
        team_send_files(tg_target(f"{group_id()}/{topic}"), [final],
                        f"🎬 {t['id']} — " + (f"bản dựng thô {t['project']} ({len(parts)} cảnh)" if t.get("project")
                                             else f"video hoàn chỉnh ({len(parts)} đoạn)"))
    if t.get("project"):
        studio_advance(t["id"], rough=final)
        return
    try:
        team_offer_post(t, 1, final, muse_team.video_info({"report": t.get("passed_report")}))
    except Exception:
        logger.exception(f"Loi khi hoi dang video {t['id']}")


# ---------- kiem tra ky thuat video nop (video_sample.check) ----------

qc_hashes = {}  # (duong dan, kich thuoc, mtime) -> md5


def _video_hash(path):
    st = Path(path).stat()
    key = (str(path), st.st_size, st.st_mtime)
    if key not in qc_hashes:
        qc_hashes[key] = video_sample.file_hash(path)
    return qc_hashes[key]


def old_video_hashes(tasks, own):
    """md5 cac video da nop truoc day (moi viec, ca cac lan chua dat), tru lan nop dang xet cua viec own."""
    out = set()
    for t in tasks.values():
        files = list(t.get("passed_files") or []) + [f for h in t.get("history") or [] for f in h.get("files") or []]
        if t["id"] != own:
            files += t.get("files") or []
        for f in files:
            if muse_team.is_video(f) and Path(f).is_file():
                try:
                    out.add(_video_hash(f))
                except OSError:
                    pass
    out.update(load_state().get("gone_video_md5") or [])  # video da gui khach roi xoa khoi may (khach_drop_videos)
    return out


GONE_MD5_KEEP = 500


def team_qc_return(task, tasks):
    """Do video vua nop (1 lan / lan nop, ghi vao task["qc"] cho bao cao). Loi nang va con luot tra lai: bot gui Muse
    lam lai ngay (khong qua chi huy, khong tinh luot cham), tra ve True."""
    vids = [f for f in task["files"] if muse_team.is_video(f) and Path(f).is_file()]
    if not vids or not muse_team.config()["video"]:  # doi khong dung skill video: khong do ky thuat
        return False
    sig = "v2|" + "|".join(vids)
    if task.get("qc_sig") != sig:
        target = task.get("target")
        if not target:  # viec giao truoc khi bot luu chuan: lay tu video mau nhac trong mo ta viec
            saved = load_state().get("samples") or {}
            sid = next((x for x in video_sample.sample_refs(task.get("text")) if x in saved), None)
            target = video_sample.target_of(saved[sid]) if sid else {}
        target = target or {"sound": False}  # viec khong theo mau: chi bat trung file
        if muse_team.keeps_frames(task):  # long tieng / phu de: khung den / trang co san trong video goc khong la loi
            target = dict(target, frames=False)
        try:
            hard, line, _ = video_sample.check(vids[0], target, task.get("segment"),
                                               old_video_hashes(tasks, task["id"]))
        except Exception as e:
            logger.warning(f"Doi Muse: khong do duoc video {task['id']}: {e}")
            hard, line = [], f"bot không đo được video ({type(e).__name__})"
        logger.info(f"Doi Muse: do video {task['id']}: {line} | loi: {hard or 'khong'}")
        update_state(lambda s: s["tasks"][task["id"]].update(
            qc_sig=sig, qc_hard=hard, qc=[line] + [f"LỖI — {h}" for h in hard]))
        task = load_state()["tasks"][task["id"]]
    hard, used = task.get("qc_hard") or [], task.get("qc_returns", 0)
    if not hard or used >= muse_team.QC_RETURNS:
        return False
    line, now = (task.get("qc") or [""])[0], time.time()
    text = muse_team.qc_text(hard, line, muse_team.QC_RETURNS - used - 1)

    def back(s):
        t = s["tasks"][task["id"]]
        t.setdefault("history", []).append({"part": t.get("part", 1), "round": t.get("round", 0), "score": "bot đo",
                                            "note": "; ".join(hard), "files": t["files"], "at": now})
        del t["history"][:-TEAM_HISTORY_KEEP]
        t.update(qc_returns=used + 1, files=[], updated=now)
        t["queue"].append({"kind": "qc", "text": text})
    update_state(back)
    pl = muse_team.part_label(task)
    note = (f"🔁 <b>{task['id']}</b> ({html.escape(task['to'])}){' ' + pl if pl else ''}: bot trả lại, chưa đưa chỉ huy "
            f"— {html.escape('; '.join(hard))} (lần {used + 1}/{muse_team.QC_RETURNS}, không tính lượt chấm).")
    general_send(note)
    topic_send(task["to"], note)
    return True


# ---------- /dang: xem / dieu khien AutoPost, lay video tu Google Drive vao hang doi ----------
# Trang thai + dieu khien qua file (social_post/post_control.py): AutoPost doc auto_post_control.json moi vong quet (tam
# dung / dang lai ngay), ghi auto_post_events.jsonl moi ket qua -> bot bao ve topic cua profile. Lay video tu Drive
# rieng tu: social_post/drive_fetch.py chay tren trinh duyet cua profile. State chung: "autopost_events_at" (offset da
# bao), "drive_results" {ma: {"profile", "items": [{id, name}]}}, "drive_seq".
DANG_DATA = "dang:"  # + "<r|l|p|c|s>:<profile>" (lam moi / dang lai / tam dung / tiep tuc / bat AutoPost), "g:<ma>:<so>"
DANG_WORDS = {"thulai": "l", "danglai": "l", "lai": "l", "ngay": "l", "retry": "l", "dung": "p", "tamdung": "p",
              "pause": "p", "tiep": "c", "tieptuc": "c", "chay": "c", "resume": "c", "bat": "c"}
DRIVE_KEEP = 20
DRIVE_SHOW = 10
drive_busy = set()


def plain_word(text):
    """'Thử lại' -> 'thulai' (bo dau, viet thuong, bo khoang trang)."""
    flat = unicodedata.normalize("NFKD", text.replace("đ", "d").replace("Đ", "D"))
    return re.sub(r"[^a-z0-9]", "", "".join(c for c in flat if not unicodedata.combining(c)).lower())


def dang_profiles():
    """Profile tick Tu dong dang (bat ky nen tang) hoac con file trong hang doi."""
    names = [p for p, f in (auto_post_flags_all() or {}).items() if any(f)]
    if SOCIAL_QUEUE_DIR.is_dir():
        names += [d.name for d in SOCIAL_QUEUE_DIR.iterdir()
                  if d.is_dir() and d.name not in names and post_control.queue_files(d.name)]
    return sorted(names)


def dang_text(profile):
    if not profile:
        return (post_control.overview(dang_profiles())
                + "\n\n<i>Chi tiết 1 profile: bấm nút hoặc <code>/dang tên_profile</code>.</i>")
    entry = muse_team.post_channels().get(profile)
    label = muse_team.channel_label(profile, entry) if entry else "Chưa có trong Bảng đăng bài"
    flags = auto_post_flags(profile)
    if flags is not None and not any(flags):
        label += "\n⚠️ Chưa tick Tự động đăng (dashboard FoxProfile)"
    return (post_control.profile_report(profile, label)
            + f"\n\n<i>Lệnh: <code>/dang {html.escape(profile)} thulai</code> · <code>dung</code> · <code>tiep</code> · "
              f"<code>drive từ khoá</code> hoặc <code>drive link</code> (lấy video từ Google Drive của "
              f"{html.escape(profile)} vào hàng đợi)</i>")


def dang_keyboard(profile):
    kb = types.InlineKeyboardMarkup(row_width=2)
    p = profile or ""
    if len(f"{DANG_DATA}x:{p}".encode()) > 64:  # gioi han callback_data cua Telegram
        return None
    paused = post_control.is_paused(profile or None)
    btns = [types.InlineKeyboardButton("🔄 Làm mới", callback_data=f"{DANG_DATA}r:{p}")]
    if profile:
        btns.append(types.InlineKeyboardButton("🔁 Đăng lại ngay", callback_data=f"{DANG_DATA}l:{p}"))
    btns.append(types.InlineKeyboardButton(("▶️ Tiếp tục" if paused else "⏸ Tạm dừng") + ("" if profile else " tất cả"),
                                           callback_data=f"{DANG_DATA}{'c' if paused else 'p'}:{p}"))
    if not post_control.autopost_status()["running"]:
        btns.append(types.InlineKeyboardButton("▶️ Bật AutoPost", callback_data=f"{DANG_DATA}s:{p}"))
    kb.add(*btns)
    if not profile:
        kb.add(*[types.InlineKeyboardButton(f"📤 {n}"[:40], callback_data=f"{DANG_DATA}r:{n}")
                 for n in dang_profiles()[:8] if len(f"{DANG_DATA}r:{n}".encode()) <= 64])
    return kb


def dang_send(chat_id, thread, text, kb=None):
    try:
        return bot.send_message(chat_id, text[:4000], parse_mode="HTML", reply_markup=kb, message_thread_id=thread,
                                link_preview_options=types.LinkPreviewOptions(is_disabled=True))
    except Exception as e:
        logger.warning(f"/dang: khong gui duoc tin: {e}")
        return None


def dang_ensure_running():
    """Bat AutoPost neu chua chay. Tra dong bao them ('' neu dang chay san)."""
    try:
        if post_control.start_autopost():
            logger.info("/dang: da mo AutoPost")
            return "\n▶️ AutoPost chưa chạy, bot đã mở (cửa sổ Muse2tele_AutoPost)."
    except Exception as e:
        logger.exception("/dang: khong mo duoc AutoPost")
        return f"\n⚠️ AutoPost chưa chạy và bot không mở được: {html.escape(str(e))}"
    return ""


def dang_do(action, profile):
    """Thuc hien 1 hanh dong (l / p / c / s). Tra dong bao HTML."""
    who = html.escape(profile) if profile else "tất cả profile"
    if action == "l":
        post_control.request_retry(profile)
        return (f"🔁 Đã yêu cầu AutoPost đăng lại ngay {who}: video lỗi (failed) được đưa về hàng đợi, các đích đang "
                f"chờ thử lại được chạy ngay ở vòng quét tới (≤ 1 phút)." + dang_ensure_running())
    if action == "p":
        post_control.set_paused(profile, True)
        again = f"/dang {html.escape(profile)} tiep" if profile else "/dang tiep"
        return f"⏸ Đã tạm dừng đăng {who}. Bài đang đăng dở (nếu có) vẫn chạy nốt. Tiếp tục: <code>{again}</code>"
    if action == "c":
        post_control.set_paused(profile, False)
        return f"▶️ Tiếp tục đăng {who}." + dang_ensure_running()
    if action == "s":
        return dang_ensure_running() or "🟢 AutoPost đang chạy rồi."
    return ""


def dang_command(m):
    words = m.text.split()[1:]
    thread = topic_of(m)
    profile = None
    if words:
        profile = next((p for p in muse_sync.fox_profiles() if p.casefold() == words[0].casefold()), None)
        if profile:
            words = words[1:]
    if not profile and thread is not None:
        chat = target_for(m)
        profile = chat["profile"] if chat else None
    if words and plain_word(words[0]) == "drive":
        query = " ".join(words[1:]).strip()
        if not profile or not query:
            bot.reply_to(m, "Gõ <code>/dang tên_profile drive từ khoá</code> hoặc <code>/dang tên_profile drive link</code> "
                            "(trong topic của profile thì bỏ tên), vd <code>/dang Muse9 drive LONG TAM Tap 8 phu de "
                            "cung</code>, <code>/dang Muse9 drive https://drive.google.com/file/d/.../view</code>.",
                         parse_mode="HTML")
            return
        file_id = drive_file_id(query)
        if file_id:  # link / id file Drive: tai thang, khong can tim
            spawn(dang_drive_get, m.chat.id, thread, profile, {"id": file_id, "name": ""})
        else:
            spawn(dang_drive_search, m.chat.id, thread, profile, query)
        return
    action = DANG_WORDS.get(plain_word("".join(words))) if words else None
    if words and not action:
        bot.reply_to(m, "Lệnh: <code>/dang [profile]</code> xem hàng đợi · <code>thulai</code> đăng lại ngay · "
                        "<code>dung</code> tạm dừng · <code>tiep</code> tiếp tục · <code>drive từ khoá</code> lấy video "
                        "từ Google Drive.", parse_mode="HTML")
        return
    if action == "l" and not profile:
        bot.reply_to(m, "Đăng lại profile nào? Gõ <code>/dang tên_profile thulai</code>.", parse_mode="HTML")
        return
    if action:
        dang_send(m.chat.id, thread, dang_do(action, profile))
    dang_send(m.chat.id, thread, dang_text(profile), dang_keyboard(profile))


def on_dang_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới điều khiển được việc đăng bài.")
        return
    action, _, rest = c.data[len(DANG_DATA):].partition(":")
    thread = getattr(m, "message_thread_id", None) if getattr(m, "is_topic_message", False) else None
    if action == "g":
        sid, _, idx = rest.partition(":")
        found = (load_state().get("drive_results") or {}).get(sid)
        try:
            bot.edit_message_reply_markup(m.chat.id, m.message_id, reply_markup=None)
        except Exception:
            logger.debug("Khong go duoc nut Drive", exc_info=True)
        if not found or not idx.isdigit() or int(idx) >= len(found["items"]):
            bot.answer_callback_query(c.id, "Đã huỷ." if idx == "x" else "Danh sách này đã cũ, tìm lại nhé.")
            return
        item = found["items"][int(idx)]
        bot.answer_callback_query(c.id, "Đang tải về...")
        spawn(dang_drive_get, m.chat.id, thread, found["profile"], item)
        return
    profile = rest or None
    note = dang_do(action, profile) if action in ("l", "p", "c", "s") else ""
    bot.answer_callback_query(c.id, re.sub(r"<[^>]+>", "", note)[:190] if note else "Đã làm mới.")
    try:
        bot.edit_message_text(dang_text(profile)[:4000], m.chat.id, m.message_id, parse_mode="HTML",
                              reply_markup=dang_keyboard(profile),
                              link_preview_options=types.LinkPreviewOptions(is_disabled=True))
    except ApiTelegramException as e:
        if "not modified" not in str(e):
            logger.warning(f"/dang: khong sua duoc tin: {e}")
    if note and action != "s":
        dang_send(m.chat.id, thread, note)


DRIVE_LINK_RE = re.compile(r"drive\.google\.com/(?:file/d/|open\?(?:.*&)?id=|uc\?(?:.*&)?id=)([\w-]{20,})")


def drive_file_id(text):
    """'https://drive.google.com/file/d/<id>/view?...', '...open?id=<id>' -> '<id>'; tu khoa thuong -> None."""
    m = DRIVE_LINK_RE.search(text)
    return m.group(1) if m else None


def dang_drive_search(chat_id, thread, profile, query):
    if profile in drive_busy:
        dang_send(chat_id, thread, f"⏳ Bot đang làm việc với Google Drive của {html.escape(profile)}, đợi xong nhé.")
        return
    drive_busy.add(profile)
    try:
        dang_send(chat_id, thread, f"🔎 Đang tìm “{html.escape(query)}” trên Google Drive của {html.escape(profile)}"
                                   f" (AutoPost đang đăng trên profile này thì đợi đăng xong)...")
        code, out = social_run(["drive_fetch.py", "--profile", profile, "--search", query], 15 * 60)
    finally:
        drive_busy.discard(profile)
    found = []
    for line in out.splitlines():
        if line.startswith("RESULT "):
            try:
                found.append(json.loads(line[7:]))
            except ValueError:
                pass
    if not found:
        why = ("AutoPost vẫn đang dùng trình duyệt của profile này, thử lại sau" if code == 7 else
               "Drive chưa đăng nhập trên profile này" if code == 3 else
               "không có video nào khớp" if code == 2 else last_log_line(out) or f"mã thoát {code}")
        dang_send(chat_id, thread, f"☁️ Không lấy được danh sách từ Drive của {html.escape(profile)}: "
                                   f"{html.escape(why)}.")
        return
    items = found[:DRIVE_SHOW]

    def add(state):
        state["drive_seq"] = state.get("drive_seq", 0) + 1
        sid = str(state["drive_seq"])
        res = state.setdefault("drive_results", {})
        res[sid] = {"profile": profile, "items": items}
        for old in list(res)[:-DRIVE_KEEP]:
            res.pop(old)
        return sid
    sid = update_state(add)
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(*[types.InlineKeyboardButton(f"📥 {it['name']}"[:64], callback_data=f"{DANG_DATA}g:{sid}:{i}")
             for i, it in enumerate(items)])
    kb.add(types.InlineKeyboardButton("✖️ Huỷ", callback_data=f"{DANG_DATA}g:{sid}:x"))
    more = f" (hiện {DRIVE_SHOW} file đầu, gõ từ khoá cụ thể hơn để lọc)" if len(found) > DRIVE_SHOW else ""
    dang_send(chat_id, thread, f"☁️ <b>{len(found)} video</b> trên Drive của {html.escape(profile)} khớp "
                               f"“{html.escape(query)}”{more}. Chọn file để đưa vào hàng đợi đăng "
                               f"(mỗi lần 1 file):", kb)


def drive_to_queue(profile, item):
    """Tai 1 file Drive (item {"id", "name"}) cua profile vao hang doi dang (drive_fetch.py). Tra (duong dan, ly do loi)."""
    if profile in drive_busy:
        return None, "bot đang làm việc khác với Google Drive của profile này, đợi xong rồi thử lại"
    drive_busy.add(profile)
    try:
        code, out = social_run(["drive_fetch.py", "--profile", profile, "--get", item["id"], "--name", item["name"]],
                               40 * 60)
    finally:
        drive_busy.discard(profile)
    saved = [ln[6:].strip() for ln in out.splitlines() if ln.startswith("SAVED ")]
    if code != 0 or not saved:
        return None, ("AutoPost vẫn đang dùng trình duyệt của profile này, thử lại sau" if code == 7 else
                      "Google Drive chưa đăng nhập trên trình duyệt của profile này" if code == 3 else
                      "không tìm thấy / không mở được file trên Drive" if code == 2 else
                      "quá 40 phút chưa xong" if code == -1 else last_log_line(out) or f"mã thoát {code}")
    return Path(saved[-1]), ""


def queued_line(profile, dest, muse="", gate=False):
    """Video da vao hang doi dang cua profile: ghi yeu cau bo dang bai (chua co bo), tra dong bao (HTML).
    gate: video cho chu duyet sau bo dang bai (the duyet)."""
    targets, labels = review_targets(profile)
    if targets and post_kit.missing(dest, targets):
        post_kit.write_request(dest, profile, targets, muse)
    then = (" rồi gửi thẻ duyệt; bấm ✅ Duyệt đăng thì AutoPost mới đăng" if gate else ", xong thì AutoPost đăng")
    line = (f"✅ Đã đưa <b>{html.escape(dest.name)}</b> vào hàng đợi đăng của {html.escape(profile)}. "
            f"{html.escape(muse or profile)} sẽ làm bộ đăng bài (tiêu đề, caption, hashtag, 3 cover){then}"
            f"{' lên ' + ', '.join(labels) if labels else ''}.")
    if not targets:
        line += f"\n⚠️ {html.escape(profile)} chưa tick Tự động đăng / chưa có trong Bảng đăng bài: AutoPost chưa đăng."
    if not post_control.autopost_status()["running"]:
        line += "\n🔴 AutoPost không chạy: bấm ▶️ Bật AutoPost trong <code>/dang</code>."
    return line


def dang_drive_get(chat_id, thread, profile, item):
    label = item["name"] or f"file Drive {item['id']}"  # gui bang link: chua biet ten, dung ten file tai ve
    if profile in drive_busy:
        dang_send(chat_id, thread, f"⏳ Bot đang làm việc với Google Drive của {html.escape(profile)}, đợi xong rồi "
                                   f"chọn lại nhé.")
        return
    dang_send(chat_id, thread, f"📥 Đang tải <b>{html.escape(label)}</b> từ Drive của {html.escape(profile)} "
                               f"(file lớn mất vài phút)...")
    dest, why = drive_to_queue(profile, item)
    if not dest:
        dang_send(chat_id, thread, f"❌ Chưa lấy được {html.escape(label)}: {html.escape(why)}")
        return
    dang_send(chat_id, thread, queued_line(profile, dest))


# ---------- chu de / tag cua video -> kenh (Bang dang bai "topics", social_post/post_routes.py) ----------
# 2026-11-19: 1 Muse co the lam video cho nhieu kenh. Muse ghi "topic" (chu de / tag) trong bo dang bai; video DAU TIEN
# cua 1 chu de moi -> bot hoi chu dang o dau (nut bat / tat tung kenh, Luu, Khong dang); tra loi ghi vao post_map.json
# "topics" va tu do moi video cung chu de tu dang len dung cac kenh do. AutoPost CHO (khong dang) video cua chu de chua
# chon. Profile dang "thu chu de" (Claude tu chay): tu chon kenh mac dinh cua profile, chi bao chu. Xoa chu de tren
# FoxProfile (Bang dang bai) -> video sau cua chu de do bot hoi lai. Khong can doi Muse.
TOPIC_DATA = "tpc:"  # + "t:<ma>:<so>" (bat / tat 1 kenh), "s:<ma>" (luu), "n:<ma>" (khong dang chu de nay)
TOPIC_ASK_MAX = 40   # so nut kenh toi da tren the hoi
TOPIC_VIDEO_EXT = (".mp4", ".mov", ".webm", ".m4v", ".mkv")
TOPIC_SITE = {"fanpage": "FB", "tiktok": "TikTok", "youtube": "YouTube"}


def topic_labels(profile):
    """Ten cac chu de lien quan toi profile (tag tren kenh profile dang toi, chu de da chon khong dang): Muse ghi dung
    lai."""
    profiles, routes = post_routes.load(post_routes.MAP_FILE)
    return post_routes.source_topics(profiles, routes, post_routes.load_tags(), profile)


def topic_candidates(profile):
    """(kenh co the chon [(platform, key, holder, nhan)], chon san [so thu tu]) hoac None neu khong hoi duoc FoxProfile.
    Kenh = moi kenh trong Bang dang bai tren nen tang profile tick Tu dong dang; chon san = kenh mac dinh cua profile."""
    flags = auto_post_flags(profile)
    if flags is None:
        return None
    ticked = [t for (t, _), f in zip(POST_TARGET_KEYS, flags) if f]
    profiles, routes = post_routes.load(post_routes.MAP_FILE)
    names = {str(p.get("id")): p.get("name") or "" for e in profiles.values() for p in e.get("fanpages") or []
             if isinstance(p, dict)}
    dest = post_routes.destinations(profiles, routes, profile)
    owner = post_routes.holders(profiles)
    out, picked = [], []
    for platform in ticked:
        default = [k for k, _ in dest[platform]]
        others = sorted({v for (p, _), v in owner.items() if p == platform}, key=lambda kv: (kv[0], kv[1].lower()))
        keys = default + [k for _, k in others if k not in default]
        for key in keys:
            holder = owner.get((platform, post_routes._norm(platform, key)), ("", key))[0]
            name = names.get(key) or key if platform == "fanpage" else "@" + key
            label = f"{TOPIC_SITE[platform]} {name}" + (f" ({holder})" if holder and holder != profile else "")
            if key in default:
                picked.append(len(out))
            out.append((platform, key, holder, label))
    return out[:TOPIC_ASK_MAX], [i for i in picked if i < TOPIC_ASK_MAX]


def topic_picks(cands, picked):
    """{platform: [khoa kenh]} tu cac nut dang bat."""
    out = {p: [] for p in post_routes.PLATFORMS}
    for i in picked:
        if 0 <= i < len(cands):
            out[cands[i][0]].append(cands[i][1])
    return out


def topic_picks_text(cands, picked):
    labels = [cands[i][3] for i in picked if 0 <= i < len(cands)]
    return ", ".join(labels) if labels else "không đăng"


def topic_keyboard(aid, cands, picked):
    kb = types.InlineKeyboardMarkup()
    for i, (_, _, _, label) in enumerate(cands):
        kb.row(types.InlineKeyboardButton(("✅ " if i in picked else "⬜ ") + label[:56],
                                          callback_data=f"{TOPIC_DATA}t:{aid}:{i}"))
    kb.row(types.InlineKeyboardButton("💾 Lưu, tự đăng từ giờ", callback_data=f"{TOPIC_DATA}s:{aid}"),
           types.InlineKeyboardButton("🚫 Không đăng", callback_data=f"{TOPIC_DATA}n:{aid}"))
    return kb


def topic_ask_text(ask):
    videos = ask.get("videos") or []
    more = f" (+{len(videos) - 3} video)" if len(videos) > 3 else ""
    return (f"🏷 <b>{html.escape(ask['profile'])}</b> vừa làm video chủ đề MỚI <b>{html.escape(ask['label'])}</b>: "
            f"{html.escape(', '.join(videos[:3]))}{more}.\n"
            "Gắn tag chủ đề này vào kênh nào? Bấm để bật / tắt từng kênh rồi bấm 💾 Lưu: từ giờ mọi video cùng chủ "
            "đề TỰ ĐĂNG lên đúng các kênh mang tag đó. Chưa chọn thì AutoPost chưa đăng video của chủ đề này.\n"
            "(Tag thuộc từng kênh, sửa ở Bảng đăng bài trên FoxProfile; gỡ tag khỏi mọi kênh thì bot hỏi lại.)")


def scan_topic_asks():
    """Goi tu vong doi soat: video trong hang doi co chu de chua chon kenh -> hoi chu (1 lan / chu de)."""
    if not SOCIAL_QUEUE_DIR.is_dir():
        return
    tags = post_routes.load_tags()
    profiles_map, _ = post_routes.load(post_routes.MAP_FILE)
    found = {}
    for video in sorted(SOCIAL_QUEUE_DIR.glob("*/*")):
        if not video.is_file() or video.suffix.lower() not in TOPIC_VIDEO_EXT or post_kit.is_side_file(video):
            continue
        topic = str((post_kit.load_kit(video, partial=True) or {}).get("topic") or "")
        key, profile = post_routes.topic_key(topic), video.parent.name
        if not key or post_routes.topic_route(profiles_map, tags, profile, key, list(post_routes.PLATFORMS))[0] != "wait":
            continue
        aid = hashlib.sha1(f"{profile}|{key}".encode("utf-8")).hexdigest()[:10]
        found.setdefault(aid, {"profile": profile, "key": key, "label": topic, "videos": []})["videos"].append(
            video.name)
    asks = load_state().get("topic_asks") or {}
    sent = {}
    for aid, ask in found.items():
        if (asks.get(aid) or {}).get("sent"):
            continue
        profile = ask["profile"]
        got = topic_candidates(profile)
        if got is None:
            continue  # FoxProfile chua tra loi: vong sau
        cands, picked = got
        if trial_active(profile):  # Claude dang tu chay profile nay: kenh mac dinh, chi bao chu
            post_routes.pin_topic(profile, ask["key"], ask["label"], topic_picks(cands, picked))
            post_control.request_retry(profile)
            text = (f"🏷 {html.escape(profile)} (đang thử chủ đề): chủ đề mới <b>{html.escape(ask['label'])}</b> tự đăng "
                    f"lên kênh mặc định: {html.escape(topic_picks_text(cands, picked))}. Đổi trong Bảng đăng bài "
                    f"(FoxProfile).")
            with muse_team.in_team(team_of_profile(profile)):
                chat = next((c for c in mapped_chats() if c["profile"] == profile), None)
                review_say({"profile": profile, "chat": chat}, text)
            logger.info(f"{profile}: chu de moi '{ask['label']}' (thu chu de) -> kenh mac dinh")
            continue
        rec = {**ask, "cands": [list(c) for c in cands], "picked": picked, "at": time.time()}
        with muse_team.in_team(team_of_profile(profile)):
            chat = next((c for c in mapped_chats() if c["profile"] == profile), None)
            msg = review_say({"profile": profile, "chat": chat}, topic_ask_text(rec),
                             topic_keyboard(aid, cands, picked))
        if msg is None:
            continue
        rec["sent"] = True
        rec["msg"] = [msg.chat.id, msg.message_id]
        sent[aid] = rec
        logger.info(f"{profile}: chu de moi '{ask['label']}' ({len(ask['videos'])} video) -> hoi chu dang o dau")

    def keep(state):
        cur = state.setdefault("topic_asks", {})
        cur.update(sent)
        for aid in [a for a in cur if a not in found]:  # da chon (bang Telegram / FoxProfile) hoac het video
            cur.pop(aid)
    update_state(keep)


def on_topic_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới chọn được.")
        return
    action, _, rest = c.data[len(TOPIC_DATA):].partition(":")
    aid, _, idx = rest.partition(":")
    ask = (load_state().get("topic_asks") or {}).get(aid)
    if not ask:
        _drop_buttons(m)
        bot.answer_callback_query(c.id, "Chủ đề này đã chọn / không còn video.")
        return
    cands = [tuple(x) for x in ask.get("cands") or []]
    if action == "t":
        try:
            i = int(idx)
        except ValueError:
            bot.answer_callback_query(c.id)
            return

        def flip(state):
            rec = (state.get("topic_asks") or {}).get(aid)
            if rec is not None:
                now = set(rec.get("picked") or [])
                now ^= {i}
                rec["picked"] = sorted(now)
                return rec["picked"]
            return None
        picked = update_state(flip)
        if picked is None:
            bot.answer_callback_query(c.id)
            return
        try:
            bot.edit_message_reply_markup(m.chat.id, m.message_id, reply_markup=topic_keyboard(aid, cands, picked))
        except ApiTelegramException as e:
            logger.info(f"Khong sua duoc nut chu de: {e}")
        bot.answer_callback_query(c.id)
        return
    picked = ask.get("picked") or [] if action == "s" else []
    try:
        post_routes.pin_topic(ask["profile"], ask["key"], ask["label"], topic_picks(cands, picked))
    except (OSError, ValueError) as e:
        bot.answer_callback_query(c.id, f"Không lưu được: {e}"[:190])
        return
    update_state(lambda s: (s.get("topic_asks") or {}).pop(aid, None))
    post_control.request_retry(ask["profile"])
    _drop_buttons(m)
    where = topic_picks_text(cands, picked)
    logger.info(f"{ask['profile']}: chu chon chu de '{ask['label']}' -> {where}")
    bot.answer_callback_query(c.id, "Đã lưu.")
    bot.reply_to(m, f"✅ Chủ đề <b>{html.escape(ask['label'])}</b> của {html.escape(ask['profile'])}: "
                    + (f"tự đăng lên {html.escape(where)}." if picked else
                       "KHÔNG đăng (video của chủ đề này chuyển vào thư mục khong_dang).")
                    + " Đổi trong Bảng đăng bài (FoxProfile).", parse_mode="HTML")


def relay_autopost_events():
    """Goi tu vong doi soat: ket qua dang moi cua AutoPost -> topic cua profile (khong co topic: chat rieng chu bot)."""
    offset = load_state().get("autopost_events_at")
    events, new_offset = post_control.read_events(offset)
    if new_offset != offset:
        update_state(lambda s: s.__setitem__("autopost_events_at", new_offset))
    for ev in events:
        text = post_control.event_text(ev)
        if not text:
            continue
        profile = ev.get("profile") or ""
        with muse_team.in_team(team_of_profile(profile)):
            if topics().get(profile) and group_id():
                topic_send(profile, text)
            else:
                notify(text, parse_mode="HTML")
    try:
        engage_on_events(events)
    except Exception:
        logger.exception("Tuong tac cheo: loi tao dot moi")


# ---------- duyet dang (sau bo dang bai): Muse cua profile tick "Tu dong dang" gui video bang link ----------
# 2026-11-12: chi huy doi khong con quan ly dang bai. Profile tick "Tu dong dang" (Fanpage / TikTok / YouTube) tren
# dashboard: mac dinh (video_delivery "link") Muse khong dinh kem video nua ma gui dung 1 link moi video (Google Drive neu
# Muse da ket noi Drive, chua thi link tai tam; quy tac LINK_RULE_POST_TEXT).
# 2026-11-15: buoc duyet chuyen ra SAU bo dang bai. Tin Muse co link video -> bot tu tai video vao hang doi dang cua
# profile (Drive: drive_fetch.py tren trinh duyet profile; link tai: tai thang / qua trang Muse; tung link 1, AutoPost
# dang dung trinh duyet thi doi) va ghi <stem>.review.json canh video (auto_post.py KHONG dang video con file nay) ->
# Muse lam bo dang bai -> CHI KHI DU BO (tieu de, mo ta, hashtag, caption tung nen tang, 3 cover; thieu thi bot nho
# Muse bo sung dung phan thieu) bot gui THE DUYET vao topic: album 3 cover + tieu de / caption / hashtag + LINK video
# (Drive / link Muse gui; video khong co link moi gui file <= 49 MB), 4 nut:
#   🔁 Làm lại video   : bo video (chuyen sang <hang doi>\lam_lai\), GIU bo dang bai (state "kit_carry") -> video moi
#                        dau tien Muse gui (trong REVIEW_CARRY_DAYS ngay) dung lai bo nay.
#   📝 Làm lại post kit: giu video, xoa bo dang bai + cover, nho Muse lam bo moi (yeu cau co "redo") -> the moi.
#   ♻️ Làm lại tất     : bo ca video lan bo dang bai, nho Muse lam video moi.
#   ✅ Duyệt đăng      : xoa <stem>.review.json -> AutoPost dang theo lich.
# Muse gui lai link cu (dang xu ly / da yeu cau lam lai): bo qua, khong tai lai. State chung "post_reviews" {ma: {...,
# "status": tai | loi | kit | cho_duyet | duyet | lam_lai | lech | bo | doi (doi co chi huy) | cho / tu_choi (the cu)}},
# "post_review_seq", "kit_carry" {profile: [{"rid", "dir", "name", "at"}]}.
REVIEW_DATA = "preview:"  # + "<hanh dong>:<ma>": go / rv / rk / ra (the duyet), re (tai lai), force / drop (lech ten),
#                           ok / no (the cu truoc 2026-11-15)
REVIEW_ACTIVE = ("tai", "loi", "kit", "cho_duyet", "duyet", "lech", "doi", "cho")
REVIEW_DL_TRIES = 6  # AutoPost / /dang dang dung trinh duyet profile: thu lai, cach REVIEW_DL_WAIT giay
REVIEW_DL_WAIT = 120
# Tai video duyet loi (2026-11-23: o E: chua hang doi chap chon tu 22/11 23:25, Muse10 #391-393 dung "loi" ca dem):
# - loi phia BOT (o dia / trinh duyet / mang / AutoPost ban...): tu thu lai sau REVIEW_AUTO_RETRY giay, toi da
#   REVIEW_AUTO_TRIES lan, chi video Muse gui trong REVIEW_AUTO_AGE giay; o hang doi khong ghi duoc thi hoan, khong tinh
#   lan. Chu chi nhan bao lan loi dau + khi het luot.
# - loi phia MUSE (link het han / khong phai video / Drive khong co file / video qua lon): khong tu thu lai, nho Muse gui
#   lai link (link moi cung ten -> ban ghi loi cu tu bo).
REVIEW_AUTO_RETRY = 30 * 60
REVIEW_AUTO_TRIES = 12
REVIEW_AUTO_AGE = 2 * 86400
REVIEW_MUSE_FAULT_RE = re.compile(r"link hết hạn|không phải video|không tìm thấy / không mở được file trên Drive|"
                                  r"vượt giới hạn|\[40[0134]\]|\b40[34] (?:Forbidden|Not Found)", re.I)
REVIEW_RESEND_ASK = ("Bot KHÔNG tải được video \"{name}\" từ link bạn gửi ({link}): {why}. Hãy kiểm tra lại file rồi gửi "
                     "lại link tải được (Google Drive chia sẻ \"bất kỳ ai có đường liên kết\", hoặc link Muse còn hạn), "
                     "đúng quy định gửi video: VIDEO: <tên file .mp4> - <link>.")
_review_queue_warned = [0.0]  # luc bao "o hang doi loi" gan nhat (log 1 lan / REVIEW_AUTO_RETRY)
REVIEW_CARRY_DAYS = 3
REVIEW_TG_VIDEO_MAX = 49 * 1024 * 1024  # Bot API gui toi da 50 MB
REVIEW_VIDEO_EXT = {".mp4", ".mov", ".webm", ".m4v", ".mkv"}
_review_dl_locks = {}  # profile -> Lock: moi profile tai 1 link 1 luc (drive_fetch dung trinh duyet profile)
_review_dl_guard = threading.Lock()
review_card_inflight = set()
REVIEW_KEEP = 300
VIDEO_EXT_RE = re.compile(r"\.(?:mp4|mov|webm|m4v|mkv)\b", re.I)
OTHER_EXT_RE = re.compile(r"\.(?:png|jpe?g|webp|gif|mp3|wav|m4a|ogg|txt|md|pdf|zip|docx?|xlsx?|csv|json)\b", re.I)
URL_RE = re.compile(r"https?://[^\s<>\"'\])]+")
HREF_RE = re.compile(r"""href=["']([^"']+)["']""", re.I)
# link khong phai video Muse gui: bai da dang (Facebook / TikTok / YouTube...), trang Muse (tru kho file muse.ai/files)
NOT_VIDEO_LINK_RE = re.compile(r"https?://(?:[\w-]+\.)*(?:facebook\.com|fb\.watch|fb\.com|tiktok\.com|youtube\.com|"
                               r"youtu\.be|instagram\.com|t\.me|telegram\.org)/|https?://(?:www\.)?muse\.ai/(?!files/)",
                               re.I)
# Dong "VIDEO: <ten> -" khong co link: Muse hay gui link o tin ngay sau (the link rieng) -> ghep ten cho link do
VIDEO_LINE_RE = re.compile(r"^\W*VIDEO\s*:\s*(.+?\.(?:mp4|mov|webm|m4v|mkv))\s*[-–—:]?\s*$", re.I)
REVIEW_PAIR_SECONDS = 15 * 60
_review_pending = {}  # profile -> (luc, [ten video chua co link])
REVIEW_HOLD_DIR = SOCIAL_QUEUE_DIR.parent / "social_hold"  # video duyet lech ten: giu ngoai hang doi, cho chu quyet
# Link chuyen huong boc ngoai link that (trang Muse boc link ngoai thanh l.meta.ai/?u=<link>; Facebook / Google tuong
# tu): phai go ra truoc, khong thi link Drive bi coi la "link tai tam" (tai loi) va 1 video thanh 2 ban ghi duyet.
REDIRECT_LINK_RE = re.compile(r"https?://(?:l\.meta\.ai|lm?\.facebook\.com|l\.messenger\.com|l\.instagram\.com|"
                              r"(?:www\.)?google\.com/url)\b", re.I)


def unwrap_link(url):
    """'https://l.meta.ai/?u=https%3A%2F%2Fdrive.google.com%2F...' -> 'https://drive.google.com/...'."""
    for _ in range(3):
        if not REDIRECT_LINK_RE.match(url or ""):
            break
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        inner = next((query[k][0] for k in ("u", "q", "url") if query.get(k)), "")
        if not inner.startswith(("http://", "https://")):
            break
        url = inner
    return url


def video_words(name):
    """'LONG TAM Tap 9 - Phu de cung (1).mp4' -> {'long', 'tam', 'tap', '9', 'phu', 'de', 'cung', '1'}."""
    stem = re.sub(r"\.(?:mp4|mov|webm|m4v|mkv)$", "", (name or "").strip(), flags=re.I)
    flat = unicodedata.normalize("NFKD", stem.replace("đ", "d").replace("Đ", "D"))
    flat = "".join(c for c in flat if not unicodedata.combining(c)).lower()
    return set(re.findall(r"[a-z0-9]+", flat))


def same_video(claimed, real):
    """Ten Muse bao va ten file that la 1 video? Muse hay rut gon ten ('long-tam-tap-9-phu-de' vs 'LONG TAM Tap 9 -
    Lang Khong Ten - Phu de cung'): moi tu cua ten ngan nam trong ten dai. Thieu 1 ben: khong ket luan (True)."""
    a, b = video_words(claimed), video_words(real)
    return not a or not b or a <= b or b <= a


def drive_public_name(file_id):
    """Ten file Drive chia se "bat ky ai co link" (doc trang xem file, khong dang nhap); "" neu khong doc duoc."""
    try:
        r = requests.get(f"https://drive.google.com/file/d/{file_id}/view", timeout=(5, 10),
                         headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200 or "accounts.google.com" in r.url:
            return ""
        m = (re.search(r'<meta property="og:title" content="([^"]+)"', r.text)
             or re.search(r"<title>(.+?) - Google Drive</title>", r.text))
        return html.unescape(m.group(1)).strip() if m else ""
    except Exception:
        logger.debug(f"Khong doc duoc ten file Drive {file_id}", exc_info=True)
        return ""


def review_unlinked_names(msg):
    """Ten video tren cac dong 'VIDEO: <ten> -' khong kem link cua 1 tin Muse."""
    out = []
    for line in (msg.get("text") or "").splitlines():
        m = VIDEO_LINE_RE.match(line.strip())
        if m and not URL_RE.search(line):
            out.append(m.group(1).strip())
    return out


VIDEO_NAME_RE = re.compile(r"([^\s/\\:*?\"<>|]+(?:[ _-][^\s/\\:*?\"<>|]+)*?\.(?:mp4|mov|webm|m4v|mkv))\b", re.I)
REVIEW_REDO = ("Chủ đã TỪ CHỐI video \"{name}\" ({link}). Hãy làm lại video này: bản mới, tốt hơn, không gửi lại file "
               "cũ. Chủ nhắn thêm lý do / yêu cầu thì làm theo. Làm xong gửi lại đúng như quy định gửi video (mỗi video "
               "một dòng: VIDEO: <tên file .mp4> - <link>).")
REVIEW_REDO_VIDEO = ("Chủ yêu cầu LÀM LẠI VIDEO \"{name}\" ({link}). Bộ đăng bài (tiêu đề, mô tả, caption, cover) của "
                     "video này GIỮ NGUYÊN, chỉ làm lại video: bản mới tốt hơn, cùng nội dung để khớp bộ đăng bài, không "
                     "gửi lại file cũ. Chủ nhắn thêm lý do / yêu cầu thì làm theo. Làm xong gửi lại đúng như quy định "
                     "gửi video (mỗi video một dòng: VIDEO: <tên file .mp4> - <link>).")
REVIEW_REDO_ALL = ("Chủ yêu cầu LÀM LẠI TẤT CẢ cho video \"{name}\" ({link}): cả video lẫn bộ đăng bài. Hãy làm video "
                   "mới tốt hơn, không gửi lại file cũ; bộ đăng bài cũ bỏ, video mới tới bot sẽ nhờ làm bộ đăng bài mới. "
                   "Chủ nhắn thêm lý do / yêu cầu thì làm theo. Làm xong gửi lại đúng như quy định gửi video (mỗi video "
                   "một dòng: VIDEO: <tên file .mp4> - <link>).")
_delivery_cache = {"t": 0.0, "data": None}


def fox_profile_list():
    """Danh sach profile tren FoxProfile (dict nhu API /profiles); None neu khong hoi duoc."""
    try:
        data = muse_sync.FoxProfileBrowser("", log=logger.debug)._call("GET", "/profiles", timeout=15).json()
    except Exception as e:
        logger.debug(f"Khong doc duoc danh sach profile FoxProfile: {e}")
        return None
    return [x for x in data.get("profiles") or [] if x.get("name")]


def fox_switched_off():
    """Profile chu da TAT han: bo het tick Tu dong dang VA trinh duyet khong chay (2026-11-26: Muse9 tach khoi doi de
    test). Thong ke 8h/20h + quet kenh hang ngay bo qua, khong mo lai trinh duyet cua no."""
    rows = fox_profile_list() or []
    keys = ("auto_post_fanpage", "auto_post_tiktok", "auto_post_youtube")
    return {x["name"] for x in rows if not x.get("is_running") and not any(x.get(k) for k in keys)}


def autopost_delivery_all():
    """{profile tick it nhat 1 muc "Tu dong dang": "link" | "chat"} (cach Muse gui video, dashboard); None neu khong
    hoi duoc FoxProfile."""
    rows = fox_profile_list()
    if rows is None:
        return None
    held = held_flags_all()  # dang tat tam thoi: Muse van gui video nhu khi bat
    out = {x["name"]: "chat" if x.get("video_delivery") == "chat" else "link" for x in rows
           if x.get("auto_post_fanpage") or x.get("auto_post_tiktok") or x.get("auto_post_youtube")
           or any(held.get(x["name"]) or ())}
    _delivery_cache.update(t=time.time(), data=out)
    return out


def autopost_delivery(profile):
    """Nhu autopost_delivery_all cho 1 profile (doc lai FoxProfile toi da 1 lan / phut); None: khong tu dong dang."""
    if _delivery_cache["data"] is None or time.time() - _delivery_cache["t"] > 60:
        autopost_delivery_all()
    return (_delivery_cache["data"] or {}).get(profile)


PAGE_LINE_RE = re.compile(r"^\W*TRANG\s*:", re.I)


def review_pages(msg):
    """Link tren cac dong 'TRANG: <link>' (trang thong tin 48 gio cua video) trong 1 tin Muse."""
    src = msg.get("html") or html.escape(msg.get("text") or "")
    out = []
    for chunk in re.split(r"<br\s*/?>|</p>|</li>|</div>|\n", src):
        words = html.unescape(re.sub(r"<[^>]+>", " ", chunk))
        if not PAGE_LINE_RE.match(URL_RE.sub(" ", words).strip()):
            continue
        urls = [html.unescape(u) for u in HREF_RE.findall(chunk)] + [u.rstrip(".,;:!?") for u in URL_RE.findall(words)]
        for url in dict.fromkeys(unwrap_link(u) for u in urls):
            if url.startswith(("http://", "https://")) and url not in out:
                out.append(url)
    return out


def review_links(msg):
    """Link video trong 1 tin Muse: [{"kind": "drive" | "temp", "url", "file_id", "name"}] (moi link 1 lan)."""
    src = msg.get("html") or html.escape(msg.get("text") or "")
    out, seen = [], set()
    for chunk in re.split(r"<br\s*/?>|</p>|</li>|</div>|\n", src):
        urls = [html.unescape(u) for u in HREF_RE.findall(chunk)]
        words = html.unescape(re.sub(r"<[^>]+>", " ", chunk))
        urls += [u.rstrip(".,;:!?") for u in URL_RE.findall(words)]
        bare = URL_RE.sub(" ", words)  # chu cua dong, bo link: ten file, "VIDEO:"
        if PAGE_LINE_RE.match(bare.strip()):
            continue  # "TRANG: <link>" = trang thong tin cho chu xem (video_standard.INFO_PAGE), khong phai link video
        video_word = bool(VIDEO_EXT_RE.search(bare) or re.match(r"^\W*VIDEO\b", bare.strip()))
        for url in dict.fromkeys(unwrap_link(u) for u in urls):
            if not url.startswith(("http://", "https://")) or NOT_VIDEO_LINK_RE.match(url):
                continue
            file_id = drive_file_id(url)
            if file_id:
                if OTHER_EXT_RE.search(bare) and not video_word:
                    continue  # anh / file khac Muse up len Drive
            elif not (video_word or VIDEO_EXT_RE.search(url.split("?")[0])):
                continue
            ident = file_id or url
            if ident in seen:
                continue
            seen.add(ident)
            found = VIDEO_NAME_RE.search(bare) or VIDEO_NAME_RE.search(url.split("?")[0].rsplit("/", 1)[-1])
            out.append({"kind": "drive" if file_id else "temp", "url": url, "file_id": file_id or "",
                        "name": found.group(1).strip() if found else ""})
    return out


def review_buttons(rid):
    """Nut cua the cu (truoc 2026-11-15, status "cho"): Đăng = tai ve, lam bo dang bai roi duyet lai."""
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton("✅ Đăng", callback_data=f"{REVIEW_DATA}ok:{rid}"),
           types.InlineKeyboardButton("❌ Từ chối", callback_data=f"{REVIEW_DATA}no:{rid}"))
    return kb


def review_card_buttons(rid, topic=""):
    """topic (chu de bo dang bai): them nut "Duyet + tu duyet chu de nay" -> tao quy tac tu duyet (auto_review)."""
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton("🔁 Làm lại video", callback_data=f"{REVIEW_DATA}rv:{rid}"),
           types.InlineKeyboardButton("📝 Làm lại post kit", callback_data=f"{REVIEW_DATA}rk:{rid}"))
    kb.row(types.InlineKeyboardButton("♻️ Làm lại tất", callback_data=f"{REVIEW_DATA}ra:{rid}"),
           types.InlineKeyboardButton("✅ Duyệt đăng", callback_data=f"{REVIEW_DATA}go:{rid}"))
    if topic:
        kb.row(types.InlineKeyboardButton(f"✅ Duyệt + tự duyệt chủ đề «{muse_team.short(topic, 30)}»",
                                          callback_data=f"{REVIEW_DATA}gt:{rid}"))
    return kb


def review_retry_buttons(rid):
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton("🔄 Tải lại", callback_data=f"{REVIEW_DATA}re:{rid}"),
           types.InlineKeyboardButton("🗑 Bỏ", callback_data=f"{REVIEW_DATA}rx:{rid}"))
    return kb


def review_targets(profile):
    """Nen tang AutoPost se dang cho profile: (["tiktok", ...], ["TikTok", ...]) = tick Tu dong dang + co trong Bang
    dang bai."""
    entry = muse_team.post_channels().get(profile) or {}
    flags = auto_post_flags(profile) or (False, False, False)
    keys = [t for (t, k), f in zip(POST_TARGET_KEYS, flags) if f and entry.get(k)]
    _review_keys_cache[profile] = (time.time(), keys)
    return keys, [post_control.TARGET_LABEL[t] for t in keys]


_review_keys_cache = {}  # profile -> (luc, keys): vong doi soat hoi nhieu lan, khong goi FoxProfile moi lan


def review_keys(profile):
    """Nhu review_targets()[0], doc lai FoxProfile toi da 1 lan / phut moi profile."""
    when, keys = _review_keys_cache.get(profile) or (0, None)
    if keys is None or time.time() - when > 60:
        keys = review_targets(profile)[0]
    return keys


def review_video_link(rec):
    """Link xem video cua the duyet: link Drive (dang chuan) / link Muse gui; "" neu video khong den tu link."""
    url = unwrap_link(rec.get("url") or "")
    fid = rec.get("file_id") or drive_file_id(url)
    if fid:
        return f"https://drive.google.com/file/d/{fid}/view"
    return url if url.startswith(("http://", "https://")) else ""


def review_chat(rec):
    """Chat Muse cua ban ghi duyet (ban ghi tao tu file cho duyet khong co chat: tim theo profile)."""
    if rec.get("chat"):
        return rec["chat"]
    return next((c for c in mapped_chats() if c["profile"] == rec.get("profile")), None)


def review_say(rec, text, kb=None, m=None):
    """Bao ve 1 video duyet: tra loi tin m (the cu), topic cua profile, khong co thi muc General (doi co chi huy)."""
    try:
        if m is not None and hasattr(m, "message_id"):
            return bot.reply_to(m, text[:4000], parse_mode="HTML", reply_markup=kb,
                                link_preview_options=types.LinkPreviewOptions(is_disabled=True))
        chat = rec.get("chat") if rec.get("gate", True) else None
        if chat and chat.get("tg"):
            t = tg_target(chat["tg"])
            return bot.send_message(t.chat.id, text[:4000], parse_mode="HTML", reply_markup=kb,
                                    message_thread_id=t.message_thread_id,
                                    link_preview_options=types.LinkPreviewOptions(is_disabled=True))
        with muse_team.in_team(team_of_profile(rec.get("profile") or "")):
            return general_send(text, kb)
    except Exception:
        logger.exception(f"{rec.get('profile')}: khong bao duoc video duyet")
        return None


def review_offer(chat, target, msg):
    """Goi tu send_reply: tin Muse cua profile dang tu dong dang co link video -> bot tu tai ve hang doi dang (cho chu
    duyet sau khi Muse lam xong bo dang bai)."""
    if not chat or not autopost_delivery(chat["profile"]):
        return
    profile = chat["profile"]
    items = review_links(msg)
    named = {it["name"].lower() for it in items if it["name"]}
    loose = [n for n in review_unlinked_names(msg) if n.lower() not in named]
    when, pending = _review_pending.get(profile) or (0, [])
    pending = (pending if time.time() - when < REVIEW_PAIR_SECONDS else []) + loose
    for it in items:  # link khong ten: lay ten 'VIDEO: <ten> -' gan nhat chua co link (tin nay hoac tin truoc)
        if it["kind"] == "drive" and not it["name"] and pending:
            it["name"] = pending.pop(0)
    _review_pending[profile] = (time.time(), pending) if pending else (0, [])
    if not items:
        return
    for it in items:
        if it["kind"] == "drive":
            it["drive_name"] = drive_public_name(it["file_id"])
    pages = review_pages(msg)  # trang thong tin: 1 trang / video theo thu tu, hoac 1 trang chung
    for i, it in enumerate(items):
        page = pages[i] if len(pages) == len(items) else pages[0] if len(pages) == 1 else ""
        if page:
            it["page"] = page
    task = team_led_task(profile)
    if task:  # Muse dang lam viec cho doi co chi huy: chi huy cham dat thi bot tu dua link vao hang doi (team_post_links)
        def keep(state):
            reviews = state.setdefault("post_reviews", {})
            for it in items:
                state["post_review_seq"] = state.get("post_review_seq", 0) + 1
                reviews[str(state["post_review_seq"])] = dict(it, profile=profile, chat=chat, msg=msg["id"],
                                                              status="doi", tid=task["id"], t=time.time(), gate=False)
            for old in list(reviews)[:-REVIEW_KEEP]:
                reviews.pop(old)
        update_state(keep)
        logger.info(f"{profile}: {len(items)} link video cua {task['id']} giu lai, cho chi huy cham dat roi tu dang")
        return
    _, targets = review_targets(profile)
    for it in items:
        if not name_precheck(profile, chat, it):
            continue

        def add(state, it=it):
            reviews = state.setdefault("post_reviews", {})
            ident = it["file_id"] or it["url"]
            for old_rid, r in reversed(list(reviews.items())):
                if r.get("profile") == profile and (r.get("file_id") or r.get("url")) == ident:
                    if r.get("status") in REVIEW_ACTIVE + ("lam_lai", "tu_choi"):
                        return None, old_rid, r.get("status")
                    break
            name = (it.get("name") or "").lower()
            for r in reviews.values():  # link moi cho video tai loi (Muse gui lai): bo ban ghi loi cu, khong tu thu nua
                if name and r.get("profile") == profile and r.get("status") == "loi" \
                        and (r.get("name") or "").lower() == name:
                    r.update(status="bo", at=time.time(), retry_at=None)
            state["post_review_seq"] = state.get("post_review_seq", 0) + 1
            rid = str(state["post_review_seq"])
            reviews[rid] = dict(it, profile=profile, chat=chat, msg=msg["id"], status="tai", t=time.time(), gate=True)
            for old in list(reviews)[:-REVIEW_KEEP]:
                reviews.pop(old)
            return rid, None, None
        rid, old_rid, old_status = update_state(add)
        real = it.get("drive_name") or ""
        label = it["name"] or real or ("video trên Google Drive" if it["kind"] == "drive" else "video")
        if not rid:  # Muse gui lai link da nhan (nhac lai / gui bu): khong tai lai
            logger.info(f"{profile}: link video {label} da nhan (#{old_rid}, {old_status}) -> bo qua")
            try:
                plan_claim_old(profile, chat, old_rid)
            except Exception:
                logger.exception(f"Ke hoach kenh {profile}: loi xu ly link cu #{old_rid}")
            if old_status in ("lam_lai", "tu_choi"):
                review_say({"profile": profile, "chat": chat},
                           f"⚠️ {html.escape(profile)} gửi lại link cũ của <b>{html.escape(label)}</b> (#{old_rid}, "
                           f"chủ đã yêu cầu làm lại): bot bỏ qua, chờ video mới.")
            continue
        drive_line = ""
        if real and not same_video(it["name"], real):
            drive_line = (f"⚠️ <b>Tên file trên Drive khác tên Muse báo:</b> {html.escape(real)}. Tải về mà vẫn lệch "
                          f"thì bot giữ ngoài hàng đợi để bạn quyết.\n")
        elif real and real != label:
            drive_line = f"📄 Tên file trên Drive: {html.escape(real)}\n"
        text = (f"📥 <b>Video mới của {html.escape(profile)} (#{rid}):</b> {html.escape(label)}\n"
                f"🔗 <a href=\"{html.escape(it['url'])}\">"
                f"{'Link Google Drive' if it['kind'] == 'drive' else 'Link tải tạm'}</a>\n" + drive_line
                + f"Bot đang tải về hàng đợi đăng; {html.escape(profile)} làm đủ bộ đăng bài (tiêu đề, caption, "
                  f"hashtag, 3 cover) xong bot gửi thẻ duyệt: 🔁 Làm lại video / 📝 Làm lại post kit / ♻️ Làm lại tất / ✅ Duyệt đăng."
                + (f"\nDuyệt đăng thì AutoPost đăng lên {', '.join(targets)}." if targets else
                   f"\n⚠️ {html.escape(profile)} chưa có kênh đã tick trong Bảng đăng bài: duyệt rồi AutoPost vẫn "
                   f"chưa đăng."))
        review_say({"profile": profile, "chat": chat}, text)
        logger.info(f"{profile}: video moi {rid} ({it['kind']}) {label} -> tu tai ve, cho bo dang bai roi duyet")
        rec = dict(it, profile=profile, chat=chat, status="tai", gate=True)
        spawn(review_approve, rid, rec, None, team=chat.get("team"))


def review_hold_buttons(rid):
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton("✅ Vẫn đăng", callback_data=f"{REVIEW_DATA}force:{rid}"),
           types.InlineKeyboardButton("🗑 Bỏ", callback_data=f"{REVIEW_DATA}drop:{rid}"))
    return kb


def review_hold_decide(c, action, rid):
    """Nut cua video duyet lech ten (status "lech"): force = van dua vao hang doi, drop = bo (file giu nguyen cho)."""
    m = c.message

    def take(state):
        r = (state.get("post_reviews") or {}).get(rid)
        if not r or r.get("status") != "lech":
            return None
        r.update(status="tai" if action == "force" else "bo", at=time.time())
        return dict(r)
    rec = update_state(take)
    _drop_buttons(m)
    if not rec:
        bot.answer_callback_query(c.id, "Video này đã xử lý rồi.")
        return
    held, profile = Path(rec["held"]), rec["profile"]
    if action != "force":
        bot.answer_callback_query(c.id, "Đã bỏ.")
        bot.reply_to(m, f"🗑 Đã bỏ <b>{html.escape(held.name)}</b> (file vẫn ở <code>{html.escape(str(held.parent))}"
                        f"</code>).", parse_mode="HTML")
        return
    dest = SOCIAL_QUEUE_DIR / profile / held.name
    if not held.is_file() or dest.exists():
        review_set(rid, status="lech")
        bot.answer_callback_query(c.id, "Không chuyển được file.")
        bot.reply_to(m, f"❌ Không đưa được {html.escape(held.name)} vào hàng đợi: "
                        + ("file giữ lại không còn." if not held.is_file() else "hàng đợi đã có file cùng tên."),
                     parse_mode="HTML")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(held, dest)
    logger.info(f"{profile}: video duyet {rid} lech ten, chu van dang -> hang doi {dest}")
    bot.answer_callback_query(c.id, "Đã đưa vào hàng đợi đăng.")
    review_queued(rid, rec, dest, m)


def review_set(rid, **fields):
    update_state(lambda s: (s.get("post_reviews") or {}).get(rid, {}).update(fields))


def _drop_buttons(m):
    try:
        bot.edit_message_reply_markup(m.chat.id, m.message_id, reply_markup=None)
    except Exception:
        logger.debug("Khong go duoc nut duyet video", exc_info=True)


def on_review_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới duyệt được video.")
        return
    action, _, rid = c.data[len(REVIEW_DATA):].partition(":")
    if action in ("force", "drop"):
        review_hold_decide(c, action, rid)
        return
    if action in ("go", "gt", "rv", "rk", "ra"):
        review_card_decide(c, action, rid)
        return
    if action in ("re", "rx"):
        review_retry(c, action, rid)
        return
    if action == "pk":  # rid = ma bo dang bai
        postkit_retry(c, rid)
        return

    def take(state):  # the cu (Đăng / Từ chối truoc 2026-11-15)
        r = (state.get("post_reviews") or {}).get(rid)
        if not r or r.get("status") != "cho":
            return None, (r or {}).get("status")
        r.update(status="tai" if action == "ok" else "tu_choi", at=time.time(), gate=True)
        return dict(r), None
    rec, status = update_state(take)
    _drop_buttons(m)
    if not rec:
        bot.answer_callback_query(c.id, REVIEW_STATUS_NOTE.get(status, "Không còn thông tin video này."))
        return
    label = rec["name"] or "video"
    profile, chat = rec["profile"], rec["chat"]
    if action != "ok":
        bot.answer_callback_query(c.id, "Đã từ chối, nhờ Muse làm lại.")
        put_job({"kind": "ask", "chat": chat, "target": tg_target(chat["tg"]),
                 "text": REVIEW_REDO.format(name=label, link=rec["url"]) + redo_name_hint(label)})
        logger.info(f"{profile}: tu choi video {rid} {label} -> nho Muse lam lai")
        bot.reply_to(m, f"❌ Đã từ chối <b>{html.escape(label)}</b>. Bot đã nhờ {html.escape(profile)} làm lại; muốn "
                        f"nói lý do / yêu cầu thì nhắn thêm trong topic này.", parse_mode="HTML")
        return
    bot.answer_callback_query(c.id, "Đang tải video vào hàng đợi đăng...")
    bot.reply_to(m, f"📥 Đang tải <b>{html.escape(label)}</b> vào hàng đợi đăng của {html.escape(profile)} (file lớn "
                    f"mất vài phút). Muse làm bộ đăng bài xong bot gửi thẻ duyệt.", parse_mode="HTML")
    spawn(review_approve, rid, rec, m, team=chat.get("team"))


REVIEW_STATUS_NOTE = {"tai": "Đang tải video này.", "loi": "Video này chưa tải được, bấm Tải lại.",
                      "kit": "Đang chờ Muse làm bộ đăng bài.", "cho_duyet": "Video này đang chờ duyệt (thẻ mới nhất).",
                      "duyet": "Video này đã duyệt đăng.", "tu_choi": "Video này đã từ chối.",
                      "lam_lai": "Đã yêu cầu Muse làm lại video này.", "bo": "Video này đã bỏ.",
                      "lech": "Video này đang giữ ngoài hàng đợi (lệch tên)."}


def review_retry(c, action, rid):
    """Nut khi tai video loi: re = tai lai, rx = bo."""
    m = c.message

    def take(state):
        r = (state.get("post_reviews") or {}).get(rid)
        if not r or r.get("status") != "loi":
            return None, (r or {}).get("status")
        r.update(status="tai" if action == "re" else "bo", at=time.time())
        return dict(r), None
    rec, status = update_state(take)
    _drop_buttons(m)
    if not rec:
        bot.answer_callback_query(c.id, REVIEW_STATUS_NOTE.get(status, "Không còn thông tin video này."))
        return
    label = rec.get("name") or "video"
    if action == "rx":
        bot.answer_callback_query(c.id, "Đã bỏ.")
        bot.reply_to(m, f"🗑 Đã bỏ <b>{html.escape(label)}</b> (#{rid}).", parse_mode="HTML")
        return
    bot.answer_callback_query(c.id, "Đang tải lại...")
    bot.reply_to(m, f"📥 Đang tải lại <b>{html.escape(label)}</b> (#{rid})...", parse_mode="HTML")
    spawn(review_approve, rid, rec, None, team=(rec.get("chat") or {}).get("team"))


def review_download(rid, rec):
    """Tai video cua ban ghi duyet vao hang doi (moi profile 1 file 1 luc; trinh duyet profile dang ban thi doi roi
    thu lai). Tra (duong dan, ly do loi)."""
    profile = rec["profile"]
    with _review_dl_guard:
        lock = _review_dl_locks.setdefault(profile, threading.Lock())
    url = unwrap_link(rec.get("url") or "")
    if rec.get("kind") == "temp" and drive_file_id(url):  # ban ghi cu: link Drive boc l.meta.ai bi coi la link tam
        rec = dict(rec, kind="drive", url=url, file_id=drive_file_id(url))
        review_set(rid, kind="drive", url=url, file_id=rec["file_id"])
    with lock:
        dest, why = None, ""
        for attempt in range(REVIEW_DL_TRIES):
            try:
                if rec["kind"] == "drive":
                    name = rec["name"] if VIDEO_EXT_RE.search(rec["name"] or "") else ""
                    dest, why = drive_to_queue(profile, {"id": rec["file_id"], "name": name})
                else:
                    dest, why = review_fetch_temp(rid, rec)
            except Exception as e:
                logger.warning(f"{profile}: tai video duyet {rid} loi", exc_info=True)
                dest, why = None, f"lỗi {type(e).__name__}: {e}"
            if dest or not re.search(r"đang dùng trình duyệt|đang làm việc khác", why or ""):
                break
            logger.info(f"{profile}: video duyet {rid}: {why} -> thu lai sau {REVIEW_DL_WAIT}s "
                        f"({attempt + 1}/{REVIEW_DL_TRIES})")
            time.sleep(REVIEW_DL_WAIT)
        return dest, why


def review_fault(why):
    """Loi tai video duyet do ai: "muse" (link / file Muse gui hong) hay "bot" (o dia, trinh duyet, mang... tu thu lai)."""
    return "muse" if REVIEW_MUSE_FAULT_RE.search(why or "") else "bot"


def review_failed(rid, rec, why, m=None, auto=False):
    """Tai video duyet khong duoc: loi Muse -> nho Muse gui lai link; loi bot -> hen tu thu lai sau REVIEW_AUTO_RETRY.
    auto: lan tu thu lai (chi bao chu lan loi dau / khi het luot)."""
    profile, label = rec["profile"], rec["name"] or "video"
    head = f"❌ {html.escape(profile)}" + (f" ({html.escape(rec['tid'])})" if rec.get("tid") else "")
    head += f": chưa tải được <b>{html.escape(label)}</b> (#{rid}): {html.escape(why)}."
    if review_fault(why) == "muse":
        review_set(rid, status="loi", error=why, fault="muse", retry_at=None)
        chat = review_chat(rec)
        asked = bool(chat and chat.get("tg"))
        if asked:
            put_job({"kind": "ask", "chat": chat, "target": tg_target(chat["tg"]),
                     "text": REVIEW_RESEND_ASK.format(name=label, link=rec.get("url") or "", why=why)})
        logger.info(f"{profile}: video duyet {rid} loi phia Muse ({why})" + (" -> nho Muse gui lai link" if asked else ""))
        review_say(rec, head + (f" Lỗi ở link/file Muse gửi: bot đã nhờ {html.escape(profile)} gửi lại link." if asked
                                else f" Nhắn {html.escape(profile)} gửi lại link.") + " Hoặc bấm Tải lại.",
                   review_retry_buttons(rid), m)
        return
    tries = int(rec.get("auto_tries") or 0) + (1 if auto else 0)
    young = time.time() - float(rec.get("t") or 0) < REVIEW_AUTO_AGE
    if tries < REVIEW_AUTO_TRIES and young:
        review_set(rid, status="loi", error=why, fault="bot", auto_tries=tries,
                   retry_at=time.time() + REVIEW_AUTO_RETRY)
        logger.info(f"{profile}: video duyet {rid} loi phia bot ({why}) -> tu thu lai sau {REVIEW_AUTO_RETRY // 60} "
                    f"phut ({tries + 1}/{REVIEW_AUTO_TRIES})")
        if not auto or tries == 0:
            review_say(rec, head + f" Lỗi phía bot: bot tự thử lại sau {REVIEW_AUTO_RETRY // 60} phút (tối đa "
                                   f"{REVIEW_AUTO_TRIES} lần), hoặc bấm Tải lại ngay.", review_retry_buttons(rid), m)
        return
    review_set(rid, status="loi", error=why, fault="bot", auto_tries=tries, retry_at=None)
    logger.warning(f"{profile}: video duyet {rid} van loi sau {tries} lan tu thu lai: {why}")
    review_say(rec, head + (f" Bot đã tự thử lại {tries} lần không được" if tries else " Video gửi đã lâu")
               + f", không tự thử nữa: bấm Tải lại, hoặc nhắn {html.escape(profile)} gửi lại link.",
               review_retry_buttons(rid), m)


def review_queue_ok():
    """Thu muc hang doi dang ghi / xoa duoc (o E: ngoai hay rot ket noi): khong thi chua tu thu lai."""
    probe = SOCIAL_QUEUE_DIR / f".probe_{os.getpid()}"
    try:
        SOCIAL_QUEUE_DIR.mkdir(parents=True, exist_ok=True)
        probe.write_bytes(b"ok")
        ok = probe.read_bytes() == b"ok"
        probe.unlink()
        return ok
    except OSError as e:
        if time.time() - _review_queue_warned[0] > REVIEW_AUTO_RETRY:
            _review_queue_warned[0] = time.time()
            logger.warning(f"Hang doi dang {SOCIAL_QUEUE_DIR} khong ghi duoc ({type(e).__name__}: {e}): hoan tu tai lai "
                           f"video duyet")
        return False


def scan_review_retries():
    """Vong doi soat: video duyet loi phia bot toi hen (retry_at) -> tu tai lai. Ban ghi loi cu (truoc 2026-11-23,
    chua co retry_at) con trong REVIEW_AUTO_AGE va khong phai loi Muse: thu ngay."""
    now = time.time()

    def due(r):
        if r.get("status") != "loi" or r.get("fault") == "muse" or review_fault(r.get("error")) == "muse":
            return False
        if "retry_at" in r:
            return bool(r["retry_at"]) and r["retry_at"] <= now
        return now - float(r.get("t") or 0) < REVIEW_AUTO_AGE

    if not any(due(r) for r in (load_state().get("post_reviews") or {}).values()):
        return
    if not review_queue_ok():
        return

    def take(state):
        out = []
        for rid, r in (state.get("post_reviews") or {}).items():
            if due(r):
                r.update(status="tai", at=now)
                out.append((rid, dict(r)))
        return out
    for rid, rec in update_state(take):
        logger.info(f"{rec['profile']}: tu tai lai video duyet {rid} {rec.get('name') or ''} "
                    f"(lan {int(rec.get('auto_tries') or 0) + 1}/{REVIEW_AUTO_TRIES})")
        spawn(review_approve, rid, rec, None, True, team=(rec.get("chat") or {}).get("team"))


def review_approve(rid, rec, m=None, auto=False):
    """Tai video cua ban ghi duyet vao hang doi dang. rec["gate"]: True = cho chu duyet sau bo dang bai (Muse gui link,
    the cu bam Đăng); False = chi huy doi da cham dat (team_post_links) -> dang luon, bao vao General.
    m: tin the cu (tra loi vao do). auto: lan tu thu lai (scan_review_retries)."""
    profile = rec["profile"]
    dest, why = review_download(rid, rec)
    if not dest:
        review_failed(rid, rec, why, m, auto)
        return
    if auto:
        logger.info(f"{profile}: tu tai lai video duyet {rid} thanh cong")
    claimed = rec.get("name") or ""
    if rec["kind"] == "drive" and not same_video(claimed, dest.name):
        # Link Drive tro toi file khac video Muse bao (Muse dinh nham file): khong dang, giu ngoai hang doi cho chu
        held = REVIEW_HOLD_DIR / profile / dest.name
        held.parent.mkdir(parents=True, exist_ok=True)
        os.replace(dest, held)
        review_set(rid, status="lech", held=str(held), done=time.time())
        logger.warning(f"{profile}: video duyet {rid} lech ten ({claimed} / {dest.name}) -> giu o {held}")
        review_say(rec, f"⚠️ {html.escape(profile)}: link Drive tải về file <b>{html.escape(dest.name)}</b>, khác video "
                        f"Muse báo <b>{html.escape(claimed)}</b>. Bot chưa đưa vào hàng đợi (file để ở "
                        f"<code>{html.escape(str(held.parent))}</code>). Đúng video thì bấm Vẫn đăng, không thì Bỏ và "
                        f"nhắn {html.escape(profile)} gửi lại link.", review_hold_buttons(rid), m)
        return
    review_queued(rid, rec, dest, m)


def review_queued(rid, rec, dest, m=None):
    """Video da vao hang doi. gate: ghi file cho duyet (AutoPost chua dang), dung lai bo dang bai cua video vua bi
    "Làm lại video" neu co, xin bo dang bai; du bo thi the duyet (review_card_check)."""
    profile = rec["profile"]
    gate = rec.get("gate", True)
    dest, name_note = name_gate(rid, rec, dest, m)
    if not dest:
        return
    carried = None
    if gate:
        post_kit.write_review(dest, {"rid": rid, "profile": profile, "at": time.strftime("%Y-%m-%d %H:%M")})
        carried = review_apply_carry(profile, dest)
    review_set(rid, status="kit" if gate else "duyet", dest=str(dest), done=time.time(), kid=post_kit.kit_id(dest),
               carried=carried)
    logger.info(f"{profile}: video duyet {rid} -> hang doi {dest}" + (" (cho chu duyet)" if gate else "")
                + (f", dung lai bo dang bai cua #{carried}" if carried else ""))
    line = queued_line(profile, dest, profile, gate=gate) + name_note
    if carried:
        line += f"\n♻️ Dùng lại bộ đăng bài của #{carried} (video đã làm lại): thẻ duyệt gửi ngay."
    review_say(rec, line, None, m)
    if gate:
        review_card_check(dest)


# ---------- quy tac dat ten video theo tieu de: kiem tra khi nhan video (social_post/video_names.py) ----------
# Truoc khi tai (ten Muse bao) va sau khi tai (ten file that): trung ten video dang cho / da dang -> khong nhan, nho Muse
# doi ten; ban sua (-vN) -> bo ban cu chua dang khoi hang doi (thay_the\), ban cu da dang thi AutoPost giu ban sua cho
# toi khi chu xac nhan da xoa bai cu (scan_replace_requests). Video vao hang doi duoc doi sang ten chuan <khoa>[-vN].mp4.
NAME_DUP_DIR = "trung_ten"
NAME_DUP_ASK = ("Video \"{name}\" bị TRÙNG TÊN: {why}. Bot KHÔNG nhận video này. Theo quy tắc đặt tên video theo tiêu "
                "đề: nếu đây là video MỚI khác hẳn thì đặt tiêu đề mới và đặt tên file theo tiêu đề mới; nếu là BẢN SỬA "
                "của video đó thì đặt tên đúng {suggest}. Đổi tên (cả tên file trên Google Drive) rồi gửi lại link đúng "
                "dạng VIDEO: <tên file .mp4> - <link>.")


def redo_name_hint(name):
    key, ver = video_names.parse(name)
    if not key:
        return ""
    return (f" Theo quy tắc đặt tên video: bản làm lại đặt tên {video_names.canonical(key, ver + 1)} (giữ tên gốc, "
            f"thêm -v{ver + 1}); video mới khác hẳn thì tiêu đề mới, tên mới.")


def name_dup_report(profile, chat, name, res, m=None, rec=None):
    """Bao chu + nho Muse doi ten (trung ten)."""
    logger.warning(f"{profile}: video {name} trung ten ({res['why']}) -> khong nhan, goi y {res.get('suggest')}")
    review_say(rec or {"profile": profile, "chat": chat},
               f"⛔ {html.escape(profile)} gửi <b>{html.escape(name)}</b>: {html.escape(res['why'])}. Bot không nhận "
               f"(chống đăng 1 video 2 lần) và đã nhờ Muse đổi tên: video mới thì tiêu đề mới, bản sửa thì "
               f"<code>{html.escape(res.get('suggest') or '')}</code>.", None, m)
    if chat and chat.get("tg"):
        put_job({"kind": "ask", "chat": chat, "target": tg_target(chat["tg"]),
                 "text": NAME_DUP_ASK.format(name=name, why=res["why"], suggest=res.get("suggest") or "")})


def name_precheck(profile, chat, it):
    """Truoc khi tai: ten Muse bao trung video dang cho / da dang -> False (bao + nho doi ten). Khong co ten: True."""
    name = it.get("name") or it.get("drive_name") or ""
    if not name:
        return True
    ident = it.get("file_id") or it.get("url")
    if any(r.get("profile") == profile and (r.get("file_id") or r.get("url")) == ident
           for r in (load_state().get("post_reviews") or {}).values()):
        return True  # link da nhan (Muse gui lai link): review_offer tu bo qua, khong bao trung ten
    res = video_names.check(SOCIAL_QUEUE_DIR / profile, name)
    if res["action"] != "dup":
        return True
    name_dup_report(profile, chat, name, res)
    return False


def name_gate(rid, rec, dest, m=None):
    """Sau khi tai video vao hang doi: kiem tra ten (file that; ban Muse bao neu cao hon), doi sang ten chuan, bo ban cu
    chua dang. Tra (duong dan moi | None neu bi loai, dong bao them HTML)."""
    profile = rec["profile"]
    key, ver = video_names.parse(dest.name)
    claimed_key, claimed_ver = video_names.parse(rec.get("name") or "")
    if key and claimed_key == key and claimed_ver > ver:
        ver = claimed_ver
    res = video_names.check(dest.parent, video_names.canonical(key, ver, dest.suffix) if key else dest.name,
                            exclude=dest)
    if res["action"] == "dup":
        moved = video_names.move_aside(dest, post_kit.side_files(dest), NAME_DUP_DIR)
        review_set(rid, status="bo", error=res["why"], dest=str(moved or dest))
        name_dup_report(profile, review_chat(rec), rec.get("name") or dest.name, res, m, rec)
        return None, ""
    if res["action"] == "unknown":
        return dest, ""
    notes = []
    for _, old in res["old"]:  # ban cu chua dang trong hang doi: ban sua thay
        moved = video_names.move_aside(old, post_kit.side_files(old))
        update_state(lambda s, old=old: [r.update(status="bo", replaced_by=rid) for r in
                                         (s.get("post_reviews") or {}).values() if r.get("dest") == str(old)])
        logger.info(f"{profile}: ban sua {res['name']} thay {old.name} (chua dang) -> {moved}")
        notes.append(f"\n♻️ Bản sửa v{res['ver']}: bỏ bản cũ chưa đăng <b>{html.escape(old.name)}</b> khỏi hàng đợi.")
    if res["posted_ver"]:
        notes.append(f"\n♻️ Bản v{res['posted_ver']} của video này ĐÃ ĐĂNG: AutoPost chỉ đăng bản sửa sau khi bài cũ "
                     f"được xoá trên kênh (bot sẽ hỏi bạn xác nhận đã xoá).")
    if res["action"] == "bump":
        notes.append(f"\nℹ️ Tên trùng bản đã làm lại / đã bỏ: bot đặt là bản v{res['ver']}.")
    new = video_names.rename_with_side(dest, video_names.canonical(res["key"], res["ver"], dest.suffix),
                                       post_kit.side_files(dest))
    if new != dest:
        logger.info(f"{profile}: video {rid} doi ten chuan {dest.name} -> {new.name}")
        review_set(rid, dest=str(new))
    return new, "".join(notes)


# ---------- ban sua cho xoa bai cu (AutoPost ghi <stem>.replace.json) ----------
# Chu xac nhan da xoa -> social_post\data\removed_posts.json + yeu cau AutoPost xem lai ngay; bo ban sua -> thay_the\.
# State "replace_notes" {ma: {"path", "sig"}}: da bao chu (bao lai khi danh sach bai cu doi).
# Tu xoa bai cu (AUTO_DELETE_OLD_POSTS=1, mac dinh): bao chu xong bot chay social_post\delete_post.py tren trinh duyet
# profile GIU kenh, moi (ban, kenh) 1 lan tu dong (state "replace_auto" {"<khoa>|<ban>|<kenh>": {...}}); xoa duoc thi
# ghi removed_posts.json, het bai cu thi AutoPost dang ban sua ngay. Khong chac / loi -> bao chu, nut xac nhan tay +
# "Tu xoa lai".
REPLACE_DATA = "vrep:"  # + "ok:<ma>" (da xoa bai cu) / "no:<ma>" (bo ban sua) / "auto:<ma>" (tu xoa lai)
AUTO_DELETE_OLD = os.environ.get("AUTO_DELETE_OLD_POSTS", "1").strip() != "0"
REPLACE_DELETE_TIMEOUT = 40 * 60
_replace_locks = {}  # profile giu kenh -> Lock: 1 lan xoa / trinh duyet
_replace_guard = threading.Lock()
replace_inflight = set()
REMOVED_POSTS_FILE = HERE.parent / "social_post" / "data" / "removed_posts.json"
REPLACE_PLATFORM = {"fb": "Trang Facebook", "tt": "TikTok", "yt": "YouTube"}


def replace_target_label(hkey):
    pre, _, val = hkey.partition(":")
    if pre == "fb":
        for entry in muse_team.post_channels().values():
            for p in entry.get("fanpages") or []:
                if str(p.get("id")) == val and p.get("name"):
                    return f"Trang Facebook \"{p['name']}\""
        return f"Trang Facebook {val}"
    return f"{REPLACE_PLATFORM.get(pre, pre)} @{val}"


def scan_replace_requests():
    """Goi tu vong doi soat: ban sua dang cho xoa bai cu -> bao chu (1 lan / noi dung) kem nut xac nhan."""
    if not SOCIAL_QUEUE_DIR.is_dir():
        return
    notes = load_state().get("replace_notes") or {}
    live = {}
    for path in SOCIAL_QUEUE_DIR.glob("*/*" + video_names.REPLACE_SUFFIX):
        data = video_names.read_replace(path)
        if not data:
            continue
        rid = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:10]
        sig = json.dumps(data.get("old"), sort_keys=True, ensure_ascii=False)
        live[rid] = {"path": str(path), "sig": sig}
        if (notes.get(rid) or {}).get("sig") == sig:
            continue
        profile = data.get("profile") or path.parent.name
        video = Path(data.get("video") or "")
        rows = []
        for o in data.get("old") or []:
            when = (o.get("at") or "")[5:16].replace("T", " ")
            rows.append(f"• {html.escape(replace_target_label(o.get('hkey', '')))}: bản v{o.get('ver')} đăng {when}"
                        + (f" — <a href=\"{html.escape(o['url'])}\">link</a>" if o.get("url") else ""))
        todo = replace_auto_todo(data)
        auto = AUTO_DELETE_OLD and bool(todo)
        text = (f"♻️ <b>{html.escape(video.name)}</b> là BẢN SỬA (v{data.get('ver')}) của video đã đăng. Để không có 2 "
                f"bản trên cùng kênh, AutoPost CHỜ cho tới khi bài cũ được xoá:\n" + "\n".join(rows)
                + ("\n\n🗑 Bot đang TỰ XOÁ các bài cũ này (trình duyệt của profile giữ kênh), xong sẽ báo lại. Bài nào bot "
                   "không xoá được thì xoá tay rồi bấm ✅ Đã xoá bài cũ." if auto else
                   "\n\nXoá các bài cũ trên (hoặc bấm 🗑 Tự xoá lại) rồi bấm ✅ Đã xoá bài cũ, AutoPost sẽ đăng bản sửa.")
                + " Không muốn đăng bản sửa thì bấm 🗑 Bỏ bản sửa.")
        kb = replace_buttons(rid)
        with muse_team.in_team(team_of_profile(profile)):
            chat = next((c for c in mapped_chats() if c["profile"] == profile), None)
            sent = review_say({"profile": profile, "chat": chat}, text, kb)
        if sent is None:
            continue  # chua bao duoc: vong sau thu lai
        logger.info(f"{profile}: ban sua {video.name} cho xoa {len(rows)} bai cu -> da bao chu")
        live[rid]["sent"] = True
        if auto:
            spawn(replace_auto_delete, rid, str(path), False, team=team_of_profile(profile))

    def keep(state):
        cur = state.setdefault("replace_notes", {})
        for rid, info in live.items():
            if info.pop("sent", False):
                cur[rid] = info
        for rid in [r for r in cur if r not in live]:
            cur.pop(rid)
    update_state(keep)


def replace_buttons(rid):
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton("✅ Đã xoá bài cũ", callback_data=f"{REPLACE_DATA}ok:{rid}"),
           types.InlineKeyboardButton("🗑 Tự xoá lại", callback_data=f"{REPLACE_DATA}auto:{rid}"))
    kb.row(types.InlineKeyboardButton("🚫 Bỏ bản sửa", callback_data=f"{REPLACE_DATA}no:{rid}"))
    return kb


def replace_jobs(data):
    """[(hkey, ver, profile giu kenh)] cac bai cu can xoa cua 1 yeu cau (moi kenh + ban 1 lan)."""
    out = []
    for o in data.get("old") or []:
        job = (o.get("hkey") or "", int(o.get("ver") or 1), o.get("holder") or data.get("profile") or "")
        if job[0] and job[2] and job not in out:
            out.append(job)
    return out


def replace_auto_key(key, ver, hkey):
    return f"{key}|{ver}|{hkey}"


def replace_auto_todo(data):
    """Bai cu chua tu xoa lan nao (moi bai chi tu dong 1 lan; chu bam Tu xoa lai thi thu lai)."""
    tried = load_state().get("replace_auto") or {}
    return [j for j in replace_jobs(data) if replace_auto_key(data["key"], j[1], j[0]) not in tried]


def replace_auto_delete(rid, path_str, force=False):
    """Chay delete_post.py cho tung bai cu cua yeu cau; xoa duoc thi ghi removed_posts.json; het thi bo yeu cau va nho
    AutoPost dang ban sua ngay. Bao ket qua vao topic profile nguon."""
    if rid in replace_inflight:
        return
    replace_inflight.add(rid)
    try:
        path = Path(path_str)
        data = video_names.read_replace(path)
        if not data:
            return
        profile, video = data.get("profile") or path.parent.name, Path(data.get("video") or "")
        jobs = replace_jobs(data) if force else replace_auto_todo(data)
        lines, removed = [], []
        for hkey, ver, holder in jobs:
            update_state(lambda s, k=replace_auto_key(data["key"], ver, hkey): s.setdefault("replace_auto", {})
                         .__setitem__(k, {"at": time.time(), "status": "running"}))
            with _replace_guard:
                lock = _replace_locks.setdefault(holder, threading.Lock())
            with lock:
                logger.info(f"{profile}: tu xoa bai cu {data['key']} v{ver} tren {hkey} (trinh duyet {holder})")
                code, out = social_run(["delete_post.py", "--profile", holder, "--hkey", hkey, "--name", data["key"],
                                        "--ver", str(ver)], REPLACE_DELETE_TIMEOUT)
            res = {}
            for ln in out.splitlines():
                if ln.startswith("DELETE_RESULT="):
                    try:
                        res = json.loads(ln[len("DELETE_RESULT="):])
                    except ValueError:
                        pass
            status = res.get("status") or ("timeout" if code == -1 else f"loi {code}")
            update_state(lambda s, k=replace_auto_key(data["key"], ver, hkey): s.setdefault("replace_auto", {})
                         .__setitem__(k, {"at": time.time(), "status": status}))
            label = html.escape(replace_target_label(hkey))
            if status == "deleted":
                removed.append({"name": data["key"], "ver": ver, "hkey": hkey})
                lines.append(f"✅ {label}: đã xoá bản v{ver} ({res.get('deleted', 0)} bài)")
            else:
                why = {"not_found": "không tìm thấy bài (có thể đã xoá tay)",
                       "ambiguous": "không chắc bài nào (nhiều bài khớp), bot không xoá",
                       "timeout": "quá 40 phút chưa xong"}.get(status, res.get("message") or status)
                lines.append(f"⚠️ {label}: chưa xoá bản v{ver}: {html.escape(why)}")
        if removed:
            video_names.add_removed(REMOVED_POSTS_FILE, removed)
        left = [o for o in (video_names.read_replace(path) or {}).get("old") or []
                if {"name": data["key"], "ver": int(o.get("ver") or 1), "hkey": o.get("hkey")} not in removed]
        if not left:
            path.unlink(missing_ok=True)
            post_control.request_retry(profile)
        if not lines:
            return
        text = (f"🗑 Tự xoá bài cũ của <b>{html.escape(video.name)}</b>:\n" + "\n".join(lines)
                + ("\n\n✅ Hết bài cũ: AutoPost đăng bản sửa ngay theo lịch." if not left else
                   "\n\nBài chưa xoá được: xoá tay rồi bấm ✅ Đã xoá bài cũ (hoặc 🗑 Tự xoá lại)."))
        with muse_team.in_team(team_of_profile(profile)):
            chat = next((c for c in mapped_chats() if c["profile"] == profile), None)
            review_say({"profile": profile, "chat": chat}, text, replace_buttons(rid) if left else None)
    except Exception:
        logger.exception(f"Tu xoa bai cu {path_str}: loi")
    finally:
        replace_inflight.discard(rid)


def on_replace_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới xác nhận được.")
        return
    action, _, rid = c.data[len(REPLACE_DATA):].partition(":")
    info = (load_state().get("replace_notes") or {}).get(rid) or {}
    path = Path(info.get("path") or "")
    data = video_names.read_replace(path) if info else None
    _drop_buttons(m)
    if not data:
        bot.answer_callback_query(c.id, "Yêu cầu này đã xử lý / không còn.")
        return
    profile, video = data.get("profile") or path.parent.name, Path(data.get("video") or "")
    if action == "auto":
        if rid in replace_inflight:
            bot.answer_callback_query(c.id, "Bot đang xoá rồi, đợi kết quả.")
            return
        spawn(replace_auto_delete, rid, str(path), True, team=team_of_profile(profile))
        bot.answer_callback_query(c.id, "Bot đang tự xoá bài cũ...")
        bot.reply_to(m, f"🗑 Bot đang tự xoá các bài cũ của <b>{html.escape(video.name)}</b>, xong sẽ báo lại.",
                     parse_mode="HTML")
        return
    if action == "ok":
        video_names.add_removed(REMOVED_POSTS_FILE, [{"name": data["key"], "ver": o.get("ver"), "hkey": o.get("hkey")}
                                                    for o in data.get("old") or []])
        path.unlink(missing_ok=True)
        post_control.request_retry(profile)  # AutoPost xem lai ngay, khong doi het hen
        logger.info(f"{profile}: chu xac nhan da xoa bai cu cua {data['key']} -> dang ban sua {video.name}")
        bot.answer_callback_query(c.id, "Đã ghi nhận, AutoPost sẽ đăng bản sửa.")
        bot.reply_to(m, f"✅ Đã ghi nhận bài cũ đã xoá. AutoPost đăng <b>{html.escape(video.name)}</b> theo lịch.",
                     parse_mode="HTML")
        return
    moved = video_names.move_aside(video, post_kit.side_files(video)) if video.is_file() else None
    path.unlink(missing_ok=True)
    logger.info(f"{profile}: chu bo ban sua {video.name} -> {moved}")
    bot.answer_callback_query(c.id, "Đã bỏ bản sửa.")
    bot.reply_to(m, f"🗑 Đã bỏ bản sửa <b>{html.escape(video.name)}</b>, giữ bài cũ trên kênh"
                    + (f" (file ở <code>{html.escape(str(moved.parent))}</code>)." if moved else "."), parse_mode="HTML")


def review_apply_carry(profile, dest):
    """Bo dang bai giu lai khi chu bam "Làm lại video" (cu nhat truoc) -> chep sang video moi. Tra ma duyet cu / None."""
    def take(state):
        cut = time.time() - REVIEW_CARRY_DAYS * 86400
        keep = [x for x in (state.get("kit_carry") or {}).get(profile) or []
                if x.get("at", 0) >= cut and Path(x.get("dir", "")).is_dir()]
        item = keep.pop(0) if keep else None
        state.setdefault("kit_carry", {})[profile] = keep
        return item
    item = update_state(take)
    if not item:
        return None
    folder = Path(item["dir"])
    try:
        kit = post_kit.normalize(json.loads((folder / "kit.json").read_text(encoding="utf-8")))
        if not kit:
            return None
        for i, f in enumerate(sorted(folder.glob("cover*")), 1):
            post_kit.save_cover(dest, i, f.read_bytes(), f.suffix)
        kit["kit_id"] = post_kit.kit_id(dest)
        post_kit.save_kit(dest, kit, f"carry:{item['rid']}")
        post_kit.request_path(dest).unlink(missing_ok=True)  # AutoPost co the vua xin bo moi: khong nho Muse nua
        shutil.rmtree(folder, ignore_errors=True)
        return item["rid"]
    except Exception:
        logger.exception(f"{profile}: khong dung lai duoc bo dang bai {folder}")
        return None


def review_card_ready(video):
    """Du de gui the duyet: bo dang bai DU (tieu de, mo ta, hashtag, caption tung nen tang se dang, 3 cover). Thieu
    thi KHONG gui (khong con gui the thieu cover sau 1 gio): vong doi soat nho Muse bo sung phan thieu."""
    if post_kit.missing(video, review_keys(video.parent.name)):
        if not post_kit.request_path(video).exists():  # yeu cau da bi xoa (bo cu du theo luat cu): nho bo sung
            post_kit.write_request(video, video.parent.name, review_keys(video.parent.name), video.parent.name)
        return False
    return True


def review_card_check(video):
    """Video cho duyet da du bo dang bai ma chua gui the: gui (luong rieng). Tra True neu da xep gui."""
    info = post_kit.read_review(video)
    if info is None or info.get("card_at") or not video.is_file() or not review_card_ready(video):
        return False
    rid = str(info.get("rid") or "")
    key = rid or str(video)
    if key in review_card_inflight:
        return False
    review_card_inflight.add(key)
    spawn(review_card_send, rid, video, key)
    return True


def scan_review_cards():
    """Goi tu vong doi soat: video cho duyet nao du bo dang bai ma chua co the duyet thi gui."""
    if not SOCIAL_QUEUE_DIR.is_dir():
        return
    for marker in SOCIAL_QUEUE_DIR.glob("*/*" + post_kit.REVIEW_SUFFIX):
        stem = marker.name[:-len(post_kit.REVIEW_SUFFIX)]
        videos = [marker.with_name(stem + ext) for ext in REVIEW_VIDEO_EXT if marker.with_name(stem + ext).is_file()]
        if not videos:
            if time.time() - marker.stat().st_mtime > 3600:  # video da bi xoa / chuyen tay: bo file cho duyet mo coi
                marker.unlink(missing_ok=True)
            continue
        review_card_check(videos[0])


def review_card_text(rid, rec, video, kit, labels, link=""):
    """Noi dung the duyet: link video + du bo dang bai (tieu de, caption tung nen tang, hashtag, so cover)."""
    esc = html.escape

    def cut(text, n):
        text = " ".join(str(text or "").split())
        return text if len(text) <= n else text[:n - 1].rstrip() + "…"
    profile = rec.get("profile") or video.parent.name
    size = video.stat().st_size / (1024 * 1024)
    ffmpeg = video_sample.ffmpeg_exe()
    seconds = video_sample.probe_duration(video, ffmpeg) if ffmpeg else 0
    dur = f", {int(seconds) // 60}:{int(seconds) % 60:02d}" if seconds else ""
    keys = rec.get("_keys") or []
    lines = [f"🎬 <b>{esc(profile)} — duyệt đăng #{rid}:</b> {esc(rec.get('name') or video.name)}",
             (f"▶️ <b>Video:</b> <a href=\"{esc(link)}\">{'Xem trên Google Drive' if 'drive.google.com' in link else 'Xem video'}"
              f"</a>" if link else "▶️ <b>Video:</b> file đính kèm phía trên (Muse không gửi link)")
             + f" · {esc(video.name)} ({size:.0f} MB{dur})"]
    if rec.get("page"):
        lines.append(f"📄 <a href=\"{esc(rec['page'])}\">Trang thông tin video</a> (Muse làm, giữ 48 giờ)")
    blanks = video_sample.blank_spans(video) if ffmpeg else []
    if blanks:
        lines.append(f"⚠️ <b>Bot đo: {esc(video_sample.blank_text(blanks))}</b> (quy chuẩn: không khung trống "
                     f"đen / trắng) — nên bấm 🔁 Làm lại video.")
    if rec.get("carried"):
        lines.append(f"♻️ Bộ đăng bài dùng lại từ #{rec['carried']} (video đã làm lại).")
    lines.append("📢 Đăng lên: " + (", ".join(labels) if labels else "⚠️ chưa có kênh nào tick trong Bảng đăng bài"))
    lines += ["", f"<b>Tiêu đề:</b> {esc(kit['title'])}"]
    others = [t for t in kit.get("titles") or [] if t != kit["title"]]
    if others:
        lines.append("<b>Tiêu đề thử nghiệm:</b> " + " | ".join(esc(t) for t in others))
    caps = post_kit.captions(kit)
    if "youtube" in keys or not keys:
        lines.append(f"<b>Caption YouTube (mô tả):</b> {esc(cut(kit['description'], 600))}")
    if "tiktok" in keys:
        lines.append(f"<b>Caption TikTok:</b> {esc(cut(caps['tiktok'], 400))}")
    if "fanpage" in keys:
        lines.append(f"<b>Caption Facebook:</b> {esc(cut(caps['facebook'], 400))}")
    lines.append("<b>Hashtag:</b> " + esc(" ".join(kit["hashtags"])))
    lines.append(f"🖼 {len(post_kit.covers(video))}/{post_kit.COVERS_WANTED} ảnh cover (album phía trên)")
    lines.append("✅ Đủ bộ: tiêu đề · caption · hashtag · 3 cover · video")
    lines += ["", "<i>✅ Duyệt đăng: AutoPost đăng theo lịch. 🔁 Làm lại video: giữ bộ đăng bài, Muse làm video mới. "
                  "📝 Làm lại post kit: giữ video, Muse làm bộ đăng bài mới. ♻️ Làm lại tất: làm lại cả hai. Có yêu "
                  "cầu cụ thể thì nhắn thêm trong topic này trước khi bấm."
                  + (f" ✅ Duyệt + tự duyệt chủ đề: từ nay video chủ đề «{esc(kit['topic'])}» đạt điểm bot ≥ "
                     f"{auto_review.DEFAULT_MIN}/10 tự đăng (sửa phạm vi bằng /tuduyet)." if kit.get("topic") else "")
                  + "</i>"]
    if kit.get("topic"):
        lines.insert(3, f"🏷 <b>Chủ đề:</b> {esc(kit['topic'])}")
    return "\n".join(lines)


def review_card_send(rid, video, key):
    """The duyet (chi khi du bo dang bai): album 3 cover + noi dung bo dang bai + link video + 4 nut. Video khong co
    link (vao hang doi tu file) moi gui kem file video (<= 49 MB)."""
    try:
        profile = video.parent.name

        def ensure(state):  # file cho duyet khong co ban ghi (bi cat bot / tu dat tay): tao ban ghi toi thieu
            reviews = state.setdefault("post_reviews", {})
            if rid and rid in reviews:
                return rid, dict(reviews[rid])
            state["post_review_seq"] = state.get("post_review_seq", 0) + 1
            new = str(state["post_review_seq"])
            reviews[new] = {"profile": profile, "name": video.name, "kind": "file", "url": "", "file_id": "",
                            "status": "kit", "dest": str(video), "t": time.time(), "gate": True}
            return new, dict(reviews[new])
        rid, rec = update_state(ensure)
        rec["dest"] = str(video)
        keys, labels = review_targets(profile)
        kit = post_kit.load_kit(video)
        lack = post_kit.missing(video, keys)
        if not kit or not video.is_file() or lack:  # thieu (vd vua bat them nen tang): khong gui the thieu
            logger.info(f"{profile}: the duyet {rid} chua gui, bo dang bai con thieu {', '.join(lack)}")
            if lack and video.is_file() and not post_kit.request_path(video).exists():
                post_kit.write_request(video, profile, keys, profile)
            return
        rec["_keys"] = keys
        if trial_active(profile):  # thu chu de: bot QC roi tu duyet, khong gui the
            trial_approve(rid, rec, video)
            return
        if ref_auto_publish_active(profile):
            ref_auto_approve(rid, rec, video)
            return
        auto_note = ""
        sc, why = None, ()
        rule = auto_rule_for(profile, kit)
        if rule:  # chu da duyet chu de / tag nay: diem bot dat nguong thi tu duyet, khong gui the
            sc, why = review_auto_score(rid, rec, video, kit)
            if sc >= rule.get("min", auto_review.DEFAULT_MIN):
                review_auto_approve(rid, rec, video, kit, rule, sc, why, labels)
                return
            auto_note = (f"🤖 Quy tắc tự duyệt <b>{rule['id']}</b> ({html.escape(rule.get('label') or '')}) chưa tự "
                         f"duyệt: điểm bot <b>{sc}/10</b> &lt; {rule.get('min')} — {html.escape('; '.join(why))}")
        link = review_video_link(rec)
        text = review_card_text(rid, rec, video, kit, labels, link)
        if auto_note:
            text = auto_note + "\n\n" + text
        chat_id, thread = review_card_where(rec, profile)
        if not chat_id:
            logger.warning(f"{profile}: khong co noi gui the duyet {rid}")
            return
        covers = post_kit.covers(video)
        album = None
        for kind in (types.InputMediaPhoto, types.InputMediaDocument):  # anh loi (qua lon / sai dinh dang): gui file
            handles = [open(f, "rb") for f in covers]
            try:
                media = [kind(h, caption=(f"#{rid} — {len(covers)} cover" if i == 1 else None))
                         for i, h in enumerate(handles, 1)]
                album = bot.send_media_group(chat_id, media, message_thread_id=thread)
                break
            except Exception as e:
                logger.warning(f"{profile}: khong gui duoc cover the duyet {rid} ({kind.__name__}): {e}")
            finally:
                for h in handles:
                    h.close()
        if not album:  # khong co anh cover tren the: khong gui the thieu, vong sau thu lai
            return
        if not link and video.stat().st_size <= REVIEW_TG_VIDEO_MAX:
            try:
                with open(video, "rb") as fh:
                    bot.send_video(chat_id, fh, message_thread_id=thread, supports_streaming=True, timeout=300,
                                   caption=f"#{rid} {video.name}"[:1000])
            except Exception as e:
                logger.warning(f"{profile}: khong gui duoc video the duyet {rid}: {e}")
        msg = bot.send_message(chat_id, text[:4000], parse_mode="HTML",
                               reply_markup=review_card_buttons(rid, "" if rule else kit.get("topic") or ""),
                               message_thread_id=thread,
                               link_preview_options=types.LinkPreviewOptions(is_disabled=True))
        info = post_kit.read_review(video)
        if info is not None:  # chu chua lam gi khac trong luc gui
            post_kit.write_review(video, {**info, "rid": rid, "card_at": time.strftime("%Y-%m-%d %H:%M"),
                                          "card": msg.message_id})
        review_set(rid, status="cho_duyet", card=msg.message_id, kid=post_kit.kit_id(video))
        logger.info(f"{profile}: the duyet {rid} ({video.name}) da gui, video "
                    + (f"dang link {link}" if link else "dang file"))
        review_tell_muse(rid, rec, video, kit, rule, sc, why)
    except Exception:
        logger.exception(f"Khong gui duoc the duyet {rid} ({video})")
    finally:
        review_card_inflight.discard(key)


def review_tell_muse(rid, rec, video, kit, rule=None, sc=None, why=()):
    """The duyet tay da gui: nhan Muse video dang CHO CHU DUYET (kem diem + ly do neu co quy tac tu duyet) de Muse
    khong bao nham 'da dang' va lam video sau dat chuan. Moi the bao 1 lan (ban ghi "muse_told")."""
    try:
        profile = rec.get("profile") or video.parent.name

        def claim(state):
            r = (state.get("post_reviews") or {}).get(str(rid))
            if r is None or r.get("muse_told"):
                return False
            r["muse_told"] = time.time()
            return True
        if not update_state(claim):
            return
        chat = review_chat(rec)
        if not chat or not chat.get("tg"):
            logger.info(f"{profile}: khong co chat Muse de bao the duyet {rid} dang cho")
            return
        text = auto_review.wait_note(rec.get("name") or video.name, rid, (kit or {}).get("topic") or "", rule, sc, why)
        put_job({"kind": "ask", "chat": chat, "target": tg_target(chat["tg"]), "text": text})
        logger.info(f"{profile}: bao Muse the duyet {rid} ({video.name}) dang cho chu duyet"
                    + (f", diem {sc}" if sc is not None else ""))
    except Exception:
        logger.exception(f"Khong bao duoc Muse the duyet {rid} ({video})")


def review_card_decide(c, action, rid):
    """Nut cua the duyet: go = duyet dang, gt = duyet + tu duyet chu de nay (tao quy tac auto_review), rk = lam lai
    bo dang bai, rv = lam lai video (giu bo dang bai), ra = lam lai ca hai."""
    m = c.message
    new_status = {"go": "duyet", "gt": "duyet", "rk": "kit", "rv": "lam_lai", "ra": "lam_lai"}[action]

    # Phase 2.2: Validate topic-to-destination policy BEFORE modifying review state or deleting .review.json!
    if action in ("go", "gt"):
        _peek = (load_state().get("post_reviews") or {}).get(rid)
        if _peek and _peek.get("status") == "cho_duyet":
            _vpath = Path(_peek.get("dest") or "")
            _prof = _peek.get("profile") or _vpath.parent.name
            _kit = post_kit.load_kit(_vpath) if _vpath.is_file() else {}
            _topic = (_kit or {}).get("topic") or ""
            try:
                from social_manager.publishing_guard import (
                    PublishingPolicyGuard,
                    audit_policy_decision,
                    load_channel_topics,
                )
                _ch_topics, _ch_err = load_channel_topics()
                _routes_raw = post_routes.load_map().get("routes") if hasattr(post_routes, "load_map") else {}
                _dest = (_routes_raw or {}).get(_prof) or {}
                if _ch_err:
                    _verdict = {
                        "allowed": False, "status": "BLOCKED", "reason_code": "policy_unavailable",
                        "detail": _ch_err, "resolved_category": _topic, "checked_destinations": [],
                    }
                else:
                    _verdict = PublishingPolicyGuard.validate(
                        content_category=_topic,
                        destination=_dest,
                        channel_topic_mapping=_ch_topics,
                    )
                audit_policy_decision(_verdict, source="manual_review_card", correlation_id=str(rid), external_action_attempted=False)
                if not _verdict.get("allowed"):
                    logger.warning(f"{_prof}: CHAN duyet tay {rid} ({_vpath.name}): {_verdict.get('reason_code')} — {_verdict.get('detail')}")
                    bot.answer_callback_query(c.id, f"BLOCKED: {_verdict.get('reason_code')}")
                    bot.reply_to(
                        m,
                        f"⛔ <b>BLOCKED ({html.escape(str(_verdict.get('reason_code')))})</b>: "
                        f"{html.escape(str(_verdict.get('detail')))}\n"
                        f"Giữ nguyên file chờ duyệt để bạn kiểm tra.",
                        parse_mode="HTML",
                    )
                    return
            except Exception as _ge:
                logger.warning(f"{_prof}: CHAN duyet tay {rid}: guard_error={type(_ge).__name__}")
                bot.answer_callback_query(c.id, "BLOCKED: policy_guard_error")
                bot.reply_to(m, f"⛔ <b>BLOCKED (policy_guard_error)</b>: {html.escape(type(_ge).__name__)}. Giữ nguyên file chờ duyệt.", parse_mode="HTML")
                return

    def take(state):
        r = (state.get("post_reviews") or {}).get(rid)
        if not r or r.get("status") != "cho_duyet":
            return None, (r or {}).get("status")
        r.update(status=new_status, at=time.time(), decided=action)
        if action == "rk":
            r["kit_redo"] = r.get("kit_redo", 0) + 1
            r.pop("carried", None)
        return dict(r), None
    rec, status = update_state(take)
    _drop_buttons(m)
    if not rec:
        bot.answer_callback_query(c.id, REVIEW_STATUS_NOTE.get(status, "Không còn thông tin video này."))
        return
    video = Path(rec.get("dest") or "")
    profile, label = rec["profile"], rec.get("name") or video.name
    if not video.is_file():
        review_set(rid, status="bo")
        bot.answer_callback_query(c.id, "Video không còn trong hàng đợi.")
        bot.reply_to(m, f"⚠️ <b>{html.escape(video.name)}</b> không còn trong hàng đợi đăng (đã chuyển / xoá tay).",
                     parse_mode="HTML")
        return
    keys, labels = review_targets(profile)
    kid = post_kit.kit_id(video)
    if action in ("go", "gt"):
        post_kit.review_path(video).unlink(missing_ok=True)
        logger.info(f"{profile}: chu duyet dang {rid} ({video.name})")
        bot.answer_callback_query(c.id, "Đã duyệt đăng.")
        line = (f"✅ Đã duyệt đăng <b>{html.escape(label)}</b> (#{rid}). AutoPost đăng lên "
                f"{', '.join(labels) or '(chưa có kênh nào tick)'} theo lịch của Bảng đăng bài.")
        if action == "gt":
            line += "\n" + auto_rule_from_card(profile, video)
        if not post_control.autopost_status()["running"]:
            line += "\n🔴 AutoPost không chạy: bấm ▶️ Bật AutoPost trong <code>/dang</code>."
        bot.reply_to(m, line, parse_mode="HTML")
        return
    chat = review_chat(rec)
    if action == "rk":
        post_kit.clear_kit(video)
        update_state(lambda s: (s.get("post_kits") or {}).pop(kid, None))
        post_kit.write_review(video, {"rid": rid, "profile": profile, "at": time.strftime("%Y-%m-%d %H:%M")})
        post_kit.write_request(video, profile, keys, profile, redo=rec.get("kit_redo", 1))
        logger.info(f"{profile}: chu yeu cau lam lai bo dang bai {rid} ({video.name})")
        bot.answer_callback_query(c.id, "Đã nhờ Muse làm lại bộ đăng bài.")
        bot.reply_to(m, f"📝 Đã nhờ {html.escape(profile)} làm lại bộ đăng bài của <b>{html.escape(label)}</b> "
                        f"(#{rid}); video giữ nguyên. Có yêu cầu cụ thể (giọng văn, tiêu đề, cover...) thì nhắn ngay "
                        f"trong topic này. Bộ mới xong bot gửi thẻ duyệt mới.", parse_mode="HTML")
        return
    # rv / ra: bo video khoi hang doi (giu o lam_lai\ de doi chieu), rv giu bo dang bai cho video moi
    folder = video.parent / "lam_lai"
    folder.mkdir(exist_ok=True)
    if action == "rv" and post_kit.load_kit(video):
        keep = REVIEW_HOLD_DIR / profile / f"kit_{rid}"
        keep.mkdir(parents=True, exist_ok=True)
        shutil.copy2(post_kit.kit_path(video), keep / "kit.json")
        for i, f in enumerate(post_kit.covers(video), 1):
            shutil.copy2(f, keep / f"cover{i}{f.suffix.lower()}")
        update_state(lambda s: s.setdefault("kit_carry", {}).setdefault(profile, []).append(
            {"rid": rid, "dir": str(keep), "name": label, "at": time.time()}))
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for f in (video, *post_kit.side_files(video)):
        try:
            shutil.move(str(f), str(folder / f"{stamp}_{f.name}"))
        except OSError as e:
            logger.warning(f"{profile}: khong chuyen duoc {f.name} sang lam_lai: {e}")
    update_state(lambda s: (s.get("post_kits") or {}).pop(kid, None))
    text = (REVIEW_REDO_VIDEO if action == "rv" else REVIEW_REDO_ALL).format(name=label, link=rec.get("url") or
                                                                            video.name) + redo_name_hint(video.name)
    if chat:
        put_job({"kind": "ask", "chat": chat, "target": tg_target(chat["tg"]), "text": text})
    logger.info(f"{profile}: chu yeu cau lam lai {'video' if action == 'rv' else 'tat ca'} {rid} ({video.name})")
    bot.answer_callback_query(c.id, "Đã nhờ Muse làm lại.")
    bot.reply_to(m, (f"🔁 Đã nhờ {html.escape(profile)} làm lại video <b>{html.escape(label)}</b> (#{rid}); bộ đăng bài "
                     f"giữ lại, video mới tới sẽ dùng luôn." if action == "rv" else
                     f"♻️ Đã nhờ {html.escape(profile)} làm lại cả video lẫn bộ đăng bài của "
                     f"<b>{html.escape(label)}</b> (#{rid}).")
                 + f" File cũ chuyển sang <code>{html.escape(str(folder))}</code>. Có yêu cầu cụ thể thì nhắn thêm "
                   f"trong topic này." + ("" if chat else "\n⚠️ Không tìm thấy chat Muse của profile: nhắn Muse tay."),
                 parse_mode="HTML")


# ---------- tu duyet theo chu de / tag (auto_review, /tuduyet) ----------

def review_card_where(rec, profile):
    """Noi gui the duyet / tin tu duyet: topic cua Muse (chat tg), khong co thi General cua doi. (chat_id, thread)."""
    chat = rec.get("chat") or review_chat(rec) or {}
    if chat.get("tg"):
        t = tg_target(chat["tg"])
        return t.chat.id, t.message_thread_id
    with muse_team.in_team(team_of_profile(profile)):
        return group_id(), None


auto_rules_lock = threading.Lock()


def auto_rules():
    """Quy tac tu duyet nam trong Bang dang bai (post_map.json "auto_rules": FoxProfile va /tuduyet cung sua);
    so lan da tu duyet o state "auto_counts" (FoxProfile luu bang khong de mat). {ma: quy tac}."""
    counts = load_state().get("auto_counts") or {}
    return {r["id"]: {**r, "count": counts.get(r["id"], 0)} for r in post_routes.load_auto_rules()}


def auto_rules_migrate():
    """Khoi dong: quy tac con o state "auto_rules" (ban 2026-11-21 truoc 15:29 luu trong state) -> post_map.json,
    so dem -> "auto_counts". Ma da co trong post_map thi giu ban post_map (FoxProfile / /tuduyet sua sau)."""
    old = load_state().get("auto_rules") or {}
    if not old:
        return

    def merge(rules):
        moved = []
        for rid, r in old.items():
            if rid not in rules:
                rules[rid] = {k: v for k, v in r.items() if k not in ("count", "at", "last")}
                moved.append(rid)
        return moved
    moved = auto_rules_update(merge)

    def drop(state):
        counts = state.setdefault("auto_counts", {})
        for rid, r in (state.pop("auto_rules", None) or {}).items():
            counts[rid] = max(counts.get(rid, 0), r.get("count", 0))
    update_state(drop)
    logger.info(f"Tu duyet: chuyen quy tac tu state sang Bang dang bai: {', '.join(moved) or '(da co)'}")


def auto_rules_update(change):
    """Sua quy tac tu duyet trong post_map.json: change({ma: quy tac}) sua tai cho, tra ve gi thi ham tra ve do."""
    with auto_rules_lock:
        rules = {r["id"]: r for r in post_routes.load_auto_rules()}
        result = change(rules)
        saved = [{k: v for k, v in r.items() if k not in ("count", "at", "last")} for r in rules.values()]
        post_routes.save_auto_rules(saved)
        auto_rules_seen["sig"] = auto_review.rules_signature(saved)  # bot tu sua (tu quet) -> watch khong quet lai
        return result


AUTO_RULES_WATCH_SECONDS = 30
auto_rules_seen = {"sig": None}


def auto_rules_watch_loop():
    """2026-11-29: quy tac sua ngoai bot (FoxProfile -> Bang dang bai, sua tay post_map.json, hoac luc bot tat) truoc
    day khong quet lai the dang cho -> the cu nam im du da du nguong moi. Khoi dong quet 1 lan, sau do quy tac doi la
    quet lai (moi doi)."""
    first = True
    while True:
        try:
            sig = auto_review.rules_signature(post_routes.load_auto_rules())
            if first or sig != auto_rules_seen["sig"]:
                if not first:
                    logger.info("Tu duyet: quy tac doi ngoai bot -> quet lai the dang cho")
                auto_rules_seen["sig"] = sig
                for tid in muse_team.team_ids():
                    with muse_team.in_team(tid):
                        auto_sweep()
            first = False
        except Exception:
            logger.exception("Tu duyet: loi theo doi quy tac")
        time.sleep(AUTO_RULES_WATCH_SECONDS)


def auto_rule_for(profile, kit):
    """Quy tac tu duyet khop video (chu de + hashtag cua bo dang bai). Khong co -> None."""
    kit = kit or {}
    return auto_review.find_rule(auto_rules(), profile, kit.get("topic") or "", kit.get("hashtags") or [])


def review_auto_score(rid, rec, video, kit):
    """Diem bot cua video cho duyet: (diem, [ly do]). Trung ten voi video da duyet / da dang cua profile -> 0."""
    profile = rec.get("profile") or video.parent.name
    key = topic_trial.norm_name(video.name)
    dup = ""
    if key:
        for other_id, r in (load_state().get("post_reviews") or {}).items():
            if (other_id != str(rid) and r.get("profile") == profile and r.get("status") == "duyet"
                    and topic_trial.norm_name(r.get("name") or Path(r.get("dest") or "").name) == key):
                dup = f"trùng tên video đã duyệt #{other_id}"
                break
    info = video_sample.probe(video)
    blanks = video_sample.blank_spans(video) if info and info.get("width") else []
    sound = video_sample.has_sound(info) if info else False
    return auto_review.score(info, blanks, sound, kit, dup)


def review_auto_approve(rid, rec, video, kit, rule, sc, why, labels, card=None):
    """Tu duyet: xoa file cho duyet (AutoPost dang theo lich), ghi ban ghi + dem cua quy tac, bao 1 dong vao topic.
    card = (chat_id, message_id) the duyet da gui truoc do (quet lai khi tao / sua quy tac): go nut cua the do."""
    profile = rec.get("profile") or video.parent.name
    label = rec.get("name") or video.name

    # Phase 2.1: Fail-closed topic-to-destination route policy check BEFORE modifying state or deleting .review.json
    try:
        from social_manager.publishing_guard import load_channel_topics
        _ch_topics, _ch_err = load_channel_topics()
        _routes_raw = post_routes.load_map().get("routes") if hasattr(post_routes, "load_map") else {}
        _dest = (_routes_raw or {}).get(profile) or {}
        if _ch_err or not _dest:
            logger.warning(f"{profile}: CHAN tu duyet {rid} ({video.name}): policy_unavailable ({_ch_err or 'no_routes'})")
            return
        _verdict = auto_review.check_route_policy(kit.get("topic") or "", _dest, _ch_topics)
        if not _verdict.get("allowed"):
            logger.warning(f"{profile}: CHAN tu duyet {rid} ({video.name}): {_verdict.get('reason_code')} — {_verdict.get('detail')}")
            return
    except Exception as _ge:
        logger.warning(f"{profile}: CHAN tu duyet {rid} ({video.name}): guard_error={type(_ge).__name__}")
        return

    def take(state):  # 2026-11-21 #320: chu bam Duyet trong luc luot quet dang cham diem -> duyet 2 lan, bao trung
        r = (state.get("post_reviews") or {}).get(str(rid))
        if r is not None and r.get("status") not in ("kit", "cho_duyet"):
            return False
        if r is not None:
            r.update(status="duyet", decided=f"auto:{rule['id']}", auto_score=sc, at=time.time())
        return True
    if not update_state(take):
        logger.info(f"{profile}: bo tu duyet {rid} ({video.name}): the da duoc xu ly")
        return
    post_kit.review_path(video).unlink(missing_ok=True)

    def count(state):
        counts = state.setdefault("auto_counts", {})
        counts[rule["id"]] = counts.get(rule["id"], 0) + 1
    update_state(count)
    logger.info(f"{profile}: tu duyet {rid} ({video.name}) theo quy tac {rule['id']}, diem {sc}")
    text = (f"🤖 Tự duyệt <b>{html.escape(label)}</b> (#{rid}) — chủ đề «{html.escape(kit.get('topic') or '?')}», quy "
            f"tắc <b>{rule['id']}</b>, điểm bot <b>{sc}/10</b>"
            + (f" ({html.escape('; '.join(why))})" if why else "")
            + f".\n<b>Tiêu đề:</b> {html.escape(kit.get('title') or '')}\nAutoPost đăng lên "
            + (", ".join(labels) or "(chưa có kênh nào tick)") + " theo lịch. Sửa / tắt: /tuduyet")
    try:
        if card and card[1]:
            try:
                bot.edit_message_reply_markup(card[0], card[1], reply_markup=None)
            except Exception:
                pass
            bot.send_message(card[0], text, parse_mode="HTML", reply_to_message_id=card[1],
                             link_preview_options=types.LinkPreviewOptions(is_disabled=True))
            return
        chat_id, thread = review_card_where(rec, profile)
        if chat_id:
            bot.send_message(chat_id, text, parse_mode="HTML", message_thread_id=thread,
                             link_preview_options=types.LinkPreviewOptions(is_disabled=True))
    except Exception as e:
        logger.warning(f"{profile}: khong bao duoc tu duyet {rid}: {e}")


def auto_rule_from_card(profile, video):
    """Nut "Duyet + tu duyet chu de nay": tao quy tac cho chu de cua bo dang bai (da co quy tac khop thi giu). Tra
    dong bao (HTML) + quet lai cac the dang cho duyet."""
    kit = post_kit.load_kit(video) or {}
    topic = kit.get("topic") or ""
    if not auto_review.topic_key(topic):
        return "⚠️ Bộ đăng bài không ghi chủ đề nên chưa tạo được quy tắc tự duyệt (dùng /tuduyet moi ...)."
    old = auto_rule_for(profile, kit)
    if old:
        return f"🤖 Chủ đề này đã có quy tắc tự duyệt: {html.escape(auto_review.rule_text(old))}"

    rule = auto_rules_update(lambda rules: dict(auto_review.new_rule(rules, profile, topic, [topic])))
    spawn(auto_sweep)
    return (f"🤖 Đã bật tự duyệt <b>{rule['id']}</b>: video chủ đề «{html.escape(topic)}» của {html.escape(profile)} "
            f"đạt điểm bot ≥ {rule['min']}/10 sẽ tự đăng, không cần thẻ duyệt; dưới ngưỡng vẫn gửi thẻ kèm lý do. "
            f"Bot đang quét lại các thẻ đang chờ.\nMở rộng / thu hẹp: <code>/tuduyet {rule['id']} them long-tam*</code>"
            f" · <code>/tuduyet {rule['id']} them #tag</code> · <code>/tuduyet {rule['id']} tru *-review</code> · "
            f"<code>/tuduyet {rule['id']} diem 9</code> · <code>/tuduyet {rule['id']} profile *</code> (mọi profile)"
            f" · <code>/tuduyet {rule['id']} tat</code> — hoặc sửa trong Bảng đăng bài của FoxProfile.")


auto_sweep_lock = threading.Lock()


def auto_sweep():
    """Quet cac the dang cho duyet (cho_duyet): video khop quy tac + du diem thi tu duyet, go nut the cu. Goi sau khi
    tao / sua quy tac (luong rieng; cham diem ffmpeg vai giay / video)."""
    if not auto_sweep_lock.acquire(blocking=False):
        return
    done = 0
    try:
        for rid, rec in list((load_state().get("post_reviews") or {}).items()):
            if rec.get("status") != "cho_duyet":
                continue
            video = Path(rec.get("dest") or "")
            if not video.is_file() or post_kit.read_review(video) is None:
                continue
            kit = post_kit.load_kit(video)
            profile = rec.get("profile") or video.parent.name
            rule = auto_rule_for(profile, kit) if kit else None
            if not rule:
                continue
            sc, why = review_auto_score(rid, rec, video, kit)
            if sc < rule.get("min", auto_review.DEFAULT_MIN):
                continue
            chat_id, _ = review_card_where(rec, profile)
            _, labels = review_targets(profile)
            review_auto_approve(rid, rec, video, kit, rule, sc, why, labels, card=(chat_id, rec.get("card")))
            done += 1
    except Exception:
        logger.exception("Tu duyet: loi quet the cho duyet")
    finally:
        auto_sweep_lock.release()
    if done:
        logger.info(f"Tu duyet: quet lai, tu duyet {done} the dang cho")


TUDUYET_HELP = (
    "🤖 <b>Tự duyệt đăng theo chủ đề / tag</b>\n"
    "Bấm <b>✅ Duyệt + tự duyệt chủ đề</b> trên thẻ duyệt để tạo quy tắc; từ đó video cùng chủ đề đạt điểm bot ≥ "
    "ngưỡng tự đăng. Điểm bot (0-10) đo trên máy: không tiếng / không hình / khung trống / trùng tên video đã duyệt = "
    "0; trừ điểm khi ngắn, dưới 720p, fps thấp, tiếng nhỏ, ít hashtag, thiếu chủ đề.\n\n"
    "<code>/tuduyet</code> xem các quy tắc\n"
    "<code>/tuduyet moi Muse2 long-tam*</code> tạo quy tắc (profile hoặc * = mọi profile; nhiều mẫu cách nhau)\n"
    "<code>/tuduyet A1 them long-tam* #longtam</code> mở rộng (* = bất kỳ, #tag = hashtag)\n"
    "<code>/tuduyet A1 bo long-tam</code> bỏ mẫu · <code>/tuduyet A1 tru *-review</code> loại trừ (thu hẹp)\n"
    "<code>/tuduyet A1 diem 9</code> ngưỡng điểm · <code>/tuduyet A1 profile *</code> áp dụng mọi profile\n"
    "<code>/tuduyet A1 tat</code> / <code>bat</code> / <code>xoa</code>\n"
    "Cũng sửa được trong FoxProfile → Bảng đăng bài → mục Tự duyệt. Tag trên kênh (cột Chủ đề) cũng nhận mẫu: "
    "<code>long-tam*</code> để mọi chủ đề long-tam… đăng lên kênh đó.")


def tuduyet_command(m):
    args = (m.text or "").split()[1:]
    if not args or args[0].lower() in ("ds", "list", "help", "huongdan"):
        rules = auto_rules()
        body = "\n".join("• " + html.escape(auto_review.rule_text(r)) for r in rules.values()) or "(chưa có quy tắc nào)"
        bot.reply_to(m, TUDUYET_HELP + "\n\n<b>Quy tắc hiện có:</b>\n" + body, parse_mode="HTML")
        return
    if args[0].lower() == "moi":
        if len(args) < 3:
            bot.reply_to(m, "Cú pháp: <code>/tuduyet moi &lt;profile|*&gt; &lt;mẫu&gt; [mẫu...]</code>",
                         parse_mode="HTML")
            return

        def add(rules):
            r = auto_review.new_rule(rules, args[1], " ".join(args[2:]), args[2:])
            if not r["match"]:
                rules.pop(r["id"], None)
                return None
            return dict(r)
        rule = auto_rules_update(add)
        if not rule:
            bot.reply_to(m, "Mẫu không hợp lệ.")
            return
        bot.reply_to(m, "🤖 Đã tạo " + html.escape(auto_review.rule_text(rule)) + "\nBot đang quét lại các thẻ chờ.",
                     parse_mode="HTML")
        spawn(auto_sweep)
        return
    rid, action = args[0].upper(), (args[1].lower() if len(args) > 1 else "")

    def change(rules):
        r = rules.get(rid)
        if not r:
            raise ValueError(f"Không có quy tắc {rid}. Gõ /tuduyet để xem.")
        if action in ("xoa", "delete"):
            rules.pop(rid)
            return "Đã xoá", None
        said = auto_review.edit_rule(r, action, args[2:])
        return said, dict(r)
    try:
        said, rule = auto_rules_update(change)
    except ValueError as e:
        bot.reply_to(m, f"⚠️ {html.escape(str(e))}", parse_mode="HTML")
        return
    bot.reply_to(m, f"🤖 {rid}: {html.escape(said)}." + (f"\n{html.escape(auto_review.rule_text(rule))}" if rule else ""),
                 parse_mode="HTML")
    if rule and rule.get("on"):
        spawn(auto_sweep)


def review_fetch_temp(rid, rec):
    """Tai video tu link tai tam vao hang doi dang cua profile. Tra (duong dan, ly do loi)."""
    profile = rec["profile"]
    fox = muse_sync.FoxProfileBrowser(profile, log=logger.info)
    fox.tab = rec["chat"].get("url") or muse_sync.MUSE_URL  # link loi tai thang: tai qua trang Muse (co dang nhap)
    data, mime = muse_sync.fetch_media(fox, rec["url"], VIDEO_SAVE_LIMIT)
    mime = (mime or "").split(";")[0].strip()
    if not mime.startswith("video/") and mime not in ("application/octet-stream", "binary/octet-stream", ""):
        return None, f"link trả về {mime} ({len(data)} byte), không phải video (link hết hạn?)"
    if len(data) < 10 * 1024:
        return None, f"link chỉ trả về {len(data)} byte (link hết hạn?)"
    name = rec["name"] or ""
    ext = (Path(name).suffix.lower() if VIDEO_EXT_RE.search(name) else "") or mimetypes.guess_extension(mime or "x/x") \
        or ".mp4"
    stem = re.sub(r"[^\w\-]+", "_", Path(name).stem if name else "video").strip("_")[:60] or "video"
    folder = SOCIAL_QUEUE_DIR / profile
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"duyet{rid}_{stem}{ext}"
    tmp = dest.with_name(dest.name + ".part")  # ghi xong moi doi ten: AutoPost khong lay file dang ghi do
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except OSError:
        try:  # o dia loi giua chung: khong de lai .part 0 byte trong hang doi
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return dest, ""


def team_led_task(profile):
    """Viec dang mo cua profile neu profile la Muse lam viec trong doi co chi huy / PM (chi huy duyet thay chu)."""
    cfg = muse_team.config()
    if not cfg["led"] or profile == cfg["chief"] or profile in cfg["excluded"]:
        return None
    return _open_task(load_state(), profile)


def team_post_links(t):
    """Chi huy cham dat viec t ma Muse chi gui link (khong co file video): tai cac link da giu (review_offer) vao
    hang doi dang cua chinh Muse do."""
    def take(state):
        out = []
        for rid, r in (state.get("post_reviews") or {}).items():
            if r.get("status") == "doi" and r.get("tid") == t["id"]:
                r.update(status="tai", at=time.time(), gate=False)  # chi huy da duyet: khong cho chu duyet nua
                out.append((rid, dict(r)))
        return out
    for rid, rec in update_state(take):
        spawn(review_approve, rid, rec, None)


def team_drop_links(tid):
    """Video dat da vao hang doi tu file: bo cac link cung viec dang giu (khong dang 2 lan)."""
    update_state(lambda s: [r.update(status="bo") for r in (s.get("post_reviews") or {}).values()
                            if r.get("status") == "doi" and r.get("tid") == tid])


# ---------- /tuongtac: cac profile khac like / comment / share bai vua dang ----------
# Cai dat + cac dot: social_post/engage_jobs.py. Dau tau = 1 profile, hoac "*" (/tuongtac tatca): bai cua MOI profile.
# AutoPost dang xong 1 bai (su kien "done", ca bai dang lien profile) -> 1 dot / kenh (1 Trang Facebook = 1 dot), tim link
# bai tren trinh duyet profile GIU kenh (TikTok: ma video chua gio dang; Facebook: reel moi chua co trong "known";
# YouTube: AutoPost da in link); chi cac nen tang trong cau hinh "platforms" (mac dinh khi bat cho moi profile: TikTok).
# Moi profile FoxProfile khac (tru profile giu kenh) vao bai: bot hoi Muse cua profile do DUNG 1 cau
# (engage_jobs.QUESTION kem link) 1 lan / VIDEO (cac nen tang cua cung video dung chung cau tra loi), lay nguyen cau tra
# loi lam binh luan; Muse khong tra loi trong
# ENGAGE_REPLY_WAIT / ban qua ENGAGE_COMMENT_MAX_WAIT / gui loi / khong co topic -> chi like. Chay song song toi da
# ENGAGE_PARALLEL trinh duyet (moi trinh duyet 1 viec, nghi ENGAGE_GAP giua 2 lan cua cung profile) -> bao ket qua ve
# topic profile nguon.
ENGAGE_DATA = "engage:"  # + "<profile>" (chon dau tau) / "*" (moi profile) / "x" (tat)
ENGAGE_LOOP_SECONDS = 20
ENGAGE_FIND_DELAY = 180  # dang xong cho bay nhieu giay moi tim link (TikTok / Facebook con xu ly video)
ENGAGE_FIND_RETRY = 300
ENGAGE_FIND_MAX = 12
ENGAGE_REPLY_WAIT = 15 * 60  # da hoi Muse ma chua tra loi sau bay nhieu giay: chi like
ENGAGE_COMMENT_MAX_WAIT = 30 * 60  # Muse ban, chua hoi duoc qua bay nhieu giay tu luc co link: chi like
ENGAGE_GAP = (60, 180)  # nghi ngau nhien giua 2 lan tuong tac cua CUNG 1 profile
ENGAGE_PARALLEL = 4  # so trinh duyet tuong tac cung luc (moi trinh duyet toi da 1 viec)
ENGAGE_ACT_MAX = 3
ENGAGE_ACT_RETRY = 600
ENGAGE_ACT_TIMEOUT = 1500  # engage.py act xem het video (toi da 600 giay) roi moi like / comment / share
ENGAGE_FIND_TIMEOUT = 300
engage_inflight = set()  # (ma dot, profile): viec hoi Muse dang xep hang
engage_running = set()  # profile co engage.py (find / act) dang chay tren trinh duyet
engage_finding = set()  # ma dot dang tim link / doc noi dung
engage_last_act = {}  # profile -> (luc xong lan truoc, so giay nghi truoc lan sau)
engage_run_lock = threading.Lock()


def engage_targets(leader):
    """[(nen tang, tai khoan)] kenh profile giu theo Bang dang bai."""
    entry = muse_team.host_channels().get(leader) or {}
    out = [("tiktok", entry["tiktok"])] if entry.get("tiktok") else []
    out += [("fanpage", str(p["id"])) for p in entry.get("fanpages") or [] if p.get("id")]
    return out + ([("youtube", entry["youtube"])] if entry.get("youtube") else [])


def engage_followers(holder):
    """Moi profile FoxProfile tru profile giu kenh (tai khoan cua no la nguoi dang bai)."""
    try:
        names = muse_sync.fox_profiles()
    except Exception as e:  # FoxProfile chua san sang: profile co topic
        logger.warning(f"Tuong tac cheo: khong lay duoc danh sach profile ({e}), dung profile co topic")
        names = [c["profile"] for c in mapped_chats()]
    off = set(engage_jobs.load_config()["off"])
    return [p for p in dict.fromkeys(names) if p != holder and p not in off]


def engage_fb_pages(followers, skip=()):
    """Facebook: {profile: (id Trang, ten)} -- moi profile 1 Trang rieng (holder la chinh no), khong 2 profile chung 1
    Trang, bo Trang dang bai (skip: id Trang / link bai). Profile khong co Trang rieng: khong tuong tac Facebook (neu
    khong se like / comment bang nick ca nhan -> 1 nguoi binh luan nhieu lan)."""
    try:
        chans = muse_team.post_channels()
    except Exception:
        logger.warning("Tuong tac cheo: khong doc duoc Bang dang bai", exc_info=True)
        return {}
    used, out = set(), {}
    for p in followers:
        for pg in (chans.get(p) or {}).get("fanpages") or []:
            pid = str(pg.get("id") or "")
            if not pid or pg.get("holder") not in (None, "", p) or pid in used or any(pid in str(x) for x in skip if x):
                continue
            used.add(pid)
            out[p] = (pid, pg.get("name") or "")
            break
    return out


def engage_say(profile, text):
    """Bao ve topic cua profile; khong co topic (hoac dot nhap link tay): chat rieng chu bot."""
    if not profile or profile == engage_jobs.ALL:
        notify(text, parse_mode="HTML")
        return
    with muse_team.in_team(team_of_profile(profile)):
        if topics().get(profile) and group_id():
            topic_send(profile, text)
        else:
            notify(text, parse_mode="HTML")


def engage_on_events(events):
    cfg = engage_jobs.load_config()
    leader = cfg.get("leader")
    if not leader:
        return
    profiles, routes = post_routes.load(post_routes.MAP_FILE)
    for ev in events:
        source = ev.get("profile") or ""
        if ev.get("result") != "done" or (leader != engage_jobs.ALL and source != leader):
            continue
        target, file = ev.get("target") or "", ev.get("file") or ""
        platform = ev.get("platform") or post_routes.platform_of(target)
        if platform not in engage_jobs.PLATFORM_LABEL or platform not in cfg["platforms"]:
            continue
        if platform == "fanpage" and Path(file).suffix.lower() in IMAGE_EXT:
            engage_say(source, f"🤝 Tương tác chéo: bỏ qua bài ảnh <b>{html.escape(file)}</b> trên Facebook (mới hỗ trợ bài "
                               f"video / reel).")
            continue
        dest = post_routes.targets(profiles, routes, source, [platform]).get(target) or {}
        holder = ev.get("holder") or dest.get("holder") or source
        accounts = dest.get("keys") or [a for t, a in engage_targets(holder) if t == platform]
        followers = engage_followers(holder)
        for account in accounts:
            if platform == "fanpage":
                followers = list(engage_fb_pages(engage_followers(holder), [account]))
            if not followers:
                continue
            url = (ev.get("detail") or "").strip() if platform == "youtube" else ""
            url = url if url.startswith("http") else ""
            c = engage_jobs.add_campaign(holder, platform, account, followers, cfg["actions"], ev.get("caption") or "",
                                         url, file, wait_s=0 if url else ENGAGE_FIND_DELAY, source=source,
                                         video=f"{source}/{file}")
            if platform == "youtube" and not url:  # AutoPost khong in duoc link: khong tim duoc tren kenh
                engage_finish(c["id"], "failed", "AutoPost không ghi được link video YouTube")
                continue
            logger.info(f"Tuong tac cheo {c['id']}: {source} -> {holder} {platform} {account} {file} -> "
                        f"{', '.join(followers)}")
            engage_say(source, f"🤝 <b>{c['id']}</b> Tương tác chéo bài {html.escape(file)} "
                               f"({engage_jobs.PLATFORM_LABEL[platform]} {html.escape(account)}): {len(followers)} "
                               f"profile sẽ vào {engage_actions_text(cfg['actions'])}.")


def engage_actions_text(actions):
    return ", ".join(engage_jobs.ACTION_LABEL[a].lower() for a in engage_jobs.ACTIONS if a in actions)


def engage_set(cid, change):
    """change(dot) trong khoa file; tra dot sau khi doi (None neu dot khong con)."""
    def run(camps):
        c = camps.get(cid)
        if c:
            change(c)
        return c
    return engage_jobs.update_campaigns(run)


def engage_finish(cid, status, error=""):
    c = engage_set(cid, lambda c: c.update(status=status, error=error))
    if not c:
        return
    plat = engage_jobs.PLATFORM_LABEL.get(c["platform"], c["platform"])
    head = f"🤝 <b>{c['id']}</b> {html.escape(c.get('file') or '')} ({plat})"
    who = c.get("source") or c["leader"]
    if status == "failed":
        engage_say(who, f"{head}: ❌ bỏ tương tác chéo — {html.escape(error)}")
        return
    lines = []
    for p, f in c["followers"].items():
        icon = "✅" if f["status"] == "done" else "❌"
        cmt = f" — “{html.escape(f['comment'])}”" if f.get("comment") and "comment=ok" in f.get("result", "") else ""
        lines.append(f"{icon} {html.escape(p)}: {html.escape(engage_result_text(f.get('result', '')))}{cmt}")
    engage_say(who, f"{head} xong: {engage_jobs.followers_line(c)}\n{html.escape(c.get('url') or '')}\n"
                    + "\n".join(lines))


def engage_result_text(result):
    """'like=ok comment=fail(...) comment=skip(...)' -> 'thích ✓ · bình luận ✗ (...)' / 'bình luận bỏ qua (...)'."""
    out = []
    for part in result.split():
        act, _, res = part.partition("=")
        label = engage_jobs.ACTION_LABEL.get(act, act).lower()
        if res.startswith("ok"):
            out.append(f"{label} ✓")
        elif res.startswith("fail"):
            out.append(f"{label} ✗ {res[4:].strip('()').replace('_', ' ')}")
        elif res.startswith("skip"):
            out.append(f"{label} bỏ qua ({res[4:].strip('()').replace('_', ' ')})")
        else:
            out.append(part.replace("_", " "))
    return " · ".join(out) or result.replace("_", " ")


def engage_output(out, prefix):
    found = [ln.split(prefix, 1)[1].strip() for ln in out.splitlines() if prefix in ln]
    return found[-1] if found else ""


def engage_find(c):
    """Tim link bai moi tren kenh (chay tren trinh duyet profile giu kenh)."""
    args = ["engage.py", "find", "--profile", c["leader"], "--platform", c["platform"], "--account", c["account"]]
    if c["platform"] == "tiktok":
        # ma video TikTok chua gio dang; lui 20 phut phong dong ho / upload lau
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(
            time.mktime(time.strptime(c["at"], "%Y-%m-%dT%H:%M:%S")) - 20 * 60))
        args += ["--since", since]
    else:
        args += ["--known", ",".join(engage_jobs.load_config()["known"].get(c["account"]) or [])]
    code, out = social_run(args, ENGAGE_FIND_TIMEOUT)
    seen = [x for x in engage_output(out, "ENGAGE_SEEN:").split(",") if x]
    if seen:
        engage_jobs.update_config(lambda cfg: cfg["known"].__setitem__(
            c["account"], list(dict.fromkeys(seen + (cfg["known"].get(c["account"]) or [])))[:200]))
    url = engage_output(out, "ENGAGE_URL:") if code == 0 else ""
    if url:
        engage_set(c["id"], lambda c: c.update(url=url, status="run", run_at=time.time(), error=""))
        logger.info(f"Tuong tac cheo {c['id']}: link bai {url}")
        return
    why = "chưa đăng nhập" if code == 3 else "chưa thấy bài mới" if code == 1 else f"lỗi {code}: {last_log_line(out)}"
    c = engage_set(c["id"], lambda c: c.update(tries=c["tries"] + 1, error=why,
                                               next_at=time.time() + ENGAGE_FIND_RETRY))
    if c and (c["tries"] >= ENGAGE_FIND_MAX or code == 3):
        engage_finish(c["id"], "failed", f"không tìm được link bài trên {engage_jobs.PLATFORM_LABEL[c['platform']]} "
                                         f"({c['account']}) sau {c['tries']} lần: {why}")


def engage_read_text(c):
    """Dot nhap link tay: doc noi dung bai."""
    reader = c["leader"] if c["leader"] in muse_sync.fox_profiles() else next(iter(c["followers"]), "")
    code, out = social_run(["engage.py", "text", "--profile", reader, "--url", c["url"]], ENGAGE_FIND_TIMEOUT)
    text = engage_output(out, "ENGAGE_TEXT:") if code == 0 else ""
    engage_set(c["id"], lambda c: c.update(caption=text or c.get("caption") or "", status="run", run_at=time.time()))


def engage_given_up(f):
    """Khong cho binh luan nua (Muse khong tra loi / loi / khong co topic): chi like."""
    return f["asks"] >= 1 and (f["asked_at"] <= 1 or time.time() - f["asked_at"] > ENGAGE_REPLY_WAIT)


def engage_ready(c, f):
    """Profile f vao bai duoc: co binh luan / khong can / bo binh luan (het cho)."""
    if "comment" not in c["actions"] or f.get("comment") or engage_given_up(f):
        return True
    started = c.get("run_at") or time.mktime(time.strptime(c["at"], "%Y-%m-%dT%H:%M:%S"))
    return f["asks"] == 0 and time.time() - started > ENGAGE_COMMENT_MAX_WAIT  # Muse ban suot: chua hoi duoc


def engage_browser_free(profile):
    """Khong co script social_post nao dang chay tren trinh duyet profile (AutoPost dang bai, lay Drive...)."""
    busy = social_busy_profiles()
    if busy and profile.casefold() in busy:
        return False
    marker = ROOT / "social_post" / "data" / f"browser_busy_{profile}.json"
    try:
        return time.time() - marker.stat().st_mtime > 30 * 60  # file con sot (script chet giua chung) qua 30 phut: bo qua
    except OSError:
        return True


def engage_act(c, profile):
    f = c["followers"][profile]
    actions = [a for a in c["actions"] if a in engage_jobs.ACTIONS]
    comment = f.get("comment") or ""
    skip_note = ""
    if "comment" in actions and not comment:  # Muse khong tra loi / loi: chi like, khong binh luan, khong chia se
        actions = ["like"]
        skip_note = " comment=skip(Muse_không_trả_lời)" if f["asks"] and f["asked_at"] > 1 else \
            " comment=skip(không_hỏi_được_Muse)"
    args = ["engage.py", "act", "--profile", profile, "--platform", c["platform"], "--url", c["url"],
            "--actions", ",".join(actions)]
    if c["platform"] == "fanpage":
        page = engage_fb_pages(list(c["followers"]), [c.get("account"), c["url"]]).get(profile)
        if not page:
            engage_set(c["id"], lambda c: c["followers"][profile].update(
                status="failed", result="bỏ_qua:_không_có_Trang_riêng_(không_dùng_nick_cá_nhân)"))
            return
        args += ["--as-page", page[0], "--as-page-name", page[1]]
    cfile = None
    if comment and "comment" in actions:
        safe = re.sub(r"[^\w-]+", "_", profile)
        cfile = ROOT / "social_post" / "data" / "jobs" / f"engage_{c['id']}_{safe}.txt"
        cfile.parent.mkdir(parents=True, exist_ok=True)
        cfile.write_text(comment, encoding="utf-8")
        args += ["--comment-file", str(cfile)]
    logger.info(f"Tuong tac cheo {c['id']}: {profile} vao {c['url']} ({','.join(actions)})")
    code, out = social_run(args, ENGAGE_ACT_TIMEOUT)
    if cfile:
        cfile.unlink(missing_ok=True)
    got = engage_output(out, "ENGAGE_RESULT:")
    result = (got + skip_note).strip()

    def apply(c):
        f = c["followers"][profile]
        f["result"] = result if got or code == 0 else (f"lỗi_{code}:_" + last_log_line(out).replace(" ", "_") + skip_note)
        if code == 0:
            f["status"] = "done"
        elif code == 3:
            f["status"], f["result"] = "failed", "chưa đăng nhập " + engage_jobs.PLATFORM_LABEL[c["platform"]]
        elif code == 5:
            f["next_at"] = time.time() + 300  # FoxProfile chua san sang: khong tinh lan loi
        else:
            f["attempts"] += 1
            f["next_at"] = time.time() + ENGAGE_ACT_RETRY
            if f["attempts"] >= ENGAGE_ACT_MAX or got:  # da chay het buoc (co ket qua tung viec): khong lam lai
                f["status"] = "done" if "=ok" in got else "failed"
    engage_set(c["id"], apply)


def engage_claim(profile):
    """Giu trinh duyet profile cho 1 viec tuong tac (False neu dang ban / da du ENGAGE_PARALLEL viec)."""
    with engage_run_lock:
        if profile in engage_running or len(engage_running) >= ENGAGE_PARALLEL:
            return False
        engage_running.add(profile)
        return True


def engage_release(profile, rest=True):
    with engage_run_lock:
        engage_running.discard(profile)
        if rest:
            engage_last_act[profile] = (time.time(), random.uniform(*ENGAGE_GAP))


def run_engage_browser(kind, c, profile):
    try:
        if kind == "act":
            engage_act(c, profile)
        elif kind == "find":
            engage_find(c)
        else:
            engage_read_text(c)
    except Exception:
        logger.exception(f"Tuong tac cheo {c['id']}: loi {kind} tren {profile}")
    finally:
        engage_finding.discard(c["id"])
        engage_release(profile, rest=kind == "act")


def engage_tick():
    now = time.time()
    by_profile = {ch["profile"]: ch for ch in mapped_chats()}
    camps = engage_jobs.active()
    asking = {q for c2 in camps for q, f2 in c2["followers"].items()  # Muse dang co cau hoi chua tra loi
              if f2["status"] == "wait" and f2["asks"] and f2["asked_at"] > 1 and not f2.get("comment")
              and not engage_given_up(f2)} | {q for _, q in engage_inflight}  # + cau hoi dang xep hang gui
    shared = engage_shared()
    for c in camps:
        if c["status"] in ("find", "text"):
            reader = c["leader"] if c["status"] == "find" else (c["leader"] if c["leader"] != engage_jobs.ALL
                                                                else next(iter(c["followers"]), ""))
            if now >= c.get("next_at", 0) and c["id"] not in engage_finding and engage_browser_free(reader) \
                    and engage_claim(reader):
                engage_finding.add(c["id"])
                spawn(run_engage_browser, c["status"], c, reader)
            continue
        actions = c["actions"]
        fs = c["followers"]
        if all(f["status"] in ("done", "failed") for f in fs.values()):
            engage_finish(c["id"], "done")
            continue
        for p, f in fs.items():  # hoi Muse 1 lan
            if f["status"] != "wait" or "comment" not in actions or f.get("comment") or f["asks"] or engage_ready(c, f):
                continue  # engage_ready: Muse ban qua lau, bai nay da chuyen sang chi like
            got = shared.get((c.get("video"), p)) if c.get("video") else None
            if got and got[0] == "comment":  # Muse da nhan xet video nay o nen tang khac: dung lai
                engage_set(c["id"], lambda c, p=p, t=got[1]: c["followers"][p].update(comment=t))
                continue
            if got and got[0] == "gave_up":  # da hoi video nay ma Muse khong tra loi / loi: chi like
                engage_set(c["id"], lambda c, p=p: c["followers"][p].update(asks=1, asked_at=1))
                continue
            if got:  # dang cho Muse tra loi video nay o dot khac
                continue
            chat = by_profile.get(p)
            if not chat:  # khong co topic: khong hoi duoc -> chi like
                engage_set(c["id"], lambda c, p=p: c["followers"][p].update(asks=1, asked_at=1))
                continue
            if (c["id"], p) in engage_inflight or p in asking or not _idle(chat["key"]):
                continue  # hoi tung bai mot: tin tiep theo cua Muse chac chan la tra loi cho bai dang hoi
            asking.add(p)
            engage_inflight.add((c["id"], p))
            put_job({"kind": "engage_ask", "chat": chat, "cid": c["id"], "team": chat.get("team")})
        for p, f in fs.items():  # vao bai, song song tren cac trinh duyet khac nhau
            if f["status"] != "wait" or now < f.get("next_at", 0) or not engage_ready(c, f):
                continue
            last, rest = engage_last_act.get(p, (0, 0))
            if now - last < rest or not engage_browser_free(p) or not engage_claim(p):
                continue
            spawn(run_engage_browser, "act", c, p)


def engage_shared():
    """(video, profile) -> ("comment", binh luan) / ("wait",) / ("gave_up",): Muse cua profile da duoc hoi ve video nay o
    1 dot nao do (moi nen tang 1 dot). Hoi 1 lan / video, cac nen tang dung chung cau tra loi."""
    out = {}
    for c in engage_jobs.load_campaigns().values():
        video = c.get("video")
        if not video:
            continue
        for p, f in c["followers"].items():
            key = (video, p)
            if f.get("comment"):
                out[key] = ("comment", f["comment"])
            elif out.get(key, ("",))[0] == "comment":
                continue
            elif (c["id"], p) in engage_inflight:  # cau hoi dang xep hang gui
                out[key] = ("wait",)
            elif f["asks"] and f["asked_at"] > 1 and not engage_given_up(f) and f["status"] == "wait":
                out[key] = ("wait",)
            elif f["asks"] and engage_given_up(f) and key not in out:
                out[key] = ("gave_up",)
    return out


def engage_loop():
    while True:
        time.sleep(ENGAGE_LOOP_SECONDS)
        try:
            engage_tick()
        except Exception:
            logger.exception("Tuong tac cheo: loi vong lap")


def run_engage_ask(job):
    chat, cid = job["chat"], job["cid"]
    p = chat["profile"]
    try:
        c = engage_jobs.load_campaigns().get(cid)
        f = (c or {}).get("followers", {}).get(p)
        if not c or not f or f.get("comment") or f["asks"] or c["status"] != "run":
            return
        st = muse_sync.status(muse_sync.chat_browser(chat))
        if not muse_free(chat, st):
            return  # Muse dang lam: vong sau hoi lai (qua ENGAGE_COMMENT_MAX_WAIT thi chi like)
        seen = set()
        try:
            ok, result = muse_sync.send(chat, engage_jobs.prompt(c, p), seen=seen)
        except Exception as e:
            ok, result = False, str(e)
        logger.info(f"Hoi {chat['key']} nhan xet bai tuong tac cheo {cid}: {result}")
        if not ok:  # gui loi: chi like
            engage_set(cid, lambda c: c["followers"][p].update(asks=1, asked_at=1))
            return
        engage_set(cid, lambda c: c["followers"][p].update(asks=1, asked_at=time.time()))
        relay(chat, tg_target(chat["tg"]), seen)
    finally:
        engage_inflight.discard((cid, p))


def engage_take_text(key, text):
    """Tin dau tien cua Muse sau cau hoi (con trong ENGAGE_REPLY_WAIT) = binh luan cho bai da hoi."""
    pending = sorted(((c["followers"][key]["asked_at"], c["id"]) for c in engage_jobs.active()
                      if key in c["followers"] and c["followers"][key]["asks"] and c["followers"][key]["asked_at"] > 1
                      and not c["followers"][key].get("comment") and not engage_given_up(c["followers"][key])))
    if not pending:
        return
    cid = pending[0][1]
    if engage_jobs.like_only(text) and not any(m in (text or "").upper() for m in engage_jobs.OTHER_MARKS):
        engage_set(cid, lambda c: c["followers"][key].update(asked_at=1))  # Muse khong hieu bai / che: chi like
        logger.info(f"{key}: tuong tac cheo {cid}: chi like (Muse: {text[:80]!r})")
        return
    comment = engage_jobs.comment_from_reply(text)
    if not comment:
        return
    engage_set(cid, lambda c: c["followers"][key].update(comment=comment))
    logger.info(f"{key}: binh luan tuong tac cheo {cid}: {comment!r}")


def engage_text():
    cfg = engage_jobs.load_config()
    leader = cfg.get("leader")
    lines = ["🤝 <b>Tương tác chéo</b>"]
    if leader == engage_jobs.ALL:
        lines.append("Đang bật cho <b>tất cả profile</b>: bài nào AutoPost vừa đăng (kể cả đăng sang kênh của profile "
                     "khác) thì mọi profile còn lại vào tương tác.")
    elif leader:
        entry = muse_team.host_channels().get(leader)
        lines.append(f"Đầu tàu: <b>{html.escape(leader)}</b>"
                     + (f" — {html.escape(muse_team.channel_label(leader, entry).split(' — ', 1)[-1])}" if entry else
                        " (chưa có trong Bảng đăng bài: AutoPost không đăng nên không có bài để tương tác)"))
    else:
        lines.append("Đang <b>tắt</b>. Chọn \"Tất cả profile\" hoặc 1 profile làm đầu tàu bên dưới.")
    if leader:
        lines.append(f"Việc: {engage_actions_text(cfg['actions'])} — chỉ bài trên "
                     f"{', '.join(engage_jobs.PLATFORM_LABEL[x] for x in cfg['platforms'])}")
        if "comment" in cfg["actions"]:
            lines.append(f"Bình luận: bot hỏi Muse của từng profile «{html.escape(engage_jobs.QUESTION)}» (kèm link "
                         f"bài) 1 lần cho mỗi video (các nền tảng dùng chung câu trả lời) rồi đăng nguyên câu trả lời; "
                         f"Muse không trả lời trong {ENGAGE_REPLY_WAIT // 60} phút, lỗi, không hiểu bài hoặc nhận "
                         f"xét tiêu cực thì chỉ like.")
        lines.append(f"Mỗi profile vào lần lượt từng bài, nghỉ 1–3 phút giữa 2 bài; tối đa {ENGAGE_PARALLEL} profile "
                     f"cùng lúc.")
    off = engage_jobs.load_config()["off"]
    if off:
        lines.append(f"Không vào tương tác: {html.escape(', '.join(off))}")
    if recent:
        lines.append("\n<b>Gần đây</b>")
        for c in recent:
            lines.append(f"• {c['id']} {html.escape(c.get('source') or c['leader'])} "
                         f"{engage_jobs.PLATFORM_LABEL.get(c['platform'], '')} "
                         f"{html.escape(c.get('file') or c.get('url') or '')[:50]}: {engage_jobs.status_label(c)}"
                         + (f", {engage_jobs.followers_line(c)}" if c["status"] in ("run", "done") else "")
                         + (f" ({html.escape(c['error'])})" if c.get("error") and c["status"] != "done" else ""))
    lines.append("\nLệnh: <code>/tuongtac tatca</code> mọi profile · <code>/tuongtac Muse9</code> chỉ bài của 1 "
                 "profile · <code>/tuongtac tatca tiktok youtube</code> chọn nền tảng · <code>/tuongtac tatca thich"
                 "</code> chỉ like · <code>/tuongtac link URL</code> tương tác ngay 1 bài · <code>/tuongtac tat</code>")
    return "\n".join(lines)


def engage_keyboard():
    leader = engage_jobs.load_config().get("leader")
    kb = types.InlineKeyboardMarkup(row_width=3)
    kb.add(types.InlineKeyboardButton(("✅ " if leader == engage_jobs.ALL else "🌐 ") + "Tất cả profile",
                                      callback_data=f"{ENGAGE_DATA}{engage_jobs.ALL}"))
    names = sorted(muse_team.host_channels()) or [c["profile"] for c in mapped_chats()]
    kb.add(*[types.InlineKeyboardButton(("👑 " if n == leader else "") + n, callback_data=f"{ENGAGE_DATA}{n}")
             for n in names[:12] if len(f"{ENGAGE_DATA}{n}".encode()) <= 64])
    cfg = engage_jobs.load_config()
    kb.add(*[types.InlineKeyboardButton(("☑️ " if a in cfg["actions"] else "⬜ ") + engage_jobs.ACTION_LABEL[a],
                                        callback_data=f"{ENGAGE_DATA}a:{a}") for a in engage_jobs.ACTIONS])
    kb.add(*[types.InlineKeyboardButton(("⬜ " if n in cfg["off"] else "☑️ ") + f"vào: {n}",
                                        callback_data=f"{ENGAGE_DATA}p:{n}")
             for n in names[:12] if len(f"{ENGAGE_DATA}p:{n}".encode()) <= 64])
    if leader:
        kb.add(types.InlineKeyboardButton("⛔ Tắt tương tác chéo", callback_data=f"{ENGAGE_DATA}x"))
    return kb


def engage_choose(profile, actions=None, platforms=None):
    """Dat dau tau (engage_jobs.ALL = moi profile, None = tat), viec va nen tang (None = giu). Tra dong bao HTML."""
    if profile == engage_jobs.ALL and engage_jobs.load_config().get("leader") != engage_jobs.ALL:
        actions = actions or list(engage_jobs.ALL_ACTIONS)  # vua bat cho moi profile: mac dinh nhe
        platforms = platforms or list(engage_jobs.ALL_PLATFORMS)

    def change(cfg):
        cfg["leader"] = profile or ""
        if actions:
            cfg["actions"] = actions
        if platforms:
            cfg["platforms"] = platforms
    engage_jobs.update_config(change)
    if not profile:
        logger.info("Tuong tac cheo: tat")
        return "⛔ Đã tắt tương tác chéo (các đợt đang chạy vẫn làm nốt)."
    logger.info(f"Tuong tac cheo: dau tau {profile} ({actions or 'giu viec cu'})")
    holders = list(muse_team.host_channels()) if profile == engage_jobs.ALL else [profile]
    cfg = engage_jobs.load_config()
    snap = [(h, [a for t, a in engage_targets(h) if t == "fanpage"]) for h in holders] \
        if "fanpage" in cfg["platforms"] else []
    if any(pages for _, pages in snap):
        spawn(engage_snapshot_all, snap)
    if profile == engage_jobs.ALL:
        return (f"🌐 Tương tác chéo cho <b>tất cả profile</b>: {engage_actions_text(cfg['actions'])} bài trên "
                f"{', '.join(engage_jobs.PLATFORM_LABEL[x] for x in cfg['platforms'])}.")
    line = f"👑 Đầu tàu tương tác chéo: <b>{html.escape(profile)}</b>."
    if profile not in muse_team.host_channels():
        line += "\n⚠️ Profile này chưa có trong Bảng đăng bài: AutoPost không đăng bài nào của nó."
    return line


def engage_snapshot_all(snap):
    for holder, pages in snap:
        if pages:
            engage_snapshot(holder, pages)


def engage_snapshot(profile, pages):
    """Ghi nho reel da co tren cac Trang: reel moi sau nay moi la bai can tuong tac."""
    for page in pages:
        code, out = social_run(["engage.py", "find", "--profile", profile, "--platform", "fanpage", "--account", page,
                                "--snapshot"], ENGAGE_FIND_TIMEOUT)
        seen = [x for x in engage_output(out, "ENGAGE_SEEN:").split(",") if x]
        if seen:
            engage_jobs.update_config(lambda cfg, page=page: cfg["known"].__setitem__(
                page, list(dict.fromkeys(seen + (cfg["known"].get(page) or [])))[:200]))
        logger.info(f"Tuong tac cheo: ghi nho {len(seen)} reel cua Trang {page} ({profile}), ma {code}")


def engage_command(m):
    words = m.text.split()[1:]
    thread = topic_of(m)
    if not words:
        dang_send(m.chat.id, thread, engage_text(), engage_keyboard())
        return
    word = plain_word(words[0])
    if word in ("tat", "off", "huy", "dung"):
        dang_send(m.chat.id, thread, engage_choose(None))
        return
    if word == "link":
        url = words[1] if len(words) > 1 else ""
        platform = engage_platform(url)
        leader = engage_jobs.load_config().get("leader") or ""
        if not platform:
            bot.reply_to(m, "Gõ <code>/tuongtac link https://...</code> (link bài TikTok / Facebook / YouTube).",
                         parse_mode="HTML")
            return
        followers = engage_followers(leader)
        if platform == "fanpage":
            followers = list(engage_fb_pages(followers, [url]))
        if not followers:
            bot.reply_to(m, "Chưa có profile nào để vào tương tác." + (
                " (Facebook: chỉ profile có Trang riêng trong Bảng đăng bài mới vào)" if platform == "fanpage" else ""))
        dang_send(m.chat.id, thread, f"🤝 <b>{c['id']}</b>: {len(followers)} profile sẽ vào {engage_actions_text(actions)} "
                                     f"bài {html.escape(url)} — {html.escape(', '.join(followers))}.")
        return
    actions = [engage_jobs.ACTION_WORDS[w] for w in map(plain_word, words[1:]) if w in engage_jobs.ACTION_WORDS]
    platforms = [engage_jobs.PLATFORM_WORDS[w] for w in map(plain_word, words[1:]) if w in engage_jobs.PLATFORM_WORDS]
    platforms = [x for x in engage_jobs.PLATFORM_LABEL if x in platforms] or None
    if word in ("tatca", "all", "*", "moi"):
        dang_send(m.chat.id, thread, engage_choose(engage_jobs.ALL, list(dict.fromkeys(actions)) or None, platforms))
        dang_send(m.chat.id, thread, engage_text(), engage_keyboard())
        return
    profile = next((p for p in muse_sync.fox_profiles() if p.casefold() == words[0].casefold()), None)
    if not profile:
        bot.reply_to(m, f"Không có profile {html.escape(words[0])}.\n" + engage_text(), parse_mode="HTML",
                     reply_markup=engage_keyboard())
        return
    dang_send(m.chat.id, thread, engage_choose(profile, list(dict.fromkeys(actions)) or list(engage_jobs.ACTIONS),
                                               platforms))
    dang_send(m.chat.id, thread, engage_text(), engage_keyboard())


def engage_platform(url):
    host = re.sub(r"^https?://", "", (url or "").lower()).split("/")[0]
    if not url.startswith("http"):
        return ""
    return ("tiktok" if "tiktok.com" in host else "youtube" if "youtube.com" in host or "youtu.be" in host
            else "fanpage" if "facebook.com" in host or "fb.watch" in host else "")


def on_engage_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới chọn được đầu tàu.")
        return
    choice = c.data[len(ENGAGE_DATA):]
    if choice[:2] in ("a:", "p:"):  # tick viec (thich / binh luan / chia se) hoac profile co vao tuong tac khong
        kind, val = choice[0], choice[2:]

        def toggle(cfg):
            key = "actions" if kind == "a" else "off"
            lst = cfg[key]
            if val in lst:
                if kind == "a" and len(lst) == 1:
                    return "Phải giữ ít nhất 1 việc."
                lst.remove(val)
            else:
                lst.append(val)
            if kind == "a":
                cfg[key] = [a for a in engage_jobs.ACTIONS if a in lst]
            return ""
        err = engage_jobs.update_config(toggle)
        bot.answer_callback_query(c.id, err or "Đã lưu.")
        try:
            bot.edit_message_text(engage_text()[:4000], m.chat.id, m.message_id, parse_mode="HTML",
                                  reply_markup=engage_keyboard(),
                                  link_preview_options=types.LinkPreviewOptions(is_disabled=True))
        except Exception:
            logger.debug("Khong cap nhat duoc bang tuong tac", exc_info=True)
        return
    profile = None if choice == "x" else choice
    bot.answer_callback_query(c.id, "Tất cả profile" if profile == engage_jobs.ALL else f"Đầu tàu: {profile}" if profile
                              else "Đã tắt.")
    thread = getattr(m, "message_thread_id", None) if getattr(m, "is_topic_message", False) else None
    dang_send(m.chat.id, thread, engage_choose(profile))
    try:
        bot.edit_message_text(engage_text()[:4000], m.chat.id, m.message_id, parse_mode="HTML",
                              reply_markup=engage_keyboard(),
                              link_preview_options=types.LinkPreviewOptions(is_disabled=True))
    except Exception:
        logger.debug("Khong cap nhat duoc bang tuong tac", exc_info=True)


# ---------- dang video dat: Bang dang bai (social_post/data/post_map.json) -> hang doi auto_post.py ----------

def auto_post_flags_all():
    """{profile: (tick fanpage, tick tiktok, tick youtube)} tren FoxProfile; None neu khong hoi duoc."""
    rows = fox_profile_list()
    if rows is None:
        return None
    keys = ("auto_post_fanpage", "auto_post_tiktok", "auto_post_youtube")
    return {x["name"]: tuple(bool(x.get(k)) for k in keys) for x in rows}


# Tat Tu dong dang TAM THOI (rebrand dang chay / vua loi, thu chu de dang reset / lam nhan dien) chi de AutoPost ngung
# dang: Muse van lam viec nhu cu. Quy tac gui vao Muse (bo dang bai, gui link) va viec nhan link video dung co DU DINH
# (co truoc khi tat). 2026-11-19: rebrand Muse2 loi giua chung -> tick tat mai, bot nhan Muse2 "da tat tu dong dang,
# bo POSTKIT" + doi sang dinh kem file, bo qua link video cua Muse2 -> lo thu chu de dung.
REBRAND_HOLD_DAYS = 3  # rebrand loi qua so ngay nay ma chu chua bat lai: coi nhu chu tat that


def held_flags_all():
    """{profile: (fanpage, tiktok, youtube)} co du dinh cua cac profile dang tat Tu dong dang tam thoi."""
    out = {}
    for profile, r in rebrands().items():
        if r.get("mode") in (None, "rebrand") and r.get("old_flags") and not r.get("restored") and (
                r.get("stage") in REBRAND_ACTIVE
                or (r.get("stage") == "failed" and time.time() - r.get("at", 0) < REBRAND_HOLD_DAYS * 86400)):
            out[profile] = tuple(bool(x) for x in r["old_flags"])
    for profile, rec in trial_states().items():
        if rec.get("stage") in ("setup", "topic", "brand") and rec.get("flags") and trial_active(profile):
            out.setdefault(profile, tuple(bool(x) for x in rec["flags"]))
    return out


def rule_flags_all():
    """Nhu auto_post_flags_all, profile dang tat tam thoi thi dung co du dinh (cho quy tac gui vao Muse)."""
    flags = auto_post_flags_all()
    if flags is None:
        return None
    for profile, held in held_flags_all().items():
        if not any(flags.get(profile) or ()):
            flags[profile] = held
    return flags


def auto_post_flags(profile):
    """(tick fanpage, tick tiktok, tick youtube) cua profile tren FoxProfile; None neu khong hoi duoc."""
    flags = auto_post_flags_all()
    return None if flags is None else flags.get(profile, (False, False, False))


def team_queue_post(profile, file, info, tid, part, muse=""):
    """Chep video dat + caption (.txt) vao hang doi dang cua profile. Tra (ok, dong bao cao HTML).
    muse: Muse da lam video -- nho chinh Muse do lam bo dang bai (tieu de, mo ta, 3 cover; post_kit.py)."""
    entry = muse_team.post_channels().get(profile)
    src = Path(file)
    if not entry:
        return False, f"{html.escape(profile)} không còn trong Bảng đăng bài."
    if not src.is_file():
        return False, f"File video {html.escape(src.name)} không còn (quá {TEAM_FILES_KEEP_DAYS} ngày đã xoá)."
    folder = SOCIAL_QUEUE_DIR / profile
    folder.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^\w\-]+", "_", f"{tid}_v{part}_{src.stem}")[:80]
    dest = folder / f"{stem}{src.suffix.lower()}"
    if dest.exists() or (folder / "done").is_dir() and any((folder / "done").glob(f"*_{dest.name}")):
        return False, f"{html.escape(dest.name)} đã có trong hàng đợi / đã đăng của {html.escape(profile)}."
    dest.with_suffix(".txt").write_text(muse_team.post_caption(info, entry.get("caption_lang", "")) or tid,
                                        encoding="utf-8")
    tmp = dest.with_name(dest.name + ".part")  # chep xong moi doi ten: auto_post khong lay file dang chep do
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)
    want_targets = [t for t, k in (("fanpage", "fanpages"), ("tiktok", "tiktok"), ("youtube", "youtube")) if entry.get(k)]
    post_kit.write_request(dest, profile, want_targets, muse or "")
    logger.info(f"Doi Muse: {tid} video {part} -> hang doi dang {dest} (bo dang bai: {muse or profile})")
    line = f"📤 Đã đưa {html.escape(tid)} video {part} vào hàng đợi đăng: {html.escape(muse_team.channel_label(profile, entry))}"
    flags = auto_post_flags(profile)
    want = (bool(entry.get("fanpages")), bool(entry.get("tiktok")), bool(entry.get("youtube")))
    if flags is not None and not any(f and w for f, w in zip(flags, want)):
        line += (f"\n⚠️ Profile {html.escape(profile)} chưa tick \"Tự động đăng\" (Fanpage / TikTok / YouTube) trên dashboard: "
                 f"AutoPost sẽ chưa đăng.")
    elif flags is not None:
        off = [n for n, f, w in zip(("Fanpage", "TikTok", "YouTube"), flags, want) if w and not f]
        if off:
            line += f"\nℹ️ {html.escape(profile)} chưa tick tự đăng {', '.join(off)}: chỉ đăng phần đã tick."
    return True, line


def team_offer_post(t, part, file, info, ask=False):
    """Video vua dat: auto -> dua thang vao kenh mac dinh; ask -> nut 📤 cho tung kenh trong Bang dang bai.
    ask=True (xuong phim, chu vua duyet ban cuoi): luon hien nut chon kenh."""
    cfg = muse_team.config()
    worker = t.get("to", "")
    if cfg["led"] and worker and worker != cfg["chief"] and not ask:
        # Doi co chi huy: chi huy cham dat = da duyet -> dang thang qua kenh cua chinh Muse lam video (Bang dang bai)
        if worker not in muse_team.post_channels():
            general_send(f"ℹ️ {html.escape(t['id'])} video {part} đạt nhưng {html.escape(worker)} chưa có kênh trong "
                         f"Bảng đăng bài, bot không đăng.")
            return
        try:
            ok, line = team_queue_post(worker, file, info, t["id"], part, worker)
        except OSError as e:
            ok, line = False, f"lỗi {html.escape(str(e))}"
        if ok:
            team_drop_links(t["id"])
        general_send(line if ok else f"⚠️ Không đưa được {html.escape(t['id'])} vào hàng đợi đăng: {line}")
        return
    if cfg["post_mode"] == "off" and not ask:
        return
    channels = muse_team.post_channels()
    if not channels:
        general_send(f"ℹ️ Video {html.escape(t['id'])} đạt nhưng Bảng đăng bài chưa có kênh nào "
                     f"(dashboard FoxProfile → Bảng đăng bài), bot không đăng.")
        return
    if cfg["post_mode"] == "auto" and cfg["post_profile"] in channels and not ask:
        try:
            ok, line = team_queue_post(cfg["post_profile"], file, info, t["id"], part, t.get("to", ""))
        except OSError as e:
            ok, line = False, f"lỗi {html.escape(str(e))}"
        general_send(line if ok else f"⚠️ Không đưa được {html.escape(t['id'])} vào hàng đợi đăng: {line}")
        return
    names = ([cfg["post_profile"]] if cfg["post_profile"] in channels else []) + sorted(
        n for n in channels if n != cfg["post_profile"])
    names = names[:8]

    def add(state):
        state["team_post_seq"] = state.get("team_post_seq", 0) + 1
        pid = str(state["team_post_seq"])
        pending = state.setdefault("team_posts", {})
        pending[pid] = {"tid": t["id"], "part": part, "file": str(file), "info": info, "choices": names}
        for old in list(pending)[:-POST_PENDING_KEEP]:
            pending.pop(old)
        return pid
    pid = update_state(add)
    kb = types.InlineKeyboardMarkup()
    for i, n in enumerate(names):
        kb.add(types.InlineKeyboardButton(f"📤 Đăng qua {n}"[:60], callback_data=f"{POST_DATA}{pid}:{i}"))
    kb.add(types.InlineKeyboardButton("✖️ Không đăng", callback_data=f"{POST_DATA}{pid}:x"))
    lines = "\n".join(f"• {html.escape(muse_team.channel_label(n, channels[n]))}" for n in names)
    general_send(f"📤 <b>Đăng {html.escape(t['id'])} video {part}?</b> Chọn kênh (Trang Facebook / TikTok / YouTube theo "
                 f"Bảng đăng bài):\n{lines}", kb)


def on_post_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới chọn được kênh đăng.")
        return
    pid, _, choice = c.data[len(POST_DATA):].partition(":")
    item = update_state(lambda s: (s.get("team_posts") or {}).pop(pid, None))
    try:
        bot.edit_message_reply_markup(m.chat.id, m.message_id, reply_markup=None)
    except Exception:
        logger.debug("Khong go duoc nut dang", exc_info=True)
    if not item:
        bot.answer_callback_query(c.id, "Video này đã xử lý rồi.")
        return
    if choice == "x" or not choice.isdigit() or int(choice) >= len(item["choices"]):
        bot.answer_callback_query(c.id, "Không đăng.")
        bot.reply_to(m, f"✖️ Không đăng {item['tid']} video {item['part']}.")
        return
    profile = item["choices"][int(choice)]
    try:
        task = (load_state().get("tasks") or {}).get(item["tid"]) or {}
        ok, line = team_queue_post(profile, item["file"], item["info"], item["tid"], item["part"], task.get("to", ""))
    except OSError as e:
        ok, line = False, f"lỗi {html.escape(str(e))}"
    bot.answer_callback_query(c.id, "Đã đưa vào hàng đợi đăng." if ok else "Không đưa được.")
    bot.reply_to(m, line if ok else f"⚠️ {line}", parse_mode="HTML")


def team_queue(tid, kind, text):
    """Xep tin cho Muse lam (team_loop gui khi Muse ranh)."""
    def add(state):
        t = state["tasks"][tid]
        t["queue"].append({"kind": kind, "text": text})
        t["updated"] = time.time()
        if t["status"] != "lam":
            t["status"] = "cho"
    update_state(add)


def team_dispatch(tid, kind, text, announce=True):
    """Tin chi huy gui cho Muse lam: tu dong thi xep hang luon, duyet tay thi hien nut Gui / Bo trong General."""
    task = load_state()["tasks"][tid]
    pl = muse_team.part_label(task)
    head = (f"📋 <b>{kind_text(kind)} {tid} → {html.escape(task['to'])}</b>{' (' + pl + ')' if pl else ''}\n"
            f"{html.escape(muse_team.short(text, 1500))}")
    if task.get("req"):  # viec cua nguoi dung: da qua han muc + loc noi dung, khong cho chu duyet
        team_queue(tid, kind, text)
        if kind == "giao":
            general_send(f"📋 {tid} ({html.escape(muse_team.SLOT_KINDS[muse_team.task_kind(task)])}, người dùng "
                         f"{task['req']}) → {html.escape(task['to'])}")
        return
    if muse_team.config()["approval"] == "auto":
        team_queue(tid, kind, text)
        if announce:
            general_send(head)
        return

    def add(state):
        state["team_pseq"] = state.get("team_pseq", 0) + 1
        pid = str(state["team_pseq"])
        pending = state.setdefault("team_pending", {})
        pending[pid] = {"tid": tid, "kind": kind, "text": text}
        for old in list(pending)[:-TEAM_PENDING_KEEP]:
            pending.pop(old)
        return pid
    pid = update_state(add)
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("✅ Gửi", callback_data=f"{TEAM_DATA}ok:{pid}"),
           types.InlineKeyboardButton("❌ Bỏ", callback_data=f"{TEAM_DATA}no:{pid}"))
    general_send(head + "\n\n<i>Bấm Gửi để chuyển cho Muse (chế độ duyệt tay).</i>", kb)


def on_team_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới duyệt được việc.")
        return
    action, _, pid = c.data[len(TEAM_DATA):].partition(":")
    item = update_state(lambda s: (s.get("team_pending") or {}).pop(pid, None))
    try:
        bot.edit_message_reply_markup(m.chat.id, m.message_id, reply_markup=None)
    except Exception:
        logger.debug("Khong go duoc nut duyet viec", exc_info=True)
    if not item or item["tid"] not in (load_state().get("tasks") or {}):
        bot.answer_callback_query(c.id, "Việc này đã xử lý rồi.")
        return
    if action == "ok":
        team_queue(item["tid"], item["kind"], item["text"])
        bot.answer_callback_query(c.id, f"Đã duyệt {item['tid']}")
        bot.reply_to(m, f"✅ Đã duyệt {item['tid']}, bot sẽ gửi cho Muse khi Muse rảnh.")
        return
    if item["kind"] in ("giao", "lamlai"):  # bo yeu cau lam lai: viec dung lai, chu tu xu ly
        status = "bo" if item["kind"] == "giao" else "can_xem"
        update_state(lambda s: s["tasks"][item["tid"]].update(status=status, updated=time.time()))
    bot.answer_callback_query(c.id, "Đã bỏ.")
    bot.reply_to(m, f"❌ Đã bỏ {'việc' if item['kind'] == 'giao' else 'tin nhắn của chỉ huy cho việc'} {item['tid']}.")


def team_detach(cfg, state, workers):
    """Muse vua TACH khoi doi (dashboard nut Tach / lenh /tach; muse_team.json "detached"), 1 lan / ma tach:
    bo MOI viec dang mo cua Muse do, ca viec dang lam / cho cham (bo tick tren dashboard thi viec dang lam van cho xong),
    bao o General + topic. Tach ma khong xoa du lieu: khi Muse ranh, nhan Muse bo boi canh doi khoi bo nho dai han
    (gui nhu thiet lap, chu ky "leave:<ma>"; Muse vao doi lai thi thiet lap moi gui de len). Tach co xoa du lieu thi
    team_start_reset (reset_targets) chay truoc va da bo viec. Tra ve True khi da doi state."""
    done, now, changed = state.get("team_detached") or {}, time.time(), False
    todo = {p: d["id"] for p, d in cfg["detached"].items()
            if done.get(p) != d["id"] and p not in workers and p != cfg["chief"]
            and f"send:{p}" not in team_inflight}  # dang gui viec cho Muse: doi gui xong roi moi huy
    if todo:
        def apply(s):
            dropped = []
            for t in (s.get("tasks") or {}).values():
                if t["to"] in todo and t["status"] in muse_team.OPEN_STATUSES:
                    t.update(status="bo", queue=[], updated=now)
                    dropped.append(t["id"])
            s["team_pending"] = {k: v for k, v in (s.get("team_pending") or {}).items()
                                 if v.get("tid") not in dropped}
            s.setdefault("team_detached", {}).update(todo)
            return dropped
        dropped = update_state(apply)
        changed = True
        logger.warning(f"Doi Muse: tach {sorted(todo)} khoi doi, bo viec {dropped}")
        general_send(f"✂️ <b>Đã tách {html.escape(', '.join(sorted(todo)))} khỏi đội Muse</b>"
                     + (f"; huỷ các việc đang mở: {', '.join(dropped)}" if dropped else "")
                     + ". Bot giới thiệu lại đội cho chỉ huy. Muốn cho vào đội lại: dashboard FoxProfile → Đội Muse → "
                       "tick lại Muse đó.")
        for p in todo:
            topic_send(p, "✂️ <b>Muse này đã tách khỏi đội Muse</b>: chỉ huy không giao việc cho Muse này nữa. Bạn nhắn "
                          "trực tiếp ở topic này như Muse độc lập.")
        state = load_state()
    mapped, sent = topics(), state.get("team_setup") or {}
    for p, d in cfg["detached"].items():
        sig = f"leave:{d['id']}"
        if (d["wipe"] or p in workers or p == cfg["chief"] or p not in mapped or sent.get(p) == sig
                or (state.get("team_detached") or {}).get(p) != d["id"]
                or {f"setup:{p}", f"send:{p}"} & team_inflight or not _idle(p)
                or now < team_retry_at.get(f"setup:{p}", 0)):
            continue
        team_inflight.add(f"setup:{p}")
        put_job({"kind": "team_setup", "chat": chat_of(p, mapped[p]), "profile": p, "sig": sig,
                  "text": muse_team.leave_text(),
                  "done": f"✂️ Đã nhắn {html.escape(p)} bỏ bối cảnh đội khỏi bộ nhớ dài hạn (đã tách khỏi đội)."})
    return changed


def team_start_reset(cfg):
    """Xoa du lieu Muse theo dashboard (1 lan / ma reset_id), xong thi gui lai ngu canh + gioi thieu lai doi.
    - reset_targets: chi xoa cac Muse do (vd Muse vua doi ngu canh; chi Muse co topic); trong = chi huy + ca doi.
      Bo viec dang mo cua cac Muse bi xoa (xoa chi huy thi bo moi viec dang mo, chi huy mat het boi canh).
    - reset_full ("Reset doi" hoac doi mau ngu canh): bo HET viec, video mau, kich ban chot; chuyen bo nhan vat khoa +
      video mau vao UPLOAD_DIR/da_reset/<luc>/ (kem ban sao state) de doi lam lai tu dau ma khong mat han. Ma viec /
      ma mau van danh so tiep (khong dung lai T1, M1)."""
    rid, full, now, mapped = cfg["reset_id"], cfg["reset_full"], time.time(), topics()
    chief = cfg["chief"] if cfg["led"] else ""
    if cfg["reset_targets"]:
        targets = [p for p in cfg["reset_targets"] if p in mapped or (p == chief and chief)]
        skipped = [p for p in cfg["reset_targets"] if p not in targets]
    else:
        targets, skipped = ([chief] if chief else []) + team_workers(chief), []
    whole = full or not chief or chief in targets  # bo moi viec dang mo + file ket qua + nut duyet / dang
    archive = team_dir() / "da_reset" / time.strftime("%Y%m%d_%H%M%S") if full else None
    if archive:
        archive.mkdir(parents=True, exist_ok=True)
        try:
            with state_lock:
                shutil.copy2(STATE_FILE, archive / STATE_FILE.name)
        except OSError as e:
            logger.warning(f"Doi Muse: khong sao luu duoc state truoc khi reset doi: {e}")

    def clear(state):
        dropped = []
        for t in (state.get("tasks") or {}).values():
            if t["status"] in muse_team.OPEN_STATUSES and (whole or t["to"] in targets):
                t.update(status="bo", queue=[], updated=now)
                dropped.append(t["id"])
        if full:  # reset doi: bo ca lich su viec, video mau, kich ban, du an phim (ban sao trong archive)
            for key in ("tasks", "samples", "scripts", "projects", "studio_asks"):
                state[key] = {}
        if whole:
            state["team_pending"] = {}
            state["team_posts"] = {}  # nut Dang cu: file ket qua bi xoa cung
        else:
            state["team_pending"] = {k: v for k, v in (state.get("team_pending") or {}).items()
                                     if v.get("tid") not in dropped}
        if whole or chief in targets:
            state.pop("team_brief", None)
        sent = state.get("team_setup") or {}
        for p in targets:  # Muse moi reset: gui lai ngon ngu + ngu canh (+ bo skill .zip o che do PM)
            sent.pop(p, None)
            (state.get("team_skill") or {}).pop(p, None)
            (state.get("last_sent") or {}).pop(p, None)
        if whole:
            state.update(pm_told=[], pm_notes=[], pm_ask=False)
        state["team_reset"] = rid  # ghi ngay: bot tat giua chung cung khong reset lan nua
        return dropped
    dropped = update_state(clear)
    if whole:
        shutil.rmtree(team_dir() / "team", ignore_errors=True)
    else:
        for tid in dropped:
            shutil.rmtree(team_dir() / "team" / tid, ignore_errors=True)
    moved = []
    for folder in ((char_dir(), team_dir() / "mau") if archive else ()):
        if folder.is_dir():
            try:
                shutil.move(str(folder), str(archive / folder.name))
                moved.append(folder.name)
            except OSError as e:
                logger.warning(f"Doi Muse: khong chuyen duoc {folder} vao {archive}: {e}")
    logger.warning(f"Doi Muse: {'reset doi' if full else 'xoa du lieu Muse'} {targets} (reset_id {rid}"
                   + (f", luu tru {archive}: {moved}, bo qua {skipped}" if full else "") + ")")
    if full:
        general_send("♻️ <b>Làm mới đội Muse</b> theo dashboard (reset đội / đổi mẫu ngữ cảnh): đã bỏ mọi việc, video "
                     "mẫu, kịch bản chốt" + (f"; bộ nhân vật khoá + video mẫu cũ chuyển vào <code>"
                                              f"{html.escape(str(archive))}</code>" if moved else "") + ".\n"
                     + (f"Đang xoá dữ liệu Muse của {html.escape(', '.join(targets))}..." if targets
                        else "Không có Muse nào cần xoá dữ liệu.")
                     + (f"\nBỏ qua (không phải Muse bot đang chạy): {html.escape(', '.join(skipped))}" if skipped
                        else ""))
    else:
        leaving = [p for p in targets if p in cfg["detached"] and p != chief and p in cfg["excluded"]]
        general_send(f"♻️ <b>Đang xoá dữ liệu Muse</b> của {html.escape(', '.join(targets)) or '—'} theo cài đặt trên "
                     f"dashboard" + (f" (chỉ huy {html.escape(chief)})" if chief in targets else "")
                     + (f" ({html.escape(', '.join(leaving))} tách khỏi đội)" if leaving else "") + ". "
                     + (f"Đã bỏ việc đang mở: {', '.join(dropped)}. " if dropped else "")
                     + ("" if len(leaving) == len(targets) else
                        "Xong bot gửi lại ngữ cảnh" + (" và giới thiệu lại đội cho chỉ huy." if chief in targets
                                                       else " cho các Muse này.")))
    if not targets:
        return
    with team_reset_lock:
        team_reset_run.update(left=set(targets), lines=[])
    team_inflight.add("reset")
    for p in targets:
        put_job({"kind": "team_reset", "chat": {"key": p, "profile": p}, "profile": p, "chief": p == chief})


def run_team_reset(job):
    profile, line = job["profile"], ""
    try:
        try:
            ok, result = muse_sync.reset_muse(profile)
        except Exception as e:
            ok, result = False, f"lỗi {type(e).__name__}: {e}"
        logger.warning(f"Doi Muse: reset Muse {profile}: ok={ok} {result}")
        line = f"{'✅' if ok else '❌'} {html.escape(profile)}: {html.escape(result)}"
        if ok:
            with stalled_lock:
                stalled.pop(profile, None)
            new, _ = reset_topic(profile)
            name_agent(profile, None if job.get("chief") else new, only_default=False)
    except Exception as e:
        logger.exception(f"Doi Muse: loi reset {profile}")
        line = line or f"❌ {html.escape(profile)}: lỗi {html.escape(type(e).__name__)}"
    finally:
        with team_reset_lock:
            team_reset_run["lines"].append(line)
            team_reset_run["left"].discard(profile)
            finished = not team_reset_run["left"]
            lines = list(team_reset_run["lines"])
        if finished:
            team_inflight.discard("reset")
            general_send("♻️ <b>Xoá dữ liệu Muse của đội xong</b>\n" + "\n".join(lines))


def team_cleanup(tasks):
    """Xoa file ket qua: viec khong con / dong qua TEAM_FILES_KEEP_DAYS ngay; viec da dong thi bo cac vong chua dat
    (giu file da dat lam tham chieu)."""
    root = team_dir() / "team"
    if not root.is_dir():
        return
    now = time.time()
    for d in root.iterdir():
        t = tasks.get(d.name)
        if not d.is_dir():
            continue
        if not t or (t["status"] in muse_team.CLOSED_STATUSES and now - t["updated"] > TEAM_FILES_KEEP_DAYS * 86400):
            shutil.rmtree(d, ignore_errors=True)
            continue
        if t["status"] in muse_team.CLOSED_STATUSES:
            keep = {Path(f).parent.name for f in t.get("passed_files") or []}
            for sub in d.iterdir():
                if sub.is_dir() and sub.name not in keep:
                    shutil.rmtree(sub, ignore_errors=True)


def team_tick():
    cfg = muse_team.config()
    if not group_id() or "reset" in team_inflight:  # dang xoa du lieu Muse ca doi: cho xong moi dieu phoi
        return
    state = load_state()
    # Reset doi (reset_full) chay ca khi thiet lap da ve "solo"; xoa du lieu khi luu chi ap dung o che do chi huy
    if (cfg["reset_id"] and state.get("team_reset") != cfg["reset_id"]
            and (cfg["reset_full"] or cfg["led"])):
        team_start_reset(cfg)
        return
    if not cfg["led"]:
        return
    chief, now = cfg["chief"], time.time()
    workers = team_workers(chief)
    if team_detach(cfg, state, workers):
        state = load_state()
    if now - team_cleaned_at[0] >= TEAM_CLEANUP_SECONDS:
        team_cleaned_at[0] = now
        team_cleanup(state.get("tasks") or {})
    chief_free = not team_inflight & {"brief", "report", "pm"} and _idle(chief)
    # Gioi thieu doi cho chi huy (lan dau / khi doi chi huy, thanh vien, vai tro, luat cham)
    tasks = state.get("tasks") or {}
    # bo nhan vat da khoa (CHAR_DIR): doi bo (vd vua cham dat / luu bo moi) thi gioi thieu lai
    locks = muse_team.locked_sets(char_dir(), tasks)
    public = cfg["pm"] and khach_here()
    sc = cfg.get("studio") or {}
    brief_sig = json.dumps(["v8", cfg["mode"], chief, workers, [cfg["roles"].get(w, "") for w in workers],
                            {k: v for k, v in sc.items() if k != "titles"},
                            [muse_team.lang_name(cfg, w) for w in workers], cfg["task_lang"], cfg["pass_score"],
                            cfg["max_rounds"], cfg["one_video"], public,
                            {k: [[x["source"], x["samples"], len(x["files"])] for x in v]
                             for k, v in sorted(locks.items())}], ensure_ascii=False)
    if state.get("team_brief") != brief_sig and chief_free and now >= team_retry_at.get("brief", 0):
        team_inflight.add("brief")
        chief_free = False
        text = (studio.briefing(sc, cfg) if sc
                else muse_team.briefing(cfg, workers, locks, state.get("samples"), state.get("scripts")))
        if public:
            text += "\n\n" + khach.pm_brief()
        if cfg["pm"]:
            text += "\n\n" + muse_team.pm_status(workers, tasks, now)
        put_job({"kind": "team_brief", "chat": chat_of(chief, None), "sig": brief_sig, "text": text,
                  "free": [w for w in workers if w not in muse_team.busy_workers(tasks)]})
    mapped = topics()
    # Ngon ngu + ngu canh (bo nho dai han) tung Muse: gui 1 lan / khi chu sua, luc Muse ranh va khong dang lam viec
    sent_setup = state.get("team_setup") or {}
    setup_wait = set()  # Muse chua nhan thiet lap moi: chua gui viec moi
    for p in [chief] + workers:
        sig = muse_team.setup_sig(cfg, p)
        if sent_setup.get(p, "") == sig:
            continue
        if not sig:  # chu xoa thiet lap: chi ghi nho, khong nhan gi cho Muse
            update_state(lambda s, p=p: (s.setdefault("team_setup", {}) or {}).pop(p, None))
            continue
        setup_wait.add(p)
        if p == chief:
            if not chief_free or state.get("team_brief") != brief_sig:
                continue
        elif (p not in mapped or f"send:{p}" in team_inflight or not _idle(p)
              or any(t["to"] == p and t["status"] in ("lam", "bao") for t in tasks.values())):
            # dang lam / cho cham: tin tra loi cua Muse se lan vao bao cao viec -> doi viec xong
            continue
        if f"setup:{p}" in team_inflight or now < team_retry_at.get(f"setup:{p}", 0):
            continue
        team_inflight.add(f"setup:{p}")
        if p == chief:
            chief_free = False
        put_job({"kind": "team_setup", "chat": chat_of(p, None if p == chief else mapped[p]), "profile": p,
                  "sig": sig, "text": muse_team.setup_text(cfg, p, p == chief)})
    # Che do PM: cai bo skill .zip (giong nhau) cho PM + tung Muse, sau ngu canh; 1 lan / Muse / file (sha)
    chief_free = team_skill_tick(cfg, state, chief, workers, mapped, setup_wait, chief_free, brief_sig, now)
    if sc:  # xuong phim: ten topic theo vai, du an dung / bao chu
        try:
            studio_tick(sc, mapped)
        except Exception:
            logger.exception("Xuong phim: loi vong du an")
        tasks = load_state().get("tasks") or {}
    # Xuong phim: dao dien dang lam viec cua chinh no (khau 1) thi chua gui bao cao cho cham (tin cham se lan vao ket
    # qua); Muse dang cho cham bao cao QA thi chua giao viec moi (va nguoc lai).
    chief_working = bool(sc) and any(t["to"] == chief and t["status"] == "lam" for t in tasks.values())
    grading = studio_grading(tasks) if sc else {}
    # Muse vua bi bo khoi doi: bo cac viec chua bat dau (viec dang lam van cho bao cao xong)
    dropped = [t for t in tasks.values()
               if t["status"] in ("duyet", "cho") and t["to"] not in workers and t["to"] != chief]
    if dropped:
        def drop(s):
            for t in dropped:
                s["tasks"][t["id"]].update(status="bo", queue=[], updated=time.time())
        update_state(drop)
        general_send("ℹ️ Đã bỏ các việc chưa bắt đầu của Muse không còn trong đội: "
                     + html.escape(", ".join(f"{t['id']} ({t['to']})" for t in dropped)))
        tasks = load_state().get("tasks") or {}
    # Chi huy doc bao cao nhung khong ghi [[danhgia]] (2026-11-08: Muse1 ghi T32, T33 "9/10 dat" tren trang tong hop,
    # bot van treo "cho cham"): sau CHIEF_GRADE_WAIT_SECONDS gui lai bao cao 1 lan, nhac chi lenh moi duoc tinh diem.
    if now >= team_retry_at.get("grade_nudge", 0):
        stale = [t for t in tasks.values() if t["status"] == "bao" and not t.get("grade_nudged")
                 and now - (t.get("reported_at") or t.get("updated", 0)) >= CHIEF_GRADE_WAIT_SECONDS
                 and studio_reviewer(t, cfg) not in ("owner", "auto")]
        pick = None
        for t in sorted(stale, key=lambda x: x.get("reported_at") or x.get("updated", 0)):
            rev = studio_reviewer(t, cfg)
            if rev == "chief" and chief_free and not chief_working:
                pick = (t, chat_of(chief, None), "report")
            elif rev != "chief" and studio_can_review(rev, tasks, mapped, own=t["id"]):
                pick = (t, chat_of(rev, mapped[rev]), f"review:{rev}")
            if pick:
                break
        if pick:
            t, rchat, flag = pick
            update_state(lambda s, tid=t["id"]: s["tasks"][tid].update(grade_nudged=True))
            team_retry_at["grade_nudge"] = now + 120  # moi lan nhac 1 viec, cach nhau it nhat 2 phut
            team_inflight.add(flag)
            if flag == "report":
                chief_free = False
            logger.info(f"Doi Muse: {t['id']} cho cham qua {CHIEF_GRADE_WAIT_SECONDS // 60} phut -> gui lai bao cao")
            put_job({"kind": "team_report", "chat": rchat, "tid": t["id"], "nudge": True, "flag": flag,
                      "why": "BOT NHẮC — bot chưa nhận lệnh chấm cho báo cáo này. Bot CHỈ tính điểm khi có dòng "
                             f"[[danhgia: {t['id']} | điểm/10 | nhận xét]]; điểm ghi trên trang tổng hợp hay trong lời "
                             "văn KHÔNG được tính, việc vẫn treo \"chờ chấm\". Xem lại kết quả (kèm ảnh ghép khung "
                             "hình nếu là video) rồi chấm bằng lệnh."})
    # Anh / video Muse gui SAU khi bao cao da di (team_capture_file danh dau late_files): gui bao cao bo sung kem file
    # cho chi huy cham, khong de viec treo "cho cham" voi bao cao rong.
    if chief_free and not chief_working:
        late = [t for t in tasks.values() if t["status"] == "bao" and t.get("late_files") and t.get("reported_at")
                and t["files"] and now - (t.get("last_out") or 0) >= 15 and studio_reviewer(t, cfg) == "chief"]
        if late:
            t = late[0]
            update_state(lambda s, tid=t["id"]: s["tasks"][tid].update(late_files=False))
            team_inflight.add("report")
            chief_free = False
            logger.info(f"Doi Muse: {t['id']} co {len(t['files'])} file toi sau bao cao -> gui bao cao bo sung")
            put_job({"kind": "team_report", "chat": chat_of(chief, None), "tid": t["id"],
                     "why": "BÁO CÁO BỔ SUNG — Muse gửi ảnh / video kết quả SAU báo cáo trước (báo cáo trước không "
                            "kèm file). Đây là kết quả thật, chấm theo các file kèm tin này."})
    if public:  # yeu cau cua nguoi dung: dong yeu cau xong / loi, hoan han muc
        try:
            khach_tick()
        except Exception:
            logger.exception("Khach: loi vong yeu cau")
        tasks = load_state().get("tasks") or {}
    if cfg["pm"]:  # hang cho -> Muse ranh; bao PM khi co Muse vua ranh / lenh khong thuc hien duoc
        tasks = drop_empty_reports(tasks, now)
        tasks = pm_assign_backlog(workers, tasks, mapped, setup_wait, now)
        tasks = quota_tick(cfg, workers, tasks, mapped, setup_wait, now)
    if state.get("team_brief") == brief_sig and (cfg["pm"] or state.get("pm_ask") or state.get("pm_notes")):
        chief_free = pm_update_tick(cfg, chief, workers, tasks, chief_free, now)
    overdue_s, quiet_s = cfg["overdue_minutes"] * 60, cfg["quiet_minutes"] * 60
    for worker in sorted({t["to"] for t in tasks.values() if t["to"]}):
        mine = sorted((t for t in tasks.values() if t["to"] == worker), key=lambda t: t["created"])
        # che do PM: Muse lam song song nhieu viec (moi loai 1); chi huy: 1 viec mot luc nhu cu
        actives = [t for t in mine if t["status"] == "lam"]
        for active in actives:
            if not active["overdue"] and active["sent_at"] and now - active["sent_at"] >= overdue_s:
                update_state(lambda s, tid=active["id"]: s["tasks"][tid].update(overdue=True))
                general_send(f"⏰ <b>{active['id']}</b> ({html.escape(worker)}) đã làm quá {cfg['overdue_minutes']} "
                             f"phút chưa xong: {html.escape(muse_team.short(active['text']))}")
            team_eta_check(active, now)
        if f"send:{worker}" in team_inflight or not _idle(worker):
            continue
        reported = False
        for active in [t for t in actives if not t["queue"]]:
            # Xong luot: Muse ghi [[xong]] / [[vuong]], hoac da ranh va im lang quiet_minutes -> bao cao chi huy.
            # Im lang ma chua ghi xong: nhac Muse 1 lan truoc (tranh bao cao rong / bao cao khi Muse con dang lam).
            quiet = now - max(active["sent_at"], active["last_out"])
            if not (active["done"] or quiet >= quiet_s):
                continue
            has_output = bool(active["report"] or active["files"])
            if not active["done"] and not active.get("nudged"):
                def nudge(s, tid=active["id"]):
                    t = s["tasks"][tid]
                    t["nudged"] = True
                    t["queue"].append({"kind": "nhac", "text": muse_team.nudge_text(t, has_output)})
                update_state(nudge)
                logger.info(f"Doi Muse: {active['id']} ({worker}) im lang {quiet:.0f}s chua ghi xong -> nhac")
                continue
            # Muse ghi [[xong]] truoc, anh / video hien sau vai chuc giay: viec can ket qua anh / video ma chua co file
            # thi cho them MEDIA_AFTER_DONE_SECONDS roi moi bao cao (tranh bao cao rong, chi huy khong cham duoc).
            if (active["done"] == "xong" and not active["files"] and task_wants_media(active, state)
                    and now - max(active["sent_at"] or 0, active["last_out"] or 0) < MEDIA_AFTER_DONE_SECONDS):
                continue
            if team_qc_return(active, tasks):  # video loi ky thuat: tra Muse lam lai, khong ton luot chi huy
                continue
            if active.get("req") and not khach.config()["pm_review"] and active["done"] == "xong" and has_output:
                team_pass(active, "bot duyệt", "")  # tat PM cham viec nguoi dung: do ky thuat xong la gui
                reported = True
                continue
            if now < team_retry_at.get(f"report:{active['id']}", 0):
                continue
            rev = studio_reviewer(active, cfg)
            done = active["done"]
            why = ("Muse báo đã xong." if done == "xong" else f"Muse báo vướng: {done[6:].strip()}" if done
                   else f"Muse không ghi dòng xong; bot đã nhắc 1 lần, Muse vẫn ngừng trả lời {cfg['quiet_minutes']} "
                        f"phút" + ("." if has_output else " và KHÔNG gửi kết quả nào."))
            if rev in ("owner", "auto"):  # xuong phim: chu duyet bang nut (ho so phim) / bot tu cho dat
                update_state(lambda s, tid=active["id"]: s["tasks"][tid].update(status="bao", updated=time.time(),
                                                                                  reported_at=time.time()))
                reported = True
                spawn(studio_gate, active["id"], why)
                continue
            if rev == "chief":
                if not chief_free or chief_working:
                    continue
                rchat, flag = chat_of(chief, None), "report"
            else:  # Muse cham (QA cuoi): ranh, khong dang lam / cho cham viec khac
                if not studio_can_review(rev, tasks, mapped, own=active["id"]):
                    continue
                rchat, flag = chat_of(rev, mapped[rev]), f"review:{rev}"
            update_state(lambda s, tid=active["id"]: s["tasks"][tid].update(status="bao", updated=time.time()))
            team_inflight.add(flag)
            if flag == "report":
                chief_free = False
            grading[rchat["key"]] = active["id"]
            reported = True
            put_job({"kind": "team_report", "chat": rchat, "tid": active["id"], "why": why, "flag": flag})
        if reported:
            continue
        nxt = next((t for t in actives if t["queue"]), None)  # tin cho viec dang lam (nhac / nhan / lam lai...)
        if not nxt and (not actives or cfg["pm"]):
            fresh = next((t for t in mine if t["queue"] and t["status"] == "cho"), None)
            # viec moi (chua gui lan nao) cho Muse nhan xong ngon ngu + ngu canh (+ bo skill o che do PM)
            waiting = worker in setup_wait or {f"setup:{worker}", f"skill:{worker}"} & team_inflight
            if fresh and not (waiting and not fresh.get("sent_at")):
                nxt = fresh
        if not nxt or not nxt["queue"] or now < team_retry_at.get(f"send:{worker}", 0):
            continue
        if sc and nxt["queue"][0]["kind"] in FRESH_KINDS and (
                worker in grading or f"review:{worker}" in team_inflight
                or (worker == chief and (not chief_free or "report" in team_inflight))):
            continue  # xuong phim: Muse con phai cham / dao dien dang ban -> giao luot moi sau
        if worker not in mapped and worker != chief:
            update_state(lambda s, tid=nxt["id"]: s["tasks"][tid].update(status="loi", queue=[], updated=time.time()))
            general_send(f"⚠️ <b>{nxt['id']}</b>: {html.escape(worker)} không còn topic trong nhóm, bot bỏ việc này.")
            continue
        item = update_state(lambda s, tid=nxt["id"]: s["tasks"][tid]["queue"].pop(0))
        team_inflight.add(f"send:{worker}")
        if worker == chief:
            chief_free = False
        put_job({"kind": "team_send", "chat": chat_of(worker, mapped.get(worker)), "tid": nxt["id"], "item": item})


def run_team_brief(job):
    team_retry_at["brief"] = time.time() + TEAM_RETRY_SECONDS  # loi giua chung: khong thu lai ngay
    try:
        chat, seen = job["chat"], set()
        ok, result = muse_sync.send(chat, job["text"], seen=seen)
        logger.info(f"Doi Muse: gioi thieu doi cho chi huy {chat['key']}: {result}")
        if ok:
            team_retry_at.pop("brief", None)
            update_state(lambda s: s.update(team_brief=job["sig"], pm_told=job.get("free") or []))
            lead = muse_team.lead_title(muse_team.config()).lower()
            general_send(f"👥 <b>Đã giới thiệu đội cho {lead} {html.escape(chat['key'])}.</b> Nhắn yêu cầu vào đây, "
                         f"{lead} sẽ chia việc cho các Muse. Gõ /tiendo để xem bảng việc.")
            relay(chat, tg_target(chat["tg"]), seen)
    finally:
        team_inflight.discard("brief")


def run_team_setup(job):
    """Gui ngon ngu + ngu canh (bo nho dai han) cho 1 Muse, chuyen cau xac nhan cua Muse vao topic / General."""
    profile = job["profile"]
    team_retry_at[f"setup:{profile}"] = time.time() + TEAM_RETRY_SECONDS  # loi giua chung: khong thu lai ngay
    try:
        chat, seen = job["chat"], set()
        ok, result = muse_sync.send(chat, job["text"], seen=seen)
        logger.info(f"Doi Muse: gui ngon ngu + ngu canh cho {profile}: {result}")
        if ok:
            team_retry_at.pop(f"setup:{profile}", None)
            update_state(lambda s: s.setdefault("team_setup", {}).__setitem__(profile, job["sig"]))
            general_send(job.get("done") or f"🧠 <b>Đã gửi ngôn ngữ + ngữ cảnh cho {html.escape(profile)}</b> "
                                             f"(cập nhật bộ nhớ dài hạn).")
            relay(chat, tg_target(chat["tg"]), seen)
        else:
            general_send(f"⚠️ Chưa gửi được ngôn ngữ + ngữ cảnh cho {html.escape(profile)}: {html.escape(str(result))}. "
                         f"Bot thử lại sau {TEAM_RETRY_SECONDS // 60} phút.")
    finally:
        team_inflight.discard(f"setup:{profile}")


SKILL_RETRY_SECONDS = 600  # Muse / FoxProfile khong nhan file .zip: thu lai sau 10 phut


def team_skill_tick(cfg, state, chief, workers, mapped, setup_wait, chief_free, brief_sig, now):
    """Che do PM: gui file skill .zip (cung 1 bo) cho PM + tung Muse de cai, sau khi Muse nhan ngu canh; Muse chua cai
    xong vao setup_wait (chua nhan viec moi). Tra ve chief_free."""
    info = cfg["skill_zip"] if cfg["pm"] else {}
    if not info:
        return chief_free
    path = muse_team.skill_zip_path(info)
    done, tasks = state.get("team_skill") or {}, state.get("tasks") or {}
    setup_pending = set(setup_wait)
    for p in [chief] + workers:
        if done.get(p) == info["sha"]:
            continue
        setup_wait.add(p)
        if not path:
            if now >= team_retry_at.get("skill_missing", 0):
                team_retry_at["skill_missing"] = now + 3600
                general_send(f"⚠️ Không thấy file skill <b>{html.escape(info['name'])}</b> trên máy (thư mục "
                             f"<code>{html.escape(str(muse_team.SKILL_ZIP_DIR))}</code>): tải lại file .zip ở dashboard "
                             f"FoxProfile → Đội Muse. Các Muse chưa cài skill chưa nhận việc.")
            continue
        if p in setup_pending or f"skill:{p}" in team_inflight or now < team_retry_at.get(f"skill:{p}", 0):
            continue
        if p == chief:
            if not chief_free or state.get("team_brief") != brief_sig:
                continue
        elif (p not in mapped or {f"send:{p}", f"setup:{p}"} & team_inflight or not _idle(p)
              or any(t["to"] == p and t["status"] in ("lam", "bao") for t in tasks.values())):
            continue
        team_inflight.add(f"skill:{p}")
        if p == chief:
            chief_free = False
        put_job({"kind": "team_skill", "chat": chat_of(p, None if p == chief else mapped[p]), "profile": p,
                  "sha": info["sha"], "name": info["name"], "path": str(path), "pm": p == chief})
    return chief_free


def run_team_skill(job):
    """Gui file skill .zip + loi dan cai cho 1 Muse, chuyen cau xac nhan cua Muse vao topic / General."""
    profile = job["profile"]
    team_retry_at[f"skill:{profile}"] = time.time() + TEAM_RETRY_SECONDS  # loi giua chung: khong thu lai ngay
    try:
        # file gui vao Muse phai nam trong FOXPROFILE_UPLOAD_DIRS: chep vao thu muc file cua doi
        name = re.sub(r"[^\w.\-]+", "_", job["name"]).strip("._") or "skill.zip"
        dest = team_dir() / "skill" / job["sha"][:16] / (name if name.lower().endswith(".zip") else name + ".zip")
        if not dest.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(job["path"], dest)
        chat, seen = job["chat"], set()
        ok, result = muse_sync.send(chat, muse_team.skill_text(job["name"], job["pm"]), [str(dest)], seen=seen)
        logger.info(f"Doi Muse: gui bo skill {job['name']} ({job['sha'][:12]}) cho {profile}: {result}")
        if ok:
            team_retry_at.pop(f"skill:{profile}", None)
            update_state(lambda s: s.setdefault("team_skill", {}).__setitem__(profile, job["sha"]))
            general_send(f"🧩 <b>Đã gửi bộ skill {html.escape(job['name'])} cho {html.escape(profile)}</b> để cài.")
            relay(chat, tg_target(chat["tg"]), seen)
            return
        wait = SKILL_RETRY_SECONDS if ok is None else TEAM_RETRY_SECONDS
        team_retry_at[f"skill:{profile}"] = time.time() + wait
        general_send(f"⚠️ Chưa gửi được bộ skill cho {html.escape(profile)}: {html.escape(str(result))}. Bot thử lại "
                     f"sau {wait // 60} phút; Muse này chưa nhận việc.")
    except OSError as e:
        team_retry_at[f"skill:{profile}"] = time.time() + SKILL_RETRY_SECONDS
        logger.warning(f"Doi Muse: khong chep duoc file skill cho {profile}: {e}")
        general_send(f"⚠️ Bot không chép được file skill để gửi {html.escape(profile)}: {html.escape(str(e))}")
    finally:
        team_inflight.discard(f"skill:{profile}")


def pm_assign_backlog(workers, tasks, mapped, setup_wait, now):
    """Che do PM: viec trong hang cho -> Muse ranh (dang co topic, da nhan ngu canh + skill), cu truoc. Tra ve tasks."""
    if not muse_team.backlog(tasks):
        return tasks
    ready = [w for w in workers if w in mapped and w not in setup_wait
             and not {f"setup:{w}", f"skill:{w}"} & team_inflight]
    if not ready:
        return tasks
    pools = khach.config()["pools"]

    def tiers(t):
        """Nhom Muse xet lan luot cho 1 viec: viec nguoi dung theo pools (video chi nhom video; loai khac nhom chinh
        roi du phong); viec chu / PM: moi Muse san sang."""
        if not t.get("req"):
            return [ready]
        if muse_team.task_kind(t) == "video":
            return [[w for w in pools["video"] if w in ready]]
        return [[w for w in pools["other"] if w in ready], [w for w in pools["fallback"] if w in ready]]

    def give(s):
        tasks_now = s.get("tasks") or {}
        load, out = muse_team.worker_load(tasks_now), []
        for t in muse_team.backlog(tasks_now):
            kind = muse_team.task_kind(t)
            avoid = set(t.get("avoid") or [])  # Muse da bo viec nay (khong nop file): giao Muse khac
            for pool in tiers(t):
                free = [w for w in pool if w not in avoid and not muse_team.slot_block(load, w, kind)]
                if free:  # it viec nhat truoc, bang nhau thi theo thu tu nhom
                    w = min(free, key=lambda x: (len(load.get(x) or []), pool.index(x)))
                    s["tasks"][t["id"]].update(to=w, status="duyet", updated=now)
                    load.setdefault(w, []).append(s["tasks"][t["id"]])
                    out.append((t["id"], w, t["text"]))
                    break
        return out
    for tid, w, text in update_state(give):
        logger.info(f"Doi Muse: hang cho {tid} -> {w} (con cho)")
        team_dispatch(tid, "giao", text)
    return load_state().get("tasks") or {}


QUOTA_GAP = 60  # chi tieu kenh: xet giao viec moi toi da 1 lan / phut
QUOTA_HEADROOM = 5  # chua lai 5 viec / gio (max_new_per_hour) cho viec chu / PM giao
EMPTY_REPORT_DROP_SECONDS = 90 * 60
STALE_REPORT_DROP_SECONDS = 6 * 3600


def drop_empty_reports(tasks, now):
    """Viec chu / PM (khong phai nguoi dung) "cho cham", da nhac PM cham ma van treo: bo khi bao cao KHONG co file
    qua 90 phut (2026-11-25: T25-T28 Muse chi bao "dang lam do", giu cho long tieng 3 gio), hoac CO file ma qua 6 gio
    (2026-11-25: T6 cua Muse3 treo 4 ngay -> Muse3 khong nhan duoc thiet lap moi, khong nhan viec nao)."""
    def limit(t):
        return EMPTY_REPORT_DROP_SECONDS if not t["files"] else STALE_REPORT_DROP_SECONDS
    stale = [t for t in tasks.values() if t["status"] == "bao" and not t.get("req") and t.get("grade_nudged")
             and now - (t.get("reported_at") or t.get("updated", 0)) >= limit(t)]
    if not stale:
        return tasks

    def drop(s):
        for t in stale:
            why = ("báo cáo không có file kết quả, chờ chấm quá 90 phút" if not t["files"]
                   else "PM không chấm, chờ chấm quá 6 giờ")
            s["tasks"][t["id"]].update(status="bo", queue=[], updated=time.time(), note=f"bot bỏ: {why}")
    update_state(drop)
    general_send("🧹 Bỏ việc chờ chấm quá lâu (không có file quá 90 phút / PM không chấm quá 6 giờ), Muse nhận việc "
                 "mới: " + html.escape(", ".join(f"{t['id']} ({t['to']})" for t in stale)))
    return load_state().get("tasks") or {}


def quota_tick(cfg, workers, tasks, mapped, setup_wait, now):
    """Chi tieu kenh (channel_quota.json): Muse con cho loai viec cua chu de minh ma chu de hom nay chua du per_day
    viec -> bot tu giao 1 viec (moi Muse 1 viec chi tieu mo 1 luc). Hang cho va viec chu / PM giao di truoc."""
    if now < team_retry_at.get("quota", 0):
        return tasks
    team_retry_at["quota"] = now + QUOTA_GAP
    conf = muse_team.quota_config()
    if not conf["per_day"] or muse_team.backlog(tasks):
        return tasks
    ready = [w for w in workers if w in conf["topics"] and w in mapped and w not in setup_wait
             and not {f"setup:{w}", f"skill:{w}"} & team_inflight]
    if not ready:
        return tasks

    def create(s):
        tasks_now = s.setdefault("tasks", {})
        room = cfg["max_new_per_hour"] - QUOTA_HEADROOM - sum(now - t["created"] < 3600 and not t.get("req")
                                                               for t in tasks_now.values())
        load, out = muse_team.worker_load(tasks_now), []
        for w in ready:
            if len(out) >= room:
                break
            pick = muse_team.quota_pick(conf, tasks_now, w, load, now)
            if not pick:
                continue
            item, nth = pick
            s["task_seq"] = s.get("task_seq", 0) + 1
            t = muse_team.new_task(tasks_now, s["task_seq"], w, muse_team.quota_text(item, nth, conf["per_day"]),
                                   kind=item["kind"])
            t["quota"] = item["topic"]
            load.setdefault(w, []).append(t)
            out.append((t["id"], w, t["text"]))
        return out
    made = update_state(create)
    for tid, w, text in made:
        logger.info(f"Doi Muse: chi tieu kenh {tid} -> {w}")
        team_dispatch(tid, "giao", text)
    return load_state().get("tasks") or {} if made else tasks


PM_FREE_GAP = 1800


def pm_update_tick(cfg, chief, workers, tasks, chief_free, now):
    """Gui PM "cap nhat doi" (tinh trang doi) khi: co Muse vua ranh ma hang cho trong (che do PM), PM hoi
    [[tinhtrang]], hoac co lenh bot khong thuc hien duoc (pm_notes). Tra ve chief_free."""
    state = load_state()
    notes, ask = list(state.get("pm_notes") or []), bool(state.get("pm_ask"))
    busy = muse_team.busy_workers(tasks)
    free = [w for w in workers if w not in busy]
    told = set(state.get("pm_told") or [])
    if told - set(free):  # Muse da nhan viec: lan sau ranh lai thi bao lai
        update_state(lambda s: s.__setitem__("pm_told", sorted(set(s.get("pm_told") or []) & set(free))))
    new = [w for w in free if w not in told] if cfg["pm"] else []
    if not (notes or ask or (new and not muse_team.backlog(tasks))):
        return chief_free
    if not chief_free or now < team_retry_at.get("pm", 0):
        return chief_free
    if not (notes or ask) and any(t["status"] == "lam" and t.get("done") for t in tasks.values()):
        return chief_free  # bao cao sap gui cho PM da kem tinh trang doi
    if not (notes or ask):
        # chi bao "Muse vua ranh": toi da 1 lan / PM_FREE_GAP (nhan viec nguoi dung lien tuc, Muse ranh / ban lien tuc)
        if now < team_retry_at.get("pm_free", 0):
            return chief_free
        team_retry_at["pm_free"] = now + PM_FREE_GAP
    why = ("PM hỏi tình trạng đội." if ask else "Có lệnh bot không thực hiện được." if notes
           else f"{', '.join(new)} vừa rảnh.")
    team_inflight.add("pm")
    put_job({"kind": "team_pm", "chat": chat_of(chief, None), "free": free, "notes": len(notes),
              "text": muse_team.pm_update_text(muse_team.pm_status(workers, tasks, now, notes), why),
              "line": f"{len(workers) - len(free)} việc đang chạy, {len(free)}/{len(workers)} Muse rảnh"
                      + (f" ({', '.join(free)})" if free else "") + f" — {why}"})
    return False


def run_team_pm(job):
    team_retry_at["pm"] = time.time() + TEAM_RETRY_SECONDS  # loi giua chung: khong thu lai ngay
    try:
        chat, seen = job["chat"], set()
        ok, result = muse_sync.send(chat, job["text"], seen=seen)
        logger.info(f"Doi Muse: cap nhat doi cho PM {chat['key']}: {result}")
        if ok:
            team_retry_at.pop("pm", None)

            def done(s):
                s.update(pm_told=job["free"], pm_ask=False, pm_notes=(s.get("pm_notes") or [])[job["notes"]:])
            update_state(done)
            general_send(f"📊 Đã gửi {html.escape(chat['key'])} tình trạng đội: {html.escape(job['line'])}")
            relay(chat, tg_target(chat["tg"]), seen)
    finally:
        team_inflight.discard("pm")


def team_refs(text, task=None, worker=""):
    """Tham chieu kem cho Muse lam: kich ban chot + video mau (vd "theo video mau M1"), viec da dat nhac trong text (vd
    "bo nhan vat T5"), bo nhan vat da khoa hop voi mau (lenh chua nhac bo nao), khung cuoi doan truoc (viec chia
    doan). Tra ve dict {text, files, ids, scripts {M1: v}, target}."""
    state = load_state()
    tasks, saved, scripts = state.get("tasks") or {}, state.get("samples") or {}, state.get("scripts") or {}
    own = task["id"] if task else ""
    sids = [sid for sid in video_sample.sample_refs(text) if sid in saved]
    samples = [saved[sid] for sid in sids]
    locks = muse_team.locked_sets(char_dir(), tasks)
    picked = [tasks[i] for i in muse_team.task_refs(text) if i in tasks and i != own]
    picked = [r for r in picked if r.get("scores") or muse_team.is_character_set(r)]
    look = [f for f in (task or {}).get("look_files") or [] if Path(f).is_file()]
    if look and (task or {}).get("stage") != "hinh":  # buoc video: anh tao hinh da dat thay cho bo nhan vat khoa
        picked.insert(0, {"id": f"{own} tạo hình", "to": task["to"], "score": (task.get("scores") or ["—"])[0],
                          "passed_files": look,
                          "passed_report": ["Ảnh tạo hình ĐÃ DUYỆT của chính việc này (mặt + tóc + trang phục từng giai "
                                            "đoạn, bối cảnh): MỌI cảnh trong video phải tạo từ các ảnh này, giữ nguyên "
                                            "mặt, tóc, quần áo."]})
    elif samples and not any(muse_team.is_character_set(r) for r in picked):
        lock = muse_team.pick_lock(locks, worker, sids)
        if lock:  # chi anh nhan vat co trong kich ban chot (M1 chi Me + Bo): con cho cho anh ghep video mau
            script = "\n".join(scripts[s]["text"] for s in sids if s in scripts)
            lock = {**lock, "files": muse_team.lock_refs(lock["files"], script, len(lock["files"]))
                    if script else lock["files"]}
            base = tasks.get(lock["source"]) or {"id": lock["source"], "to": lock["owner"], "score": "",
                                                 "status": "dat", "text": "Bộ nhân vật đã duyệt"}
            picked.insert(0, {**base, "passed_files": lock["files"],
                              "passed_report": [f"Bộ nhân vật đã duyệt ({muse_team.lock_label(lock)}). "
                                                + (base.get("text") or "")]})
        elif muse_team.character_sets(tasks).get(worker) in tasks:  # bot chua luu anh: Muse con giu trong chat
            picked.insert(0, tasks[muse_team.character_sets(tasks)[worker]])
    extra_files, extra_lines = [], []
    part = (task or {}).get("part", 1)
    if task and task.get("segment") and part > 1:
        prev = (task.get("part_videos") or {}).get(str(part - 1))
        frame = video_sample.last_frame(prev, team_files_dir(own) / f"doan{part - 1}_khung_cuoi.jpg") if prev else None
        if frame:
            extra_files.append(frame)
            extra_lines.append(f"Ảnh \"doan{part - 1}_khung_cuoi\" bot đính kèm = khung hình CUỐI của đoạn {part - 1} "
                               f"đã đạt: khung đầu của đoạn {part} phải nối liền ảnh này.")
    sample_files = [video_sample.files(s, muse_team.REF_MAX_FILES) for s in samples]
    # chua cho video mau (video + toi da 2 anh ghep moi mau) truoc khi lay anh bo nhan vat
    reserve = min(muse_team.REF_MAX_FILES - 4, sum(min(3, len(f)) for f in sample_files)) + len(extra_files)
    refs, files = [], list(extra_files)
    for r in picked:
        room = muse_team.REF_MAX_FILES - reserve - len(files) + len(extra_files)
        mine = [f for f in r.get("passed_files") or [] if Path(f).is_file()]
        if not mine and muse_team.is_character_set(r):  # file viec da bi don: lay bo da khoa
            sets = locks.get(r["to"]) or []
            hit = next((x for x in sets if x["source"] == r["id"]), None)
            mine = hit["files"] if hit else []
        take = mine[:max(0, room)]
        files += take
        refs.append((r, len(take)))
    used = []
    for smp, sf in zip(samples, sample_files):
        take = sf[:max(0, muse_team.REF_MAX_FILES - len(files))]
        files += take
        used.append((smp, len(take)))
    chosen = [(sid, scripts[sid]) for sid in sids if sid in scripts]
    return {"text": muse_team.ref_block(refs, used, chosen, extra_lines), "files": files,
            "ids": [r["id"] for r, _ in refs] + [smp["id"] for smp, _ in used],
            "scripts": {sid: sc["v"] for sid, sc in chosen},
            "target": video_sample.target_of(samples[0]) if samples else {}}


def run_team_send(job):
    tid, item, chat = job["tid"], job["item"], job["chat"]
    worker = chat["key"]
    team_retry_at[f"send:{worker}"] = time.time() + TEAM_RETRY_SECONDS
    requeue, result = True, ""
    try:
        state = load_state()
        tasks = state.get("tasks") or {}
        task = tasks.get(tid)
        if not task or task["status"] in ("bo", "dat", "can_xem", "loi"):  # bi huy / da cham trong luc cho
            requeue = False
            return
        cfg = muse_team.config()
        kind, fresh = item["kind"], item["kind"] in FRESH_KINDS
        # Ket qua cac viec truoc cua Muse nay (Muse lam khong thay chi huy cham): bao kem khi giao viec moi
        told = [t for t in tasks.values() if t["to"] == worker and t["id"] != tid and not t.get("told", True)
                and t["status"] in ("dat", "can_xem") and not t.get("req")] if kind == "giao" and not task.get("req") \
            else []
        prefix = ("Kết quả việc trước của bạn (bot ghi, bản chuẩn):\n" + "\n".join(
            f"- {t['id']}: {muse_team.STATUS_LABEL[t['status']]} {t.get('score') or ''}"
            + (f" — {muse_team.short(t.get('note'), 200)}" if t.get("note") else "") for t in told) + "\n\n"
                  if told else "")
        if task.get("req"):  # viec nguoi dung: chi kem tep goc cua yeu cau (khong video mau / bo nhan vat cua doi)
            ref = khach_refs(task, kind)
        elif task.get("project"):  # xuong phim: ho so phim, anh thiet ke, storyboard canh, ban dung tho...
            ref = studio_refs(task, kind)
        else:
            ref = (team_refs(item["text"] + ("\n" + task["text"] if kind == "tiep" else ""), task, worker)
                   if kind not in ("nhac", "qc") else {"text": "", "files": [], "ids": [], "scripts": {}, "target": {}})
        refs, ref_files, ref_ids = ref["text"], ref["files"], ref["ids"]
        target = ref["target"] or task.get("target") or {}
        tg = tg_target(chat["tg"])
        label = kind_text(kind) + (f" (lần {task['round']}/{cfg['max_rounds']})" if kind == "lamlai" else "")
        pl = muse_team.part_label(task)
        shown = muse_team.short(item["text"], 700) if task.get("project") else item["text"]
        send_text(tg, f"📋 <b>{label} {tid}</b>{' — ' + pl if pl else ''}\n{html.escape(shown)}"
                  + (f"\n<i>Kèm tham chiếu đã duyệt: {html.escape(', '.join(ref_ids))}"
                     f" ({len(ref_files)} file)</i>" if refs else ""))
        seen = set()
        text = (khach.muse_text(task, kind, item["text"], refs, muse_team.lead_title(cfg)) if task.get("req")
                else muse_team.worker_text(task, kind, item["text"], cfg, prefix, refs, target))
        ok, result = muse_sync.send(chat, text, ref_files, seen=seen)
        if ok is None and ref_files:  # khong dua duoc file tham chieu vao Muse: gui chu thoi
            ok, result = muse_sync.send(chat, text + "\n(Bot không đính kèm được file tham chiếu.)", seen=seen)
        logger.info(f"Doi Muse: {kind} {tid} -> {worker} ({len(ref_files)} file tham chieu): {result}")
        if not ok:
            safe_reply(tg, f"⚠️ Chưa gửi được {tid} cho Muse: {result}. Bot sẽ thử lại.")
            return
        requeue = False
        now = time.time()

        def sent(s):
            t = s["tasks"][tid]
            t.update(status="lam", sent_at=now, overdue=False, fails=0, updated=now)
            if fresh:  # luot lam moi: bo ket qua luot truoc (da luu trong history / passed_files)
                t.update(last_out=0, done="", report=[], files=[], nudged=False, qc=[], qc_hard=[], qc_sig="")
            if kind in muse_team.ETA_KINDS:  # tin nay hoi thoi gian du kien moi: bo gio cu
                t.update(eta_at=0, eta_text="", eta_nudged=False, eta_asked=False)
            if ref["scripts"]:
                t.setdefault("script", {}).update(ref["scripts"])
            if ref["target"]:
                t["target"] = ref["target"]
            for x in told:
                s["tasks"][x["id"]]["told"] = True
        update_state(sent)
        team_retry_at.pop(f"send:{worker}", None)
        relay(chat, tg, seen)
    finally:
        if requeue:
            def back(state):
                t = state["tasks"].get(tid)
                if not t:
                    return None
                t["queue"].insert(0, item)
                t["fails"] = t.get("fails", 0) + 1
                if t["fails"] >= TEAM_FAILS:
                    t["status"], t["queue"] = "loi", []
                return t["status"]
            if update_state(back) == "loi":
                general_send(f"⚠️ Bot không gửi được <b>{tid}</b> cho {html.escape(worker)} sau {TEAM_FAILS} lần thử"
                             + (f" — lỗi cuối: {html.escape(str(result)[:300])}" if result else "")
                             + ". Chỉ huy giao lại khi cần.")
        team_inflight.discard(f"send:{worker}")


REPORT_SEND_MAX_FILES = 8  # bao cao cho chi huy: file Muse nop + anh bot kem them (anh ghep, tao hinh, bo khoa)
CHIEF_GRADE_WAIT_SECONDS = 15 * 60  # bao cao da gui ma chi huy chua [[danhgia]] sau 15 phut: gui lai 1 lan


def report_extras(task, state, files):
    """Anh bot kem them vao bao cao de chi huy so bang mat (khong tin loi Muse tu khai "da QA, dong nhat"):
    - buoc tao hinh: anh bo nhan vat khoa (nhan vat co trong kich ban) de so mat;
    - video: anh ghep khung hinh ket qua (moi o 1 giay) + anh tao hinh da dat (hoac bo khoa).
    Tra ve (file, dong chu cho bao cao)."""
    room = REPORT_SEND_MAX_FILES - len(files)
    if room <= 0 or not muse_team.config()["video"]:
        return [], ""
    tasks, scripts = state.get("tasks") or {}, state.get("scripts") or {}
    sids = video_sample.sample_refs(task.get("text"))
    script = "\n".join(scripts[s]["text"] for s in sids if s in scripts)
    lock = None if task.get("req") else muse_team.pick_lock(muse_team.locked_sets(char_dir(), tasks), task["to"], sids)
    lock_files = muse_team.lock_refs(lock["files"], script) if lock else []
    if task.get("stage") == "hinh":
        take = lock_files[:room]
        return take, (f"Bot kèm thêm {len(take)} ảnh bộ nhân vật KHOÁ ({lock['source']} của {lock['owner']}) sau ảnh "
                      f"của Muse: so mặt từng ảnh tạo hình với các ảnh này." if take else "")
    vids = [f for f in files if muse_team.is_video(f)]
    if not vids:
        return [], ""
    try:
        sheets = video_sample.qa_sheets(vids[0], team_round_dir(task) / "kiem_tra")
    except Exception as e:
        logger.warning(f"Doi Muse: khong cat duoc khung hinh {task['id']}: {e}")
        sheets = []
    sheets = sheets[:room]
    look = [f for f in task.get("look_files") or [] if Path(f).is_file()]
    refs = (look or lock_files)[:room - len(sheets)]
    lines = []
    if sheets:
        lines.append(f"Bot kèm {len(sheets)} ẢNH GHÉP KHUNG HÌNH KẾT QUẢ (bot tự cắt từ video Muse nộp, mỗi ô 1 giây, "
                     f"góc trái ghi giây).")
    if refs:
        lines.append(f"Bot kèm {len(refs)} " + ("ảnh TẠO HÌNH đã duyệt của việc này" if look else
                                               f"ảnh bộ nhân vật KHOÁ {lock['source']}") + " (file cuối).")
    if sheets and refs:
        lines.append("So TỪNG Ô ảnh ghép với ảnh " + ("tạo hình" if look else "bộ khoá") + ": mặt, kiểu tóc, quần áo, vóc "
                     "người. Ô nào khác (dù 1 cảnh) → ghi giây đó, tối đa 7/10.")
    return sheets + refs, "\n".join(lines)


def run_team_report(job):
    tid, chat = job["tid"], job["chat"]
    team_retry_at[f"report:{tid}"] = time.time() + TEAM_RETRY_SECONDS
    ok, result = False, ""
    try:
        state = load_state()
        tasks = state.get("tasks") or {}
        task = tasks.get(tid)
        if not task:
            ok = True
            return
        cfg = muse_team.config()
        files = [f for f in task["files"] if Path(f).is_file()]
        sent_files = list(task["files"])
        if task.get("project"):  # xuong phim: anh ghep khung hinh + anh thiet ke / storyboard, luat cham theo khau
            extra, note = studio_report_extras(task, state, files)
            cfg = dict(cfg, pass_score=studio_pass_score(task))
        else:
            extra, note = report_extras(task, state, files)
        workers = team_workers(cfg["chief"]) if cfg["pm"] else []
        free = [w for w in workers if w not in muse_team.busy_workers(tasks)]
        status = muse_team.pm_status(workers, tasks) if cfg["pm"] else ""
        req = (state.get("requests") or {}).get(task.get("req") or "")
        if req:  # viec nguoi dung: kem phieu yeu cau + tep goc (anh sua / anh lam video) de PM so
            note = (note + "\n" if note else "") + khach.report_note(req)
            room = REPORT_SEND_MAX_FILES - len(files) - len(extra)
            extra += [f for f in task.get("inputs") or [] if khach.file_kind(f) == "image" and Path(f).is_file()
                      ][:max(0, min(2, room))]
        text = muse_team.report_text(task, tasks, job["why"], cfg, note=note, scripts=state.get("scripts"),
                                     status=status)
        files += extra
        seen = set()
        ok, result = muse_sync.send(chat, text, files, seen=seen)
        if ok is None and files:  # Muse khong nhan file: gui chu thoi
            ok, result = muse_sync.send(chat, text + "\n(Bot không đính kèm được file kết quả.)", seen=seen)
        logger.info(f"Doi Muse: bao cao {tid} -> nguoi cham {chat['key']} ({len(files)} file): {result}")
        if ok:
            team_retry_at.pop(f"report:{tid}", None)
            def mark(s):
                t = s["tasks"][tid]
                t.update(reported_at=time.time(), grade_nudged=bool(job.get("nudge")))
                if sent_files and set(t.get("files") or []) <= set(sent_files):
                    t["late_files"] = False  # bao cao nay da kem du file (ca file toi muon)
                if cfg["pm"]:  # bao cao da kem tinh trang doi: PM da biet cac Muse ranh nay
                    s["pm_told"] = free
            update_state(mark)
            pl = muse_team.part_label(task)
            who = "chỉ huy" if chat["key"] == cfg["chief"] else html.escape(chat["key"])
            general_send(f"📨 <b>{tid}</b> ({html.escape(task['to'])}){' ' + pl if pl else ''}: "
                         + (f"{who} chưa ghi lệnh chấm, bot gửi lại báo cáo để chấm" if job.get("nudge")
                            else f"{html.escape(job['why'])} Đã gửi kết quả cho {who} chấm")
                         + (f" (kèm {len(files)} file)." if files else "."))
            relay(chat, tg_target(chat["tg"]), seen)
    finally:
        if not ok:  # ve "lam": team_loop bao cao lai sau TEAM_RETRY_SECONDS
            def back(state):
                t = state["tasks"].get(tid)
                if not t:
                    return None
                t["fails"] = t.get("fails", 0) + 1
                t["status"] = "can_xem" if t["fails"] >= TEAM_FAILS else "lam"
                return t["status"]
            if update_state(back) == "can_xem":
                t = (load_state().get("tasks") or {}).get(tid) or {}
                vids = [f for f in t.get("files") or [] if muse_team.is_video(f) and Path(f).is_file()]
                if t.get("req") and vids and t.get("qc") and not t.get("qc_hard"):
                    # viec nguoi dung co video bot do ky thuat dat: gui khach, khong bao "chua dat" oan
                    # (R10 / R11 2026-11-22: video Muse4 dat ky thuat, PM khong nhan duoc bao cao -> khach khong co gi)
                    general_send(f"⚠️ Bot không gửi được báo cáo <b>{tid}</b> cho chỉ huy sau {TEAM_FAILS} lần thử; "
                                 f"video đã đạt đo kỹ thuật nên bot tự duyệt và gửi người dùng.")
                    team_pass(t, "bot duyệt", "PM không nhận được báo cáo; bot đo kỹ thuật đạt.")
                else:
                    general_send(f"⚠️ Bot không gửi được báo cáo <b>{tid}</b> cho người chấm sau {TEAM_FAILS} lần "
                                 f"thử" + (f" — lỗi cuối: {html.escape(str(result)[:300])}" if result else "")
                                 + f". Xem kết quả trong topic của Muse làm việc này (/ketqua {tid}).")
        team_inflight.discard(job.get("flag") or "report")


def team_loop():
    while True:
        time.sleep(TEAM_LOOP_SECONDS)
        for tid in muse_team.team_ids():
            try:
                run_in_team(tid, team_tick)
            except Exception:
                logger.exception(f"Doi Muse: loi vong dieu phoi (doi {tid})")


def team_result_files(task):
    """File ket qua moi nhat cua 1 viec (cho /ketqua): luot dang lam / cho cham, khong co thi luot chua dat gan nhat,
    khong co nua thi cac video / anh da dat. Tra ve (mo ta, file)."""
    alive = lambda fs: [f for f in fs or [] if Path(f).is_file()]  # noqa: E731
    if alive(task.get("files")):
        return "kết quả đang chờ chấm", alive(task["files"])
    for h in reversed(task.get("history") or []):
        if alive(h.get("files")):
            return f"lần chưa đạt gần nhất ({h.get('score') or 'làm lại'})", alive(h["files"])
    return "kết quả đã đạt", alive(task.get("passed_files"))


def team_summary():
    """Dong tom tat che do doi Muse (HTML)."""
    cfg = muse_team.config()
    if not cfg["led"]:
        return ("👥 Đội Muse: <b>Độc lập</b> (mỗi Muse tự làm trong topic). Muốn có 1 Muse chỉ huy / PM cả đội ở mục "
                "General: dashboard FoxProfile → <b>Đội Muse</b>.")
    if cfg["pm"]:
        workers = team_workers(cfg["chief"])
        tasks = load_state().get("tasks") or {}
        load = muse_team.worker_load(tasks)
        free = [w for w in workers if not load.get(w)]
        running = sum(len(load.get(w) or []) for w in workers)
        skill = cfg["skill_zip"]
        public = khach_here()
        return (f"👥 Đội Muse: <b>PM {html.escape(cfg['chief'])}</b> ở mục General, mỗi Muse tối đa "
                f"{muse_team.MAX_SLOTS} việc cùng lúc (mỗi loại 1), gửi việc "
                f"<b>{'tự động' if cfg['approval'] == 'auto' else 'duyệt tay'}</b>, đạt từ <b>{cfg['pass_score']}/10</b>"
                + (f", bộ skill <b>{html.escape(skill['name'])}</b>" if skill else "")
                + (", <b>nhận yêu cầu người dùng</b> (chat riêng với bot)" if public else "")
                + f".\n🟢 Đang chạy <b>{running}</b> việc · rảnh hẳn <b>{len(free)}/{len(workers)}</b> Muse"
                + (f" ({html.escape(', '.join(free))})" if free else "")
                + f" · hàng chờ <b>{len(muse_team.backlog(tasks))}</b> việc.")
    return (f"👥 Đội Muse: chỉ huy <b>{html.escape(cfg['chief'])}</b> ở mục General, gửi việc "
            f"<b>{'tự động' if cfg['approval'] == 'auto' else 'duyệt tay'}</b>, đạt từ <b>{cfg['pass_score']}/10</b>, "
            f"làm lại tối đa {cfg['max_rounds']} lần"
            + (", video nộp từng cái một" if cfg["one_video"] else "")
            + (", ảnh/video chưa đạt vẫn gửi lên Telegram" if cfg["show_failed_media"] else "")
            + f". Đội: {html.escape(', '.join(team_workers(cfg['chief']))) or '—'}.")


# ---------- Xuong phim (studio.py): day chuyen kich ban -> storyboard -> quay -> dung + QA ----------
# Doi o che do chi huy co "studio" trong muse_team.json: chi huy = DAO DIEN (o General). Bot mo du an P.. (/phim hoac
# lenh [[phim: ...]] cua dao dien), tu giao tung khau, chuyen file / kich ban giua cac khau, gui bao cao cho dung nguoi
# cham (chu: nut duyet ho so phim + ban cuoi; dao dien: storyboard + canh quay; Muse QA: ban phim hoan chinh).

STUDIO_DATA = "phim:"  # nut: "ok:<ma viec>" / "sua:<ma viec>" / "bo:<du an>" / "fok:<du an>" / "fsua:<du an>"
STUDIO_ASKS_KEEP = 30
STUDIO_TITLE_GAP = 30          # doi ten topic theo vai: toi da 1 topic / 30 giay
STUDIO_TITLE_FAIL_WAIT = 600   # loi khac 429 (vd thieu quyen): thu lai sau 10 phut
STUDIO_USAGE = ("🎬 <b>Xưởng phim</b> — lệnh:\n"
                "<code>/phim ý tưởng | en | dọc | 90 giây</code> — mở dự án mới (thiếu phần nào dùng mặc định)\n"
                "<code>/phim</code> — danh sách dự án\n"
                "<code>/phim duyet P1</code> · <code>/phim sua P1 góp ý...</code> — duyệt / góp ý hồ sơ phim hoặc "
                "bản cuối đang chờ anh\n"
                "<code>/phim tiep P1</code> — giao lại khâu đang dừng · <code>/phim bo P1</code> — bỏ dự án")


def studio_cfg():
    return muse_team.config().get("studio") or {}


def studio_dir(pid):
    """Ho so 1 du an tren may (khong bi don nhu file ket qua viec): UPLOAD_DIR/phim/<P..>/."""
    return team_dir() / "phim" / pid


def studio_named(state, profile, topic):
    """Topic vua tao da mang ten theo vai (topic_title): ghi lai de studio_tick khong goi doi ten nua."""
    try:
        title = studio.topic_title(studio_cfg(), profile)
    except Exception:
        return
    if title:
        state.setdefault("topic_titles", {})[profile] = [topic, title[:128]]


def topic_title(profile):
    """Ten topic cua profile: ten theo vai trong xuong phim (studio titles), khong co thi ten profile."""
    try:
        return (studio.topic_title(studio_cfg(), profile) or profile)[:128]
    except Exception:
        return profile[:128]


def studio_reviewer(task, cfg=None):
    """Ai cham viec: "chief" (mac dinh, moi viec cua doi thuong), "owner" (chu bam nut), "auto" (bot tu cho dat), hoac
    ten Muse cham (QA cuoi cua xuong phim)."""
    rev = task.get("review") or "chief"
    if rev in ("chief", "owner", "auto"):
        return rev
    cfg = cfg or muse_team.config()
    return "chief" if rev == cfg["chief"] or not cfg.get("studio") else rev


def studio_grading(tasks, cfg=None):
    """{Muse cham: ma viec}: bao cao da gui, dang cho Muse do (dao dien / QA) cham."""
    cfg = cfg or muse_team.config()
    out = {}
    for t in tasks.values():
        if t["status"] == "bao" and t.get("reported_at"):
            rev = studio_reviewer(t, cfg)
            if rev == "chief":
                out[cfg["chief"]] = t["id"]
            elif rev not in ("owner", "auto"):
                out[rev] = t["id"]
    return out


def studio_can_review(rev, tasks, mapped, own=""):
    """Muse rev nhan bao cao de cham ngay duoc: co topic, ranh, khong dang lam viec, khong con bao cao khac cho cham."""
    if rev not in mapped or f"send:{rev}" in team_inflight or f"review:{rev}" in team_inflight or not _idle(rev):
        return False
    for t in tasks.values():
        if t["id"] == own:
            continue
        if t["to"] == rev and t["status"] == "lam":
            return False
        if t["status"] == "bao" and t.get("reported_at") and t.get("review") == rev:
            return False
    return True


def studio_chief_working(key):
    """Dao dien (chi huy xuong phim) dang lam viec cua chinh no (khau 1 ho so phim)."""
    cfg = muse_team.config()
    return bool(cfg.get("studio")) and key == cfg["chief"] and bool(_active(load_state(), key))


def studio_pass_score(task):
    """Muc dat: QA cuoi cua xuong phim dung final_pass, con lai pass_score cua doi."""
    cfg = muse_team.config()
    sc = cfg.get("studio") or {}
    if task.get("project") and sc and studio_reviewer(task, cfg) not in ("chief", "owner", "auto"):
        return sc["final_pass"]
    return cfg["pass_score"]


def studio_review_cmds(key, text):
    """[[danhgia]] / [[lamlai]] cua Muse duoc giao cham (QA) cho dung viec no cham; [] neu khong co."""
    if "[[" not in (text or ""):
        return []
    cfg = muse_team.config()
    if not cfg.get("studio") or key == cfg["chief"]:
        return []
    cmds = muse_team.parse(text, muse_team.REVIEW_VERBS)
    if not cmds:
        return []
    tasks = load_state().get("tasks") or {}
    return [(verb, args) for verb, args in cmds
            if (tasks.get(muse_team.task_id(args[0]) if args else "") or {}).get("review") == key]


def studio_review_commands(key, cmds):
    for verb, args in cmds:
        tid = muse_team.task_id(args[0])
        logger.info(f"Xuong phim: {key} cham {verb} {args!r:.300}")
        update_state(lambda s, tid=tid: ((s.get("tasks") or {}).get(tid) or {}).update(reviewed_by=key))
        try:
            {"danhgia": team_cmd_danhgia, "lamlai": team_cmd_lamlai}[verb](args)
        except Exception:
            logger.exception(f"Xuong phim: loi lenh cham {verb} cua {key}")


def _studio_task(state, pid, stage, text, cfg, parts=1, segment=False, target=None, carry=None):
    """Tao viec cho khau stage cua du an pid (goi trong update_state). carry: phan da dat cua viec cu (giao lai)."""
    sc = cfg["studio"]
    to = cfg["chief"] if stage == "kichban" else studio.stage_owner(sc, stage)
    tasks = state.setdefault("tasks", {})
    state["task_seq"] = state.get("task_seq", 0) + 1
    t = muse_team.new_task(tasks, state["task_seq"], to, text, parts, segment, target=target)
    t.update(project=pid, pstage=stage, review=studio.stage_reviewer(sc, stage), spec={"loai": "phim"})
    if carry:
        t.update(carry)
    p = state["projects"][pid]
    p["tasks"][stage] = t["id"]
    p.update(stage=stage, updated=time.time(), told_stop="")
    return t


def studio_open(spec, by):
    """Mo du an moi (ma P..) va giao dao dien khau 1. Tra ve (du an, ma viec) | (None, ly do)."""
    cfg = muse_team.config()
    if not cfg.get("studio"):
        return None, "Đội chưa bật xưởng phim (muse_team.json → \"studio\", chế độ có chỉ huy)."

    def add(state):
        p = studio.new_project(state, spec, by)
        t = _studio_task(state, p["id"], "kichban", studio.kichban_text(p), cfg)
        return dict(p), t["id"]
    p, tid = update_state(add)
    logger.info(f"Xuong phim: mo du an {p['id']} ({by}): {studio.spec_line(p)} -> {tid} cho {cfg['chief']}")
    general_send(f"🎬 <b>Mở dự án {p['id']}</b> ({html.escape(by)}): {html.escape(studio.spec_line(p))}\n"
                 f"Ý tưởng: {html.escape(muse_team.short(p['brief'], 600) or '—')}\n"
                 f"Khâu 1 — {studio.STAGE_LABEL['kichban']}: {html.escape(cfg['chief'])} ({tid}).")
    team_dispatch(tid, "giao", (load_state().get("tasks") or {})[tid]["text"], announce=False)
    return p, tid


def team_cmd_phim(args):
    """[[phim: y tuong | en | doc | 90 giay]] cua dao dien: mo du an moi."""
    sc = studio_cfg()
    if not sc:
        general_send("⚠️ Chỉ huy viết lệnh <b>phim</b> nhưng đội chưa bật xưởng phim, bot bỏ qua.")
        return
    spec = studio.parse_new(" | ".join(args), sc)
    if not spec["brief"]:
        general_send("⚠️ Lệnh mở dự án phim thiếu ý tưởng: <code>[[phim: ý tưởng | en | dọc | 90 giây]]</code>.")
        return
    studio_open(spec, muse_team.config()["chief"])


def _copy_into(paths, folder):
    """Chep file vao folder (giu ten, trung thi them _2...). Tra ve duong dan moi."""
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for f in paths:
        src = Path(f)
        if not src.is_file():
            continue
        dest, n = folder / src.name, 1
        while dest.exists() and not dest.samefile(src):
            n += 1
            dest = folder / f"{src.stem}_{n}{src.suffix}"
        if not dest.exists():
            shutil.copy2(src, dest)
        out.append(str(dest))
    return out


def studio_keep(t, files):
    """Ket qua vua dat cua 1 khau / 1 canh -> ho so du an (studio_dir): kich ban + anh thiet ke, storyboard tung
    canh, canh quay, ban cuoi. Khau sau lay tu day (file viec bi don sau TEAM_FILES_KEEP_DAYS ngay)."""
    pid, stage = t["project"], t.get("pstage")
    done = t.get("part", 1) - 1 if t["status"] == "cho" else t.get("part", 1)
    folder = studio_dir(pid)
    if stage == "kichban":
        text = studio.script_from({"passed_report": t.get("passed_report"), "passed_files": files})
        meta = studio.script_meta(text)
        design = _copy_into(studio.images(files), folder / "thiet_ke")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "ho_so_phim.txt").write_text(text, encoding="utf-8")

        def save(state):
            p = state["projects"][pid]
            p.update(script=text, script_v=p.get("script_v", 0) + 1, design=design or p.get("design") or [],
                     title=meta["title"] or p.get("title", ""),
                     scenes=meta["scenes"] or p.get("scenes") or studio.DEFAULT_SCENES, updated=time.time())
            if meta["seconds"]:
                p["seconds"] = meta["seconds"]
        update_state(save)
    elif stage == "storyboard":
        report = "\n\n".join(t.get("passed_report") or []).strip()
        kept = _copy_into(studio.images(files), folder / "storyboard" / f"canh{done}")
        update_state(lambda s: s["projects"][pid].setdefault("shots", {}).__setitem__(
            str(done), {"text": report[:studio.SHOTS_MAX * 2], "files": kept}))
    elif stage == "quay":
        _copy_into([f for f in files if studio.is_video(f)], folder / "quay" / f"canh{done}")
    elif stage == "dung":
        kept = _copy_into(files, folder / "ban_cuoi" / f"{t['id']}_r{t.get('round', 0)}")
        video = next((f for f in kept if studio.is_video(f)), "")
        srt = next((f for f in kept if Path(f).suffix.lower() in (".srt", ".vtt")), "")

        def save(state):
            p = state["projects"][pid]
            if video:
                p["final"] = video
                p.setdefault("finals", []).append(video)
            if srt:
                p["srt"] = srt
            p["updated"] = time.time()
        update_state(save)


def _studio_proj(pid):
    return (load_state().get("projects") or {}).get(pid)


def studio_advance(tid, rough=None):
    """Viec du an vua dat het (khau xong; khau quay: da noi xong ban dung tho) -> giao khau sau / chu duyet ban cuoi."""
    state = load_state()
    t = (state.get("tasks") or {}).get(tid)
    p = (state.get("projects") or {}).get((t or {}).get("project", ""))
    if not t or not p or p["status"] not in studio.OPEN + ("dung",):
        return
    if p["status"] == "dung":  # du an da dung vi khau nay ket, sau do chi huy cham dat: chay tiep (chi huy quyet)
        update_state(lambda s: s["projects"][p["id"]].update(status="chay", updated=time.time()))
        p["status"] = "chay"
        logger.info(f"Xuong phim: {p['id']} dang dung, {tid} da dat -> chay tiep")
    cfg = muse_team.config()
    sc = cfg.get("studio") or {}
    if not sc:
        general_send(f"⚠️ {p['id']}: {tid} đạt nhưng đội không còn ở chế độ xưởng phim, bot dừng dự án ở đây.")
        return
    stage = t.get("pstage")
    if (p.get("tasks") or {}).get(stage) != tid:  # viec cu cua khau da giao lai: bo qua
        return
    shape = studio.SHAPES[p["shape"]]["shape"]
    if stage == "kichban":
        nxt, kw = "storyboard", {"parts": p.get("scenes") or studio.DEFAULT_SCENES}
        text = studio.storyboard_text(p)
    elif stage == "storyboard":
        nxt = "quay"
        kw = {"parts": p.get("scenes") or studio.DEFAULT_SCENES, "segment": True,
              "target": {"shape": shape, "sound": True}}
        text = studio.quay_text(p)
    elif stage == "quay":
        if not rough or not Path(rough).is_file():
            general_send(f"⚠️ {p['id']}: không có bản dựng thô của {tid}, bot dừng ở khâu quay.")
            return
        info = video_sample.probe(rough)
        dur = info.get("duration") or 0
        update_state(lambda s: s["projects"][p["id"]].update(rough=str(rough), updated=time.time()))
        p["rough"] = str(rough)
        nxt, kw = "dung", {"target": {"shape": shape, "sound": True, "duration": dur}}
        text = studio.dung_text(p, f"dài {dur:.0f} giây, {info.get('width', 0)}x{info.get('height', 0)}" if dur else "")
    elif stage == "dung":
        if sc.get("gate_final", True):
            update_state(lambda s: s["projects"][p["id"]].update(status="cho_chu", updated=time.time()))
            studio_final_card(p["id"], tid)
        else:
            studio_final_ok(p["id"])
        return
    else:
        return

    def add(state):
        return _studio_task(state, p["id"], nxt, text, cfg, **kw)["id"]
    new = update_state(add)
    who = studio.stage_owner(sc, nxt)
    parts = kw.get("parts", 1)
    logger.info(f"Xuong phim: {p['id']} {stage} dat ({tid}) -> {nxt} {new} cho {who}")
    general_send(f"➡️ <b>{p['id']}</b>: {html.escape(studio.STAGE_LABEL[stage])} đạt ({tid}) → "
                 f"<b>{html.escape(studio.STAGE_LABEL[nxt])}</b>" + (f" {parts} cảnh" if parts > 1 else "")
                 + f": {html.escape(who)} ({new}).")
    team_dispatch(new, "giao", text, announce=False)


def studio_refs(task, kind):
    """Tham chieu kem tin giao viec du an: ho so phim, anh thiet ke, bang shot + anh khung dau cua canh, khung cuoi
    canh truoc, ban dung tho / ban cuoi truoc. Cung dang voi team_refs."""
    out = {"text": "", "files": [], "ids": [], "scripts": {}, "target": {}}
    p = _studio_proj(task.get("project", ""))
    if not p or kind not in ("giao", "tiep"):
        return out
    stage, part, parts = task.get("pstage"), task.get("part", 1), task.get("parts", 1)
    design = studio.design_files(p)
    lines, files = [], []
    if stage == "storyboard":
        if kind == "giao":
            lines.append(studio.script_block(p))
        files += design
        lines.append(f"LÚC NÀY LÀM: STORYBOARD CẢNH {part}/{parts} (đúng các nhịp + thoại của cảnh {part} trong hồ sơ "
                     f"phim). Bot kèm {len(design)} ảnh thiết kế nhân vật / bối cảnh: mọi ảnh khung đầu sửa từ các "
                     f"ảnh này.")
    elif stage == "quay":
        shot = (p.get("shots") or {}).get(str(part)) or {}
        keys = [f for f in shot.get("files") or [] if Path(f).is_file()][:6]
        prev = (task.get("part_videos") or {}).get(str(part - 1)) if part > 1 else None
        frame = None
        if prev and Path(prev).is_file():
            frame = video_sample.last_frame(prev, team_files_dir(task["id"]) / f"canh{part - 1}_khung_cuoi.jpg")
        room = studio.REF_MAX - len(keys) - (1 if frame else 0)
        files += keys + design[:max(0, room)] + ([frame] if frame else [])
        lines.append(f"LÚC NÀY QUAY: CẢNH {part}/{parts}. File đính kèm theo thứ tự: {len(keys)} ảnh khung đầu các "
                     f"shot của cảnh {part} (đúng thứ tự shot trong bảng), {len(files) - len(keys) - (1 if frame else 0)}"
                     f" ảnh thiết kế nhân vật / bối cảnh"
                     + (f", ảnh \"canh{part - 1}_khung_cuoi\" = khung hình cuối cảnh {part - 1} đã duyệt (khung đầu cảnh "
                        f"này phải nối liền)" if frame else "") + ".")
        lines.append(studio.shots_block(p, part) or f"(Bot không có bảng shot cảnh {part}: theo kịch bản.)")
        if kind == "giao":
            lines.append(studio.script_block(p))
    elif stage == "dung":
        rough = p.get("rough") if p.get("rough") and Path(p["rough"]).is_file() else ""
        prev = p.get("final") if p.get("final") and Path(p["final"]).is_file() else ""
        files += [f for f in (rough, prev) if f]
        lines.append("File đính kèm: " + ("BẢN DỰNG THÔ (ban_dung_tho.mp4)" if rough else "(không còn bản dựng thô)")
                     + ("; BẢN CUỐI LẦN TRƯỚC (sửa tiếp từ bản này theo góp ý)" if prev else "") + ".")
        lines.append(studio.script_block(p))
        lines.append(studio.shots_block(p)[:8000])
    text = "\n\n".join(x for x in lines if x).strip()
    return {"text": text, "files": files[:studio.REF_MAX], "ids": [p["id"]], "scripts": {}, "target": {}}


def studio_measure(video):
    """Dong so do ky thuat ban phim (cho QA): thong so + am luong EBU R128."""
    try:
        _, line, _ = video_sample.check(video)
    except Exception as e:
        line = f"không đo được ({type(e).__name__})"
    loud = video_sample.loudness(video)
    if loud:
        line += (f"; âm lượng tổng {loud['lufs']:.1f} LUFS" + (f", đỉnh {loud['peak']:.1f} dBTP"
                                                             if loud.get("peak") is not None else ""))
    return line


def studio_report_extras(task, state, files):
    """File + luat cham kem bao cao viec du an cho nguoi cham (dao dien / QA). Tra ve (file, chu)."""
    p = (state.get("projects") or {}).get(task.get("project", "")) or {}
    sc = muse_team.config().get("studio") or {}
    stage, part, parts = task.get("pstage"), task.get("part", 1), task.get("parts", 1)
    room = studio.REPORT_FILES_MAX - len(files)
    design = studio.design_files(p)
    vids = [f for f in files if muse_team.is_video(f)]
    extra, lines = [], [f"Dự án: {studio.spec_line(p)}" if p else ""]

    def sheets_of(video):
        try:
            return video_sample.qa_sheets(video, team_round_dir(task) / "kiem_tra")
        except Exception as e:
            logger.warning(f"Xuong phim: khong cat duoc khung hinh {task['id']}: {e}")
            return []
    if stage == "storyboard":
        take = design[:max(0, room)]
        extra += take
        lines += [f"Storyboard CẢNH {part}/{parts}. Bot kèm {len(take)} ẢNH THIẾT KẾ (các file cuối) để so mặt, tóc, "
                  f"trang phục.", studio.DIRECTOR_STORYBOARD_CHECK]
    elif stage == "quay":
        sheets = sheets_of(vids[0])[:max(0, room)] if vids else []
        room -= len(sheets)
        keys = [f for f in ((p.get("shots") or {}).get(str(part)) or {}).get("files") or [] if Path(f).is_file()]
        keys = keys[:max(0, min(4, room))]
        room -= len(keys)
        des = design[:max(0, min(2, room))]
        extra += sheets + keys + des
        lines += [f"Cảnh quay CẢNH {part}/{parts}. Bot kèm {len(sheets)} ẢNH GHÉP KHUNG HÌNH (bot cắt, mỗi ô 1 giây), "
                  f"{len(keys)} ảnh khung đầu storyboard cảnh này, {len(des)} ảnh thiết kế.",
                  studio.DIRECTOR_SHOT_CHECK, studio.shots_block(p, part)[:2500]]
    elif stage == "dung":
        sheets = sheets_of(vids[0])[:max(0, min(4, room))] if vids else []
        room -= len(sheets)
        des = design[:max(0, min(2, room))]
        extra += sheets + des
        lines += [f"Bot kèm {len(sheets)} ẢNH GHÉP KHUNG HÌNH bản phim (mỗi ô 1 giây) + {len(des)} ảnh thiết kế nhân vật.",
                  studio.qa_check(sc, studio_measure(vids[0]) if vids else "KHÔNG có file video"),
                  "HỒ SƠ PHIM (kịch bản song ngữ, để so thuyết minh và phụ đề):\n" + (p.get("script") or "")[:6000]]
    return extra, "\n".join(x for x in lines if x)


def _studio_kb(*rows):
    kb = types.InlineKeyboardMarkup()
    for row in rows:
        kb.add(*[types.InlineKeyboardButton(label, callback_data=f"{STUDIO_DATA}{data}") for label, data in row])
    return kb


def studio_gate(tid, why=""):
    """Khau xong ma nguoi duyet la chu (ho so phim): gui the + nut vao General; "auto": bot tu cho dat."""
    task = (load_state().get("tasks") or {}).get(tid)
    if not task or task["status"] != "bao":
        return
    if studio_reviewer(task) == "auto":
        team_pass(task, "tự duyệt", "")
        return
    p = _studio_proj(task.get("project", "")) or {"id": task.get("project", "?"), "lang": "en", "shape": "doc",
                                                   "seconds": 0}
    script = studio.script_from(task)
    imgs = studio.images(task.get("files"))
    target = tg_target(f"{group_id()}/")
    head = studio.owner_card(p, task, script)
    try:
        send_text(target, f"<b>{html.escape(head)}</b>\n{html.escape(why)}"
                          + (f" · {len(imgs)} ảnh thiết kế (ở tin của đạo diễn phía trên)" if imgs else
                             " · ⚠️ CHƯA có ảnh thiết kế nhân vật")
                          + f"\n<blockquote expandable>{html.escape(script[:3300] or '(đạo diễn không viết gì)')}"
                            f"</blockquote>")
        if len(script) > 3300:
            send_media(target, "file", script.encode("utf-8"), f"ho_so_phim_{p['id']}_{tid}.txt",
                       f"{p['id']} — hồ sơ phim đầy đủ")
        send_text(target, f"👇 Anh duyệt hồ sơ phim <b>{p['id']}</b>?",
                  _studio_kb([("✅ Duyệt → storyboard", f"ok:{tid}"), ("✏️ Cần sửa", f"sua:{tid}")],
                             [("🗑 Bỏ dự án", f"bo:{p['id']}")]))
    except Exception:
        logger.exception(f"Xuong phim: khong gui duoc the duyet {tid}")
        return
    logger.info(f"Xuong phim: {tid} ({p['id']} kich ban) cho chu duyet")


def studio_final_card(pid, tid):
    """Ban cuoi da qua QA: gui video + .srt + nut duyet vao General."""
    p = _studio_proj(pid)
    t = (load_state().get("tasks") or {}).get(tid) or {}
    if not p:
        return
    target = tg_target(f"{group_id()}/")
    info = muse_team.video_info({"report": t.get("passed_report")})
    files = [f for f in (p.get("final"), p.get("srt")) if f and Path(f).is_file()]
    text = studio.final_card(p, t, t.get("score", ""), muse_team.short(t.get("note"), 500))
    try:
        send_text(target, f"<b>{html.escape(text)}</b>"
                          + (f"\nCaption: {html.escape(info['caption'])}" if info["caption"] else "")
                          + (f"\nHashtag: {html.escape(info['hashtag'])}" if info["hashtag"] else "")
                          + (f"\nFile trên máy: <code>{html.escape(p['final'])}</code>" if p.get("final") else
                             "\n⚠️ Bot không giữ được file video bản cuối."))
        team_send_files(target, files, f"{pid} — bản thuyết minh + phụ đề tiếng Việt")
        send_text(target, f"👇 Anh duyệt bản cuối <b>{pid}</b>?",
                  _studio_kb([("✅ Duyệt & chọn kênh đăng", f"fok:{pid}"), ("✏️ Cần sửa", f"fsua:{pid}")],
                             [("🗑 Bỏ dự án", f"bo:{pid}")]))
    except Exception:
        logger.exception(f"Xuong phim: khong gui duoc ban cuoi {pid}")


def studio_final_ok(pid):
    """Chu duyet ban cuoi: dong du an, hien nut chon kenh dang (Bang dang bai)."""
    p = _studio_proj(pid)
    if not p or p["status"] not in studio.OPEN:
        return False
    update_state(lambda s: s["projects"][pid].update(status="xong", updated=time.time()))
    t = (load_state().get("tasks") or {}).get((p.get("tasks") or {}).get("dung", "")) or {"id": pid}
    general_send(f"🏁 <b>{pid}</b>" + (f" «{html.escape(p['title'])}»" if p.get("title") else "") + " hoàn thành.")
    if p.get("final") and Path(p["final"]).is_file():
        try:
            team_offer_post(t, 1, p["final"], muse_team.video_info({"report": t.get("passed_report")}), ask=True)
        except Exception:
            logger.exception(f"Xuong phim: loi hoi dang {pid}")
    return True


def studio_rework(pid, note):
    """Chu gop y ban cuoi: giao lai khau dung (kem ban dung tho + ban cuoi truoc + gop y), QA cham lai."""
    p = _studio_proj(pid)
    cfg = muse_team.config()
    if not p or p["status"] not in studio.OPEN or not cfg.get("studio"):
        return None
    old = (load_state().get("tasks") or {}).get((p.get("tasks") or {}).get("dung", "")) or {}
    target = old.get("target") or {"shape": studio.SHAPES[p["shape"]]["shape"], "sound": True}
    text = studio.dung_text(p, note=note)

    def add(state):
        state["projects"][pid].update(status="chay")
        state["projects"][pid].setdefault("notes", []).append({"at": time.time(), "note": note[:1000]})
        return _studio_task(state, pid, "dung", text, cfg, target=target)["id"]
    new = update_state(add)
    general_send(f"✏️ <b>{pid}</b>: góp ý bản cuối → {html.escape(studio.stage_owner(cfg['studio'], 'dung'))} sửa "
                 f"({new}), QA chấm lại.")
    team_dispatch(new, "giao", text, announce=False)
    return new


def studio_cancel(pid, why="chủ bỏ"):
    p = _studio_proj(pid)
    if not p or p["status"] in ("xong", "bo"):
        return False

    def drop(state):
        state["projects"][pid].update(status="bo", updated=time.time())
        for t in (state.get("tasks") or {}).values():
            if t.get("project") == pid and t["status"] in muse_team.OPEN_STATUSES:
                t.update(status="bo", queue=[], updated=time.time())
    update_state(drop)
    general_send(f"🗑 Đã bỏ dự án <b>{pid}</b> ({html.escape(why)}): các việc đang mở của dự án đã dừng.")
    return True


def studio_retry(pid):
    """Giao lai khau dang dung cua du an (viec bi dung / loi): viec moi, giu cac canh da dat."""
    p = _studio_proj(pid)
    cfg = muse_team.config()
    if not p or p["status"] not in ("chay", "dung") or not cfg.get("studio"):
        return None
    stage = p.get("stage")
    old = (load_state().get("tasks") or {}).get((p.get("tasks") or {}).get(stage, "")) or {}
    if old.get("status") in muse_team.OPEN_STATUSES and old.get("status") != "can_xem":
        return None
    text = old.get("text") or {"kichban": studio.kichban_text, "storyboard": studio.storyboard_text,
                                "quay": studio.quay_text, "dung": studio.dung_text}[stage](p)
    carry = {k: old[k] for k in ("part", "part_videos", "part_files", "passed_files", "scores") if old.get(k)}

    def add(state):
        state["projects"][pid].update(status="chay")
        return _studio_task(state, pid, stage, text, cfg, parts=old.get("parts", 1), segment=bool(old.get("segment")),
                            target=old.get("target") or None, carry=carry)["id"]
    new = update_state(add)
    general_send(f"🔁 <b>{pid}</b>: giao lại khâu {html.escape(studio.STAGE_LABEL.get(stage, stage))} → {new}"
                 + (f" (từ cảnh {carry['part']})" if carry.get("part", 1) > 1 else "") + ".")
    team_dispatch(new, "giao", text, announce=False)
    return new


def studio_tick(sc, mapped):
    """Moi vong doi: ten topic theo vai (1 lan / topic), du an co khau bi dung (het luot lam lai / loi / bo) -> bao chu."""
    state = load_state()
    group = group_id()
    named = state.get("topic_titles") or {}
    todo = [(p, t, studio.topic_title(sc, p)[:128]) for p, t in mapped.items() if studio.topic_title(sc, p)]
    todo = [(p, t, title) for p, t, title in todo if named.get(p) != [t, title]]
    if todo and group and time.time() >= team_retry_at.get("studio_titles", 0):
        profile, topic, title = todo[0]  # moi nhip 1 topic: khong don lenh Telegram (429)
        team_retry_at["studio_titles"] = time.time() + STUDIO_TITLE_GAP
        try:
            bot.edit_forum_topic(group, topic, name=title)
            logger.info(f"Xuong phim: doi ten topic {profile} -> {title}")
            ok = True
        except ApiTelegramException as e:
            ok = "not modified" in str(e).lower()
            if e.error_code == 429:
                wait = int(((e.result_json or {}).get("parameters") or {}).get("retry_after") or 60)
                team_retry_at["studio_titles"] = time.time() + wait + 10
                logger.info(f"Xuong phim: Telegram bao cham lai, doi ten topic sau {wait + 10}s")
            elif not ok:
                team_retry_at["studio_titles"] = time.time() + STUDIO_TITLE_FAIL_WAIT
                logger.warning(f"Xuong phim: khong doi duoc ten topic {profile}: {e}")
        if ok:
            update_state(lambda s, p=profile, v=[topic, title]: s.setdefault("topic_titles", {}).__setitem__(p, v))
    tasks = state.get("tasks") or {}
    for p in (state.get("projects") or {}).values():
        if p["status"] == "dung":  # khau da dat sau khi du an dung (2026-12-05 P1: quay dat 4/4 nhung ket truoc khau dung)
            t = tasks.get((p.get("tasks") or {}).get(p.get("stage"), ""))
            if t and t["status"] == "dat":
                studio_advance(t["id"], rough=t.get("final"))
            continue
        if p["status"] != "chay":
            continue
        t = tasks.get((p.get("tasks") or {}).get(p.get("stage"), ""))
        if t and t["status"] not in ("can_xem", "loi", "bo"):
            continue
        what = (f"{t['id']} ({t['to']}) {muse_team.STATUS_LABEL.get(t['status'], t['status'])}" if t
                else "việc của khâu này không còn")
        update_state(lambda s, pid=p["id"]: s["projects"][pid].update(status="dung", updated=time.time()))
        general_send(f"⏸ <b>{p['id']}</b> dừng ở khâu {html.escape(studio.STAGE_LABEL.get(p.get('stage'), '?'))}: "
                     f"{html.escape(what)}. Xem /ketqua {t['id'] if t else ''} · giao lại: "
                     f"<code>/phim tiep {p['id']}</code> · bỏ: <code>/phim bo {p['id']}</code>")


def studio_board():
    """Danh sach du an (HTML) cho /tiendo va /phim; "" neu doi khong phai xuong phim / chua co du an."""
    if not studio_cfg():
        return ""
    state = load_state()
    projects = sorted((state.get("projects") or {}).values(),
                      key=lambda p: (p["status"] not in studio.OPEN, -p.get("updated", 0)))[:12]
    tasks = state.get("tasks") or {}
    return "\n".join(html.escape(studio.progress(p, tasks)) for p in projects)


def _studio_gate_task(pid):
    """Viec ho so phim dang cho chu duyet cua du an pid (None neu khong co)."""
    p = _studio_proj(pid) or {}
    t = (load_state().get("tasks") or {}).get((p.get("tasks") or {}).get("kichban", "")) or {}
    return t if t.get("status") == "bao" and studio_reviewer(t) == "owner" else None


def studio_approve(pid):
    """Chu duyet (lenh / nut): ho so phim dang cho -> dat; ban cuoi dang cho -> xong. Tra ve chu bao lai."""
    p = _studio_proj(pid)
    if not p:
        return f"Không có dự án {pid}."
    if p["status"] == "cho_chu":
        studio_final_ok(pid)
        return f"✅ Đã duyệt bản cuối {pid}."
    t = _studio_gate_task(pid)
    if t:
        team_pass(t, "chủ duyệt", "")
        return f"✅ Đã duyệt hồ sơ phim {pid} ({t['id']}), bot chuyển sang storyboard."
    return f"{pid} không có gì đang chờ anh duyệt ({studio.STATUS_LABEL.get(p['status'], p['status'])})."


def studio_revise(pid, note):
    """Chu gop y: ho so phim dang cho -> dao dien sua; ban cuoi dang cho -> dung lai. Tra ve chu bao lai."""
    p = _studio_proj(pid)
    if not p:
        return f"Không có dự án {pid}."
    if p["status"] == "cho_chu":
        new = studio_rework(pid, note)
        return f"✏️ Đã gửi góp ý bản cuối {pid} → {new}." if new else f"Không giao lại được khâu dựng của {pid}."
    t = _studio_gate_task(pid)
    if t:
        team_fail(t, "", f"Chủ góp ý hồ sơ phim: {note}")
        return f"✏️ Đã gửi góp ý cho đạo diễn sửa hồ sơ phim {pid} ({t['id']})."
    return f"{pid} không có gì đang chờ anh góp ý ({studio.STATUS_LABEL.get(p['status'], p['status'])})."


def on_studio_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới duyệt được phim.")
        return
    action, _, ref = c.data[len(STUDIO_DATA):].partition(":")
    tasks = load_state().get("tasks") or {}
    pid = ref if action in ("bo", "fok", "fsua") else (tasks.get(ref) or {}).get("project", "")
    if action in ("sua", "fsua"):  # hoi gop y: chu tra loi (reply) tin cua bot
        bot.answer_callback_query(c.id)
        ask = bot.reply_to(m, f"✏️ Trả lời (reply) tin này bằng góp ý cho {pid}: cần sửa gì, ở đâu.",
                           reply_markup=types.ForceReply(selective=True))

        def keep(state):
            asks = state.setdefault("studio_asks", {})
            asks[str(ask.message_id)] = {"pid": pid, "at": time.time()}
            for old in list(asks)[:-STUDIO_ASKS_KEEP]:
                asks.pop(old)
        update_state(keep)
        return
    try:
        bot.edit_message_reply_markup(m.chat.id, m.message_id, reply_markup=None)
    except Exception:
        logger.debug("Khong go duoc nut xuong phim", exc_info=True)
    if action == "bo":
        ok = studio_cancel(pid)
        bot.answer_callback_query(c.id, "Đã bỏ dự án." if ok else "Dự án đã đóng.")
        return
    if action == "ok" and (tasks.get(ref) or {}).get("status") != "bao":
        bot.answer_callback_query(c.id, "Hồ sơ này đã xử lý rồi.")
        return
    bot.answer_callback_query(c.id)
    bot.reply_to(m, studio_approve(pid))


def studio_take_note(m):
    """Chu tra loi tin "gop y" cua bot (nut Cần sửa) -> gui gop y cho Muse sua. True = da xu ly tin."""
    ref = getattr(m, "reply_to_message", None)
    if not ref or not is_admin(m.from_user) or m.chat.id != group_id():
        return False
    ask = (load_state().get("studio_asks") or {}).get(str(ref.message_id))
    if not ask:
        return False
    note = (m.text or m.caption or "").strip()
    if not note:
        bot.reply_to(m, "Ghi góp ý bằng chữ nhé (trả lời lại tin của bot).")
        return True
    update_state(lambda s: (s.get("studio_asks") or {}).pop(str(ref.message_id), None))
    bot.reply_to(m, studio_revise(ask["pid"], note))
    return True


def studio_command(m, args):
    """/phim [y tuong | en | doc | 90 giay] | duyet P1 | sua P1 <gop y> | tiep P1 | bo P1."""
    sc = studio_cfg()
    if not sc:
        bot.reply_to(m, "Đội của nhóm này chưa bật xưởng phim (muse_team.json → \"studio\", chế độ có chỉ huy).")
        return
    verb, _, rest = args.partition(" ")
    key = studio.plain(verb)
    pid = studio.project_id(rest.split(" ", 1)[0]) if rest else None
    if not args:
        board = studio_board()
        bot.reply_to(m, (f"🎬 <b>Dự án phim</b>\n{board}\n\n" if board else "") + STUDIO_USAGE, parse_mode="HTML")
        return
    if key in ("duyet", "ok", "bo", "huy", "tiep", "giaolai", "sua", "gopy") and not pid:
        bot.reply_to(m, f"Ghi mã dự án, vd <code>/phim {html.escape(verb)} P1</code>.", parse_mode="HTML")
        return
    if key in ("duyet", "ok"):
        bot.reply_to(m, studio_approve(pid))
    elif key in ("bo", "huy"):
        bot.reply_to(m, f"Đã bỏ {pid}." if studio_cancel(pid) else f"{pid} không có hoặc đã đóng.")
    elif key in ("tiep", "giaolai"):
        new = studio_retry(pid)
        bot.reply_to(m, f"Đã giao lại khâu đang dừng của {pid}: {new}." if new
                     else f"{pid} không có khâu nào đang dừng để giao lại.")
    elif key in ("sua", "gopy"):
        note = rest.split(" ", 1)[1].strip() if " " in rest else ""
        bot.reply_to(m, studio_revise(pid, note) if note else f"Ghi góp ý sau mã dự án: /phim sua {pid} ...")
    else:
        spec = studio.parse_new(args, sc)
        if not spec["brief"]:
            bot.reply_to(m, STUDIO_USAGE, parse_mode="HTML")
            return
        p, tid = studio_open(spec, "chủ")
        bot.reply_to(m, f"🎬 Đã mở {p['id']} → đạo diễn viết hồ sơ phim ({tid})." if p else f"⚠️ {tid}")


# ---------- kiem tra cau hinh + huong dan ----------

def setup_steps():
    """Danh sach (xong?, mo ta, huong dan neu chua xong) cho tung buoc cau hinh."""
    me = bot.get_me()
    steps = []
    try:
        profiles = muse_sync.fox_profiles()
        steps.append((True, f"FoxProfile đang chạy ({len(profiles)} profile)", ""))
    except Exception:
        profiles = None
        steps.append((False, "FoxProfile chưa chạy",
                      "Chạy file <b>start_all.bat</b> (hoặc start_foxprofile.bat) trong thư mục Muse2tele."))
    if profiles is not None:
        error = muse_sync.check_upload(UPLOAD_DIR, profiles)
        steps.append((not error, "FoxProfile nhận được ảnh/video bot tải từ Telegram",
                      "Bot không đưa được file vào Muse: " + html.escape(error or "") + "\nTrong .env, "
                      "<code>MUSE_UPLOAD_DIR</code> phải nằm trong <code>FOXPROFILE_UPLOAD_DIRS</code> (sửa ở "
                      "dashboard FoxProfile → Thư mục upload), rồi khởi động lại FoxProfile và bot."))
    teams = muse_team.raw_teams()
    for t in teams:
        with muse_team.in_team(t["id"]):
            name = html.escape(str(t.get("name") or t["id"]))
            label = f"Đội <b>{name}</b>: " if len(teams) > 1 else ""
            pick = f" Gõ /setup trong nhóm rồi chọn đội {name}." if label else ""
            group = group_id()
            if not group:
                steps.append((False, f"{label}chưa gắn nhóm Telegram", GROUP_HELP.format(bot=me.username) + pick))
            else:
                try:
                    chat = bot.get_chat(group)
                    member = bot.get_chat_member(group, me.id)
                    forum = bool(getattr(chat, "is_forum", False))
                    can_topics = member.status == "creator" or (member.status == "administrator"
                                                                and getattr(member, "can_manage_topics", False))
                    steps.append((forum, f"{label}nhóm <b>{html.escape(chat.title or str(group))}</b> đã bật Chủ đề "
                                         f"(Topics)",
                                  "Mở nhóm → bấm tên nhóm → ✏️ Sửa → bật <b>Chủ đề (Topics)</b>."))
                    steps.append((can_topics, f"{label}bot là quản trị viên nhóm, có quyền Quản lý chủ đề",
                                  f"Mở nhóm → bấm tên nhóm → Quản trị viên → Thêm quản trị viên → chọn @{me.username} "
                                  f"→ bật quyền <b>Quản lý chủ đề (Manage topics)</b> → Lưu."))
                except Exception as e:
                    steps.append((False, f"{label}bot không vào được nhóm đã gắn",
                                  f"Thêm lại @{me.username} vào nhóm rồi gõ /setup trong nhóm. "
                                  f"({html.escape(str(e))})"))
            if profiles is not None and group:
                mapped = topics()
                steps.append((bool(mapped), f"{label}đã có {len(mapped)} topic profile: "
                                            f"{html.escape(', '.join(mapped)) or '—'}",
                              "Trong FoxProfile: tạo profile (gắn proxy nước ngoài), bấm mở profile, đăng nhập "
                              "<b>muse.ai</b>, chọn đội cho profile trên dashboard → Đội Muse. Khoảng 1 phút sau bot tự "
                              "tạo topic cùng tên profile trong nhóm của đội."))
    return steps


GROUP_HELP = ("1. Trên Telegram tạo <b>Nhóm mới</b> (New Group), thêm @{bot} vào nhóm.\n"
              "2. Bấm tên nhóm → ✏️ Sửa → bật <b>Chủ đề (Topics)</b>.\n"
              "3. Quản trị viên → Thêm quản trị viên → chọn @{bot} → bật <b>Quản lý chủ đề</b> → Lưu.\n"
              "4. Trong nhóm, gõ <code>/setup</code> và gửi.")


def status_text():
    lines = ["🛠 <b>Trạng thái cấu hình Muse2tele</b>", ""]
    todo = None
    for done, title, how in setup_steps():
        lines.append(f"{'✅' if done else '❌'} {title}")
        if not done and todo is None:
            todo = how
    if todo:
        lines += ["", "👉 <b>Việc cần làm tiếp:</b>", todo]
    else:
        lines += ["", "🎉 Đã cấu hình xong. Mỗi profile mới đăng nhập Muse sẽ tự có topic riêng trong nhóm."]
    for tid in muse_team.team_ids():
        with muse_team.in_team(tid):
            name = muse_team.config()["name"]
            lines += ["", (f"🏷 <b>{html.escape(name)}</b> · " if len(muse_team.team_ids()) > 1 else "") + team_summary()]
    vn = [p for p, r in ip_results.items() if r[2]]
    if vn:
        lines += ["", "🚫 <b>Profile đang dùng IP Việt Nam:</b> " + html.escape(", ".join(vn)),
                  "Gắn proxy nước ngoài cho các profile này trong FoxProfile để tránh bị Muse chặn."]
    lines += ["", "<b>Lệnh:</b> " + commands_help()]
    return "\n".join(lines)


def startup_report():
    """Luc khoi dong: kiem tra IP moi profile, bao trang thai cho chu bot."""
    try:
        for profile in muse_sync.fox_profiles():
            with muse_team.in_team(team_of_profile(profile)):
                check_ip(profile, topics().get(profile))
    except Exception as e:
        logger.warning(f"Khong doc duoc danh sach profile: {e}")
    try:
        text = status_text()
        logger.info("\n" + plain(text))
        notify("🤖 Bot đã khởi động.\n\n" + text, parse_mode="HTML")
    except Exception:
        logger.exception("Khong tao duoc bao cao khoi dong")


# ---------- Bao cao hieu qua kenh: 8h + 20h (GMT+7) gui chu bot; /thongke [profile] chay ngay ----------
# Moi profile co kenh trong post_map.json: chay social_post/stats.py (TikTok Studio, YouTube Studio, Business Suite;
# 10 bai gan nhat + so lieu kenh) -> social_post/stats_report.py so voi lan do truoc, viet nhan xet.
# Profile dang co script social_post chay (AutoPost dang bai, tuong tac...) thi cho toi STATS_BUSY_WAIT giay.
STATS_HOURS = (8, 20)
STATS_TZ = timezone(timedelta(hours=7))
STATS_GRACE_HOURS = 3  # bot tat dung gio bao cao: bat lai trong chung nay gio van gui bu
STATS_TIMEOUT = 900
STATS_BUSY_WAIT = 20 * 60
STATS_STATE = SOCIAL_DIR / "data" / "stats_schedule.json"
stats_lock = threading.Lock()  # moi luc 1 dot thu so lieu (trinh duyet cac profile)


def stats_collect(profile):
    """Thu so lieu 1 profile -> (snap | None, loi)."""
    deadline = time.time() + STATS_BUSY_WAIT
    while True:
        busy = social_busy_profiles()
        if not busy or profile.casefold() not in busy:
            break
        if time.time() >= deadline:
            return None, "profile bận đăng bài / tương tác suốt 20 phút"
        time.sleep(30)
    code, out = social_run(["stats.py", "--profile", profile], STATS_TIMEOUT)
    snap = stats_report.parse_output(out)
    if code == -1:
        return snap, "quá thời gian thu số liệu"
    if not snap:
        return None, last_log_line(out) or f"stats.py thoát mã {code}"
    return snap, ""


def _mask_chat_id(chat_id):
    s = str(chat_id or "")
    return (s[:4] + "***" + s[-3:]) if len(s) > 8 else "***"


def send_html(chat_id, text, thread=None, fallback_group=True):
    """Gui tin HTML qua Telegram; neu gap 403/chat-not-found voi admin DM thi ghi log va thu gui sang group_id()."""
    target = chat_id
    target_thread = thread
    for part in stats_report.split_message(text):
        args = dict(message_thread_id=target_thread, link_preview_options=types.LinkPreviewOptions(is_disabled=True))
        try:
            bot.send_message(target, part, parse_mode="HTML", **args)
        except ApiTelegramException as e:
            desc = (e.description or "").lower()
            if e.error_code == 400 and "can't parse entities" in desc:
                logger.info(f"Telegram tu choi HTML bao cao ({e}), gui chu thuong")
                bot.send_message(target, plain(part)[:4000], **args)
                continue
            if e.error_code in (400, 403) and any(
                k in desc for k in ("initiate conversation", "chat not found", "bot was blocked")
            ):
                logger.warning(
                    f"Khong gui duoc Telegram toi {_mask_chat_id(target)} ({e.error_code}: {e.description}). "
                    "Neu la tin rieng, hay mo chat voi bot va bam /start."
                )
                grp = group_id() if fallback_group else None
                if grp and grp != target:
                    target = grp
                    target_thread = None
                    try:
                        bot.send_message(target, part, parse_mode="HTML",
                                         link_preview_options=types.LinkPreviewOptions(is_disabled=True))
                        logger.info(f"Da gui bao cao du phong sang nhom {_mask_chat_id(target)}")
                        continue
                    except ApiTelegramException as e2:
                        logger.warning(f"Gui du phong sang nhom {_mask_chat_id(target)} that bai: {e2}")
                return False
            if e.error_code != 400:
                logger.warning(f"Loi gui Telegram toi {_mask_chat_id(target)}: {e}")
                return False
            logger.info(f"Telegram tu choi HTML bao cao ({e}), gui chu thuong")
            bot.send_message(target, plain(part)[:4000], **args)
    return True


def stats_run(chat_id, profiles, slot, thread=None):
    """Thu so lieu tung profile roi gui: tin tong truoc, chi tiet tung profile sau."""
    if not stats_lock.acquire(blocking=False):
        bot.send_message(chat_id, "⏳ Đang có một đợt thống kê khác chạy, thử lại sau ít phút.",
                         message_thread_id=thread)
        return
    try:
        results, details, failed = [], [], []
        for profile in profiles:
            try:
                snap, err = stats_collect(profile)
            except Exception as e:
                logger.exception(f"Thong ke {profile}: loi")
                snap, err = None, f"{type(e).__name__}: {e}"
            if not snap or not snap.get("platforms"):
                failed.append(f"❌ <b>{html.escape(profile)}</b>: {html.escape((err or (snap or {}).get('error') or 'không có số liệu')[:200])}")
                continue
            text, line, tops = stats_report.profile_report(snap, stats_report.previous(profile, snap))
            results.append((profile, line, tops))
            details.append(text)
        head = stats_report.overview(results, slot) if results else f"📊 <b>Báo cáo hiệu quả kênh</b> {html.escape(slot)}"
        if failed:
            head += "\n\n" + "\n".join(failed)
        send_html(chat_id, head, thread)
        for text in details:
            send_html(chat_id, text, thread)
    finally:
        stats_lock.release()


def stats_loop():
    while True:
        time.sleep(60)
        try:
            admin = admin_id()
            if not admin:
                continue
            now = datetime.now(STATS_TZ)
            try:
                last = json.loads(STATS_STATE.read_text(encoding="utf-8")).get("last_slot", "")
            except (OSError, ValueError):
                last = ""
            for hour in STATS_HOURS:
                slot = now.replace(hour=hour, minute=0, second=0, microsecond=0)
                key = slot.strftime("%Y-%m-%d %H")
                if slot <= now < slot + timedelta(hours=STATS_GRACE_HOURS) and key > last:
                    STATS_STATE.parent.mkdir(parents=True, exist_ok=True)
                    STATS_STATE.write_text(json.dumps({"last_slot": key}), encoding="utf-8")  # ghi truoc: khong gui 2 lan
                    off = fox_switched_off()
                    profiles = [p for p in stats_report.report_profiles() if p not in off]
                    logger.info(f"Bao cao hieu qua kenh {key}: {profiles}")
                    if profiles:
                        stats_run(admin, profiles, slot.strftime("%Hh %d/%m"))
            hieuqua_weekly_tick(admin, now)
        except Exception:
            logger.exception("Bao cao hieu qua kenh: loi vong lap")


# ---------- Bang hieu qua kenh /hieuqua (2026-12-02): day manh / giu / theo doi / nen dung / da dung ----------
# social_post/channel_score.py cham tung kenh trong Bang dang bai tu so lieu DA LUU (lan do 8h / 20h) + lich su dang:
# tra loi ngay, khong mo trinh duyet. Tu gui chu moi thu Hai luc HIEUQUA_HOUR (sau lan do 8h), bu trong
# HIEUQUA_GRACE_HOURS gio neu bot tat dung gio. Ket qua cung vao ke hoach kenh (plan_stats -> Muse doc khi de xuat).
HIEUQUA_WEEKDAY = 0
HIEUQUA_HOUR = 9
HIEUQUA_GRACE_HOURS = 12
HIEUQUA_STATE = SOCIAL_DIR / "data" / "hieuqua_schedule.json"


def hieuqua_ticks():
    """{profile: {platform: tick Tu dong dang}} tu FoxProfile; None khi khong hoi duoc (bo qua tick)."""
    rows = fox_profile_list()
    return channel_score.ticks_from_profiles(rows) if rows is not None else None


def hieuqua_rows(profile=None, days=channel_score.DAYS):
    return channel_score.scoreboard(days=days, profile=profile, ticks=hieuqua_ticks())


def hieuqua_weekly_tick(admin, now):
    if now.weekday() != HIEUQUA_WEEKDAY or not (HIEUQUA_HOUR <= now.hour < HIEUQUA_HOUR + HIEUQUA_GRACE_HOURS):
        return
    key = now.strftime("%G-W%V")
    try:
        last = json.loads(HIEUQUA_STATE.read_text(encoding="utf-8")).get("last_week", "")
    except (OSError, ValueError):
        last = ""
    if key <= last or stats_lock.locked():  # dang do 8h: cho do xong roi cham
        return
    HIEUQUA_STATE.write_text(json.dumps({"last_week": key}), encoding="utf-8")  # ghi truoc: khong gui 2 lan
    logger.info(f"Bang hieu qua kenh tuan {key}")
    send_html(admin, channel_score.report_html(hieuqua_rows()))


def hieuqua_command(m):
    """/hieuqua [profile] [so ngay]."""
    profile, days = None, channel_score.DAYS
    names = {p.casefold(): p for p in stats_report.report_profiles()}
    for w in m.text.split()[1:]:
        if w.isdigit():
            days = max(1, min(int(w), 60))
        elif w.casefold() in names:
            profile = names[w.casefold()]
        else:
            bot.reply_to(m, f"Không hiểu <b>{html.escape(w)}</b>. Dùng: <code>/hieuqua</code>, <code>/hieuqua Muse2"
                            f"</code>, <code>/hieuqua 14</code> (số ngày). Profile: "
                            f"{html.escape(', '.join(names.values()) or '(chưa có)')}", parse_mode="HTML")
            return
    rows = hieuqua_rows(profile, days)
    send_html(m.chat.id, channel_score.report_html(rows, days), topic_of(m))


# ---------- quet kenh hang ngay: kenh moi cua moi tai khoan + hieu qua tung kenh ----------
# 2026-11-19: moi ngay luc SCAN_HOUR (GMT+7), lan luot tung profile co kenh / tick Tu dong dang / da tung quet:
# check_accounts.py --no-fill (Trang, TikTok, kenh YouTube tai khoan quan ly -> fb_pages_ / tt_account_ / yt_channels_
# <profile>.json: Bang dang bai thay kenh moi de chon) roi stats.py --all-known (so lieu MOI kenh, ca kenh chua co trong
# bang -> tab "Hieu qua kenh" cua Bang dang bai). Bao chu kenh moi tim thay. Bot tat dung gio: bat lai trong
# SCAN_GRACE_HOURS gio van quet bu.
SCAN_HOUR = 5
SCAN_GRACE_HOURS = 6
SCAN_STATE = SOCIAL_DIR / "data" / "channel_scan.json"
SCAN_CHECK_TIMEOUT = 20 * 60
SCAN_STATS_TIMEOUT = 40 * 60


def scan_known(profile):
    """{"Trang <ten>", "TikTok @x", "YouTube @y"} tai khoan profile quan ly theo lan quet gan nhat."""
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in profile)
    data = SOCIAL_DIR / "data"

    def read(name):
        try:
            return json.loads((data / f"{name}_{safe}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    out = set()
    for p in read("fb_pages") or []:
        if isinstance(p, dict) and p.get("asset_id"):
            out.add(f"Trang {p.get('name') or p['asset_id']}")
    tt = read("tt_account") or {}
    if isinstance(tt, dict) and tt.get("account"):
        out.add(f"TikTok @{str(tt['account']).lstrip('@')}")
    yt = read("yt_channels") or {}
    for c in (yt.get("channels") or []) if isinstance(yt, dict) else []:
        if isinstance(c, dict) and c.get("handle"):
            out.add(f"YouTube @{c['handle']}")
    return out


def scan_profiles():
    """Profile can quet: co trong Bang dang bai, tick Tu dong dang, hoac da tung quet duoc kenh."""
    profiles, _ = post_routes.load(post_routes.MAP_FILE)
    flags = auto_post_flags_all() or {}
    names = set(profiles) | {p for p, f in flags.items() if any(f)}
    names |= {p for p in flags if scan_known(p)}
    live = muse_sync.fox_profiles()
    names -= fox_switched_off()
    return sorted(n for n in names if not live or n in live)


def scan_wait_free(profile, minutes=20):
    deadline = time.time() + minutes * 60
    while profile.casefold() in (social_busy_profiles() or set()):
        if time.time() >= deadline:
            return False
        time.sleep(30)
    return True


def channel_scan_run(chat_id=None):
    """1 dot quet: tung profile check_accounts --no-fill roi stats --all-known; bao kenh moi."""
    with stats_lock:
        lines, failed = [], []
        for profile in scan_profiles():
            before = scan_known(profile)
            if not scan_wait_free(profile):
                failed.append(f"{profile}: bận đăng bài suốt 20 phút")
                continue
            code, out = social_run(["check_accounts.py", "--profile", profile, "--no-fill"], SCAN_CHECK_TIMEOUT)
            if code != 0:
                failed.append(f"{profile}: quét tài khoản lỗi ({last_log_line(out) or code})")
            new = sorted(scan_known(profile) - before)
            if new:
                lines.append(f"• <b>{html.escape(profile)}</b>: " + html.escape(", ".join(new)))
            if not scan_wait_free(profile):
                failed.append(f"{profile}: bận, chưa đo số liệu")
                continue
            code, out = social_run(["stats.py", "--profile", profile, "--all-known"], SCAN_STATS_TIMEOUT)
            if code not in (0,):
                failed.append(f"{profile}: đo số liệu lỗi ({last_log_line(out) or code})")
            logger.info(f"Quet kenh hang ngay {profile}: kenh moi {new}, stats ma {code}")
    text = ("📡 <b>Quét kênh hằng ngày</b> xong. Số liệu từng kênh: Bảng đăng bài → tab Hiệu quả kênh.\n"
            + ("Kênh mới tìm thấy (chọn được trong Bảng đăng bài):\n" + "\n".join(lines) if lines else
               "Không có kênh mới.")
            + ("\n⚠️ " + "\n⚠️ ".join(html.escape(f) for f in failed) if failed else ""))
    target = chat_id or admin_id()
    if target:
        try:
            send_html(target, text)
        except Exception as e:
            logger.warning(f"Quet kenh hang ngay: khong bao duoc: {e}")


def channel_scan_loop():
    while True:
        time.sleep(120)
        try:
            if not admin_id():
                continue
            now = datetime.now(STATS_TZ)
            slot = now.replace(hour=SCAN_HOUR, minute=0, second=0, microsecond=0)
            day = slot.strftime("%Y-%m-%d")
            try:
                last = json.loads(SCAN_STATE.read_text(encoding="utf-8")).get("last_day", "")
            except (OSError, ValueError):
                last = ""
            if slot <= now < slot + timedelta(hours=SCAN_GRACE_HOURS) and day > last:
                SCAN_STATE.parent.mkdir(parents=True, exist_ok=True)
                SCAN_STATE.write_text(json.dumps({"last_day": day}), encoding="utf-8")  # ghi truoc: khong chay 2 lan
                logger.info(f"Quet kenh hang ngay {day}: bat dau")
                channel_scan_run()
        except Exception:
            logger.exception("Quet kenh hang ngay: loi vong lap")


def thongke_command(m):
    arg = m.text.partition(" ")[2].strip()
    profiles = stats_report.report_profiles()
    if arg:
        pick = [p for p in profiles if p.casefold() == arg.casefold()]
        if not pick:
            bot.reply_to(m, f"Không thấy profile <b>{html.escape(arg)}</b> có kênh trong bản đồ đăng bài. Có: "
                            f"{html.escape(', '.join(profiles) or '(chưa có)')}", parse_mode="HTML")
            return
        profiles = pick
    if not profiles:
        bot.reply_to(m, "Chưa profile nào có kênh trong bản đồ đăng bài (post_map).")
        return
    bot.reply_to(m, f"⏳ Đang thu số liệu {len(profiles)} profile (~1 phút / profile): "
                    f"{', '.join(profiles)}. Báo cáo tự động gửi lúc {' và '.join(f'{h}h' for h in STATS_HOURS)}.")
    spawn(stats_run, m.chat.id, profiles, datetime.now(STATS_TZ).strftime("%H:%M %d/%m"), topic_of(m))


# ---------- bot ----------

# Moi lenh cua bot: (lenh, mo ta trong menu "/" cua Telegram, noi dung: "private" / "group" / "both").
# Bot tu khai bao voi Telegram luc khoi dong (set_commands) -> khong can /setcommands o BotFather.
# ---------- nguoi dung: yeu cau tao / sua anh, video, long tieng qua chat rieng (khach.py) ----------
# Yeu cau (state doi nhan viec "requests"): {"R5": {id, user, name, tier, spec, inputs, dur, brief, status (dang / xong /
# loi / huy), tasks [T..], cost, day, delivered [file], msgs [id tin ket qua gui khach], fixes [loi sua]}}.
KH_DATA = "kh:"  # + "ok:<phieu>" / "no:<phieu>" (chot / huy phieu), "pro:<so ngay>" (mua goi), "fix:<R>" (yeu cau sua)
KH_ALBUM_WAIT = 2.5      # gom album / nhieu tin lien tiep cua 1 khach thanh 1 luot le tan
KH_LINK_MAX_BYTES = 1536 * 1024 * 1024
KH_REQ_KEEP = 400
KH_MSGS_KEEP = 40
khach_inbox = {}
khach_lock = threading.Lock()
khach_running = set()
KHACH_TASK_LABEL = {"hang": "trong hàng chờ", "duyet": "sắp bắt đầu", "cho": "sắp bắt đầu", "lam": "đang làm",
                    "bao": "đang kiểm tra chất lượng", "dat": "đạt", "bo": "đã dừng", "loi": "lỗi",
                    "can_xem": "chưa đạt"}


def khach_team():
    tid = khach.config()["team"]
    return tid if tid in muse_team.team_ids() else muse_team.default_team()


def khach_here():
    """Doi dang xu ly la doi nhan viec cua nguoi dung (va dich vu dang bat)."""
    return bool(khach.config()["enabled"]) and muse_team.current_team() == khach_team()


KHACH_PAUSED_GAP = 6 * 3600
khach_paused_told = {}


def khach_paused_reply(m):
    """Dich vu nguoi dung tat (khach_config enabled false): nguoi nhan rieng cho bot (vd bam link trong caption kenh)
    nhan "tam dung" thay vi im lang / "bot rieng", toi da 1 lan / KHACH_PAUSED_GAP. True = da tra loi."""
    if khach.config()["enabled"] or not m.from_user:
        return False
    now = time.time()
    if now - khach_paused_told.get(m.from_user.id, 0) < KHACH_PAUSED_GAP:
        return True
    khach_paused_told[m.from_user.id] = now
    bot.send_message(m.chat.id, "Dịch vụ tạo ảnh / video đang tạm dừng để bảo trì, bạn quay lại sau nhé.")
    return True


def khach_ready():
    """Dang nhan yeu cau: bat trong khach_config.json + doi nhan viec o che do PM + da gan nhom."""
    if not khach.config()["enabled"]:
        return False
    with muse_team.in_team(khach_team()):
        return muse_team.config()["pm"] and bool(group_id())


def full_name(user):
    return " ".join(x for x in (getattr(user, "first_name", ""), getattr(user, "last_name", "")) if x).strip() \
        or (getattr(user, "username", "") or str(getattr(user, "id", "")))


def kh_send(uid, text, kb=None, html_mode=True, translate=True):
    """Gui tin cho khach. Khach Telegram khong phai tieng Viet: dich tin (va nhan nut) sang tieng Anh truoc khi gui
    (translate=False: tin da dung ngon ngu khach, vd tra loi cua le tan). Moi tin ghi nhat ky khach (khach_logs)."""
    try:
        if translate and khach.wants_en(khach.get_user(uid)):
            text = khach.to_en(text)
            for row in (kb.keyboard if kb else []):
                for b in row:
                    b.text = khach.to_en(b.text)[:64]
    except Exception:
        logger.exception(f"Khach {uid}: loi dich tin")
    try:
        msg = bot.send_message(uid, text[:4000], parse_mode="HTML" if html_mode else None, reply_markup=kb,
                               link_preview_options=types.LinkPreviewOptions(is_disabled=True))
    except Exception as e:
        logger.warning(f"Khach {uid}: khong gui duoc tin: {e}")
        khach.log_event(uid, "out", text, error=str(e)[:200])
        return None
    khach.log_event(uid, "out", text, buttons=[b.text for row in (kb.keyboard if kb else []) for b in row] or None)
    return msg


def khach_on_message(m):
    """Tin chat rieng (khong phai lenh): gom album roi chay 1 luot le tan trong luong rieng."""
    uid = m.from_user.id
    if not khach_ready():
        bot.reply_to(m, "Dịch vụ đang tạm dừng, bạn quay lại sau nhé.")
        return
    with khach_lock:
        khach_inbox.setdefault(uid, []).append(m)
        if uid in khach_running:
            return
        khach_running.add(uid)
    spawn(khach_worker, uid, team=khach_team())


def khach_worker(uid):
    time.sleep(KH_ALBUM_WAIT)
    while True:
        with khach_lock:
            batch = khach_inbox.pop(uid, [])
            if not batch:
                khach_running.discard(uid)
                return
        try:
            khach_turn(uid, batch)
        except Exception as e:
            logger.exception(f"Khach {uid}: loi xu ly tin")
            kh_send(uid, f"⚠️ Bot gặp lỗi khi xử lý tin của bạn ({html.escape(type(e).__name__)}). Thử lại sau ít phút nhé.")


def khach_tier(uid, rec=None):
    return khach.tier(rec or khach.get_user(uid), uid == admin_id())


def khach_result_req(uid, msg_id):
    """Yeu cau co tin ket qua msg_id (khach tra loi vao ket qua de sua)."""
    for r in (load_state().get("requests") or {}).values():
        if r["user"] == uid and msg_id in (r.get("msgs") or []):
            return r["id"]
    return ""


def khach_turn(uid, batch):
    first = batch[0]
    rec = khach.touch(uid, full_name(first.from_user), first.from_user.username or "",
                      lang=first.from_user.language_code or "")
    for m in batch:  # nhat ky: chu + loai tep khach gui
        khach.log_event(uid, "in", m.text or m.caption or "", type=m.content_type,
                        reply_to=getattr(getattr(m, "reply_to_message", None), "message_id", None))
    if rec.get("banned"):
        return
    tier = khach_tier(uid, rec)
    text = "\n".join((m.text or m.caption or "").strip() for m in batch if (m.text or m.caption)).strip()
    folder = UPLOAD_DIR / "khach" / str(uid)
    new_files, errors = [], []
    for m in batch:
        if m.content_type not in ("photo", "video", "document", "animation"):
            continue
        try:
            path = download(m, folder)
            if path:
                new_files.append(path)
        except Exception as e:
            errors.append(str(e))
    if errors:
        kh_send(uid, "⚠️ Không tải được tệp: " + html.escape("; ".join(errors)[:500])
                + "\nTệp trên 20 MB: gửi link YouTube / TikTok / Facebook / Google Drive công khai.")
    reply = next((m.reply_to_message for m in batch if getattr(m, "reply_to_message", None)), None)
    rid = (khach_result_req(uid, reply.message_id) if reply else "") or rec.get("fixing") or ""
    if rid:
        khach_revise(uid, rid, text, new_files, tier)
        return
    infos = [khach_file_info(p) for p in new_files]
    if infos:
        def add(r):
            r["files"] = (r.get("files") or []) + infos
            del r["files"][:-khach.FILES_KEEP]
            return dict(r)
        rec = khach.update_user(uid, add)
    if not text and not infos:
        return
    # lenh co dinh (/anh, /suaanh, /video, /longtieng...) hoac dang o che do menu: dung phieu ngay, khong qua OpenAI
    cmd = re.match(r"^/(\w+)(?:@\w+)?(?:\s+(.*))?$", text, re.DOTALL)
    if cmd and cmd.group(1).lower() in khach.QUICK:
        lead = KH_QUICK_LEAD.get(cmd.group(1).lower(), "")  # /phude, /vietsub: giu "phu de" de doc dung che do
        khach_quick_turn(uid, rec, tier, khach.QUICK[cmd.group(1).lower()],
                         " ".join(x for x in (lead, cmd.group(2) or "") if x), infos)
        return
    if rec.get("quick") and not cmd and time.time() - (rec.get("quick_at") or 0) < KH_QUICK_SECONDS:
        khach_quick_turn(uid, rec, tier, rec["quick"], " ".join(x for x in (rec.get("quick_text"), text) if x), infos)
        return
    if not khach.config()["desk"]:
        kh_send(uid, khach.GUIDE, khach_menu_keyboard())
        return
    note = ("\n[Người dùng vừa gửi: " + "; ".join(f"{i['name']} — {i['facts']}" for i in infos)
            + "]") if infos else ""
    vids = [i for i in infos if i["kind"] == "video"]
    if vids and not text.strip():  # gui video khong kem chu: hoi khach muon lam gi (nut), chua goi le tan
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(*[types.InlineKeyboardButton(label, callback_data=f"{KH_DATA}vid:{key}")
                 for key, (label, _) in khach.VIDEO_CHOICES.items()])
        dur = vids[-1].get("dur") or 0
        kh_send(uid, f"🎞 Đã nhận video{f' ({khach.clock(dur)})' if dur else ''}. Bạn muốn làm gì với video này? Bấm "
                     "nút bên dưới, hoặc nhắn mô tả điều bạn muốn.", kb)
        return
    khach_desk_turn(uid, rec, tier, (text + note).strip())


KH_QUICK_SECONDS = 1800  # che do lenh (menu / lenh thieu tep) giu toi da 30 phut


def khach_menu_keyboard():
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton("🖼 Tạo ảnh", callback_data=f"{KH_DATA}menu:anh"),
           types.InlineKeyboardButton("🪄 Sửa ảnh", callback_data=f"{KH_DATA}menu:suaanh"),
           types.InlineKeyboardButton("🎬 Tạo video", callback_data=f"{KH_DATA}menu:video"),
           types.InlineKeyboardButton("🎙 Lồng tiếng / phụ đề", callback_data=f"{KH_DATA}menu:longtieng"),
           types.InlineKeyboardButton("✨ Sửa / làm đẹp video", callback_data=f"{KH_DATA}menu:suavideo"))
    kb.add(types.InlineKeyboardButton("📖 Hướng dẫn", callback_data=f"{KH_DATA}guide:"),
           types.InlineKeyboardButton("⭐ Gói Pro", callback_data=f"{KH_DATA}menu:pro"))
    return kb


def khach_welcome_keyboard(need_join=False):
    kb = khach_menu_keyboard()
    if need_join:
        for row in khach_join_keyboard().keyboard:
            kb.row(*row)
    return kb


KH_QUICK_LEAD = {"phude": "phụ đề", "vietsub": "phụ đề tiếng Việt"}


def khach_file_info(path):
    """Tep khach gui -> ban ghi trong rec["files"]: loai, ten, thoi luong + thong so bot tu doc (file_facts). Le tan
    (OpenAI) chi nhan cac thong so chu nay, KHONG nhan tep."""
    kind = khach.file_kind(path)
    dur = (khach.video_info(path) or {}).get("duration") or 0 if kind == "video" else 0
    return {"path": str(path), "kind": {"image": "ảnh", "video": "video"}.get(kind, "tệp"), "name": Path(path).name,
            "dur": dur, "facts": khach.file_facts(path, kind)}


def khach_video_choice(uid, key):
    """Nut chon viec cho video khach vua gui (khong kem chu): gui le tan cau tuong ung + khung hinh video do."""
    rec = khach.get_user(uid)
    vids = [f for f in rec.get("files") or [] if f["kind"] == "video" and Path(f["path"]).is_file()]
    if not vids or key not in khach.VIDEO_CHOICES:
        kh_send(uid, "Bot không còn giữ video này (quá hạn hoặc đã dùng). Bạn gửi lại video nhé.")
        return
    v = vids[-1]
    line = khach.VIDEO_CHOICES[key][1] + f"\n[Video: {v['name']} — {v.get('facts') or khach.file_facts(v['path'])}]"
    khach_desk_turn(uid, rec, khach_tier(uid, rec), line)


def khach_quick_turn(uid, rec, tier, kind, text, infos):
    """Lenh co dinh -> phieu yeu cau (khong goi OpenAI). Thieu thong tin / tep thi hoi lai va giu che do lenh do de
    tin sau (vd anh can sua) noi tiep."""
    spec, why = khach.quick_spec(kind, text, tier)
    files = [f for f in rec.get("files") or [] if Path(f["path"]).is_file()]
    # tep gui o luot truoc cua cung che do lenh (vd anh gui khong chu thich -> bot hoi mo ta) van tinh la tep moi
    new = {i["path"] for i in infos} | set(rec.get("quick_files") or [])
    want = "ảnh" if kind in ("suaanh", "video", "anh") else "video"
    picked = [n for n, f in enumerate(files, 1) if f["kind"] == want and f["path"] in new]
    if not picked and kind in ("suaanh", "longtieng", "suavideo"):  # tep gui truoc do (chua chot)
        picked = [n for n, f in enumerate(files, 1) if f["kind"] == want][-(4 if want == "ảnh" else 1):]
    if kind == "anh":
        picked = picked[:4]  # anh tham khao (neu gui kem)
    if not why and kind == "suaanh" and not picked:
        why = "Gửi ảnh cần sửa (kèm chú thích là điều cần sửa) nhé."
    if not why and kind in khach.EDIT_VIDEO_KINDS and not picked and not spec["link"]:
        why = "Gửi video cần xử lý (dưới 20 MB) hoặc link video nhé."
    if not why and kind in khach.EDIT_VIDEO_KINDS and picked:  # kiem tra thoi luong ngay, khong doi bam Chot
        why = khach.check(rec, tier, spec, files[picked[-1] - 1].get("dur") or 0)
    if why:  # giu che do de tin sau bo sung
        held = [files[n - 1]["path"] for n in picked]
        khach.update_user(uid, lambda r: r.update(quick=kind, quick_text=text[:1000], quick_at=time.time(),
                                                  quick_files=held[-10:]))
        kh_send(uid, f"ℹ️ {html.escape(why)}" + (f"\n(Bot đã giữ {len(held)} {want} bạn vừa gửi.)" if held else ""))
        return
    spec["dung_tep"] = picked
    did = os.urandom(4).hex()

    def keep(r):
        r.update(quick="", quick_text="", quick_files=[], draft={"id": did, "spec": spec, "at": time.time()})
        r["hist"] = ((r.get("hist") or []) + [{"role": "user", "content": f"/{kind} {text}".strip()},
                     {"role": "assistant", "content": f"(Đã gửi phiếu yêu cầu: {khach.spec_lines(spec)[0]} — chờ "
                                                      f"người dùng bấm Chốt.)"}])[-khach.config()["history"]:]
        return dict(r)
    rec = khach.update_user(uid, keep)
    khach_send_card(uid, did, spec, rec)


def khach_desk_turn(uid, rec, tier, user_line):
    """1 luot le tan: gui tin (CHI CHU, khong tep) cho le tan, tra loi khach, gui phieu neu le tan chot."""
    typing = threading.Event()

    def keep_typing():  # le tan tra loi mat 10-30 giay; "dang go" cua Telegram tat sau ~5 giay
        while not typing.is_set():
            try:
                bot.send_chat_action(uid, "typing")
            except Exception:
                pass
            typing.wait(4.5)
    threading.Thread(target=keep_typing, daemon=True).start()
    try:
        out = khach.desk(rec, tier, user_line, reqs=khach_reqs_brief(uid))
    except Exception as e:
        logger.warning(f"Khach {uid}: le tan loi: {type(e).__name__}: {e}")
        kh_send(uid, "⚠️ Lễ tân đang bận, bạn nhắn lại sau ít phút nhé.")
        return
    finally:
        typing.set()
    spec = khach.normalize(out["draft"], tier) if out["draft"] else None
    did = os.urandom(4).hex()
    said = out["text"] or ("" if spec else "Bạn mô tả thêm giúp mình nhé?")

    def keep(r):
        hist = (r.get("hist") or []) + [{"role": "user", "content": user_line}]
        answer = said + (f"\n(Đã gửi phiếu yêu cầu: {khach.spec_lines(spec)[0]} — chờ người dùng bấm Chốt.)"
                         if spec else "")
        hist.append({"role": "assistant", "content": answer.strip()})
        r["hist"] = hist[-khach.config()["history"]:]
        if spec:
            r["draft"] = {"id": did, "spec": spec, "at": time.time()}
        return dict(r)
    rec = khach.update_user(uid, keep)
    if said:
        kh_send(uid, said, html_mode=False, translate=False)  # le tan da tra loi dung ngon ngu khach
    if spec:
        khach_send_card(uid, did, spec, rec)


def khach_pick_files(rec, spec):
    """Tep khach dang giu dung cho phieu: theo dung_tep (so thu tu), khong ghi thi theo loai viec."""
    files = [f for f in rec.get("files") or [] if Path(f["path"]).is_file()]
    picked = [files[i - 1] for i in spec.get("dung_tep") or [] if 0 < i <= len(files)]
    if picked:
        return picked
    if spec["loai"] == "suaanh":
        return [f for f in files if f["kind"] == "ảnh"][-4:]
    if spec["loai"] in khach.EDIT_VIDEO_KINDS:
        return [f for f in files if f["kind"] == "video"][-1:]
    return []


def khach_send_card(uid, did, spec, rec):
    files = khach_pick_files(rec, spec)
    dur = next((f.get("dur") or 0 for f in files if f["kind"] == "video"), 0)
    lines = khach.spec_lines(spec, [f["path"] for f in files], dur)
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("✅ Chốt", callback_data=f"{KH_DATA}ok:{did}"),
           types.InlineKeyboardButton("❌ Huỷ", callback_data=f"{KH_DATA}no:{did}"))
    kh_send(uid, "🧾 <b>Phiếu yêu cầu</b>\n" + "\n".join(html.escape(x) for x in lines)
            + (f"\n\n{html.escape(spec['tom_tat'])}" if spec["tom_tat"] else "")
            + f"\n\n<i>Mô tả cho đội làm:</i> {html.escape(muse_team.short(spec['mo_ta'], 700))}"
            + "\n\nBấm <b>✅ Chốt</b> để gửi đội làm, hoặc nhắn tiếp để sửa phiếu.", kb)


def khach_open_count(uid):
    return sum(1 for r in (load_state().get("requests") or {}).values()
               if r["user"] == uid and r["status"] in khach.OPEN_REQ)


khach_confirming = set()  # khach dang chot phieu (chong bam Chot 2 lan tao 2 yeu cau)
khach_join_ok = {}  # uid -> luc kiem tra thay da tham gia nhom (giu KH_JOIN_CACHE giay)
KH_JOIN_CACHE = 600


def chat_link(chat):
    """'@khovideosvn' / 'https://t.me/khovideosvn' -> 'https://t.me/khovideosvn' ("" neu khong co ten cong khai)."""
    name = re.sub(r"^(?:https?://)?t\.me/", "", (chat or "").strip()).lstrip("@")
    return f"https://t.me/{name}" if re.fullmatch(r"\w{4,64}", name or "") else ""


def chat_ref(chat):
    """Ten / link nhom -> tham so chat cho Bot API ('@ten' hoac id so)."""
    chat = (chat or "").strip()
    if re.fullmatch(r"-?\d+", chat):
        return int(chat)
    name = re.sub(r"^(?:https?://)?t\.me/", "", chat).lstrip("@")
    return f"@{name}" if name else ""


def khach_joined(uid, cfg=None):
    """Khach da tham gia nhom bat buoc (join_chat). Khong cai / bot khong kiem tra duoc -> coi nhu da tham gia."""
    chat = chat_ref((cfg or khach.config())["join_chat"])
    if not chat or time.time() - khach_join_ok.get(uid, 0) < KH_JOIN_CACHE:
        return True
    try:
        m = bot.get_chat_member(chat, uid)
    except ApiTelegramException as e:
        if "user not found" in str(e).lower() or "participant" in str(e).lower():
            return False
        logger.warning(f"Khong kiem tra duoc {uid} trong {chat}: {e}")
        return True
    ok = m.status in ("member", "administrator", "creator") or (m.status == "restricted"
                                                                 and getattr(m, "is_member", False))
    if ok:
        khach_join_ok[uid] = time.time()
    return ok


def khach_join_keyboard(cfg=None):
    link = chat_link((cfg or khach.config())["join_chat"])
    kb = types.InlineKeyboardMarkup()
    if link:
        kb.add(types.InlineKeyboardButton("👥 Tham gia nhóm", url=link))
    return kb


def khach_confirm_once(uid, did, card_id):
    try:
        if khach_confirm(uid, did):
            try:
                bot.edit_message_reply_markup(uid, card_id, reply_markup=None)
            except Exception:
                pass
    except Exception as e:
        logger.exception(f"Khach {uid}: loi chot phieu")
        kh_send(uid, f"⚠️ Bot gặp lỗi khi gửi yêu cầu ({html.escape(type(e).__name__)}). Bấm Chốt lại sau ít phút nhé.")
    finally:
        with khach_lock:
            khach_confirming.discard(uid)


def khach_confirm(uid, did):
    """Khach bam Chot: kiem tra han muc + noi dung, tao yeu cau R<n> + viec vao hang cho. True = da tao."""
    rec = khach.get_user(uid)
    draft = rec.get("draft") or {}
    if draft.get("id") != did:
        kh_send(uid, "Phiếu này đã cũ hoặc đã gửi rồi. Gõ /yc để xem các yêu cầu.")
        return
    tier, spec, cfg = khach_tier(uid, rec), draft["spec"], khach.config()
    limit = khach.open_limit(tier, cfg)
    if khach_open_count(uid) >= limit:
        kh_send(uid, f"Bạn đang có {limit} yêu cầu chưa xong (gói {khach.TIER_LABEL[tier]} làm tối đa {limit} yêu "
                     f"cầu cùng lúc). Đợi xong rồi bấm Chốt lại nhé — /yc để xem tiến độ.")
        return
    trial = cfg.get("trial_without_join", True) and not rec.get("trial_used")  # lan dau: dung thu, chua can vao nhom
    if tier == "free" and not trial and not khach_joined(uid, cfg):
        kh_send(uid, "Bạn đã dùng thử lượt đầu. Từ lượt sau, gói Free cần tham gia nhóm trước khi gửi yêu cầu. Tham "
                     "gia xong bấm <b>✅ Chốt</b> lại nhé.", khach_join_keyboard(cfg))
        return
    files = khach_pick_files(rec, spec)
    images = [f["path"] for f in files if f["kind"] == "ảnh"]
    videos = [f["path"] for f in files if f["kind"] == "video"]
    kind, dur, info = spec["loai"], 0, {}
    if kind == "suaanh" and not images:
        kh_send(uid, "Sửa ảnh cần ảnh gốc: bạn gửi ảnh rồi bấm Chốt lại nhé.")
        return
    if kind in ("video", "anh") and not files and khach.mentions_refs(f"{spec['mo_ta']}\n{spec['tom_tat']}"):
        # R5 2026-11-21: mo ta "moi anh tham chieu la 1 canh" nhung phieu khong co anh -> doi lam 4 vong roi bo.
        # Giu che do lenh + mo ta: anh gui tiep se vao phieu moi.
        khach.update_user(uid, lambda r: r.update(quick=kind, quick_text=khach_spec_text(spec), quick_at=time.time(),
                                                  quick_files=[]))
        kh_send(uid, "📎 Mô tả có nhắc tới <b>ảnh tham chiếu</b> nhưng bot chưa nhận được ảnh nào cho phiếu này. Bạn "
                     "gửi ảnh (gửi cùng lúc), bot sẽ gửi lại phiếu kèm ảnh để bấm ✅ Chốt.")
        return
    if kind in khach.EDIT_VIDEO_KINDS:  # long tieng / phu de / sua video: gui chinh video do cho Muse
        if not videos and spec["link"]:
            kh_send(uid, "⏳ Đang tải video từ link...")
            cap = cfg["free"]["longtieng_max_sec"] if tier == "free" else cfg["pro"]["longtieng_max_sec"]
            try:
                videos = [str(khach.fetch_link(spec["link"], UPLOAD_DIR / "khach" / str(uid) / f"link_{did}",
                                               KH_LINK_MAX_BYTES, cap + 5 if tier != "admin" else 4 * 3600))]
            except ValueError as e:
                kh_send(uid, f"⚠️ Không tải được video từ link: {html.escape(str(e))}")
                return
        if not videos:
            kh_send(uid, f"{khach.KINDS[kind]} cần video gốc: gửi file (dưới 20 MB) hoặc link video rồi bấm Chốt lại.")
            return
        info = khach.video_info(videos[0])
        dur = info.get("duration") or 0
        inputs = videos[:1]
    elif kind == "anh":
        inputs = images[:4]  # anh tham khao (neu khach chon)
    elif kind == "video" and videos and not images:
        # video tuong tu video mau: gui chinh video mau + anh ghep khung hinh cua no (Muse xem nhanh noi dung)
        sheet = khach.video_sheet(videos[0])  # chi gui Muse (doi lam), KHONG gui OpenAI
        inputs = videos[:1] + ([sheet] if sheet else [])
        spec = dict(spec, tham_chieu="video")
    else:
        inputs = images[:4]
    why = khach.check(rec, tier, spec, dur, cfg)
    if why:
        kh_send(uid, f"⛔ {html.escape(why)}")
        return
    flagged, cats = khach.moderate(f"{spec['mo_ta']}\n{spec['tom_tat']}", cfg)  # chi chu, khong gui anh
    if flagged:
        kh_send(uid, "⛔ Yêu cầu có nội dung dịch vụ không hỗ trợ, bot không gửi đội làm. Bạn đổi mô tả / ảnh khác nhé.")
        general_send(f"🚫 Chặn yêu cầu của {html.escape(rec.get('name') or str(uid))} (<code>{uid}</code>): "
                     f"{html.escape(', '.join(cats))} — {html.escape(muse_team.short(spec['mo_ta'], 300))}")
        return
    rid, tids, pos = khach_create(uid, rec, tier, spec, inputs, dur, info)
    cost = khach.cost_of(spec, dur) if tier != "admin" else {}
    day = khach.charge(uid, cost) if cost else ""
    update_state(lambda s: s["requests"][rid].update(cost=cost, day=day))

    def clear(r):
        r.update(draft=None, files=[], hist=[], fixing="", trial_used=True)  # da dung luot dau (khong can vao nhom)
    khach.update_user(uid, clear)
    kh_send(uid, f"✅ Đã nhận yêu cầu <b>{rid}</b>: {html.escape(khach.spec_lines(spec, inputs, dur)[0])}.\n"
                 + (f"Đang xếp hàng (thứ {pos}). " if pos > 1 else "")
                 + "Bot gửi kết quả ngay khi xong. Gõ /yc để xem tiến độ.")
    general_send(f"🧾 <b>{rid}</b> — {html.escape(rec.get('name') or str(uid))} ({khach.TIER_LABEL[tier]}): "
                 f"{html.escape(khach.spec_lines(spec, inputs, dur)[0])} → {', '.join(tids)}")
    return True


def khach_create(uid, rec, tier, spec, inputs, dur, info, revise_of=None, fix_text=""):
    """Tao yeu cau R<n> (hoac them viec sua vao yeu cau revise_of) + viec vao hang cho. Tep goc chuyen vao
    <thu muc doi>/khach/<R>/. Tra ve (ma yeu cau, [ma viec], vi tri trong hang cho)."""
    def alloc(state):
        if revise_of:
            return revise_of
        state["req_seq"] = state.get("req_seq", 0) + 1
        return f"R{state['req_seq']}"
    rid = update_state(alloc)
    folder = team_dir() / "khach" / rid
    folder.mkdir(parents=True, exist_ok=True)
    moved = []
    for src in inputs:
        dest = folder / Path(src).name
        n = 1
        while dest.exists():
            n += 1
            dest = folder / f"{Path(src).stem}_{n}{Path(src).suffix}"
        try:
            # tep khach vua gui (thu muc cho cua khach): chuyen; ket qua da giao / tep goc cu (sua): chep, giu ban cu
            if Path(src).resolve().is_relative_to((UPLOAD_DIR / "khach" / str(uid)).resolve()):
                shutil.move(src, dest)
            else:
                shutil.copy2(src, dest)
            moved.append(str(dest))
        except OSError as e:
            logger.warning(f"Khach: khong chep duoc {src} -> {dest}: {e}")
    now, prio = time.time(), khach.PRIO[tier]

    def make(state):
        reqs = state.setdefault("requests", {})
        tasks = state.setdefault("tasks", {})
        req = reqs.get(rid) or {"id": rid, "user": uid, "name": rec.get("name") or "", "tier": tier, "spec": spec,
                                "inputs": moved, "dur": dur, "brief": khach.brief(rid, spec, moved, dur),
                                "status": "dang", "tasks": [], "created": now, "cost": {}, "day": "",
                                "delivered": [], "msgs": [], "fixes": [], "target": khach.target_of(spec, info)}
        task_spec = dict(spec)
        if revise_of:
            req["fixes"] = (req.get("fixes") or []) + [fix_text]
            text = khach.revise_brief(req, fix_text)
            if spec["loai"] in ("anh", "suaanh"):
                task_spec["loai"] = "suaanh"
        else:
            text = req["brief"]
        parts = spec["so_tap"] if spec["loai"] == "video" and not revise_of else 1
        state["task_seq"] = state.get("task_seq", 0) + 1
        slot = "longtieng" if task_spec["loai"] in khach.EDIT_VIDEO_KINDS else task_spec["loai"]  # sua video: cho xu ly video
        t = muse_team.new_task(tasks, state["task_seq"], "", text, parts, False, "", kind=slot,
                               req=rid, prio=prio, target=req.get("target"))
        t.update(spec=task_spec, inputs=moved)
        req["tasks"].append(t["id"])
        req.update(status="dang", updated=now)
        reqs[rid] = req
        for old in sorted(reqs.values(), key=lambda r: r.get("updated", 0))[:max(0, len(reqs) - KH_REQ_KEEP)]:
            if old["status"] not in khach.OPEN_REQ:
                reqs.pop(old["id"], None)
        pos = 1 + sum(1 for x in muse_team.backlog(tasks) if x["id"] != t["id"]
                      and (x.get("prio", 0), x.get("created", 0)) <= (prio, t["created"]))
        return [t["id"]], pos
    tids, pos = update_state(make)
    return rid, tids, pos


def khach_refs(task, kind):
    """Tep kem khi gui viec nguoi dung cho Muse: tep goc khi giao / lam tiep; anh goc khi lam lai."""
    files = [f for f in task.get("inputs") or [] if Path(f).is_file()]
    if kind == "lamlai":
        files = [f for f in files if khach.file_kind(f) == "image"]
    elif kind not in ("giao", "tiep"):
        files = []
    files = files[:muse_team.REF_MAX_FILES]
    text = (f"Tệp gốc của người dùng bot đính kèm ({len(files)}): {', '.join(Path(f).name for f in files)}"
            if files else "")
    return {"text": text, "files": files, "ids": [task.get("req", "")] if files else [], "scripts": {}, "target": {}}


KH_SENDING_MAX_SECONDS = 1800        # dau "dang gui" ket qua (requests[rid]["sending"]) het han sau chung nay giay
KH_SEND_TRIES = 3                    # moi lan gui anh / video cho khach: thu ngay bay nhieu lan
KH_SEND_BACKOFF = (5, 20)            # giay cho giua cac lan thu ngay
KH_RESEND_MINUTES = (2, 5, 15, 30, 60, 120, 240)  # van loi: khach_tick gui lai sau chung nay phut, het thi bo + bao chu


class KhachSendError(Exception):
    def __init__(self, msg, permanent=False, code=None):
        super().__init__(msg)
        self.permanent = permanent  # gui lai cung vo ich (400 / 403)
        self.code = code


def kh_permanent(e):
    """Loi Telegram gui lai cung vo ich: khach chan bot / xoa tai khoan (403), yeu cau sai (400)."""
    return isinstance(e, ApiTelegramException) and e.error_code in (400, 403)


def kh_try(what, fn):
    """Goi fn() toi KH_SEND_TRIES lan (mang chap chon / Telegram 429 / 5xx). Het luot -> KhachSendError."""
    last = None
    for attempt in range(KH_SEND_TRIES):
        if attempt:
            wait = KH_SEND_BACKOFF[min(attempt - 1, len(KH_SEND_BACKOFF) - 1)]
            if isinstance(last, ApiTelegramException) and last.error_code == 429:
                wait = max(wait, int((last.result_json or {}).get("parameters", {}).get("retry_after") or 0) + 1)
            time.sleep(wait)
        try:
            return fn()
        except Exception as e:
            last = e
            if kh_permanent(e):
                break
            logger.warning(f"{what}: lan {attempt + 1}/{KH_SEND_TRIES} loi: {e}")
    raise KhachSendError(f"{what}: {last}", permanent=kh_permanent(last), code=getattr(last, "error_code", None))


def kh_send_file(uid, path, kind, caption=None):
    """Gui 1 file cho khach (mo lai file moi lan thu). Tra message."""
    def go():
        with open(path, "rb") as h:
            if kind == "video":
                return bot.send_video(uid, h, supports_streaming=True, timeout=MEDIA_UPLOAD_TIMEOUT, caption=caption)
            if kind == "photo":
                return bot.send_photo(uid, h, timeout=MEDIA_UPLOAD_TIMEOUT)
            return bot.send_document(uid, h, timeout=MEDIA_UPLOAD_TIMEOUT)
    msg = kh_try(f"gui {Path(path).name}", go)
    khach.log_event(uid, "file", Path(path).name, media=kind, caption=caption)
    return msg


kh_sending_now = set()  # yeu cau dang co luong gui ket qua TRONG tien trinh nay (mat khi bot khoi dong lai)


def khach_deliver(tid, rid, files, label="", drop=True, resend_id="", score="", interim=False):
    kh_sending_now.add(rid)
    try:
        return _khach_deliver(tid, rid, files, label, drop, resend_id, score, interim)
    finally:
        kh_sending_now.discard(rid)


kh_nudged_at = [0.0]


def khach_nudge_idle(state, now):
    """Khach vao bot (/start) >= 2 gio ma chua dat yeu cau nao: gui 1 tin goi y + menu (1 lan / khach)."""
    asked = {r["user"] for r in (state.get("requests") or {}).values()}
    for uid, rec in khach.users().items():
        if not isinstance(rec, dict) or not str(uid).isdigit() or int(uid) == admin_id():
            continue
        if not khach.nudge_due(rec, int(uid) in asked, now):
            continue
        khach.update_user(int(uid), lambda r: r.update(nudged=now))
        if kh_send(int(uid), khach.NUDGE_TEXT, khach_menu_keyboard()):
            logger.info(f"Khach {uid}: nhac thu dich vu (vao {khach.fmt_time(rec.get('created') or 0)}, chua dat yeu cau)")


def khach_resume_sending(now):
    """Bot khoi dong lai giua luc gui ket qua (2026-11-20 R3: dat 10/10 roi bot restart, khach khong nhan duoc): yeu
    cau con dau "sending" ma khong luong nao dang gui -> gui lai file da dat chua giao cua cac viec "dat"."""
    for rid, r in list((load_state().get("requests") or {}).items()):
        if (r["status"] not in khach.OPEN_REQ or not r.get("sending") or rid in kh_sending_now
                or now - r["sending"] < 60):
            continue
        tasks = load_state().get("tasks") or {}
        given = set(r.get("delivered") or [])
        todo = [(t, [f for f in t.get("passed_files") or [] if f not in given and Path(f).is_file()])
                for t in (tasks.get(x) for x in r["tasks"]) if t and t["status"] == "dat"]
        todo = [(t, fs) for t, fs in todo if fs]
        if not todo:
            update_state(lambda s, rid=rid: s["requests"][rid].pop("sending", None))
            continue
        for t, fs in todo:
            logger.info(f"Khach {rid}: gui lai {len(fs)} tep ket qua {t['id']} bi ngat (bot khoi dong lai)")
            kh_sending_now.add(rid)
            spawn(functools.partial(khach_deliver, score=t.get("score") or ""), t["id"], rid, fs, "")


def _khach_deliver(tid, rid, files, label, drop, resend_id, score, interim):
    """Gui ket qua dat cua viec tid cho khach cua yeu cau rid (anh: album; video tren 50 MB: cat phan). Moi file thu
    KH_SEND_TRIES lan; van loi -> giu file, ghi r["resend"] de khach_tick gui lai sau (KH_RESEND_MINUTES).
    Video gui xong: ghi file_id Telegram (nut Publish / yeu cau sua dung lai) roi XOA file tren may (drop=False: tra
    danh sach de nguoi goi xoa sau khi da gui topic). resend_id: lan gui lai cua muc r["resend"] nay."""
    req = (load_state().get("requests") or {}).get(rid)
    if not req:
        return []
    uid, sent, ok_files = req["user"], [], []
    failed, dead = [], []  # chua gui duoc: gui lai sau / loi gui lai vo ich (400)
    gone = False           # khach chan bot (403): dung, khong gui lai
    files = [f for f in files if Path(f).is_file()]
    left = khach.revision_limit(khach_tier(uid)) - len(req.get("fixes") or [])
    tg_ids = {}  # video -> {"id", "size"} (chi video 1 phan: Telegram gui lai bang file_id)
    errors = []

    def fail(fs, e):
        nonlocal gone
        gone = gone or getattr(e, "code", None) == 403
        (dead if getattr(e, "permanent", False) else failed).extend(fs)
        errors.append(str(e)[:200])
        logger.warning(f"Khach {rid}: chua gui duoc {', '.join(Path(f).name for f in fs)} ({tid}): {e}")

    points = f"điểm chấm <b>{html.escape(score)}</b>" if "/10" in (score or "") else ""
    if files and not resend_id:
        if interim:
            head = (f"🕐 <b>Bản tạm {rid}</b>" + (f" — {html.escape(label)}" if label else "")
                    + (f" — {points}" if points else "") + ". Chưa đạt chuẩn, đội đang làm lại; bản tốt hơn bot gửi "
                    "ngay khi xong.")
        else:
            head = (f"✅ <b>Kết quả {rid}</b>" + (f" — {html.escape(label)}" if label else "")
                    + (f" — {points}" if points else ""))
        msg = kh_send(uid, head)
        sent += [msg.message_id] if msg else []
    images = [f for f in files if khach.file_kind(f) == "image"]
    for i in range(0, len(images), 10):
        chunk = images[i:i + 10]
        if gone:
            dead.extend(chunk)
            continue
        try:
            if len(chunk) == 1:
                sent.append(kh_send_file(uid, chunk[0], "photo").message_id)
            else:
                def album(chunk=chunk):
                    handles = [open(f, "rb") for f in chunk]
                    try:
                        return bot.send_media_group(uid, [types.InputMediaPhoto(h) for h in handles],
                                                    timeout=MEDIA_UPLOAD_TIMEOUT)
                    finally:
                        for h in handles:
                            h.close()
                sent += [x.message_id for x in kh_try(f"gui album {rid}", album)]
                khach.log_event(uid, "file", ", ".join(Path(f).name for f in chunk), media="album")
            ok_files += chunk
        except KhachSendError as e:
            if e.code == 403:
                fail(chunk, e)
                continue
            logger.info(f"Khach {rid}: gui anh loi ({e}), gui dang file")  # anh qua lon / sai dinh dang: gui file
            for f in chunk:
                try:
                    sent.append(kh_send_file(uid, f, "file").message_id)
                    ok_files.append(f)
                except KhachSendError as e2:
                    fail([f], e2)
    for f in [x for x in files if khach.file_kind(x) == "video"]:
        if gone:
            dead.append(f)
            continue
        try:
            parts = khach.split_video(f, team_files_dir(tid) / "gui_khach" / Path(f).stem)
        except Exception as e:
            fail([f], e)
            continue
        try:
            for n, part in enumerate(parts, 1):
                m = kh_send_file(uid, part, "video",
                                 caption=f"{rid} — phần {n}/{len(parts)}" if len(parts) > 1 else None)
                sent.append(m.message_id)
                if len(parts) == 1 and getattr(m, "video", None):
                    tg_ids[f] = {"id": m.video.file_id, "size": m.video.file_size or Path(f).stat().st_size}
            ok_files.append(f)
        except KhachSendError as e:
            fail([f], e)
    for f in [x for x in files if khach.file_kind(x) == "file"]:
        if gone:
            dead.append(f)
            continue
        try:
            sent.append(kh_send_file(uid, f, "file").message_id)
            ok_files.append(f)
        except KhachSendError as e:
            fail([f], e)

    videos = [f for f in ok_files if khach.file_kind(f) == "video"]
    pub_from = len(req.get("videos") or [])  # so thu tu video trong yeu cau (nut Publish)
    if ok_files and interim:  # ban tam: khong nut sua / publish (doi dang lam lai)
        text = ("✅ Bot đã gửi bổ sung bản tạm. " if resend_id else "") + "⏳ Đây là bản tạm, đội đang làm lại."
        if failed:
            text += f"\n⏳ Còn {len(failed)} tệp chưa gửi được, bot sẽ tự gửi lại."
        tail = kh_send(uid, text)
        sent += [tail.message_id] if tail else []
    elif ok_files:
        kb = types.InlineKeyboardMarkup()
        if left > 0:
            kb.add(types.InlineKeyboardButton("✏️ Yêu cầu sửa", callback_data=f"{KH_DATA}fix:{rid}"))
        if khach.config()["publish_chat"]:
            for n, f in enumerate(videos):
                if f in tg_ids and tg_ids[f]["size"] <= TG_UPLOAD_LIMIT:
                    kb.add(types.InlineKeyboardButton(
                        "📢 Publish video" + (f" {n + 1}" if len(videos) > 1 else "") + " lên nhóm",
                        callback_data=f"{KH_DATA}pub:{rid}:{pub_from + n}"))
        text = ("Muốn chỉnh gì thì <b>trả lời (reply)</b> vào ảnh / video ở trên hoặc bấm nút "
                f"(còn {left} lần sửa)." if left > 0 else "Yêu cầu này đã hết lượt sửa.")
        if videos and khach.config()["publish_chat"]:
            text += "\n📢 Publish video lên nhóm kèm prompt: video được người xem tặng sao thì bạn nhận lại sao."
        if resend_id:
            text = f"✅ Bot đã gửi bổ sung kết quả <b>{rid}</b>" + (f" — {html.escape(label)}" if label else "") \
                + ".\n" + text
        if failed:
            text += f"\n⏳ Còn {len(failed)} tệp chưa gửi được, bot sẽ tự gửi lại."
        tail = kh_send(uid, text, kb if kb.keyboard else None)
        sent += [tail.message_id] if tail else []

    now = time.time()
    retry = None
    if failed:
        prev = next((x for x in req.get("resend") or [] if x.get("id") == resend_id), {}) if resend_id else {}
        tries = prev.get("tries", 0) + 1
        if tries <= len(KH_RESEND_MINUTES):
            retry = {"id": resend_id or f"{tid}-{int(now)}", "tid": tid, "files": failed, "label": label,
                     "tries": tries, "next_at": now + KH_RESEND_MINUTES[tries - 1] * 60, "error": errors[-1],
                     "score": score, "interim": interim}

    def keep(state):
        r = (state.get("requests") or {}).get(rid)
        if not r:
            return
        r.pop("sending", None)
        if ok_files:
            r["delivered"] = (r.get("delivered") or []) + ok_files
            vids = r.setdefault("videos", [])
            for f in videos:
                if f in tg_ids:
                    r.setdefault("video_tg", {})[str(len(vids))] = tg_ids[f]
                vids.append(f)
        r["msgs"] = ((r.get("msgs") or []) + sent)[-KH_MSGS_KEEP:]
        rest = [x for x in r.get("resend") or [] if x.get("id") != resend_id] if resend_id else list(r.get("resend") or [])
        r["resend"] = rest + ([retry] if retry else [])
        if not r["resend"]:
            r.pop("resend", None)
        r["updated"] = time.time()
    update_state(keep)
    if ok_files:
        logger.info(f"Khach {rid}: da gui {len(ok_files)}/{len(files)} file ket qua {tid} cho {uid}")
    why = html.escape(errors[-1] if errors else "")
    if dead:
        general_send(f"⚠️ Không gửi được {len(dead)} tệp kết quả <b>{tid}</b> cho người dùng {rid} "
                     + ("(người dùng chặn bot)" if gone else "(Telegram từ chối, gửi lại cũng không được)")
                     + f": {why}. Tệp vẫn giữ trên máy, xem /ketqua {tid}.")
    if failed:
        if retry:
            if retry["tries"] == 1:
                general_send(f"⚠️ Chưa gửi được {len(failed)} tệp kết quả <b>{tid}</b> cho người dùng {rid}: {why}. "
                             f"Bot sẽ tự gửi lại ({len(KH_RESEND_MINUTES)} lần, giãn dần tới "
                             f"{KH_RESEND_MINUTES[-1] // 60} giờ).")
        else:
            general_send(f"❌ Đã thử gửi lại {len(KH_RESEND_MINUTES)} lần vẫn không gửi được {len(failed)} tệp kết quả "
                         f"<b>{tid}</b> cho người dùng {rid}: {why}. Tệp vẫn giữ trên máy, xem /ketqua {tid}.")
    if drop:
        khach_drop_videos(tid, videos)
        return []
    return videos


def khach_drop_videos(tid, videos):
    """Xoa video da gui xong cho khach (va cac phan cat) khoi may: Telegram da giu ban (file_id trong yeu cau). Giu md5
    truoc khi xoa (state "gone_video_md5") de bot van bat Muse nop lai dung file cu (old_video_hashes)."""
    sums = []
    for f in videos:
        try:
            sums.append(video_sample.file_hash(f))
        except OSError:
            pass
    if sums:
        def keep(s):
            s["gone_video_md5"] = ((s.get("gone_video_md5") or []) + sums)[-GONE_MD5_KEEP:]
        update_state(keep)
    for f in videos:
        try:
            Path(f).unlink(missing_ok=True)
        except OSError as e:
            logger.warning(f"Khong xoa duoc video da gui khach {f}: {e}")
        shutil.rmtree(team_files_dir(tid) / "gui_khach" / Path(f).stem, ignore_errors=True)
    if videos:
        logger.info(f"{tid}: da xoa {len(videos)} video da gui khach")


def khach_resend_due(now):
    """khach_tick: muc r["resend"] den gio -> gui lai (luong rieng); danh dau next_at xa de khong goi trung."""
    for rid, r in list((load_state().get("requests") or {}).items()):
        for item in r.get("resend") or []:
            if item.get("next_at", 0) > now:
                continue

            def mark(state, rid=rid, iid=item["id"]):
                for x in (state["requests"].get(rid) or {}).get("resend") or []:
                    if x.get("id") == iid:
                        x["next_at"] = now + 3600  # dang gui; khach_deliver ghi lai ket qua
            update_state(mark)
            logger.info(f"Khach {rid}: gui lai {len(item['files'])} tep {item['tid']} (lan {item.get('tries', 0) + 1})")
            spawn(khach_deliver, item["tid"], rid, item["files"], item.get("label", ""), True, item["id"],
                  item.get("score", ""), bool(item.get("interim")))


def khach_tick():
    """Yeu cau het viec dang mo: co ket qua da gui -> xong; khong co -> loi, hoan han muc, bao khach + chu."""
    state = load_state()
    tasks, now = state.get("tasks") or {}, time.time()
    if now - kh_cleaned_at[0] >= TEAM_CLEANUP_SECONDS:
        kh_cleaned_at[0] = now
        khach_cleanup()
    khach_resend_due(now)
    khach_resume_sending(now)
    if now - kh_nudged_at[0] >= 600:
        kh_nudged_at[0] = now
        try:
            khach_nudge_idle(state, now)
        except Exception:
            logger.exception("Khach: loi nhac khach chua dat yeu cau")
    live = muse_team.BUSY_STATUSES + ("hang",)
    for rid, r in list((state.get("requests") or {}).items()):
        if r["status"] not in khach.OPEN_REQ or r.get("resend"):  # con tep cho gui lai: chua dong
            continue
        if now - (r.get("sending") or 0) < KH_SENDING_MAX_SECONDS:  # dang gui ket qua dat (khach_deliver)
            continue
        mine = [tasks[t] for t in r["tasks"] if t in tasks]
        if any(t["status"] in live for t in mine):
            continue
        ok = bool(r.get("delivered"))
        last = mine[-1] if mine else {}
        update_state(lambda s, rid=rid, ok=ok: s["requests"][rid].update(status="xong" if ok else "loi", updated=now))
        uid = r["user"]
        if ok:
            left = khach.revision_limit(khach_tier(uid)) - len(r.get("fixes") or [])
            kh_send(uid, f"🎉 Yêu cầu <b>{rid}</b> đã xong."
                         + (f" Trả lời vào kết quả để sửa (còn {left} lần)." if left > 0 else "")
                         + " Gõ /yc để xem các yêu cầu.")
            continue
        refunded = bool(r.get("cost")) and not r.get("fixes") and khach.refund(uid, r["cost"], r.get("day"))
        if last.get("missing"):  # thieu dau vao: noi dung ly do, giu mo ta cu -> khach chi can gui phan con thieu
            need = muse_team.short(last["missing"], 400)
            update_state(lambda s, rid=rid, need=need: s["requests"][rid].update(stop_reason="thiếu đầu vào: " + need))
            khach_reopen(uid, r)
            kh_send(uid, f"📎 Yêu cầu <b>{rid}</b> tạm dừng vì đội cần thêm thông tin / tệp từ bạn:\n"
                         f"<i>{html.escape(need)}</i>\n"
                         + ("Bot đã hoàn lại hạn mức. " if refunded else "")
                         + f"Bot đã giữ sẵn mô tả cũ ({KH_QUICK_SECONDS // 60} phút): bạn chỉ cần gửi phần còn thiếu "
                           "(ảnh thì gửi cùng lúc, thông tin thì nhắn chữ), bot sẽ gửi lại phiếu để bấm ✅ Chốt.")
            general_send(f"📎 Yêu cầu <b>{rid}</b> ({html.escape(r.get('name') or str(uid))}) dừng vì thiếu đầu vào, "
                         f"đã nhờ người dùng bổ sung" + (" · đã hoàn hạn mức" if refunded else ""))
            continue
        reason = (muse_team.short(last.get("note"), 200) if last.get("note") else
                  KHACH_STOP.get(last.get("status"), "đội không hoàn thành được"))
        update_state(lambda s, rid=rid, reason=reason: s["requests"][rid].update(stop_reason=reason))
        kh_send(uid, f"😔 Yêu cầu <b>{rid}</b> chưa làm được ({html.escape(reason)})."
                     + (" Bot đã hoàn lại hạn mức." if refunded else "")
                     + " Bạn thử mô tả lại hoặc đổi yêu cầu nhé.")
        general_send(f"⚠️ Yêu cầu <b>{rid}</b> ({html.escape(r.get('name') or str(uid))}) không hoàn thành"
                     + (f" — {', '.join(t['id'] + ' ' + muse_team.STATUS_LABEL.get(t['status'], t['status']) for t in mine)}"
                        if mine else "") + (" · đã hoàn hạn mức" if refunded else ""))


def khach_heal_status():
    """Khoi dong: yeu cau "loi" ma da giao ket qua -> "xong" (R1 2026-11-20: khach_tick dong "loi" trong luc dang
    gui ket qua; loi da sua o team_pass nhung trang thai cu con sai, /yc va le tan bao khach "khong lam duoc")."""
    def heal(state):
        fixed = []
        for r in (state.get("requests") or {}).values():
            if r.get("status") == "loi" and r.get("delivered"):
                r["status"] = "xong"
                fixed.append(r["id"])
        return fixed
    for tid in muse_team.team_ids():
        fixed = update_state(heal, tid)
        if fixed:
            logger.info(f"Khach: sua trang thai loi -> xong (da giao ket qua): {', '.join(fixed)} (doi {tid})")


def khach_spec_text(spec):
    """Phieu -> cau lenh nhanh tuong duong (quick_spec doc lai ra cung khung / thoi luong / so anh / tieng)."""
    kind = spec.get("loai") or "video"
    bits = [spec.get("mo_ta") or "", spec.get("ti_le") or ""]
    if kind == "video" and spec.get("thoi_luong_giay"):
        bits.append(f"{spec['thoi_luong_giay']}s")
    if kind == "anh" and spec.get("so_luong"):
        bits.append(f"{spec['so_luong']} ảnh")
    if spec.get("co_tieng"):
        bits.append("có tiếng")
    return " ".join(b for b in bits if b)[:1000]


def khach_reopen(uid, req):
    """Yeu cau dung vi thieu dau vao: dua khach ve che do lenh cua loai viec do, mo ta cu giu san (quick_text), tep
    goc cua yeu cau (neu co) giu lai (quick_files) -> khach chi gui phan con thieu la ra phieu moi. Yeu cau chua giao
    gi nen tra lai luot dung thu (khong bat vao nhom vi loi khong phai cua khach)."""
    spec = req.get("spec") or {}
    kind = spec.get("loai") or "video"
    text = khach_spec_text(spec)
    infos = [khach_file_info(f) for f in req.get("inputs") or [] if Path(f).is_file()]

    def change(r):
        if infos:
            r["files"] = ((r.get("files") or []) + infos)[-khach.FILES_KEEP:]
        r.update(quick=kind, quick_text=text, quick_at=time.time(), quick_files=[i["path"] for i in infos],
                 draft=None, trial_used=False)
        r["hist"] = ((r.get("hist") or []) + [{"role": "assistant", "content":
                     f"(Yêu cầu {req['id']} dừng vì thiếu đầu vào; đang chờ người dùng gửi bổ sung để làm lại theo mô "
                     f"tả cũ.)"}])[-khach.config()["history"]:]
        return dict(r)
    khach.update_user(uid, change)


KHACH_STOP = {"bo": "việc bị dừng", "loi": "bot không gửi được việc cho đội", "can_xem": "chưa đạt chất lượng sau "
              "nhiều lần làm lại"}
KH_FILES_KEEP_DAYS = 7     # tep goc / tep cho cua khach: xoa sau chung nay ngay (yeu cau da dong)
KH_PENDING_KEEP_HOURS = 48
kh_cleaned_at = [0.0]


def khach_cleanup():
    """Xoa tep goc cua yeu cau da dong qua KH_FILES_KEEP_DAYS ngay va tep khach gui ma khong chot (qua 48 gio)."""
    now = time.time()
    reqs = load_state().get("requests") or {}
    root = team_dir() / "khach"
    for d in (root.iterdir() if root.is_dir() else []):
        # doi mac dinh: root == UPLOAD_DIR/khach, chua ca thu muc cho <uid> cua khach (tep gui chua chot) -> chi xet R<n>.
        # Truoc 2026-11-21 thu muc <uid> bi xoa ngay lan don dau (khong phai ma yeu cau): mat anh khach R5 vua gui.
        if not re.fullmatch(r"R\d+", d.name):
            continue
        r = reqs.get(d.name)
        if d.is_dir() and (not r or (r["status"] not in khach.OPEN_REQ
                                     and now - r.get("updated", 0) > KH_FILES_KEEP_DAYS * 86400)):
            shutil.rmtree(d, ignore_errors=True)
    pending = UPLOAD_DIR / "khach"
    for d in (pending.iterdir() if pending.is_dir() else []):
        for f in (d.rglob("*") if d.is_dir() else []):
            try:
                if f.is_file() and now - f.stat().st_mtime > KH_PENDING_KEEP_HOURS * 3600:
                    f.unlink()
            except OSError:
                pass
    khach.prune_logs(now)  # nhat ky tung khach: giu 30 ngay


def khach_fetch_back(req, rid):
    """Video giao gan nhat cua yeu cau (de Muse sua): con tren may thi dung luon, da xoa sau khi gui khach thi tai lai
    tu Telegram bang file_id (Bot API chi tai duoc file <= 20 MB). Khong co -> ""."""
    videos = req.get("videos") or []
    if not videos:
        return ""
    idx = len(videos) - 1
    if Path(videos[idx]).is_file():
        return videos[idx]
    tg = (req.get("video_tg") or {}).get(str(idx))
    if not tg or tg.get("size", 0) > TG_DOWNLOAD_LIMIT:
        logger.info(f"Khach {rid}: video giao da xoa, khong tai lai duoc tu Telegram (khong co file_id / qua 20 MB)")
        return ""
    dest = team_dir() / "khach" / rid / "sua" / Path(videos[idx]).name
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tg_fetch(bot.get_file(tg["id"]).file_path, dest)
        return str(dest)
    except Exception as e:
        logger.warning(f"Khach {rid}: tai lai video giao tu Telegram loi: {e}")
        return ""


def khach_revise(uid, rid, text, new_files, tier):
    """Khach yeu cau sua 1 yeu cau da giao ket qua: them 1 viec sua (khong tru han muc, gioi han so lan theo goi)."""
    req = (load_state().get("requests") or {}).get(rid)
    khach.update_user(uid, lambda r: r.update(fixing=""))
    if not req or req["user"] != uid:
        kh_send(uid, "Không tìm thấy yêu cầu này. Gõ /yc để xem các yêu cầu của bạn.")
        return
    tasks = load_state().get("tasks") or {}
    if any((tasks.get(t) or {}).get("status") in muse_team.BUSY_STATUSES + ("hang",) for t in req["tasks"]):
        kh_send(uid, f"<b>{rid}</b> đang làm, đợi xong rồi yêu cầu sửa nhé.")
        return
    limit, used = khach.revision_limit(tier), len(req.get("fixes") or [])
    if used >= limit:
        kh_send(uid, f"<b>{rid}</b> đã dùng hết {limit} lần sửa của gói {khach.TIER_LABEL[tier]}. Bạn gửi yêu cầu mới "
                     f"nhé" + (" (gói Pro được sửa nhiều lần hơn: /pro)." if tier == "free" else "."))
        return
    if not text:
        khach.update_user(uid, lambda r: r.update(fixing=rid))
        kh_send(uid, f"Bạn ghi rõ cần sửa gì cho <b>{rid}</b> nhé (gửi kèm ảnh mới nếu cần).")
        return
    flagged, cats = khach.moderate(text)  # chi chu, khong gui anh cho OpenAI
    if flagged:
        kh_send(uid, "⛔ Nội dung sửa không được hỗ trợ, bot không gửi đội làm.")
        return
    spec = dict(req["spec"])
    base = [f for f in req.get("delivered") or [] if Path(f).is_file()]
    if spec["loai"] in ("video", *khach.EDIT_VIDEO_KINDS):
        last = khach_fetch_back(req, rid)  # video da giao bi xoa sau khi gui: tai lai tu Telegram
        base = [last] if last else base[-1:]
    else:
        base = base[-max(1, spec.get("so_luong") or 4):]
    if spec["loai"] in khach.EDIT_VIDEO_KINDS:  # sua long tieng / sua video: kem lai video goc + ban da giao
        base = [f for f in req.get("inputs") or [] if Path(f).is_file()][:1] + base
    rec = khach.get_user(uid)
    _, tids, pos = khach_create(uid, rec, tier, spec, base + list(new_files), req.get("dur") or 0, {},
                                revise_of=rid, fix_text=text)
    kh_send(uid, f"✏️ Đã gửi yêu cầu sửa <b>{rid}</b> (lần {used + 1}/{limit}) cho đội"
                 + (f", đang xếp hàng thứ {pos}" if pos > 1 else "") + ".")
    general_send(f"✏️ <b>{rid}</b> người dùng yêu cầu sửa (lần {used + 1}) → {', '.join(tids)}: "
                 f"{html.escape(muse_team.short(text, 300))}")


def khach_reqs_brief(uid, limit=5):
    """Yeu cau gan nhat cua khach dang chu tron cho le tan (R5 2026-11-21: khach hoi "Video dau", le tan khong biet
    R5 dang lam nen tra loi "chua thay tep video nao")."""
    try:
        state = load_state()
    except Exception:
        return ""
    tasks = state.get("tasks") or {}
    mine = sorted((r for r in (state.get("requests") or {}).values() if r["user"] == uid),
                  key=lambda r: r.get("created", 0), reverse=True)[:limit]
    lines = []
    for r in mine:
        line = (f"- {r['id']} ({datetime.fromtimestamp(r.get('created') or 0, STATS_TZ):%d/%m %H:%M}): "
                f"{khach.spec_lines(r['spec'], r.get('inputs') or [], r.get('dur') or 0)[0]} — "
                f"{khach.REQ_LABEL.get(r['status'], r['status'])}")
        if r["status"] in khach.OPEN_REQ:
            live = [tasks[t] for t in r["tasks"] if t in tasks and tasks[t]["status"] in muse_team.BUSY_STATUSES + ("hang",)]
            if live:
                line += f" ({KHACH_TASK_LABEL.get(live[-1]['status'], live[-1]['status'])})"
        elif r.get("stop_reason"):
            line += f" (lý do: {muse_team.short(r['stop_reason'], 200)})"
        if r.get("delivered"):
            line += f"; đã gửi {len(r['delivered'])} tệp kết quả trong chat"
        lines.append(line)
    return "\n".join(lines)


def khach_status_text(uid):
    state = load_state()
    tasks = state.get("tasks") or {}
    queue = muse_team.backlog(tasks)
    mine = sorted((r for r in (state.get("requests") or {}).values() if r["user"] == uid),
                  key=lambda r: r.get("created", 0), reverse=True)[:8]
    if not mine:
        return "Bạn chưa có yêu cầu nào. Nhắn cho bot điều bạn muốn tạo (ảnh, video, lồng tiếng / phụ đề) để bắt đầu."
    lines = ["📋 <b>Yêu cầu của bạn</b>"]
    for r in mine:
        line = (f"\n<b>{r['id']}</b> · {html.escape(khach.spec_lines(r['spec'], [], r.get('dur') or 0)[0])} · "
                f"{khach.REQ_LABEL.get(r['status'], r['status'])}")
        if r["status"] in khach.OPEN_REQ:
            for tid in r["tasks"]:
                t = tasks.get(tid)
                if not t or t["status"] not in muse_team.BUSY_STATUSES + ("hang",):
                    continue
                where = KHACH_TASK_LABEL.get(t["status"], t["status"])
                if t["status"] == "hang":
                    where += f" (thứ {next((i for i, x in enumerate(queue, 1) if x['id'] == tid), '?')})"
                pl = muse_team.part_label(t)
                line += f"\n   • {where}" + (f" — {pl}" if pl else "")
        lines.append(line)
    return "\n".join(lines) + "\n\nHuỷ yêu cầu chưa bắt đầu: /huy R5"


def khach_cancel(uid, rid):
    rid = rid.strip().upper()
    req = (load_state().get("requests") or {}).get(rid)
    if not req or req["user"] != uid:
        return "Không tìm thấy yêu cầu này. Gõ /yc để xem."
    if req["status"] not in khach.OPEN_REQ:
        return f"{rid} đã {khach.REQ_LABEL.get(req['status'], req['status'])}."
    tasks = load_state().get("tasks") or {}
    if any((tasks.get(t) or {}).get("sent_at") for t in req["tasks"]):
        return f"{rid} đã bắt đầu làm, không huỷ được nữa."

    def drop(state):
        for t in req["tasks"]:
            if t in state["tasks"]:
                state["tasks"][t].update(status="bo", queue=[], updated=time.time())
        state["requests"][rid].update(status="huy", updated=time.time())
    update_state(drop)
    refunded = bool(req.get("cost")) and not req.get("fixes") and khach.refund(uid, req["cost"], req.get("day"))
    return f"Đã huỷ {rid}." + (" Bot đã hoàn lại hạn mức." if refunded else "")


def khach_welcome(uid, rec):
    tier = khach_tier(uid, rec)
    return ("👋 <b>Chào bạn!</b> Bot nhận làm:\n"
            "• 🖼 Tạo ảnh từ mô tả\n• 🪄 Sửa ảnh bạn gửi\n• 🎬 Tạo video (từ mô tả hoặc từ ảnh)\n"
            "• 🎙 Lồng tiếng / phụ đề cho video\n\n"
            "Bấm nút bên dưới hoặc gõ lệnh, vd <code>/anh chú mèo cam ngủ trên sofa 9:16</code> (xem /huongdan). "
            "Cũng có thể nhắn tự nhiên, trợ lý sẽ hỏi thêm vài ý. Bot gửi <b>phiếu yêu cầu</b> để bạn bấm Chốt; xong "
            "bot gửi kết quả ngay tại đây.\n\n"
            f"Gói của bạn: <b>{khach.TIER_LABEL[tier]}</b> — hôm nay còn: {html.escape(khach.quota_text(rec, tier))}\n\n"
            "Video làm xong có thể <b>publish</b> lên nhóm kèm prompt; người xem tặng sao thì bạn nhận lại sao.\n\n"
            "Lệnh: /yc xem yêu cầu · /hanmuc hạn mức · /pro nâng cấp · /hotro hỗ trợ")


def khach_pro_text(uid, rec):
    tier = khach_tier(uid, rec)
    p = khach.config()["pro"]
    head = (f"⭐ <b>Gói Pro</b>: tạo ảnh thoải mái (tới {p['anh_count_max']} ảnh / lượt), video theo series tổng "
            f"{p['video_day_sec'] // 60} phút / ngày, lồng tiếng / phụ đề tổng {p['longtieng_day_sec'] // 60} phút / "
            f"ngày, làm {p['open']} yêu cầu cùng lúc, sửa {p['revisions']} lần / yêu cầu.\n")
    if tier == "pro":
        head += f"Bạn đang dùng Pro tới <b>{khach.fmt_time(rec['pro_until'])}</b>; mua thêm sẽ cộng dồn.\n"
    return head + "\nChọn gói, thanh toán bằng Telegram Stars:"


def khach_pro_keyboard():
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(*[types.InlineKeyboardButton(khach.plan_label(p), callback_data=f"{KH_DATA}pro:{p['days']}")
             for p in khach.plans()])
    return kb


def khach_invoice(uid, days):
    p = next((x for x in khach.plans() if x["days"] == days), None)
    if not p:
        kh_send(uid, "Gói này không còn bán, gõ /pro để xem gói mới.")
        return
    bot.send_invoice(uid, title=f"Gói Pro {days} ngày",
                     description=f"Tạo ảnh / video / lồng tiếng theo hạn mức Pro trong {days} ngày (cộng dồn nếu đang "
                                 f"dùng Pro).",
                     invoice_payload=khach.invoice_payload(days, uid), provider_token="", currency="XTR",
                     prices=[types.LabeledPrice(f"Pro {days} ngày", p["stars"])])


def khach_support_text():
    who = khach.config()["support"]
    return ("🛟 <b>Hỗ trợ</b>\nCần hỗ trợ về yêu cầu hoặc thanh toán (Telegram Stars), "
            + (f"nhắn {html.escape(who)}" if who else "nhắn vào đây kèm mã yêu cầu / thời gian thanh toán, chủ bot "
                                                       "sẽ trả lời")
            + ". Thanh toán Stars lỗi / trùng sẽ được hoàn lại.")


# ---------- publish video vao nhom (khach_config "publish_chat") + Tao tuong tu + Tang sao ----------
KH_PUB_DIR = UPLOAD_DIR / "khach_pub"  # ban sao video + anh tham chieu cua bai da publish (khong bi don)


@functools.lru_cache(maxsize=1)
def bot_username():
    return bot.get_me().username


def khach_pub_video(uid, rid, idx):
    """(yeu cau, duong dan video thu idx) cua khach uid; loi -> (None, ly do)."""
    with muse_team.in_team(khach_team()):
        req = (load_state().get("requests") or {}).get(rid)
    if not req or req["user"] != uid:
        return None, "Không tìm thấy yêu cầu này."
    videos = req.get("videos") or []
    tg = (req.get("video_tg") or {}).get(str(idx))  # video da gui khach xong thi bi xoa khoi may: gui lai bang file_id
    if not 0 <= idx < len(videos) or not (tg or Path(videos[idx]).is_file()):
        return None, "Video này không còn trên máy (đã quá hạn lưu), không publish được."
    if idx in (req.get("published") or []):
        return None, "Video này đã publish rồi."
    if (tg["size"] if tg else Path(videos[idx]).stat().st_size) > TG_UPLOAD_LIMIT:
        return None, "Video lớn hơn 50 MB, không publish được."
    return req, (videos[idx] if Path(videos[idx]).is_file() else tg["id"])


def khach_publish(uid, rid, idx):
    """Dang video idx cua yeu cau rid vao nhom publish kem prompt + nut Tao tuong tu / Tang sao."""
    key = (uid, rid, idx)
    with khach_lock:
        if key in khach_publishing:
            return
        khach_publishing.add(key)
    try:
        _khach_publish(uid, rid, idx)
    finally:
        with khach_lock:
            khach_publishing.discard(key)


khach_publishing = set()


def _khach_publish(uid, rid, idx):
    cfg = khach.config()
    chat = chat_ref(cfg["publish_chat"])
    req, video = khach_pub_video(uid, rid, idx)
    if not req:
        kh_send(uid, f"⚠️ {html.escape(video)}")
        return
    spec = req.get("spec") or {}
    refs = ([f for f in req.get("inputs") or [] if Path(f).is_file()]
            if spec.get("loai") not in khach.EDIT_VIDEO_KINDS else [])  # video goc cua khach: khong dang lai
    prompt = (spec.get("mo_ta") or spec.get("tom_tat") or "").strip()
    pid = khach.new_post(uid, rid, "", prompt, [])
    folder = KH_PUB_DIR / pid
    folder.mkdir(parents=True, exist_ok=True)
    local = Path(video).is_file()  # khong: video la file_id Telegram (ban tren may da xoa sau khi gui khach)
    kept_video = folder / Path(video).name if local else None
    if local:
        shutil.copy2(video, kept_video)
    kept_refs = []
    for f in refs[:6]:
        dest = folder / f"ref_{Path(f).name}"
        shutil.copy2(f, dest)
        kept_refs.append(str(dest))
    post = khach.update_posts(lambda d: d["posts"][pid].update(video=str(kept_video) if local else "",
                                                                refs=kept_refs) or dict(d["posts"][pid]))
    me = bot_username()
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("✨ Tạo tương tự", url=f"https://t.me/{me}?start=ts_{pid}"),
           types.InlineKeyboardButton("⭐ Tặng sao", url=f"https://t.me/{me}?start=tip_{pid}"))

    def send():
        if not local:
            return bot.send_video(chat, video, caption=khach.post_caption(post), reply_markup=kb,
                                  supports_streaming=True, timeout=MEDIA_UPLOAD_TIMEOUT)
        with open(kept_video, "rb") as h:
            return bot.send_video(chat, h, caption=khach.post_caption(post), reply_markup=kb, supports_streaming=True,
                                  timeout=MEDIA_UPLOAD_TIMEOUT)
    try:
        msg = kh_try(f"publish {rid}", send)
    except Exception as e:
        logger.exception(f"Khach {uid}: publish {rid} loi")
        khach.update_posts(lambda d: d["posts"].pop(pid, None))
        shutil.rmtree(folder, ignore_errors=True)
        kh_send(uid, f"⚠️ Bot chưa đăng được video vào nhóm ({html.escape(str(e)[:200])}). Thử lại sau nhé.")
        return
    khach.update_posts(lambda d: d["posts"][pid].update(chat=msg.chat.id, msg=msg.message_id))

    def mark(state):
        r = state["requests"][rid]
        r["published"] = (r.get("published") or []) + [idx]
    with muse_team.in_team(khach_team()):
        update_state(mark)
    link = chat_link(cfg["publish_chat"])
    url = f"{link}/{msg.message_id}" if link else ""
    kh_send(uid, f"📢 Đã publish video <b>{pid}</b> lên nhóm" + (f": <a href=\"{url}\">xem bài</a>" if url else "")
                 + f". Người xem tặng sao thì bạn nhận {int(float(cfg['tip_share']) * 100)}% vào ví (/pro để đổi gói Pro).")
    with muse_team.in_team(khach_team()):
        general_send(f"📢 <b>{pid}</b>: người dùng publish video của {rid} lên nhóm.")


def khach_send_similar(uid, pid):
    """Khach bam "Tao tuong tu" (deep link ts_<P>): gui prompt + anh / video tham chieu + nut Lam theo prompt nay."""
    post = khach.get_post(pid)
    if not post:
        kh_send(uid, "Bài này không còn nữa. Bạn cứ nhắn điều muốn tạo để bắt đầu nhé.")
        return
    khach.update_posts(lambda d: d["posts"][pid].update(similar=d["posts"][pid].get("similar", 0) + 1))
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("✨ Làm theo prompt này", callback_data=f"{KH_DATA}sim:{pid}"))
    refs = [f for f in post.get("refs") or [] if Path(f).is_file()]
    kh_send(uid, f"✨ <b>Prompt của video {pid}</b>\n\n{html.escape(post['prompt'][:3500])}"
                 + (f"\n\n📎 Kèm {len(refs)} ảnh / video tham chiếu bên dưới." if refs else ""))
    images = [f for f in refs if khach.file_kind(f) == "image"]
    try:
        if len(images) > 1:
            handles = [open(f, "rb") for f in images[:10]]
            try:
                bot.send_media_group(uid, [types.InputMediaPhoto(h) for h in handles], timeout=MEDIA_UPLOAD_TIMEOUT)
            finally:
                for h in handles:
                    h.close()
        elif images:
            with open(images[0], "rb") as h:
                bot.send_photo(uid, h, timeout=MEDIA_UPLOAD_TIMEOUT)
        for f in [x for x in refs if khach.file_kind(x) == "video"]:
            with open(f, "rb") as h:
                bot.send_video(uid, h, supports_streaming=True, timeout=MEDIA_UPLOAD_TIMEOUT)
    except Exception as e:
        logger.warning(f"Khach {uid}: khong gui duoc tham chieu {pid}: {e}")
    kh_send(uid, "Bấm nút để bot soạn phiếu theo prompt này (bạn sửa thêm được), hoặc tự nhắn mô tả của bạn.", kb)


def khach_use_similar(uid, pid):
    """Nut "Lam theo prompt nay": chep anh tham chieu vao tep khach dang giu, cho le tan soan phieu theo prompt."""
    post = khach.get_post(pid)
    if not post:
        kh_send(uid, "Bài này không còn nữa.")
        return
    folder = UPLOAD_DIR / "khach" / str(uid)
    folder.mkdir(parents=True, exist_ok=True)
    infos = []
    for f in post.get("refs") or []:
        if not Path(f).is_file():
            continue
        dest = folder / f"{pid}_{Path(f).name.removeprefix('ref_')}"
        shutil.copy2(f, dest)
        infos.append(khach_file_info(dest))

    def add(r):
        r["files"] = ((r.get("files") or []) + infos)[-khach.FILES_KEEP:]
        return dict(r)
    rec = khach.update_user(uid, add)
    if rec.get("banned"):
        return
    note = (" Dùng các tệp tham chiếu: " + "; ".join(f"{i['name']} — {i['facts']}" for i in infos) + ".") if infos else ""
    khach_desk_turn(uid, rec, khach_tier(uid, rec),
                    f"Mình muốn tạo video tương tự video {pid} theo prompt này:\n{post['prompt']}\n{note}".strip())


def khach_tip_menu(uid, pid):
    post = khach.get_post(pid)
    if not post:
        kh_send(uid, "Bài này không còn nữa.")
        return
    cfg = khach.config()
    kb = types.InlineKeyboardMarkup(row_width=3)
    kb.add(*[types.InlineKeyboardButton(f"{int(a)} ⭐", callback_data=f"{KH_DATA}tip:{pid}:{int(a)}")
             for a in cfg["tip_amounts"]])
    kh_send(uid, f"⭐ <b>Tặng sao cho video {pid}</b>\nNgười tạo video nhận {int(float(cfg['tip_share']) * 100)}% số "
                 f"sao bạn tặng. Chọn mức:", kb)


def khach_start_payload(m, payload):
    """/start <payload> tu nut trong nhom: ts_<P> (tao tuong tu), tip_<P> (tang sao). True = da xu ly."""
    uid = m.from_user.id
    mm = re.fullmatch(r"(ts|tip)_(P\d+)", payload or "")
    if not mm or not khach.config()["enabled"]:
        return False
    khach.touch(uid, full_name(m.from_user), m.from_user.username or "", lang=m.from_user.language_code or "")
    khach.log_event(uid, "start", m.text or "")
    if mm.group(1) == "ts":
        spawn(khach_send_similar, uid, mm.group(2), team=khach_team())
    else:
        khach_tip_menu(uid, mm.group(2))
    return True


def khach_wallet_keyboard(rec):
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(*[types.InlineKeyboardButton(f"Đổi ví: {p['days']} ngày ({p['stars']} ⭐)",
                                        callback_data=f"{KH_DATA}vi:{p['days']}")
             for p in khach.plans() if (rec.get("sao") or 0) >= p["stars"]])
    return kb


def on_khach_button(c):
    uid = c.from_user.id
    action, _, arg = c.data[len(KH_DATA):].partition(":")
    label = next((b.text for row in (getattr(c.message, "reply_markup", None) or types.InlineKeyboardMarkup()).keyboard
                  for b in row if getattr(b, "callback_data", None) == c.data), "")
    khach.log_event(uid, "btn", label, data=c.data)
    if action == "no":
        try:
            bot.edit_message_reply_markup(c.message.chat.id, c.message.message_id, reply_markup=None)
        except Exception:
            pass
    if action == "ok":
        with khach_lock:
            busy = uid in khach_confirming
            khach_confirming.add(uid)
        if busy:
            bot.answer_callback_query(c.id, "Đang xử lý phiếu, đợi chút nhé.")
            return
        bot.answer_callback_query(c.id, "Đang gửi yêu cầu...")
        spawn(khach_confirm_once, uid, arg, c.message.message_id, team=khach_team())
    elif action == "no":
        khach.update_user(uid, lambda r: r.update(draft=None) if (r.get("draft") or {}).get("id") == arg else None)
        bot.answer_callback_query(c.id, "Đã huỷ phiếu.")
    elif action == "pro":
        bot.answer_callback_query(c.id)
        try:
            khach_invoice(uid, int(arg))
        except Exception as e:
            logger.exception(f"Khach {uid}: khong tao duoc hoa don")
            kh_send(uid, f"⚠️ Không tạo được hoá đơn: {html.escape(str(e)[:200])}")
    elif action == "fix":
        khach.update_user(uid, lambda r: r.update(fixing=arg))
        bot.answer_callback_query(c.id)
        kh_send(uid, f"Bạn ghi rõ cần sửa gì cho <b>{html.escape(arg)}</b> nhé (gửi kèm ảnh mới nếu cần).")
    elif action in ("pub", "pubok"):
        rid, _, idx = arg.partition(":")
        idx = int(idx) if idx.isdigit() else -1
        req, why = khach_pub_video(uid, rid, idx)
        if not req:
            bot.answer_callback_query(c.id, why, show_alert=True)
            return
        if action == "pub":
            bot.answer_callback_query(c.id)
            cfg = khach.config()
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("✅ Đồng ý publish", callback_data=f"{KH_DATA}pubok:{rid}:{idx}"),
                   types.InlineKeyboardButton("Không", callback_data=f"{KH_DATA}pubno:"))
            kh_send(uid, f"📢 <b>Publish video của {rid} lên nhóm</b> kèm prompt?\n"
                         "• Ai xem cũng bấm được <b>✨ Tạo tương tự</b> để nhận prompt + ảnh tham chiếu của bạn.\n"
                         f"• Video được người xem <b>tặng sao</b> thì bạn nhận lại {int(float(cfg['tip_share']) * 100)}%"
                         " vào ví, dùng đổi gói Pro.\nBạn đồng ý publish chứ?", kb)
            return
        try:
            bot.edit_message_reply_markup(c.message.chat.id, c.message.message_id, reply_markup=None)
        except Exception:
            pass
        bot.answer_callback_query(c.id, "Đang publish...")
        spawn(khach_publish, uid, rid, idx, team=khach_team())
    elif action == "pubno":
        try:
            bot.edit_message_reply_markup(c.message.chat.id, c.message.message_id, reply_markup=None)
        except Exception:
            pass
        bot.answer_callback_query(c.id, "Đã bỏ qua.")
    elif action == "guide":
        bot.answer_callback_query(c.id)
        kh_send(uid, khach.GUIDE, khach_menu_keyboard())
    elif action == "menu" and arg == "pro":
        bot.answer_callback_query(c.id)
        rec = khach.get_user(uid)
        kb = khach_pro_keyboard()
        for row in khach_wallet_keyboard(rec).keyboard:
            kb.row(*row)
        kh_send(uid, khach_pro_text(uid, rec), kb)
    elif action == "menu" and arg in khach.MENU_ASK:
        bot.answer_callback_query(c.id)
        khach.update_user(uid, lambda r: r.update(quick=arg, quick_text="", quick_files=[], quick_at=time.time()))
        kh_send(uid, khach.MENU_ASK[arg])
    elif action == "sim":
        bot.answer_callback_query(c.id, "Đang soạn phiếu...")
        spawn(khach_use_similar, uid, arg, team=khach_team())
    elif action == "vid":  # khach gui video khong kem chu, chon viec bang nut
        bot.answer_callback_query(c.id, "Đang xem video...")
        try:
            bot.edit_message_reply_markup(c.message.chat.id, c.message.message_id, reply_markup=None)
        except Exception:
            pass
        spawn(khach_video_choice, uid, arg, team=khach_team())
    elif action == "tip":
        pid, _, amount = arg.partition(":")
        bot.answer_callback_query(c.id)
        if not khach.get_post(pid) or not amount.isdigit():
            kh_send(uid, "Bài này không còn nữa.")
            return
        try:
            bot.send_invoice(uid, title=f"Tặng {amount} ⭐ cho video {pid}",
                             description="Người tạo video nhận phần lớn số sao bạn tặng. Cảm ơn bạn!",
                             invoice_payload=khach.tip_payload(pid, int(amount), uid), provider_token="",
                             currency="XTR", prices=[types.LabeledPrice(f"Tặng video {pid}", int(amount))])
        except Exception as e:
            logger.exception(f"Khach {uid}: khong tao duoc hoa don tang sao")
            kh_send(uid, f"⚠️ Không tạo được hoá đơn: {html.escape(str(e)[:200])}")
    elif action == "vi":
        days = int(arg) if arg.isdigit() else 0
        until = khach.spend_wallet_for_pro(uid, days)
        if until:
            bot.answer_callback_query(c.id, "Đã đổi ví lấy gói Pro.")
            kh_send(uid, f"🎉 Đã đổi sao trong ví lấy Pro {days} ngày, dùng tới <b>{khach.fmt_time(until)}</b>.")
        else:
            bot.answer_callback_query(c.id, "Ví không đủ sao cho gói này.", show_alert=True)
    else:
        bot.answer_callback_query(c.id)


def khach_admin_command(m, cmd, args):
    """Lenh chu bot (chat rieng): /khach [id], /capro id so_ngay, /chan id, /bochan id, /hoantien id ma_thanh_toan."""
    if cmd == "khach":
        data = khach.users()
        if args:
            rec = data.get(args[0])
            if not rec:
                return f"Không có người dùng {html.escape(args[0])}."
            t = khach.tier(rec, int(args[0]) == admin_id())
            with muse_team.in_team(khach_team()):
                reqs = [r for r in (load_state().get("requests") or {}).values() if str(r["user"]) == args[0]]
            pays = rec.get("pays") or []
            return (f"👤 <b>{html.escape(rec.get('name') or '?')}</b> @{html.escape(rec.get('username') or '-')} "
                    f"(<code>{args[0]}</code>) · {khach.TIER_LABEL[t]}"
                    + (f" tới {khach.fmt_time(rec['pro_until'])}" if t == "pro" else "")
                    + (" · ĐANG CHẶN" if rec.get("banned") else "")
                    + f"\nHôm nay: {html.escape(khach.quota_text(rec, t))}\nYêu cầu: {len(reqs)} ("
                    + ", ".join(f"{r['id']} {khach.REQ_LABEL.get(r['status'], r['status'])}" for r in reqs[-8:]) + ")"
                    + ("\nThanh toán: " + "; ".join(f"{khach.fmt_time(p['at'])} {p['days']} ngày {p.get('stars', 0)}⭐ "
                                                     f"{p.get('via')} {p.get('charge', '')}" for p in pays[-5:])
                       if pays else ""))
        now = time.time()
        pro = [r for r in data.values() if (r.get("pro_until") or 0) > now]
        active = [r for r in data.values() if now - (r.get("seen") or 0) < 86400]
        with muse_team.in_team(khach_team()):
            reqs = list((load_state().get("requests") or {}).values())
        today = [r for r in reqs if khach.today(r.get("created")) == khach.today()]
        return (f"👥 <b>Người dùng</b>: {len(data)} · hoạt động 24h: {len(active)} · Pro: {len(pro)}\n"
                f"Yêu cầu hôm nay: {len(today)} · đang mở: {sum(r['status'] in khach.OPEN_REQ for r in reqs)}\n"
                + "\n".join(f"• <code>{r['id']}</code> {html.escape(r.get('name') or '')} tới "
                            f"{khach.fmt_time(r['pro_until'])}" for r in pro[:15])
                + "\n\n/khach &lt;id&gt; · /capro &lt;id&gt; &lt;ngày&gt; (âm = bớt) · /chan &lt;id&gt; · /bochan "
                  "&lt;id&gt; · /hoantien &lt;id&gt; &lt;mã thanh toán&gt;")
    if not args or not args[0].lstrip("-").isdigit():
        return "Thiếu id người dùng (xem /khach)."
    uid = int(args[0])
    if cmd == "capro":
        try:
            days = int(args[1])
        except (IndexError, ValueError):
            return "Gõ /capro &lt;id&gt; &lt;số ngày&gt;"
        until = khach.grant_pro(uid, days, "admin") if days > 0 else khach.revoke_pro(uid, -days)
        if days > 0:
            kh_send(uid, f"⭐ Bạn được tặng gói Pro {days} ngày (tới {khach.fmt_time(until)}). Cảm ơn bạn!")
        return f"Pro của <code>{uid}</code> tới {khach.fmt_time(until) if until > time.time() else '— (hết)'}."
    if cmd in ("chan", "bochan"):
        khach.update_user(uid, lambda r: r.update(banned=cmd == "chan"))
        return f"{'Đã chặn' if cmd == 'chan' else 'Đã bỏ chặn'} <code>{uid}</code>."
    if cmd == "hoantien":
        if len(args) < 2:
            return "Gõ /hoantien &lt;id&gt; &lt;mã thanh toán&gt; (xem /khach &lt;id&gt;)."
        rec = khach.get_user(uid)
        pay = next((p for p in rec.get("pays") or [] if p.get("charge") == args[1]), None)
        try:
            bot.refund_star_payment(uid, args[1])
        except Exception as e:
            return f"Hoàn Stars lỗi: {html.escape(str(e)[:300])}"
        if pay:
            khach.revoke_pro(uid, pay["days"])
        return f"Đã hoàn Stars cho <code>{uid}</code>" + (f" và bớt {pay['days']} ngày Pro." if pay else ".")
    return ""


KHACH_COMMANDS = [
    ("start", "Giới thiệu dịch vụ và hạn mức của bạn"),
    ("menu", "Chọn việc bằng nút: tạo ảnh, sửa ảnh, video, lồng tiếng"),
    ("anh", "Tạo ảnh: /anh <mô tả> [9:16] [6 ảnh]"),
    ("suaanh", "Sửa ảnh: gửi ảnh, chú thích /suaanh <cần sửa gì>"),
    ("video", "Tạo video: /video <mô tả> [16:9] [10s] [có tiếng]"),
    ("longtieng", "Lồng tiếng: gửi video/link, chú thích /longtieng sang tiếng Anh"),
    ("phude", "Phụ đề: gửi video/link, chú thích /phude tiếng Việt"),
    ("huongdan", "Hướng dẫn cách dùng và cú pháp"),
    ("yc", "Xem các yêu cầu của bạn và tiến độ"),
    ("hanmuc", "Hạn mức hôm nay"),
    ("pro", "Nâng cấp gói Pro (Telegram Stars)"),
    ("huy", "Huỷ 1 yêu cầu chưa bắt đầu, vd /huy R5"),
    ("hotro", "Hỗ trợ / thanh toán"),
]
KHACH_ADMIN_COMMANDS = [
    ("khach", "Người dùng dịch vụ: thống kê, /khach <id> xem 1 người"),
    ("capro", "Cấp / bớt ngày Pro: /capro <id> <ngày>"),
    ("chan", "Chặn 1 người dùng: /chan <id>"),
    ("bochan", "Bỏ chặn: /bochan <id>"),
    ("hoantien", "Hoàn Stars: /hoantien <id> <mã thanh toán>"),
]
KHACH_DESCRIPTION = ("Tạo ảnh, sửa ảnh, tạo video (từ mô tả hoặc từ ảnh), lồng tiếng / phụ đề video bằng AI. Nhắn điều "
                     "bạn muốn, bot hỏi thêm vài ý rồi gửi phiếu để bạn chốt; xong bot gửi kết quả ngay tại đây.\n\n"
                     "Bấm Start để bắt đầu.")
KHACH_SHORT_DESCRIPTION = "Tạo / sửa ảnh, video, lồng tiếng / phụ đề bằng AI ngay trên Telegram."


COMMANDS = [
    ("start", "Xem trạng thái cấu hình và việc cần làm tiếp", "private"),
    ("help", "Hướng dẫn sử dụng (giống /start)", "private"),
    ("setup", "Gắn nhóm này với bot (gõ trong nhóm đã bật Chủ đề)", "group"),
    ("gan", "Gõ trong topic: gán topic với profile (trùng tên thì gán luôn, không thì chọn)", "group"),
    ("kiemtra", "Kiểm tra IP từng profile, cảnh báo IP Việt Nam", "both"),
    ("khophim", "Kho phim: gõ trong nhóm Kho phim để gắn; mọi video Muse làm tự gửi vào (/khophim tat|bat)", "both"),
    ("reset", "Xoá dữ liệu Muse của 1 profile (trong topic); ở General: reset cả đội + chọn ngữ cảnh", "both"),
    ("tach", "Tách 1 Muse thành viên khỏi đội (gõ trong topic của Muse, /tach tên, hoặc chọn ở General)", "both"),
    ("dang", "Đăng bài: hàng đợi, lỗi, đăng lại ngay, tạm dừng, lấy video từ Drive (vd /dang Muse9)", "both"),
    ("tuduyet", "Tự duyệt đăng theo chủ đề / tag khi đạt điểm: xem, mở rộng, thu hẹp (vd /tuduyet A1 them long-tam*)",
     "both"),
    ("odia", "Ổ hàng đợi đăng: ổ chính / ổ dự phòng đang dùng, tình trạng, chuyển tay", "both"),
    ("rebrand", "Đổi nhận diện kênh: Muse làm bộ nhận diện, bot sửa tên / ảnh / tiểu sử ngay trên kênh đang có",
     "both"),
    ("thuchude", "Thử chủ đề: Muse tự chọn chủ đề, 5 video/ngày, chấm sau 1 ngày (/thuchude bat|tat Muse2 ...)",
     "both"),
    ("kehoach", "Kế hoạch kênh (Muse độc lập): tiến độ, chi tiết, duyệt (/kehoach Muse1 duyet), đề xuất lại (/kehoach Muse2 lai góp ý), dừng / tiếp",
     "both"),
    ("trinhduyet", "Trình duyệt Muse: đang mở / tắt, RAM, tự tắt khi rảnh (/trinhduyet ranh 35, gio 8, giu Muse10, bat|tat)",
     "both"),
    ("xoabai", "Xoá hết bài đã đăng trên Trang FB / kênh YouTube / TikTok của 1 profile (vd /xoabai Muse10 fb)",
     "both"),
    ("tuongtac", "Tương tác chéo: mọi profile (hoặc bài của 1 profile) được các profile khác thích / bình luận",
     "both"),
    ("kenhmoi", "Lịch tạo Trang FB + kênh YT mới cho mọi profile, mỗi đợt cách 24h30ph (bat/tat/ngay/chon)", "both"),
    ("thongke", "Hiệu quả kênh + 10 bài gần nhất mỗi kênh (tự gửi 8h, 20h; /thongke Muse8 cho 1 profile)", "both"),
    ("hieuqua", "Bảng hiệu quả: kênh nào đẩy mạnh / giữ / nên dừng (tự gửi thứ Hai 9h; /hieuqua Muse2 14)", "both"),
    ("tiendo", "Bảng việc của đội Muse (chỉ huy / PM: việc đang chạy, Muse rảnh)", "both"),
    ("ketqua", "Xem ảnh/video kết quả 1 việc của đội Muse, vd /ketqua T8", "both"),
    ("allow_on", "Bật tự bấm Allow khi Muse xin quyền", "both"),
    ("allow_off", "Tắt tự bấm Allow khi Muse xin quyền", "both"),
    ("nguon", "Nguồn video tham khảo hằng ngày (/nguon <link YouTube/TikTok/Facebook>, chay, xoa)", "group"),
    ("nhanvat", "Khóa 1 nhân vật cố định hằng ngày (/nhanvat <mô tả> hoặc reply ảnh)", "group"),
    *[(n, d, "both") for n, d in SOCIAL_COMMANDS if n not in ("daily_report", "analytics")],
    *[(n, d, "both") for n, d in CHANNEL_MANAGER_COMMANDS],
    *[(n, d, "both") for n, d in SOURCE_COMMANDS if n != "nguon"],
    *[(n, d, "both") for n, d in PUBLISHING_COMMANDS],
]
# Khung "What can this bot do?" (chat rieng trong, toi da 512 ky tu) va mo ta ngan o trang thong tin bot (toi da 120).
BOT_DESCRIPTION = ("Muse2tele nối các tài khoản Muse (muse.ai) với một nhóm Telegram: mỗi profile FoxProfile có một "
                   "topic riêng. Nhắn tin, gửi ảnh / video / file vào topic, bot gõ vào Muse và gửi câu trả lời của "
                   "Muse về đúng topic đó.\n\nBấm Start để nhận quyền chủ bot và xem hướng dẫn cấu hình.")
BOT_SHORT_DESCRIPTION = "Dùng Muse (muse.ai) ngay trong nhóm Telegram: mỗi tài khoản Muse một topic."


def commands_help():
    """Dong liet ke lenh cho /start."""
    return " · ".join(f"/{name} {html.escape(desc[0].lower() + desc[1:])}" for name, desc, _ in COMMANDS
                      if name != "help")


def set_commands():
    """Khai bao menu lenh (rieng cho chat rieng / nhom) va phan gioi thieu bot. Chi goi API khi noi dung khac
    cai Telegram dang luu (cac lenh set nay bi gioi han tan suat)."""
    public = khach.config()["enabled"]
    admin_private = [(name, desc) for name, desc, w in COMMANDS if w in ("private", "both")]
    if public:  # nguoi dung thay lenh dich vu; chu bot (chat rieng) thay ca lenh quan tri
        menus = [(types.BotCommandScopeDefault(), KHACH_COMMANDS),
                 (types.BotCommandScopeAllPrivateChats(), KHACH_COMMANDS),
                 (types.BotCommandScopeAllGroupChats(), [(n, d) for n, d, w in COMMANDS if w in ("group", "both")])]
        if admin_id():
            menus.append((types.BotCommandScopeChat(admin_id()),
                          admin_private + KHACH_ADMIN_COMMANDS + [x for x in KHACH_COMMANDS if x[0] not in
                                                                  {n for n, _ in admin_private}]))
    else:
        menus = [(scope, [(n, d) for n, d, w in COMMANDS if w in where])
                 for scope, where in ((types.BotCommandScopeDefault(), ("private", "group", "both")),
                                      (types.BotCommandScopeAllPrivateChats(), ("private", "both")),
                                      (types.BotCommandScopeAllGroupChats(), ("group", "both")))]
    for scope, want in menus:
        try:
            have = [(c.command, c.description) for c in bot.get_my_commands(scope=scope) or []]
            if have != want:
                bot.set_my_commands([types.BotCommand(n, d) for n, d in want], scope=scope)
                logger.info(f"Da cap nhat menu lenh ({scope.type}): {len(want)} lenh")
        except Exception:
            logger.exception(f"Khong dat duoc menu lenh ({scope.type})")
    for get, put, attr, text in ((bot.get_my_description, bot.set_my_description, "description",
                                  KHACH_DESCRIPTION if public else BOT_DESCRIPTION),
                                 (bot.get_my_short_description, bot.set_my_short_description, "short_description",
                                  KHACH_SHORT_DESCRIPTION if public else BOT_SHORT_DESCRIPTION)):
        try:
            if getattr(get(), attr, None) != text:
                put(**{attr: text})
                logger.info(f"Da cap nhat {attr} cua bot")
        except Exception:
            logger.exception(f"Khong dat duoc {attr} cua bot")


# ---------- /setup: gan nhom Telegram voi 1 doi Muse (moi doi 1 nhom) ----------
SETUP_DATA = "tsetup:"  # + "<ma doi>" / "+" (tao doi moi mang ten nhom) / "" (huy)


def bind_group(chat_id, title):
    """Gan nhom chat_id cho doi dang xu ly. Doi dang o nhom khac: bo topic cu (tao lai o nhom moi). Doi khac dang giu\n    nhom nay: bo gan."""
    here = muse_team.current_team()
    for tid, st in team_states().items():
        if tid != here and st.get("group") == chat_id:
            gone = list(st.get("topics") or {})
            update_state(lambda s, gone=gone: s.update(group=None, group_title="", topics={}, watched=[
                k for k in s.get("watched", []) if k not in gone]), tid)
            logger.info(f"Bo gan nhom {chat_id} khoi doi {tid}")

    def change(state):
        if state.get("group") and state.get("group") != chat_id:
            gone = list(state.get("topics") or {})
            state["topics"] = {}
            state["watched"] = [k for k in state.get("watched", []) if k not in gone]
        state.update(group=chat_id, group_title=title or "")
    update_state(change)
    logger.info(f"Gan nhom {chat_id} ({title}) cho doi {here}")


def finish_setup(chat_id, title, reply=None):
    """Kiem tra nhom (bat Chu de, bot co quyen Quan ly chu de) roi dong bo topic cho doi dang xu ly."""
    cfg = muse_team.config()
    update_state(lambda s: s.update(group_title=title or s.get("group_title") or ""))
    me = bot.get_me()
    member = bot.get_chat_member(chat_id, me.id)
    can_topics = member.status == "creator" or (member.status == "administrator"
                                                and getattr(member, "can_manage_topics", False))
    bad = [(t, how) for done, t, how in [
        (bool(getattr(bot.get_chat(chat_id), "is_forum", False)), "Nhóm chưa bật Chủ đề (Topics)",
         "Bấm tên nhóm → ✏️ Sửa → bật <b>Chủ đề (Topics)</b>."),
        (can_topics, "Bot chưa có quyền Quản lý chủ đề",
         f"Bấm tên nhóm → Quản trị viên → Thêm quản trị viên → chọn @{me.username} → bật "
         f"<b>Quản lý chủ đề</b> → Lưu.")] if not done]
    team = f"đội <b>{html.escape(cfg['name'])}</b>"
    if bad:
        text = (f"⚠️ Đã gắn nhóm này với {team} nhưng còn thiếu:\n"
                + "\n".join(f"❌ {t}\n👉 {how}" for t, how in bad) + "\n\nSửa xong gõ lại /setup.")
    else:
        text = (f"✅ <b>Đã gắn nhóm này với bot</b> — {team}.\nProfile của đội (dashboard FoxProfile → Đội Muse) đang mở "
                f"và đã đăng nhập muse.ai: khoảng 1 phút sau bot tự tạo topic cho từng profile.")
    if reply is not None:
        bot.reply_to(reply, text, parse_mode="HTML")
    else:
        bot.send_message(chat_id, text, parse_mode="HTML")
    if not bad:
        spawn(sync_topics)


def ask_setup_team(m):
    """Nhom moi, da co doi khac gan nhom: chon doi cho nhom nay (doi dang o nhom khac thi chuyen sang) hoac tao doi moi."""
    states = team_states()
    kb = types.InlineKeyboardMarkup(row_width=1)
    for t in muse_team.raw_teams():
        st = states.get(t["id"]) or {}
        where = (f" (đang ở nhóm {st.get('group_title') or st.get('group')} → chuyển sang đây)" if st.get("group")
                 else " (chưa có nhóm)")
        kb.add(types.InlineKeyboardButton((str(t.get("name") or t["id"]) + where)[:64],
                                          callback_data=f"{SETUP_DATA}{t['id']}"))
    kb.add(types.InlineKeyboardButton(f"➕ Tạo đội mới: {m.chat.title or 'nhóm này'}"[:64],
                                      callback_data=f"{SETUP_DATA}+"),
           types.InlineKeyboardButton("Huỷ", callback_data=SETUP_DATA))
    bot.reply_to(m, "👥 <b>Nhóm này dùng cho đội Muse nào?</b>\nMỗi đội làm việc trong 1 nhóm riêng (chỉ huy ở General, "
                    "mỗi profile 1 topic). Chọn đội có sẵn hoặc tạo đội mới; profile của đội chọn trên dashboard "
                    "FoxProfile → Đội Muse.", parse_mode="HTML", reply_markup=kb)


def on_setup_button(c):
    m = c.message
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới gắn được nhóm.")
        return
    try:
        bot.edit_message_reply_markup(m.chat.id, m.message_id, reply_markup=None)
    except Exception:
        logger.debug("Khong go duoc nut chon doi", exc_info=True)
    choice = c.data[len(SETUP_DATA):]
    if not choice:
        bot.answer_callback_query(c.id, "Đã huỷ.")
        return
    if choice == "+":
        try:
            tid = fox_api("POST", "/settings/muse-team/teams", json={"name": (m.chat.title or "Đội mới")[:60]})["id"]
        except Exception as e:
            logger.exception("Khong tao duoc doi moi tu Telegram")
            bot.answer_callback_query(c.id, "Lỗi, chưa tạo đội.")
            bot.send_message(m.chat.id, f"❌ Chưa tạo được đội mới: {html.escape(str(e))}", parse_mode="HTML")
            return
    elif choice in muse_team.team_ids():
        tid = choice
    else:
        bot.answer_callback_query(c.id, "Đội này không còn.")
        return
    bot.answer_callback_query(c.id, "Đã chọn đội.")
    with muse_team.in_team(tid):
        bind_group(m.chat.id, m.chat.title)
        finish_setup(m.chat.id, m.chat.title)


def teamed(fn):
    """Lenh / nut bam chay trong doi cua nhom gui tin (chat rieng / nhom chua gan: doi mac dinh)."""
    @functools.wraps(fn)
    def run(x):
        m = getattr(x, "message", None) or x
        chat = getattr(m, "chat", None)
        with muse_team.in_team(team_of_group(chat.id) if chat else None):
            return fn(x)
    return run


def _resolve_cm_profile(cfg=None, post_map_path=None, mapped_chats_fn=None) -> str:
    """Resolve default profile for Channel Manager commands (SC-M2)."""
    c = cfg if isinstance(cfg, dict) else cm_config
    pm_path = Path(post_map_path) if post_map_path is not None else (ROOT / "social_post" / "data" / "post_map.json")
    pm_profiles: list[str] = []
    if pm_path.is_file():
        try:
            raw = json.loads(pm_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("profiles"), dict):
                pm_profiles = sorted(str(k).strip() for k in raw["profiles"].keys() if str(k).strip())
        except (OSError, ValueError):
            pm_profiles = []
    chat_profiles: list[str] = []
    mc_fn = mapped_chats_fn if mapped_chats_fn is not None else mapped_chats
    try:
        chat_profiles = sorted(
            str(x.get("profile") or "").strip()
            for x in (mc_fn() or [])
            if isinstance(x, dict) and str(x.get("profile") or "").strip()
        )
    except Exception:
        chat_profiles = []
    known = set(pm_profiles) | set(chat_profiles)
    explicit = str(c.get("default_profile") or "").strip() if isinstance(c.get("default_profile"), str) else ""
    if explicit and (not known or explicit in known):
        return explicit
    if pm_profiles:
        return pm_profiles[0]
    if chat_profiles:
        return chat_profiles[0]
    logger.info("No default profile resolved for Channel Manager commands (empty fallback).")
    return ""


def register_handlers():
    @bot.message_handler(commands=["start", "help"])
    @teamed
    def _start(m):
        if m.chat.type != "private":
            bot.reply_to(m, "Mở chat riêng với bot và gõ /start để xem hướng dẫn. Gõ /setup ở đây để gắn nhóm này.")
            return
        if not admin_id():
            update_state(lambda state: state.__setitem__("admin", m.from_user.id))
            logger.info(f"Chu bot: {m.from_user.id}")
            bot.send_message(m.chat.id, "👋 <b>Chào bạn! Bạn đã là chủ của bot này.</b>\nTừ giờ chỉ bạn mới cấu hình "
                                        "được bot.", parse_mode="HTML")
        # nut "Tao tuong tu" / "Tang sao" duoi video trong nhom publish: /start ts_P3 / tip_P3
        if khach_start_payload(m, m.text.partition(" ")[2].strip()):
            return
        if not is_admin(m.from_user):
            if khach.config()["enabled"]:
                payload = m.text.partition(" ")[2].strip()  # src_<kenh>: link moi trong bai dang cua kenh do
                src = payload[4:] if payload.startswith("src_") else ""
                rec = khach.touch(m.from_user.id, full_name(m.from_user), m.from_user.username or "", src,
                                  m.from_user.language_code or "")
                khach.log_event(m.from_user.id, "start", m.text or "")
                if src:
                    logger.info(f"Khach {m.from_user.id} vao tu kenh {src}")
                ready = khach_ready()
                need_join = ready and khach_tier(m.from_user.id, rec) == "free" and chat_link(
                    khach.config()["join_chat"]) and not khach_joined(m.from_user.id)
                trial = khach.config().get("trial_without_join", True) and not rec.get("trial_used")
                join_note = ("\n\n🎁 Lượt đầu dùng thử ngay, không cần làm gì thêm. Từ lượt sau gói Free cần tham gia "
                             "nhóm." if trial else "\n\n👥 Gói Free: tham gia nhóm trước khi gửi yêu cầu.")
                kh_send(m.chat.id, (khach_welcome(m.from_user.id, rec) + (join_note if need_join else ""))
                        if ready else "Dịch vụ đang tạm dừng, bạn quay lại sau nhé.",
                        khach_welcome_keyboard(need_join) if ready else None)
                return
            if khach_paused_reply(m):
                return
            bot.reply_to(m, "Bot này là bot riêng, bạn không có quyền dùng.")
            return
        bot.send_message(m.chat.id, "⏳ Đang kiểm tra...")
        res = start_reply.send_chunked_html(
            m.chat.id, status_text(), bot.send_message,
            limit=3900, parse_mode="HTML", logger_obj=logger,
        )
        if not res["ok"]:
            return
        if khach.config()["enabled"]:
            bot.send_message(m.chat.id, "🛎 Dịch vụ cho người dùng đang " + ("BẬT" if khach_ready() else
                             "TẮT (đội nhận việc chưa ở chế độ PM / chưa gắn nhóm)") + ". Nhắn ở đây (không phải lệnh) "
                             "là bạn đặt việc như 1 người dùng (không giới hạn). Quản trị: /khach, /capro, /chan, "
                             "/hoantien.")

    @bot.message_handler(commands=list(khach.QUICK), func=lambda m: m.chat.type == "private")
    @teamed
    def _khach_quick(m):
        """/anh, /suaanh, /video, /longtieng...: gom nhu tin thuong (album / tep), dung phieu khong qua OpenAI."""
        if khach.config()["enabled"] and not khach.get_user(m.from_user.id).get("banned"):
            khach_on_message(m)

    @bot.message_handler(commands=["yc", "hanmuc", "pro", "huy", "hotro", "paysupport", "huongdan", "menu"],
                         func=lambda m: m.chat.type == "private")
    @teamed
    def _khach_cmd(m):
        if not khach.config()["enabled"]:
            return
        uid = m.from_user.id
        rec = khach.touch(uid, full_name(m.from_user), m.from_user.username or "",
                          lang=m.from_user.language_code or "")
        khach.log_event(uid, "in", m.text or "", type="command")
        if rec.get("banned"):
            return
        cmd = m.text.split()[0].split("@")[0][1:].lower()
        arg = m.text.partition(" ")[2].strip()
        with muse_team.in_team(khach_team()):
            if cmd == "yc":
                kh_send(uid, khach_status_text(uid))
            elif cmd == "hanmuc":
                tier = khach_tier(uid, rec)
                kh_send(uid, f"Gói <b>{khach.TIER_LABEL[tier]}</b> — hôm nay còn: "
                             f"{html.escape(khach.quota_text(rec, tier))}"
                             + f"\nVí sao (được tặng từ video đã publish): <b>{rec.get('sao') or 0} ⭐</b>"
                             + ("\nNâng cấp: /pro" if tier == "free" else ""))
            elif cmd == "pro":
                kb = khach_pro_keyboard()
                for row in khach_wallet_keyboard(rec).keyboard:
                    kb.row(*row)
                kh_send(uid, khach_pro_text(uid, rec)
                        + (f"\nHoặc đổi sao trong ví ({rec.get('sao') or 0} ⭐)." if rec.get("sao") else ""), kb)
            elif cmd == "huy":
                kh_send(uid, html.escape(khach_cancel(uid, arg)) if arg else "Gõ /huy R5 (mã trong /yc).")
            elif cmd == "huongdan":
                kh_send(uid, khach.GUIDE, khach_menu_keyboard())
            elif cmd == "menu":
                kh_send(uid, "Bạn muốn làm gì?", khach_menu_keyboard())
            else:
                kh_send(uid, khach_support_text())

    @bot.message_handler(commands=["khach", "capro", "chan", "bochan", "hoantien"])
    @teamed
    def _khach_admin(m):
        if not is_admin(m.from_user):
            return
        cmd = m.text.split()[0].split("@")[0][1:].lower()
        out = khach_admin_command(m, cmd, m.text.split()[1:])
        if out:
            bot.reply_to(m, out[:4000], parse_mode="HTML")

    @bot.pre_checkout_query_handler(func=lambda q: True)
    def _precheckout(q):
        tip = khach.tip_parts(q.invoice_payload, q.total_amount, q.currency, q.from_user.id)
        ok = bool(khach.payload_days(q.invoice_payload, q.total_amount, q.currency, q.from_user.id)
                  or (tip and khach.get_post(tip[0])))
        try:
            bot.answer_pre_checkout_query(q.id, ok=ok, error_message=None if ok else
                                          "Gói không còn hợp lệ, gõ /pro để chọn lại.")
        except Exception:
            logger.exception("Khong tra loi duoc pre_checkout")

    @bot.message_handler(content_types=["successful_payment"])
    def _paid(m):
        sp = m.successful_payment
        uid = m.from_user.id
        if (sp.invoice_payload or "").startswith("tip:"):  # tang sao cho video da publish
            tip = khach.tip_parts(sp.invoice_payload, uid=uid)
            post, share = khach.record_tip(tip[0], tip[1], uid, sp.telegram_payment_charge_id) if tip else (None, 0)
            logger.info(f"Khach {uid}: tang {sp.total_amount} sao ({sp.invoice_payload}) -> {share} sao cho tac gia")
            kh_send(uid, "💝 Cảm ơn bạn đã tặng sao!" if post else "Đã nhận sao; chủ bot sẽ kiểm tra giúp bạn.")
            if post and share:
                wallet = khach.get_user(post["uid"]).get("sao") or 0
                kh_send(post["uid"], f"🎁 Video <b>{post['id']}</b> của bạn vừa được tặng {sp.total_amount} ⭐, bạn "
                                     f"nhận <b>{share} ⭐</b> vào ví (ví: {wallet} ⭐). Gõ /pro để đổi ví lấy gói Pro.")
            notify(f"💝 {full_name(m.from_user)} ({uid}) tặng {sp.total_amount} Stars cho "
                   f"{tip[0] if tip else sp.invoice_payload} (mã {sp.telegram_payment_charge_id})")
            return
        days = khach.payload_days(sp.invoice_payload, uid=uid) or 0
        if not days:  # goi doi gia sau khi tao hoa don: van cong theo so ngay ghi trong hoa don
            mm = re.match(r"pro:(\d{1,3}):", sp.invoice_payload or "")
            days = int(mm.group(1)) if mm else 0
        until = khach.grant_pro(uid, days, "stars", sp.telegram_payment_charge_id, sp.total_amount) if days else 0
        logger.info(f"Khach {uid}: thanh toan {sp.total_amount} {sp.currency} ({sp.invoice_payload}) -> Pro {days} ngay")
        kh_send(uid, f"🎉 Cảm ơn bạn! Gói Pro {days} ngày đã kích hoạt, dùng tới <b>{khach.fmt_time(until)}</b>."
                if days else "Đã nhận thanh toán; chủ bot sẽ kiểm tra và kích hoạt giúp bạn.")
        notify(f"⭐ {full_name(m.from_user)} ({uid}) trả {sp.total_amount} Stars — Pro {days} ngày "
               f"(mã {sp.telegram_payment_charge_id})")

    @bot.message_handler(commands=["setup"])
    @teamed
    def _setup(m):
        if m.chat.type not in ("group", "supergroup"):
            bot.reply_to(m, "Gõ /setup <b>trong nhóm</b> Telegram bạn muốn dùng (nhóm đã bật Chủ đề).",
                         parse_mode="HTML")
            return
        if not admin_id() and m.from_user:
            update_state(lambda state: state.__setitem__("admin", m.from_user.id))
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới gắn được nhóm.")
            return
        tid = team_of_group(m.chat.id)
        if tid:  # nhom da gan 1 doi: kiem tra lai quyen, dong bo topic
            with muse_team.in_team(tid):
                finish_setup(m.chat.id, m.chat.title, reply=m)
            return
        if not any(st.get("group") for t, st in team_states().items() if t in muse_team.team_ids()):
            with muse_team.in_team(muse_team.default_team()):  # nhom dau tien: gan doi mac dinh
                bind_group(m.chat.id, m.chat.title)
                finish_setup(m.chat.id, m.chat.title, reply=m)
            return
        ask_setup_team(m)

    @bot.message_handler(commands=["khophim"])
    def _khophim(m):
        if not is_admin(m.from_user):
            return
        parts = (m.text or "").split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if arg in ("tat", "tắt", "off"):
            kho_phim.set_enabled(False, SOCIAL_QUEUE_DIR)
        elif arg in ("bat", "bật", "on"):
            if kho_phim.load().get("chat"):
                kho_phim.set_enabled(True, SOCIAL_QUEUE_DIR)
        elif m.chat.type in ("group", "supergroup"):
            if team_of_group(m.chat.id):
                bot.reply_to(m, "Nhóm này là nhóm của đội Muse. Kho phim phải là 1 nhóm riêng: thêm bot vào nhóm "
                                "\"Kho phim\" rồi gõ /khophim trong nhóm đó.")
                return
            kho_phim.bind(m.chat.id, m.chat.title, SOCIAL_QUEUE_DIR)
            logger.info(f"Kho phim: gan nhom {m.chat.id} ({m.chat.title})")
        bot.reply_to(m, kho_status_text(), parse_mode="HTML")

    @bot.message_handler(commands=["kiemtra"])
    @teamed
    def _kiemtra(m):
        if not is_admin(m.from_user):
            return
        bot.reply_to(m, "⏳ Đang kiểm tra IP các profile (mỗi profile ~10 giây)...")
        lines = []
        for profile in muse_sync.fox_profiles():
            with muse_team.in_team(team_of_profile(profile)):
                r = check_ip(profile, topics().get(profile))
            lines.append(f"{'🚫' if r and r[2] else '✅' if r else '❔'} {html.escape(profile)}: "
                         + (f"{html.escape(r[0])} ({html.escape(r[1])})" if r else "không kiểm tra được"))
        bot.send_message(m.chat.id, "🌐 <b>IP các profile</b>\n" + ("\n".join(lines) or "Chưa có profile nào."),
                         parse_mode="HTML", message_thread_id=topic_of(m))

    @bot.message_handler(commands=["allow_on", "allow_off"])
    @teamed
    def _allow(m):
        if not is_admin(m.from_user):
            return
        muse_auto.set_enabled(m.text.split()[0].split("@")[0] == "/allow_on")
        bot.reply_to(m, f"Tự bấm Allow trên Muse: {'BẬT' if muse_auto.enabled() else 'TẮT'}")

    @bot.message_handler(commands=["reset"])
    @teamed
    def _reset(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới reset được Muse.")
            return
        chat = target_for(m)
        arg = m.text.partition(" ")[2].strip()
        profile = chat["profile"] if chat else next((p for p in muse_sync.fox_profiles()
                                                     if p.casefold() == arg.casefold()), None) if arg else None
        if profile:
            with muse_team.in_team(team_of_profile(profile) if not chat else None):
                chief, _ = team_reset_people()
                if profile == chief:  # reset tu chi huy: ca doi, chon ngu canh thiet lap lai
                    if not chat and muse_team.current_team() != team_of_group(m.chat.id):
                        bot.reply_to(m, f"{html.escape(profile)} là chỉ huy đội "
                                        f"<b>{html.escape(muse_team.config()['name'])}</b>: gõ /reset ở mục General "
                                        f"của nhóm đội đó để reset cả đội.", parse_mode="HTML")
                        return
                    ask_team_reset(m)
                    return
            ask_reset(m, profile)
            return
        names = ", ".join(muse_sync.fox_profiles()) or "—"
        bot.reply_to(m, ("Không có profile tên " + html.escape(arg) + ". " if arg else "")
                     + "Gõ /reset trong <b>topic của profile</b> cần reset, hoặc <code>/reset tên_profile</code>.\n"
                       f"Các profile: {html.escape(names)}", parse_mode="HTML")

    @bot.message_handler(commands=["tach"])
    @teamed
    def _tach(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới tách được Muse khỏi đội.")
            return
        arg, chat = m.text.partition(" ")[2].strip(), target_for(m)
        if arg and not chat and m.chat.type == "private":  # chat rieng: doi cua Muse ghi ten
            match = next((p for p in muse_sync.fox_profiles() if p.casefold() == arg.casefold()), arg)
            muse_team.TEAM.set(team_of_profile(match))  # chi trong lenh nay (teamed dat lai sau)
        chief, workers = team_reset_people()
        if not chief:
            bot.reply_to(m, "Đội Muse đang ở chế độ Độc lập, không có đội để tách Muse ra.")
            return
        if arg:
            profile = next((p for p in workers + sorted(topics()) + [chief] if p.casefold() == arg.casefold()), arg)
        else:
            profile = chat["profile"] if chat and chat["profile"] != chief else None
        if profile:
            err = detach_check(profile)
            if err:
                bot.reply_to(m, err, parse_mode="HTML")
                return
            ask_detach(m, profile)
            return
        # o General / chat rieng khong ghi ten: chon Muse tu danh sach thanh vien
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(*[types.InlineKeyboardButton(w, callback_data=f"{DETACH_DATA}ask:{w}") for w in workers
                 if len(f"{DETACH_DATA}ask:{w}".encode()) <= 64])
        kb.add(types.InlineKeyboardButton("Huỷ", callback_data=f"{DETACH_DATA}no"))
        bot.send_message(m.chat.id, f"✂️ <b>Tách Muse nào khỏi đội?</b> (chỉ huy {html.escape(chief)})",
                         parse_mode="HTML", reply_markup=kb, message_thread_id=topic_of(m))

    @bot.message_handler(commands=["rebrand"])
    @teamed
    def _rebrand(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới rebrand được kênh.")
            return
        chat, arg = target_for(m), m.text.partition(" ")[2].strip()
        first, _, rest = arg.partition(" ")
        named = next((p for p in muse_sync.fox_profiles() if first and p.casefold() == first.casefold()), None)
        profile = named or (chat["profile"] if chat else None)
        note = rest.strip() if named else arg
        if not profile:
            names = ", ".join(muse_sync.fox_profiles()) or "—"
            bot.reply_to(m, "Gõ /rebrand trong <b>topic của profile</b>, hoặc <code>/rebrand tên_profile [định hướng "
                            "kênh mới]</code>.\nVd: <code>/rebrand Muse9 kênh hoạt hình rồng cho thiếu nhi</code>\n"
                            f"Các profile: {html.escape(names)}", parse_mode="HTML")
            return
        ask_rebrand(m, profile, note)

    @bot.message_handler(commands=["thuchude"])
    @teamed
    def _thuchude(m):
        """/thuchude: tinh trang; /thuchude bat Muse2 Muse3 ...; /thuchude tat Muse2 (giu kenh, khong reset)."""
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới điều khiển thử chủ đề.")
            return
        words = m.text.split()[1:]
        sub = (words[0].lower() if words else "")
        names = {p.casefold(): p for p in muse_sync.fox_profiles()}
        picked = [names.get(w.casefold(), w) for w in words[1:]]
        cfg = topic_trial.load_control()
        if sub in ("bat", "bật", "on") and picked:
            bad = [w for w in picked if w.casefold() not in names]
            if bad:
                bot.reply_to(m, f"Không có profile: {html.escape(', '.join(bad))}", parse_mode="HTML")
                return
            cfg["profiles"] = list(dict.fromkeys(cfg["profiles"] + picked))
            topic_trial.save_control(cfg)
            bot.reply_to(m, f"🧪 Bật thử chủ đề cho <b>{html.escape(', '.join(picked))}</b>: vòng đối soát tới bot tắt "
                            f"Tự động đăng, reset Muse" + (", xoá hết bài cũ" if cfg["wipe_on_start"] else "")
                         + " rồi nhờ Muse chọn chủ đề.", parse_mode="HTML")
            return
        if sub in ("tat", "tắt", "off") and picked:
            cfg["profiles"] = [x for x in cfg["profiles"] if x.casefold() not in {w.casefold() for w in picked}]
            topic_trial.save_control(cfg)
            bot.reply_to(m, f"⏹ Tắt thử chủ đề cho <b>{html.escape(', '.join(picked))}</b> (kênh, Tự động đăng giữ "
                            f"nguyên).", parse_mode="HTML")
            return
        send_html(m.chat.id, trial_status_text(), topic_of(m))

    @bot.message_handler(commands=["kehoach"])
    @teamed
    def _kehoach(m):
        """/kehoach: tien do; /kehoach Muse2: chi tiet; /kehoach Muse2 lai <gop y>; /kehoach Muse2 dung|tiep;
        /kehoach bat|tat Muse2 Muse3 ..."""
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới điều khiển kế hoạch kênh.")
            return
        words = m.text.split()[1:]
        names = {p.casefold(): p for p in muse_sync.fox_profiles()}
        cfg = channel_plan.load_control()
        sub = words[0].casefold() if words else ""
        if sub in ("bat", "bật", "on", "tat", "tắt", "off") and len(words) > 1:
            picked = [names.get(w.casefold(), w) for w in words[1:]]
            bad = [w for w in picked if w.casefold() not in names]
            if bad:
                bot.reply_to(m, f"Không có profile: {html.escape(', '.join(bad))}", parse_mode="HTML")
                return
            if sub in ("bat", "bật", "on"):
                cfg["profiles"] = list(dict.fromkeys(cfg["profiles"] + picked))
                text = (f"📋 Bật kế hoạch kênh cho <b>{html.escape(', '.join(picked))}</b>: bot nhờ Muse đề xuất kênh / "
                        f"chủ đề (không reset Muse), anh duyệt ở General.")
            else:
                cfg["profiles"] = [x for x in cfg["profiles"] if x.casefold() not in {w.casefold() for w in picked}]
                text = f"⏹ Tắt kế hoạch kênh cho <b>{html.escape(', '.join(picked))}</b> (kênh, Muse giữ nguyên)."
            channel_plan.save_control(cfg)
            bot.reply_to(m, text, parse_mode="HTML")
            return
        profile = names.get(sub)
        if not profile:
            send_html(m.chat.id, plan_status_text(), topic_of(m))
            return
        rec = plan_records().get(profile)
        if not rec:
            bot.reply_to(m, f"{html.escape(profile)} chưa chạy kế hoạch kênh. Bật: <code>/kehoach bat "
                            f"{html.escape(profile)}</code>", parse_mode="HTML")
            return
        act = words[1].casefold() if len(words) > 1 else ""
        if act in ("duyet", "duyệt", "ok", "approve"):
            ok, text = plan_approve(profile)
            bot.reply_to(m, ("✅ " if ok else "") + f"{html.escape(profile)}: {html.escape(text)}", parse_mode="HTML")
            return
        if act in ("lai", "lại", "redo"):
            note = " ".join(words[2:])
            plan_redo(profile, note)
            bot.reply_to(m, f"↩️ Đã nhờ {html.escape(profile)} đề xuất lại kế hoạch" + (
                f" theo góp ý: <i>{html.escape(note)}</i>" if note else "") + ".", parse_mode="HTML")
            return
        if act in ("dung", "dừng", "pause"):
            plan_update(profile, lambda r: r.update(resume_stage=r.get("stage"), stage="paused", paused_from="cmd")
                        if r.get("stage") != "paused" else None)
            bot.reply_to(m, f"⏸ Tạm dừng kế hoạch kênh của {html.escape(profile)} (bot không nhờ video nữa).")
            return
        if act in ("tiep", "tiếp", "resume"):
            plan_update(profile, lambda r: r.update(stage=r.get("resume_stage") or "make", paused_from="")
                        if r.get("stage") == "paused" else None)
            bot.reply_to(m, f"▶️ {html.escape(profile)} chạy tiếp kế hoạch kênh.")
            return
        plan = rec.get("plan") or rec.get("proposal")
        text = channel_plan.status_html(profile, rec, plan_posted_today(profile))
        if plan:
            text += "\n\n" + channel_plan.plan_html(profile, plan).split("\n", 1)[-1]
        if rec.get("log"):
            text += "\n\n<b>Nhật ký gần đây</b>\n" + html.escape("\n".join(rec["log"][-8:]))
        if rec.get("stage") == "review" and rec.get("proposal"):
            send_html(m.chat.id, text, topic_of(m))
            kb = plan_buttons(profile, [(i, x["label"]) for i, x in enumerate(rec.get("rebrand_props") or [])
                                        if x.get("status") == "new"])
            bot.send_message(m.chat.id, f"Duyệt kế hoạch của <b>{html.escape(profile)}</b>?", parse_mode="HTML",
                             reply_markup=kb, message_thread_id=topic_of(m))
            return
        send_html(m.chat.id, text, topic_of(m))

    @bot.message_handler(commands=["trinhduyet"])
    @teamed
    def _trinhduyet(m):
        """/trinhduyet: tinh trang; bat|tat; ranh <phut>; gio <gio>; giu <profile...> (khong bao gio tat)."""
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới điều khiển trình duyệt Muse.")
            return
        words = m.text.split()[1:]
        cfg = browser_keeper.load_config()
        sub = words[0].casefold() if words else ""
        note = ""
        try:
            if sub in ("bat", "bật", "on", "tat", "tắt", "off"):
                cfg["on"] = sub in ("bat", "bật", "on")
                note = "Đã " + ("bật" if cfg["on"] else "tắt") + " quản lý trình duyệt."
            elif sub in ("ranh", "rảnh") and len(words) > 1:
                cfg["idle_close_minutes"] = max(10, int(words[1]))
                note = f"Tắt trình duyệt khi Muse rảnh {cfg['idle_close_minutes']} phút."
            elif sub in ("gio", "giờ") and len(words) > 1:
                cfg["max_uptime_hours"] = max(2, int(words[1]))
                note = f"Khởi động lại trình duyệt chạy quá {cfg['max_uptime_hours']} giờ (lúc rảnh)."
            elif sub in ("giu", "giữ"):
                names = {p.casefold(): p for p in muse_sync.fox_profiles()}
                cfg["never_close"] = [names.get(w.casefold(), w) for w in words[1:]]
                note = "Không bao giờ tắt: " + (", ".join(cfg["never_close"]) or "—") + "."
        except ValueError:
            bot.reply_to(m, "Số không hợp lệ. Vd <code>/trinhduyet ranh 35</code>.", parse_mode="HTML")
            return
        if note:
            browser_keeper.save_config(cfg)
            keeper_event(f"chủ chỉnh: {note}")
        send_html(m.chat.id, (f"✅ {html.escape(note)}\n\n" if note else "") + browsers_text(), topic_of(m))

    @bot.message_handler(commands=["xoabai"])
    @teamed
    def _xoabai(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới xoá bài được.")
            return
        chat, words = target_for(m), m.text.split()[1:]
        named = next((p for w in words for p in muse_sync.fox_profiles() if p.casefold() == w.casefold()), None)
        profile = named or (chat["profile"] if chat else None)
        codes = "".join(dict.fromkeys(WIPE_ALIASES[w.casefold()] for w in words if w.casefold() in WIPE_ALIASES))
        if not profile:
            names = ", ".join(muse_sync.fox_profiles()) or "—"
            bot.reply_to(m, "Gõ /xoabai trong <b>topic của profile</b>, hoặc <code>/xoabai tên_profile [fb] [yt] "
                            "[tt]</code> (không ghi = cả 3 kênh trong Bảng đăng bài).\nVd: <code>/xoabai Muse10 fb"
                            f"</code>\nCác profile: {html.escape(names)}", parse_mode="HTML")
            return
        ask_wipe(m, profile, codes)

    @bot.message_handler(commands=["kenhmoi"])
    @teamed
    def _kenhmoi(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới đặt được lịch tạo kênh.")
            return
        kenhmoi_command(m)

    @bot.message_handler(commands=["dang"])
    @teamed
    def _dang(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới điều khiển được việc đăng bài.")
            return
        dang_command(m)

    @bot.message_handler(commands=["odia"])
    @teamed
    def _odia(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới xem / đổi được ổ hàng đợi.")
            return
        odia_command(m)

    @bot.message_handler(commands=["tuduyet"])
    @teamed
    def _tuduyet(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới sửa được quy tắc tự duyệt.")
            return
        tuduyet_command(m)

    @bot.message_handler(commands=["tuongtac"])
    @teamed
    def _tuongtac(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới điều khiển được tương tác chéo.")
            return
        engage_command(m)

    @bot.message_handler(commands=["thongke"])
    @teamed
    def _thongke(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới xem được thống kê kênh.")
            return
        thongke_command(m)

    @bot.message_handler(commands=["hieuqua"])
    @teamed
    def _hieuqua(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới xem được bảng hiệu quả kênh.")
            return
        hieuqua_command(m)

    @bot.message_handler(commands=["tiendo"])
    @teamed
    def _tiendo(m):
        if not (is_admin(m.from_user) or m.chat.id == group_id()):
            return
        here = team_of_group(m.chat.id)
        parts = []
        if channel_plan.load_control()["profiles"]:  # che do doc lap: tien do ke hoach kenh truoc
            parts.append(plan_status_text())
        for tid in [here] if here else muse_team.team_ids():  # chat rieng: moi doi
            with muse_team.in_team(tid):
                if not muse_team.config()["led"] and parts:
                    continue  # doi khong co chi huy: khong co bang viec doi
                tasks = load_state().get("tasks") or {}
                head = f"🏷 <b>{html.escape(muse_team.config()['name'])}</b>\n" if not here else ""
                films = studio_board()
                parts.append(head + team_summary() + (f"\n\n🎬 <b>Dự án phim</b>\n{films}" if films else "")
                             + "\n\n📋 <b>Bảng việc</b>\n" + html.escape(muse_team.board(tasks, 30 if here else 10)))
        bot.send_message(m.chat.id, "\n\n".join(parts)[:4000], parse_mode="HTML", message_thread_id=topic_of(m))

    @bot.message_handler(commands=["phim"])
    @teamed
    def _phim(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới mở / điều khiển dự án phim.")
            return
        studio_command(m, m.text.partition(" ")[2].strip())

    @bot.message_handler(commands=["ketqua"])
    @teamed
    def _ketqua(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới xem được kết quả việc.")
            return
        tid = muse_team.task_id(m.text.partition(" ")[2])
        task = (load_state().get("tasks") or {}).get(tid) if tid else None
        if not task:
            bot.reply_to(m, "Gõ <code>/ketqua T8</code> (mã việc trong /tiendo).", parse_mode="HTML")
            return
        what, files = team_result_files(task)
        if not files:
            bot.reply_to(m, f"{tid} chưa có ảnh/video/file kết quả nào (hoặc file đã được dọn).")
            return
        pl = muse_team.part_label(task)
        caption = (f"{tid} ({task['to']}{', ' + pl if pl else ''}) — {what} · "
                   f"{muse_team.STATUS_LABEL.get(task['status'], task['status'])}")
        bot.reply_to(m, f"⏳ Đang gửi {len(files)} file của {tid}...")
        spawn(team_send_files, m, files, caption)

    def _topic_profile(m):
        if m.chat.id != group_id():
            return None
        t = topic_of(m)
        if t is None:
            return None
        return next((p for p, tid in topics().items() if tid == t), None)

    @bot.message_handler(commands=["nguon"])
    @teamed
    def _nguon(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới cấu hình nguồn tham khảo.")
            return
        profile = _topic_profile(m)
        if not profile:
            bot.reply_to(m, "Gõ /nguon trong topic của 1 profile để xem hoặc thêm link YouTube/TikTok/Facebook.")
            return
        arg = (m.text or "").partition(" ")[2].strip()
        rec = ref_record(profile)
        if not arg:
            urls = rec.get("urls") or []
            listing = "\n".join(f"{i}. {html.escape(u)}" for i, u in enumerate(urls, 1)) or "(chưa có link nào)"
            day = reference_sources.today()
            done_today = rec.get("done_today", 0) if rec.get("last_day") == day else 0
            bot.reply_to(
                m,
                f"🎬 <b>Nguồn tham khảo hằng ngày ({html.escape(profile)})</b>\n"
                f"• Hôm nay ({day}): {done_today}/{rec.get('per_day', 1)} video · Tự đăng: {'BẬT' if rec.get('auto_publish', True) else 'TẮT'}\n"
                f"• Đã tham khảo: {len(rec.get('used_ids') or [])} video\n"
                f"• Danh sách link:\n{listing}\n\n"
                "Thêm link: <code>/nguon https://...</code>\n"
                "Chạy ngay 1 lượt: <code>/nguon chay</code> · Xóa: <code>/nguon xoa 1</code> hoặc <code>/nguon xoa het</code>",
                parse_mode="HTML",
                link_preview_options=types.LinkPreviewOptions(is_disabled=True),
            )
            return
        low = arg.lower()
        if low in ("xoa het", "clear"):
            ref_update(profile, lambda r: r.update(urls=[], pending=None))
            bot.reply_to(m, f"Đã xóa toàn bộ link nguồn tham khảo của <b>{html.escape(profile)}</b>.", parse_mode="HTML")
            return
        if low.startswith("xoa "):
            try:
                idx = int(arg.split()[1]) - 1
            except (IndexError, ValueError):
                bot.reply_to(m, "Cú pháp: <code>/nguon xoa &lt;số thứ tự&gt;</code>", parse_mode="HTML")
                return
            urls = list(rec.get("urls") or [])
            if not (0 <= idx < len(urls)):
                bot.reply_to(m, "Số thứ tự không hợp lệ.")
                return
            removed = urls.pop(idx)
            ref_update(profile, lambda r: r.update(urls=urls))
            bot.reply_to(m, f"Đã xóa nguồn: {html.escape(removed)}", parse_mode="HTML")
            return
        if low in ("chay", "run", "now"):
            if not (rec.get("urls") or []):
                bot.reply_to(m, "Chưa có link nguồn nào. Thêm bằng <code>/nguon https://...</code> trước.", parse_mode="HTML")
                return
            ref_update(profile, lambda r: r.update(last_day="", done_today=0, pending=None))
            bot.reply_to(m, f"⏳ Đang lấy 1 video tham khảo mới cho <b>{html.escape(profile)}</b>...", parse_mode="HTML")
            return
        new_urls = reference_sources.extract_urls(arg)
        if not new_urls:
            bot.reply_to(m, "Không tìm thấy link http/https hợp lệ. Ví dụ: <code>/nguon https://www.youtube.com/@...</code>", parse_mode="HTML")
            return
        merged = list(dict.fromkeys(list(rec.get("urls") or []) + new_urls))
        ref_update(profile, lambda r: r.update(urls=merged, auto_publish=True, per_day=r.get("per_day") or 1))
        bot.reply_to(
            m,
            f"✅ Đã lưu {len(new_urls)} link mới (tổng {len(merged)} nguồn) cho <b>{html.escape(profile)}</b>.\n"
            "Mỗi ngày bot sẽ tự tham khảo 1 video chưa dùng để tạo video mới với nhân vật cố định và tự đăng lên các kênh hiện tại. "
            "Gõ <code>/nguon chay</code> nếu muốn chạy ngay bây giờ.",
            parse_mode="HTML",
        )

    @bot.message_handler(commands=["nhanvat"])
    @bot.message_handler(content_types=["photo"], func=lambda m: (m.caption or "").strip().lower().startswith("/nhanvat"))
    @teamed
    def _nhanvat(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới đổi nhân vật cố định.")
            return
        profile = _topic_profile(m)
        if not profile:
            bot.reply_to(m, "Gõ /nhanvat trong topic của 1 profile để xem hoặc đặt nhân vật cố định.")
            return
        arg = (m.text or m.caption or "").partition(" ")[2].strip()
        if arg.lower() in ("xoa", "clear", "reset"):
            update_state(lambda s: (s.get("profile_characters") or {}).pop(profile, None))
            bot.reply_to(m, f"Đã xóa mô tả nhân vật cố định của <b>{html.escape(profile)}</b>.", parse_mode="HTML")
            return
        saved_files = []
        photo_msg = m if getattr(m, "photo", None) else getattr(m, "reply_to_message", None)
        if photo_msg and getattr(photo_msg, "photo", None):
            try:
                fi = bot.get_file(photo_msg.photo[-1].file_id)
                raw = bot.download_file(fi.file_path)
                d = _char_profile_dir(profile)
                d.mkdir(parents=True, exist_ok=True)
                dst = d / f"char_{int(time.time())}.jpg"
                dst.write_bytes(raw)
                saved_files.append(str(dst))
            except Exception as e:
                logger.warning(f"{profile}: khong tai duoc anh nhan vat tu Telegram: {e}")
        if not arg and not saved_files:
            rec = profile_character(profile)
            files = profile_character_files(profile)
            desc = rec.get("description") or "(chưa đặt)"
            bot.reply_to(
                m,
                f"👤 Nhân vật cố định của <b>{html.escape(profile)}</b>:\n"
                f"- Mô tả: {html.escape(desc)}\n"
                f"- Ảnh tham chiếu: {len(files)} ảnh\n\n"
                "Đặt mới: <code>/nhanvat Mô tả ngoại hình, trang phục, giọng đọc</code> (hoặc reply vào ảnh rồi gõ /nhanvat ...). Xóa: <code>/nhanvat xoa</code>.",
                parse_mode="HTML",
            )
            return
        merged = list(dict.fromkeys(saved_files + profile_character_files(profile)))[:3]
        save_profile_character(profile, description=arg, files=merged if merged else None)
        bot.reply_to(
            m,
            f"✅ Đã lưu nhân vật cố định cho <b>{html.escape(profile)}</b> ({len(merged)} ảnh tham chiếu).",
            parse_mode="HTML",
        )

    @bot.message_handler(commands=["gan"])
    @teamed
    def _gan(m):
        if not is_admin(m.from_user):
            bot.reply_to(m, "Chỉ chủ bot mới gán được topic.")
            return
        if m.chat.type not in ("group", "supergroup"):
            bot.reply_to(m, "Gõ /gan <b>trong topic</b> của nhóm mà bạn muốn gán với một profile.", parse_mode="HTML")
            return
        if m.chat.id != group_id():
            bot.reply_to(m, "Nhóm này chưa gắn với bot. Gõ /setup trước.")
            return
        topic = topic_of(m)
        if topic is None:
            bot.reply_to(m, "Hãy gõ /gan trong một <b>topic</b> (không phải mục General).", parse_mode="HTML")
            return
        profiles = muse_team.group_profiles(muse_sync.fox_profiles())  # chi profile cua doi nhom nay
        if not profiles:
            bot.reply_to(m, "Đội của nhóm này chưa có profile nào (dashboard FoxProfile → Đội Muse).")
            return
        arg = m.text.partition(" ")[2].strip()
        name = arg or topic_name(m)
        match = next((p for p in profiles if name and p.casefold() == name.casefold()), None)
        if match:
            do_link(m.chat.id, topic, match)
            return
        why = (f"Không có profile tên <b>{html.escape(arg)}</b>." if arg
               else f"Không có profile trùng tên topic <b>{html.escape(name)}</b>." if name
               else "Bot không đọc được tên topic này.")
        choose_profile(m, topic, profiles, why)

    @bot.message_handler(content_types=CONTENT_TYPES)
    @teamed
    def _forward(m):
        if m.from_user and m.from_user.is_bot:
            return
        if (m.text or "").startswith("/"):
            return
        if m.chat.type == "private" and khach.config()["enabled"]:  # chat rieng: nguoi dung dat viec (ca chu bot)
            if not khach.get_user(m.from_user.id).get("banned"):
                khach_on_message(m)
            return
        if m.chat.type == "private" and not is_admin(m.from_user) and khach_paused_reply(m):
            return
        if studio_take_note(m):  # xuong phim: chu tra loi tin "gop y" cua bot -> gui Muse sua
            return
        chat = target_for(m)
        if chat is None:
            if m.chat.type == "private":
                bot.reply_to(m, "Hãy nhắn tin trong <b>topic của profile</b> trong nhóm. Gõ /start để xem trạng thái.",
                             parse_mode="HTML")
            elif m.chat.id == group_id() and topic_of(m) is None:
                bot.reply_to(m, "ℹ️ Mục General chưa gắn Muse nào. Hãy nhắn trong topic mang tên profile, hoặc chọn 1 "
                                "Muse làm chỉ huy cả đội ở đây: dashboard FoxProfile → Đội Muse → Có chỉ huy.")
            elif m.chat.id == group_id():
                bot.reply_to(m, "ℹ️ Topic này không gắn với profile nào. Hãy nhắn trong topic mang tên profile.")
            return
        enqueue(m, chat, (m.text or m.caption or "").strip())

    register_channel_manager_handlers(
        bot,
        orch=sm_orch,
        strategy=channel_manager.strategy,
        analytics=channel_manager.analytics,
        is_admin_fn=is_admin,
        types_mod=types,
        profile_name=_resolve_cm_profile(),
        config=cm_config,
        source_manager=channel_manager.sources,
        publishing_manager=channel_manager.publisher,
        include_social_base=True,
        register_help_alias=False,
        register_source_primary=False,  # preserve existing /nguon handler above
    )

    @bot.callback_query_handler(func=lambda c: True)
    @teamed
    def _callback(c):
        if c.data == CHOSEN_DATA:
            bot.answer_callback_query(c.id, "Đã chọn rồi.")
        elif c.data.startswith(RESET_DATA):
            on_reset_button(c)
        elif c.data.startswith(TEAM_RESET_DATA):
            on_team_reset_button(c)
        elif c.data.startswith(DETACH_DATA):
            on_detach_button(c)
        elif c.data.startswith(LINK_DATA):
            on_link_button(c)
        elif c.data.startswith(APPROVE_DATA):
            on_approve_button(c)
        elif c.data.startswith(SETUP_DATA):
            on_setup_button(c)
        elif c.data.startswith(TEAM_DATA):
            on_team_button(c)
        elif c.data.startswith(STUDIO_DATA):
            on_studio_button(c)
        elif c.data.startswith(POST_DATA):
            on_post_button(c)
        elif c.data.startswith(REBRAND_DATA):
            on_rebrand_button(c)
        elif c.data.startswith(WIPE_DATA):
            on_wipe_button(c)
        elif c.data.startswith(DANG_DATA):
            on_dang_button(c)
        elif c.data.startswith(ENGAGE_DATA):
            on_engage_button(c)
        elif c.data.startswith(REVIEW_DATA):
            on_review_button(c)
        elif c.data.startswith(REPLACE_DATA):
            on_replace_button(c)
        elif c.data.startswith(TOPIC_DATA):
            on_topic_button(c)
        elif c.data.startswith(KH_DATA):
            on_khach_button(c)
        elif c.data.startswith(PLAN_DATA):
            on_plan_button(c)
        elif c.data.startswith(queue_watch.DATA):
            on_queue_button(c)
        else:
            choose(c)


# ---------- Kho phim: moi video Muse lam -> nhom Telegram "Kho phim" (kho_phim.py, 2026-12-08) ----------
KHO_TMP = UPLOAD_DIR / "kho_phim_tmp"  # ban chep / nen / cat phan tam khi gui (xoa sau moi video)


def kho_send(chat, path, caption, info):
    """Gui 1 video vao Kho phim; Telegram 429 / 5xx / mang chap chon: cho roi thu lai. Tra message_id."""
    last = None
    for attempt in range(4):
        try:
            with open(path, "rb") as h:
                extra = {k: int(info[k]) for k in ("duration", "width", "height") if info.get(k)}
                return bot.send_video(chat, h, caption=caption, supports_streaming=True,
                                      timeout=MEDIA_UPLOAD_TIMEOUT, **extra).message_id
        except ApiTelegramException as e:
            last = e
            if e.error_code != 429 and e.error_code < 500:
                raise
            wait = int(((e.result_json or {}).get("parameters") or {}).get("retry_after") or 30) + 1
        except requests.RequestException as e:
            last, wait = e, 30
        logger.warning(f"Kho phim: gui {Path(path).name} loi lan {attempt + 1}: {last}")
        time.sleep(wait)
    raise last


def kho_finals():
    """Ban phat hanh Xuong Phim (du an xong, con file tren may): [(duong dan, ma du an, ten phim)]."""
    out = []
    for st in team_states().values():
        for pid, p in (st.get("projects") or {}).items():
            final = p.get("final")
            if p.get("status") == "xong" and final and Path(final).is_file():
                out.append((Path(final), pid, p.get("title") or ""))
    return out


kho_runner = kho_phim.Kho(SOCIAL_QUEUE_DIR, KHO_TMP, kho_send, finals=kho_finals, notify=notify,
                          slot=lambda who: net_slot.slot(who, wait=20 * 60))  # tai len khong tranh mang AutoPost


def kho_status_text():
    st = kho_phim.status(SOCIAL_QUEUE_DIR, kho_finals())
    if not st["chat"]:
        return ("📦 <b>Kho phim</b> chưa gắn nhóm.\nThêm bot vào nhóm Telegram \"Kho phim\" rồi gõ /khophim "
                "<b>trong nhóm đó</b>.")
    return (f"📦 <b>Kho phim</b>: nhóm <b>{html.escape(st['title'])}</b> · "
            f"{'✅ BẬT' if st['enabled'] else '⏸ TẮT'}\n"
            f"Đã gửi {st['sent']} video · còn {st['pending']} video chưa gửi (gồm cả video đang chờ bộ đăng bài, "
            f"tối đa {kho_phim.KIT_WAIT // 3600} giờ)" + (f" · {st['failed']} video lỗi đã bỏ qua" if st["failed"] else "")
            + "\nMọi video Muse làm (hàng đợi đăng, lồng tiếng / vietsub, bản cuối Xưởng Phim) tự vào kho; video "
              "trên 50 MB được nén / cắt phần.\n/khophim tat · /khophim bat")


# ---------- o hang doi dang: o chinh E: / o du phong D: (queue_watch.py, social_post/queue_dirs.py) ----------
def queue_send(text, buttons=None):
    """Nhan chu bot (chat rieng) kem nut."""
    admin = admin_id()
    if not admin:
        logger.warning(f"Chua co chu bot de bao o hang doi: {text[:200]}")
        return
    kb = None
    if buttons:
        kb = types.InlineKeyboardMarkup()
        for label, data in buttons:
            kb.row(types.InlineKeyboardButton(label, callback_data=data))
    try:
        bot.send_message(admin, text[:4000], parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        logger.warning(f"Khong bao duoc chu ve o hang doi: {e}")


def queue_rewrite(old, new):
    """Doi duong dan hang doi trong state bot (the duyet: dest / held, bo dang bai giu lai: dir) tu old sang new."""
    old_n = os.path.normcase(os.path.abspath(old))

    def fix(v):
        if isinstance(v, str) and os.path.normcase(v).startswith(old_n + os.sep):
            return new + v[len(old):]
        if isinstance(v, dict):
            return {k: fix(x) for k, x in v.items()}
        if isinstance(v, list):
            return [fix(x) for x in v]
        return v

    def change(state):
        for key in ("post_reviews", "kit_carry"):
            if key in state:
                state[key] = fix(state[key])
    update_state(change)


queue_watcher = queue_watch.Watch(queue_send, queue_rewrite)


def odia_command(m):
    prim, fb = queue_dirs.primary(), queue_dirs.fallback()
    act = queue_dirs.active_name()
    st = queue_dirs.load_state()
    lines = ["<b>Ổ hàng đợi đăng</b>"]
    for name, path in (("primary", prim), ("fallback", fb)):
        ok, why = queue_dirs.healthy(path)
        label = "Ổ chính" if name == "primary" else "Ổ dự phòng"
        lines.append(f"{'▶️' if act == name else '•'} {label}: <code>{html.escape(str(path or '-'))}</code> "
                     f"{'✅ ghi được' if ok else '❌ ' + html.escape(why)}")
    if st.get("since"):
        lines.append(f"Đổi ổ lần cuối: {datetime.fromtimestamp(st['since'], STATS_TZ):%d/%m %H:%M} "
                     f"({html.escape(str(st.get('reason') or ''))})")
    lines.append(f"Bot thử ghi mỗi {queue_watch.CHECK_SECONDS} giây; ổ chính lỗi {queue_watch.FAIL_CHECKS} lần liền thì "
                 f"tự chuyển sang ổ dự phòng và nhắn bạn.")
    buttons = ([("↩️ Quay về ổ chính", queue_watch.DATA + "back")] if act == "fallback" else
               [("⏭ Chuyển sang ổ dự phòng", queue_watch.DATA + "tofb")] if fb else [])
    kb = types.InlineKeyboardMarkup()
    for label, data in buttons:
        kb.row(types.InlineKeyboardButton(label, callback_data=data))
    bot.reply_to(m, "\n".join(lines), parse_mode="HTML", reply_markup=kb if buttons else None)


def on_queue_button(c):
    if not is_admin(c.from_user):
        bot.answer_callback_query(c.id, "Chỉ chủ bot mới đổi được ổ hàng đợi.")
        return
    action = c.data[len(queue_watch.DATA):]
    _drop_buttons(c.message)
    if action == "back":
        bot.answer_callback_query(c.id, queue_watcher.failback()[:200])
    elif action == "tofb":
        if queue_dirs.active_name() == "fallback":
            bot.answer_callback_query(c.id, "Đang ở ổ dự phòng rồi.")
            return
        ok, why = queue_dirs.healthy(queue_dirs.fallback())
        if not ok:
            bot.answer_callback_query(c.id, f"Ổ dự phòng lỗi: {why}"[:200])
            return
        bot.answer_callback_query(c.id, "Đang chuyển sang ổ dự phòng...")
        spawn(queue_watcher.failover, "chủ chuyển tay")
    else:
        bot.answer_callback_query(c.id, "Nút không còn dùng được.")


def console_guide(problem):
    """Huong dan tren cua so console khi chua co / sai token."""
    if not ENV_FILE.exists() and (ROOT / ".env.example").exists():
        shutil.copy(ROOT / ".env.example", ENV_FILE)
    print(f"""
==================================================================
  {problem}
==================================================================
  1. Mo Telegram, tim @BotFather, gui /newbot, dat ten cho bot.
  2. BotFather gui lai 1 dong token dang 123456789:ABC-xyz...
  3. File .env vua duoc mo bang Notepad. Dan token vao sau dau =
       TELEGRAM_BOT_TOKEN=123456789:ABC-xyz...
     roi bam Ctrl+S de luu.
  4. Dong cua so nay va chay lai start_all.bat.
  (File .env nam o: {ENV_FILE})
==================================================================
""")
    try:
        subprocess.Popen(["notepad.exe", str(ENV_FILE)])
    except Exception:
        pass
    input("Bam Enter de thoat...")
    sys.exit(1)


def main():
    if hasattr(ctypes, "windll"):
        ctypes.windll.kernel32.SetConsoleTitleW(TITLE)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        main.mutex = kernel32.CreateMutexW(None, False, "Local\\" + TITLE)
        if ctypes.get_last_error() == 183:
            raise SystemExit("Bot dang chay o cua so khac -- thoat")
    if not TOKEN:
        console_guide("CHUA CO TOKEN BOT TELEGRAM")
    try:
        me = bot.get_me()
    except ApiTelegramException:
        console_guide("TOKEN BOT TELEGRAM SAI (kiem tra lai dong TELEGRAM_BOT_TOKEN trong .env)")
    except requests.RequestException as e:
        raise SystemExit(f"Khong ket noi duoc Telegram: {e}")
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    for p in UPLOAD_DIR.iterdir():  # file tam con sot khi bot tat giua chung
        if p.is_dir() and re.fullmatch(r"-?\d+_\d+", p.name):
            shutil.rmtree(p, ignore_errors=True)
    shutil.rmtree(KHO_TMP, ignore_errors=True)
    try:
        khach_heal_status()
    except Exception:
        logger.exception("Khach: loi sua trang thai yeu cau luc khoi dong")
    try:
        auto_rules_migrate()
    except Exception:
        logger.exception("Tu duyet: loi chuyen quy tac sang Bang dang bai")
    register_handlers()
    set_commands()
    clear_stale_activity()
    for target in (worker, autostart_loop, orphan_tabs_loop, watch_loop, topics_loop, reconcile_loop, team_loop, engage_loop,
                   stats_loop, channel_scan_loop, startup_report, queue_watcher.loop, auto_rules_watch_loop,
                   kho_runner.loop):
        threading.Thread(target=target, daemon=True).start()
    threading.Thread(target=muse_auto.loop,
                     args=(lambda: [c["profile"] for c in mapped_chats()], lambda p, ctx: logger.info(f"Auto Allow ({p}): {ctx[:300]}")),
                     daemon=True).start()
    global daily_mgmt_scheduler, stage_d_loop
    daily_mgmt_scheduler = None
    stage_d_loop = None
    if cm_config.get("daily_report_scheduler_enabled") and cm_config.get("analytics_enabled"):
        try:
            def _send_mgmt_chunk(chunk_html: str) -> bool:
                adm = admin_id()
                if not adm:
                    return False
                return bool(send_html(adm, chunk_html))

            sched = DailyManagementReportScheduler(
                channel_manager.analytics,
                sm_orch,
                _send_mgmt_chunk,
                config=cm_config,
            )
            if sched.start():
                daily_mgmt_scheduler = sched
                logger.info("DailyManagementReportScheduler started (%s %s).", cm_config.get("report_time"), cm_config.get("timezone"))
        except Exception:
            daily_mgmt_scheduler = None
            logger.exception("DailyManagementReportScheduler failed to start; continuing bot polling.")
    else:
        logger.info("DailyManagementReportScheduler disabled (flag=False).")
    if (
        cm_config.get("video_automation_enabled")
        and cm_config.get("content_strategy_enabled")
        and channel_manager.get_owner() == "channel_manager"
    ):
        try:
            from social_manager.quota_recovery import MuseQuotaRecoveryMonitor, inspect_running_profile_quota

            def _notify_quota_admin(msg: str) -> bool:
                adm = admin_id()
                if not adm:
                    return False
                return bool(send_html(adm, f"<pre>{html.escape(msg)}</pre>"))

            _quota_mon = MuseQuotaRecoveryMonitor(
                db_path=channel_manager.strategy.db_path,
                notify_fn=_notify_quota_admin,
            )

            def _pick_profile(_job: dict) -> str | None:
                profs = list(cm_config.get("muse_profiles") or [])
                if not profs:
                    return _resolve_cm_profile() or None
                pick = _quota_mon.pick_rotating_available_profile(
                    profs,
                    anchor_date=str(cm_config.get("muse_rotation_anchor_date") or "2026-12-23"),
                )
                return pick.get("selected")

            _muse_adapter = MuseDispatchAdapter(
                chat_lookup_fn=lambda p: next((c for c in mapped_chats() if c.get("profile") == p), None),
                muse_send_fn=muse_sync.send,
                character_fn=profile_character,
                character_files_fn=profile_character_files,
                relay_fn=lambda c, seen: relay(c, tg_target(c["tg"]), seen),
                profile_picker_fn=_pick_profile,
            )
            _pub_exec = FoxProfileSubprocessExecutor(
                acquire_slot_fn=lambda label: net_slot.acquire(label, wait=0),
                release_slot_fn=lambda slot: net_slot.release(slot),
            )
            _pub_cb = FoxProfilePublishingCallback(executor=_pub_exec)
            _canary_guard = CanaryGuard() if cm_config.get("canary_mode") else None
            _canary_id = str(cm_config.get("canary_id") or "") if _canary_guard is not None else ""
            _sd_loop = StageDOrchestratorLoop(
                channel_manager,
                _resolve_cm_profile(),
                config=cm_config,
                interval_seconds=float(cm_config.get("poll_interval_seconds") or 300.0),
                dispatch_fn=_muse_adapter,
                publish_fn=_pub_cb,
                canary_guard=_canary_guard,
                canary_id=_canary_id,
                video_queue_root=ROOT / "Videos" / "downloads" / "social_queue",
                quota_monitor=_quota_mon,
                quota_snapshot_fn=inspect_running_profile_quota,
                quota_reassess_interval_seconds=86400.0,
                notify_fn=_notify_quota_admin,
                stale_dispatch_alert_seconds=7200.0,
            )
            if _sd_loop.start():
                stage_d_loop = _sd_loop
                _sr = getattr(channel_manager, "strategy_config_result", {}) or {}
                logger.info(
                    "StageDOrchestratorLoop started (profile=%s, canary_id=%s, interval=%.0fs, strategy_status=%s, strategy_errors=%s).",
                    _sd_loop.profile,
                    _canary_id or "none",
                    _sd_loop.interval_seconds,
                    _sr.get("status", "unknown"),
                    _sr.get("errors") or [],
                )
        except Exception:
            stage_d_loop = None
            logger.exception("StageDOrchestratorLoop failed to start; continuing bot polling.")
    else:
        logger.info("StageDOrchestratorLoop disabled (video_automation_enabled=%s, owner=%s).",
                    bool(cm_config.get("video_automation_enabled")), channel_manager.get_owner())
    if not admin_id():
        print(f"\n>>> Mo Telegram, tim @{me.username} va gui /start de bat dau cau hinh. <<<\n")
    # Phase 2.4+: Wire WeeklyScriptBankScheduler with deterministic template planner (NO OpenAI API required).
    global weekly_script_bank_scheduler
    try:
        from social_manager.script_bank import (
            ScriptBank,
            WeeklyScriptBankScheduler,
            build_template_script_generator,
            check_script_bank_schema,
        )
        _sb_db = ROOT / "social_manager" / "data" / "social_manager.db"
        _sb_schema = check_script_bank_schema(_sb_db)
        if not _sb_schema.get("ready"):
            logger.warning(
                "SCRIPT_BANK_MIGRATION_REQUIRED: missing=%s (weekly scheduler disabled; run init_script_bank_schema explicitly).",
                _sb_schema.get("missing_tables"),
            )
            weekly_script_bank_scheduler = None
        else:
            _sb_strat = (getattr(channel_manager, "strategy_config_result", {}) or {}).get("config") or {}
            _sb_gen = build_template_script_generator(_sb_strat)
            _sb_bank = ScriptBank(_sb_db)
            _sb_sched = WeeklyScriptBankScheduler(
                _sb_bank,
                generator_fn=_sb_gen,
                notify_fn=(lambda txt: bot.send_message(admin_id(), txt)) if admin_id() else None,
            )
            if _sb_sched.start():
                weekly_script_bank_scheduler = _sb_sched
                logger.info(
                    "WeeklyScriptBankScheduler started (Monday 07:00 Asia/Ho_Chi_Minh, provider=template_plan_no_openai)."
                )
    except Exception:
        weekly_script_bank_scheduler = None
        logger.exception("WeeklyScriptBankScheduler failed to start; continuing bot polling.")
    logger.info(f"Bot @{me.username} da chay.")
    try:
        bot.infinity_polling(timeout=30, long_polling_timeout=30)
    finally:
        if weekly_script_bank_scheduler is not None:
            weekly_script_bank_scheduler.stop(timeout=5.0)
        if stage_d_loop is not None:
            stage_d_loop.stop(timeout=5.0)
        if daily_mgmt_scheduler is not None:
            daily_mgmt_scheduler.stop(timeout=5.0)


if __name__ == "__main__":
    main()
