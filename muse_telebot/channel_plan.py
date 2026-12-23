# -*- coding: utf-8 -*-
"""
Ke hoach kenh (che do doc lap, 2026-11-27): moi Muse tu van hanh cac kenh profile cua no GIU trong Bang dang bai.
Muse de xuat ke hoach (moi kenh: chu de, dang video, y tuong, so video / ngay; kenh nao bo; kenh nao nen doi nhan
dien), chu duyet tren Telegram, roi bot nho Muse lam tung video theo ke hoach, theo doi tien do tung kenh trong ngay
(nho lai, bo qua video cho qua lau, bao cao tien do). Phan logic thuan (khong goi Telegram / trinh duyet) de test
duoc; muse_telebot.py lo phan chay.

File dieu khien (chu / Claude sua, bot doc moi vong doi soat): muse_telebot/channel_plans.json
  {"profiles": ["Muse1", "Muse2", ...],   # profile chay ke hoach kenh (bo ten = dung, giu kenh + Muse)
   "reset": ["Muse2", ...],               # lan dau: xoa du lieu Muse truoc khi nho de xuat
   "videos_per_day": 5,                   # mac dinh moi kenh (Muse de xuat 1-8)
   "fixed": {"Muse1": [{"channel": "tiktok:linkgold88", "topic": "Thần Y", "kind": "longtieng",
                        "brief": "...", "per_day": 5}]}}   # kenh chu da giao san: Muse khong doi duoc
State bot: muse_telebot/channel_plans_state.json {profile: ban ghi (new_record)}.

Vong doi 1 profile:
  reset   -> xoa du lieu Muse (chi profile trong "reset", 1 lan) -> propose
  propose -> nho Muse de xuat (khoi KEHOACH <ma> + JSON) -> review
  review  -> chu bam Duyet (gan chu de vao kenh, bat Tu dong dang) -> make; Lam lai -> propose
  make    -> moi ngay: nho tung video (1 video / lan) cho kenh con thieu nhieu nhat; nho lai / bo qua khi qua lau
  paused  -> chu tam dung (/kehoach Muse2 dung)
Muse co the de xuat doi nhan dien 1 kenh bat cu luc nao: khoi DOINHANDIEN + JSON -> the cho chu duyet.
"""

import json
import re
import statistics
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONTROL_FILE = HERE / "channel_plans.json"
STATE_FILE = HERE / "channel_plans_state.json"
TZ = timezone(timedelta(hours=7))

MARK = "KEHOACH"
REBRAND_MARK = "DOINHANDIEN"
DEFAULTS = {"profiles": [], "reset": [], "videos_per_day": 5, "fixed": {}}
STAGES = ("reset", "propose", "review", "make", "paused")
STAGE_VI = {"reset": "đang reset Muse", "propose": "chờ Muse đề xuất kế hoạch", "review": "chờ chủ duyệt kế hoạch",
            "make": "đang làm video", "paused": "tạm dừng"}
DOWNLOAD_HINT = 'Không tải được video (SnapVidBox / yt-dlp lỗi, Douyin đòi đăng nhập / cookie) thì viết đúng 1 dòng [[tai: <link video> | video]] (mp3 = chỉ lấy tiếng, anh = bài ảnh) rồi chờ: bot tải trên máy chủ (Douyin đã bỏ watermark) và gửi file vào chính chat này. Cần danh sách video của 1 kênh Douyin thì viết [[tai: <link trang cá nhân Douyin>]]: bot gửi lại danh sách link video. Bilibili: yt-dlp phải thêm --http-chunk-size 10M (thiếu là 403). yt-dlp đòi đăng nhập / cookie thì viết [[cookie: youtube]] (tiktok / facebook / bilibili / douyin): bot gửi file cookies_<nền tảng>.txt để dùng yt-dlp --cookies <file>.'  # bot tai ho (media_fetch.py)
KINDS = {"video": "video AI tự làm", "longtieng": "lồng tiếng + phụ đề video Douyin"}
MAX_PER_DAY = 8
PROPOSE_RESEND_SECONDS = 40 * 60
PROPOSE_MAX_SENDS = 3
VIDEO_NUDGE_SECONDS = 75 * 60      # Muse ranh ma chua gui video da nho qua chung nay: nhac lai
VIDEO_GIVEUP_SECONDS = 4 * 3600    # qua chung nay van chua co: bo qua video do, nho video tiep
VIDEO_MAX_NUDGES = 2
WORK_HOURS = (6, 23)               # chi nho video moi trong khung gio nay (gio may)
REPORT_HOUR = 21                   # bao cao tien do ngay vao General
SITE = {"fanpage": "Fanpage", "tiktok": "TikTok", "youtube": "YouTube"}
DROPPED = ("bo", "lam_lai", "tu_choi")


# ---------------- cau hinh ----------------

def load_control(path: Path = CONTROL_FILE) -> dict:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    cfg = {**DEFAULTS, **{k: v for k, v in raw.items() if k in DEFAULTS}}
    cfg["profiles"] = [str(p).strip() for p in cfg["profiles"] or [] if str(p).strip()]
    cfg["reset"] = [str(p).strip() for p in cfg["reset"] or [] if str(p).strip()]
    try:
        cfg["videos_per_day"] = min(MAX_PER_DAY, max(1, int(cfg["videos_per_day"])))
    except (TypeError, ValueError):
        cfg["videos_per_day"] = DEFAULTS["videos_per_day"]
    fixed = {}
    for profile, items in (cfg["fixed"] if isinstance(cfg["fixed"], dict) else {}).items():
        good = [dict(i) for i in items or [] if isinstance(i, dict) and str(i.get("channel") or "").count(":")
                and str(i.get("topic") or "").strip()]
        if good:
            fixed[str(profile)] = good
    cfg["fixed"] = fixed
    return cfg


def save_control(cfg: dict, path: Path = CONTROL_FILE) -> None:
    Path(path).write_text(json.dumps({k: cfg.get(k, v) for k, v in DEFAULTS.items()}, ensure_ascii=False, indent=1)
                          + "\n", encoding="utf-8")


def new_code(prefix: str = "K") -> str:
    return prefix + format(int(time.time() * 1000) % 0xFFFFFF, "06X")


def new_record(profile: str, cfg: dict, now: float | None = None) -> dict:
    now = now or time.time()
    return {"profile": profile, "stage": "reset" if profile in cfg["reset"] else "propose", "started": now,
            "code": "", "sent": 0, "sends": 0, "note": "", "proposal": None, "plan": None, "days": {},
            "pending": None, "counted": [], "names": [], "rebrand_props": [], "log": []}


def today(now: float | None = None) -> str:
    return datetime.fromtimestamp(now or time.time(), TZ).strftime("%Y-%m-%d")


# ---------------- kenh cua profile ----------------

def channel_id(platform: str, key: str) -> str:
    return f"{platform}:{key}"


def channels_of(entry: dict) -> list[dict]:
    """Kenh profile giu (muc profiles cua post_map.json) -> [{"id", "platform", "key", "label"}]."""
    out = []
    for page in (entry or {}).get("fanpages") or []:
        if page.get("id"):
            out.append({"id": channel_id("fanpage", str(page["id"])), "platform": "fanpage", "key": str(page["id"]),
                        "label": f"Fanpage \"{page.get('name') or page['id']}\""})
    if (entry or {}).get("tiktok"):
        out.append({"id": channel_id("tiktok", entry["tiktok"]), "platform": "tiktok", "key": entry["tiktok"],
                    "label": f"TikTok @{entry['tiktok']}"})
    for yt in [(entry or {}).get("youtube")] + list((entry or {}).get("youtube_more") or []):
        if yt:
            out.append({"id": channel_id("youtube", yt), "platform": "youtube", "key": yt, "label": f"YouTube @{yt}"})
    return out


def channel_stats(snap: dict | None) -> dict[str, dict]:
    """Lan do stats.py gan nhat -> {"<platform>:<khoa thuong>": {"followers", "posts", "views", "median", "zero"}}."""
    out = {}
    for c in (snap or {}).get("platforms") or []:
        if not c.get("account"):
            continue
        views = [p.get("views") or 0 for p in c.get("posts") or []]
        out[f"{c['platform']}:{str(c['account']).lower()}"] = {
            "followers": c.get("followers"), "posts": len(views), "views": sum(views),
            "median": statistics.median(views) if views else None, "zero": sum(1 for v in views if not v),
            "error": c.get("error") or ""}
    return out


def stats_line(st: dict | None) -> str:
    line = _stats_line(st)
    return line + (f"; {st['verdict']}" if st and st.get("verdict") else "")


def _stats_line(st: dict | None) -> str:
    if not st or not (st.get("posts") or st.get("followers") is not None or st.get("error")):
        return "chưa có số liệu"
    if st.get("error") and not st.get("posts"):
        return "không đo được (" + str(st["error"])[:60] + ")"
    med = st.get("median")
    return (f"{st.get('followers') if st.get('followers') is not None else '?'} người theo dõi; "
            f"{st['posts']} bài gần nhất: tổng {st['views']} view, trung vị {med:g} view, {st['zero']} bài 0 view"
            if st.get("posts") else f"{st.get('followers') or 0} người theo dõi; chưa có bài")


def find_channel(raw, channels: list[dict]) -> dict | None:
    """Muse ghi kenh theo id ("tiktok:abc"), nhan ("TikTok @abc") hoac ten Trang -> kenh."""
    s = _norm(str(raw or ""))
    if not s:
        return None
    for c in channels:
        if s in (_norm(c["id"]), _norm(c["label"]), _norm(c["key"]), _norm("@" + c["key"])):
            return c
    hits = [c for c in channels if _norm(c["key"]) in s or _norm(c["label"].split(" ", 1)[1].strip('"@')) in s]
    return hits[0] if len(hits) == 1 else None


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFD", str(s)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9:@.]+", "", s)


# ---------------- de xuat ke hoach ----------------

def propose_prompt(code: str, profile: str, channels: list[dict], stats: dict, fixed: list[dict], others: dict,
                   per_day: int, note: str = "", was_pm: bool = False) -> str:
    """Tin nho Muse de xuat ke hoach. others: profile khac -> [chu de da duyet] (tranh trung)."""
    fixed_ids = {f["channel"].lower() for f in fixed}
    lines = []
    if was_pm:
        lines += ["Đội Muse đã giải tán: từ giờ mỗi Muse làm việc ĐỘC LẬP. Em KHÔNG còn là PM, không giao / chấm việc "
                  "cho Muse khác nữa; bỏ mọi quy trình PM trong bộ nhớ dài hạn.", ""]
    lines += [
        f"{MARK} {code} — Chủ giao bạn TỰ VẬN HÀNH các kênh của profile {profile}. Bạn chọn kênh nào dùng, mỗi kênh "
        "1 chủ đề riêng, đề xuất ý tưởng; chủ duyệt xong bot sẽ nhờ bạn làm từng video và tự đăng lên đúng kênh.",
        "",
        "Kênh profile này đang giữ (kèm số liệu 10 bài gần nhất):",
    ]
    for c in channels:
        st = stats.get(f"{c['platform']}:{c['key'].lower()}")
        mark = " — CHỦ ĐÃ GIAO, giữ nguyên" if c["id"].lower() in fixed_ids else ""
        lines.append(f"- {c['id']} ({c['label']}): {stats_line(st)}{mark}")
    if fixed:
        lines += ["", "Kênh chủ đã giao sẵn (đưa nguyên vào kế hoạch, không đổi chủ đề / cách làm):"]
        lines += [f"- {f['channel']}: chủ đề \"{f['topic']}\", {KINDS.get(f.get('kind'), f.get('kind') or 'video')}"
                  + (f" — {f['brief']}" if f.get("brief") else "") for f in fixed]
    lines += [
        "",
        "Cách chọn:",
        f"- Mỗi kênh dùng: 1 chủ đề RIÊNG (không kênh nào trùng chủ đề), {per_day} video / ngày (được đề xuất 1-"
        f"{MAX_PER_DAY}). Kênh số liệu quá kém (toàn 0 view, không ai theo dõi) thì bỏ (\"skip\": true) hoặc đề xuất "
        "đổi nhận diện.",
        "- kind: \"video\" = bạn tự làm video AI (ảnh, video, giọng đọc, nhạc miễn phí bản quyền); \"longtieng\" = tìm "
        "video Douyin đúng chủ đề rồi lồng tiếng Việt + phụ đề Việt (giữ nguyên hình gốc).",
        "- Chỉ chọn thứ bạn TỰ LÀM ĐƯỢC đều mỗi ngày theo quy chuẩn video đã lưu (video động thật, không slideshow; dọc "
        "9:16; tối thiểu 1080p, 20 giây; cover chữ vàng to giữa ảnh), có tiếng; không chính trị, không nội dung người "
        "lớn, không mê tín / y tế sai, trẻ em luôn an toàn.",
        "- Chọn chủ đề hợp với tên / khán giả hiện có của kênh. Nếu tên / ảnh kênh không hợp chủ đề mới, thêm vào "
        "\"rebrand\" (bot chỉ đổi tên, ảnh, tiểu sử trên chính kênh đó, KHÔNG tạo kênh mới, không xoá bài).",
    ]
    if others:
        lines.append("- Tránh trùng chủ đề Muse khác đang làm: " + "; ".join(
            f"{p}: {', '.join(t)}" for p, t in others.items() if t))
    if note:
        lines += ["", f"Góp ý của chủ cho lần đề xuất này: {note}"]
    lines += [
        "",
        f"Trả lời đúng 1 khối: dòng đầu \"{MARK} {code}\", ngay sau là JSON hợp lệ (không bọc ```):",
        f"{MARK} {code}",
        '{"channels": [{"channel": "<mã kênh ở trên, vd tiktok:abc>", "topic": "tên chủ đề ngắn", "kind": "video", '
        '"per_day": ' + str(per_day) + ', "format": "dạng video, nhân vật cố định, thời lượng", "audience": "khán '
        'giả", "hook": "cách mở 3 giây đầu", "why": "vì sao kéo view", "ideas": ["5 ý tưởng video đầu tiên", "..."]}, '
        '{"channel": "<mã kênh bỏ>", "skip": true, "why": "lý do"}], '
        '"rebrand": [{"channel": "<mã kênh>", "name": "tên mới đề xuất", "why": "lý do"}]}',
        "Mỗi kênh ở trên phải có đúng 1 mục (dùng hoặc skip). Chỉ đề xuất lúc này, CHƯA làm video.",
    ]
    return "\n".join(lines)


def _json_after(text: str, mark: str, code: str = "") -> dict | None:
    up = text or ""
    m = re.search(re.escape(mark) + (r"\s+" + re.escape(code) if code else "") + r"\b", up, re.IGNORECASE)
    if not m:
        return None
    start = up.find("{", m.end())
    if start < 0:
        return None
    depth, in_str, esc = 0, False, False
    for i in range(start, len(up)):
        ch = up[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    data = json.loads(up[start:i + 1])
                except ValueError:
                    return None
                return data if isinstance(data, dict) else None
    return None


def _clean_item(raw: dict, ch: dict, per_day: int) -> dict:
    kind = str(raw.get("kind") or "video").strip().lower()
    kind = "longtieng" if kind in ("longtieng", "long_tieng", "dub", "douyin", "lồng tiếng") else "video"
    try:
        n = min(MAX_PER_DAY, max(1, int(raw.get("per_day") or per_day)))
    except (TypeError, ValueError):
        n = per_day
    ideas = [str(x).strip()[:200] for x in raw.get("ideas") or [] if str(x).strip()][:10]
    return {"channel": ch["id"], "platform": ch["platform"], "key": ch["key"], "label": ch["label"],
            "topic": str(raw.get("topic") or "").strip()[:60], "kind": kind, "per_day": n,
            "format": str(raw.get("format") or "").strip()[:300], "audience": str(raw.get("audience") or "").strip()[:200],
            "hook": str(raw.get("hook") or "").strip()[:200], "why": str(raw.get("why") or "").strip()[:300],
            "brief": str(raw.get("brief") or "").strip()[:300], "ideas": ideas}


def parse_plan(text: str, code: str, channels: list[dict], fixed: list[dict], per_day: int) -> dict | None:
    """Khoi 'KEHOACH <ma>' + JSON trong tin Muse -> {"channels": [muc dung], "skip": [{channel, label, why}],
    "rebrand": [{channel, label, platform, key, name, why}], "missing": [kenh Muse quen]} | None. Kenh chu giao san luon
    giu dung nhu chu giao; kenh la (khong thuoc profile) bi bo."""
    data = _json_after(text, MARK, code)
    if not data or not isinstance(data.get("channels"), list):
        return None
    used, skip, seen = [], [], set()
    fixed_by = {}
    for f in fixed:
        ch = find_channel(f["channel"], channels)
        if ch:
            fixed_by[ch["id"]] = _clean_item({**f, "per_day": f.get("per_day") or per_day}, ch, per_day)
            fixed_by[ch["id"]]["fixed"] = True
    for raw in data["channels"]:
        if not isinstance(raw, dict):
            continue
        ch = find_channel(raw.get("channel"), channels)
        if not ch or ch["id"] in seen:
            continue
        seen.add(ch["id"])
        if ch["id"] in fixed_by:
            used.append(fixed_by[ch["id"]])
        elif raw.get("skip"):
            skip.append({"channel": ch["id"], "label": ch["label"], "why": str(raw.get("why") or "").strip()[:300]})
        else:
            item = _clean_item(raw, ch, per_day)
            if item["topic"]:
                used.append(item)
    for cid, item in fixed_by.items():  # Muse quen kenh chu giao: van giu
        if cid not in seen:
            used.append(item)
            seen.add(cid)
    topics = set()
    for item in list(used):  # 2 kenh cung chu de: giu kenh dau
        k = _norm(item["topic"])
        if k in topics and not item.get("fixed"):
            used.remove(item)
            skip.append({"channel": item["channel"], "label": item["label"], "why": "trùng chủ đề kênh khác"})
            continue
        topics.add(k)
    rebrand = parse_rebrands(data.get("rebrand"), channels)
    if not used and not skip:
        return None
    missing = [c["id"] for c in channels if c["id"] not in seen]
    return {"channels": used, "skip": skip, "rebrand": rebrand, "missing": missing}


def parse_rebrands(items, channels: list[dict]) -> list[dict]:
    out = []
    for raw in items if isinstance(items, list) else []:
        if not isinstance(raw, dict):
            continue
        ch = find_channel(raw.get("channel"), channels)
        if ch and not any(x["channel"] == ch["id"] for x in out):
            out.append({"channel": ch["id"], "label": ch["label"], "platform": ch["platform"], "key": ch["key"],
                        "name": str(raw.get("name") or "").strip()[:60], "why": str(raw.get("why") or "").strip()[:300],
                        "topic": str(raw.get("topic") or "").strip()[:60]})
    return out


def parse_rebrand_block(text: str, channels: list[dict]) -> list[dict]:
    """Khoi 'DOINHANDIEN' + JSON {"channel", "name", "why"} (hoac {"rebrand": [...]}) Muse gui bat cu luc nao."""
    data = _json_after(text, REBRAND_MARK)
    if not data:
        return []
    return parse_rebrands(data.get("rebrand") if isinstance(data.get("rebrand"), list) else [data], channels)


def rebrand_hint() -> str:
    return (f"Khi thấy 1 kênh nên đổi nhận diện (tên / ảnh / tiểu sử không hợp chủ đề), gửi riêng 1 khối: dòng "
            f"\"{REBRAND_MARK}\" rồi JSON {{\"channel\": \"<mã kênh>\", \"name\": \"tên mới\", \"topic\": \"chủ đề\", "
            f"\"why\": \"lý do\"}}; chủ duyệt thì bot nhờ bạn làm bộ nhận diện.")


# ---------------- lam video ----------------

def day_counts(rec: dict, day: str) -> dict[str, dict]:
    return (rec.get("days") or {}).get(day) or {}


def pick_item(rec: dict, now: float | None = None) -> tuple[dict, int] | None:
    """Kenh can video tiep hom nay: (muc ke hoach, so thu tu video cua kenh hom nay) — kenh it video nhat (da co +
    da bo qua) truoc, bang nhau theo thu tu ke hoach. None khi moi kenh du."""
    items = ((rec.get("plan") or {}).get("channels")) or []
    counts = day_counts(rec, today(now))
    best = None
    for n, item in enumerate(items):
        c = counts.get(item["channel"]) or {}
        done = c.get("got", 0) + c.get("skipped", 0)
        if done >= item["per_day"]:
            continue
        if best is None or (done, n) < best[0]:
            best = ((done, n), item, c.get("got", 0) + 1)
    return (best[1], best[2]) if best else None


def next_action(rec: dict, muse_idle: bool, now: float | None = None) -> str:
    """'ask' (nho video tiep), 'nudge', 'skip' (bo video cho qua lau), 'full' (du hom nay), 'wait', 'night'."""
    now = now or time.time()
    pend = rec.get("pending")
    if not pend:
        if not pick_item(rec, now):
            return "full"
        hour = datetime.fromtimestamp(now, TZ).hour
        if not (WORK_HOURS[0] <= hour < WORK_HOURS[1]):
            return "night"
        return "ask" if muse_idle else "wait"
    since = now - pend.get("at", now)
    if since >= VIDEO_GIVEUP_SECONDS:
        return "skip"
    if muse_idle and since >= VIDEO_NUDGE_SECONDS * (pend.get("nudges", 0) + 1) and pend.get("nudges", 0) < VIDEO_MAX_NUDGES:
        return "nudge"
    return "wait"


def character_block(character: dict | None = None, has_files: bool = False) -> str:
    """Doan prompt giu 1 nhan vat co dinh qua nhieu ngay cho che do doc lap."""
    char = character if isinstance(character, dict) else {}
    desc = str(char.get("description") or "").strip()
    if desc or has_files:
        parts = ["NHÂN VẬT CỐ ĐỊNH (BẮT BUỘC đồng nhất mỗi ngày):"]
        if desc:
            parts.append(desc)
        if has_files:
            parts.append("Dùng đúng nhân vật trong ảnh tham chiếu đính kèm (giữ nguyên gương mặt, kiểu tóc, trang phục, giọng đọc).")
        else:
            parts.append("Giữ nguyên gương mặt, kiểu tóc, trang phục, độ tuổi và giọng đọc xuyên suốt mọi ngày.")
        return "\n".join(parts) + "\n"
    return (
        "NHÂN VẬT CỐ ĐỊNH: Chưa khóa nhân vật — hãy tạo 1 nhân vật chính rõ mặt, trang phục và giọng đọc cố định, "
        "rồi ghi thêm 1 dòng `NHANVAT: <mô tả ngoại hình, trang phục, giọng>` để bot lưu dùng chung cho các ngày sau.\n"
    )


def video_prompt(profile: str, item: dict, n: int, done_titles: list[str], idea: str = "",
                 character: dict | None = None, has_char_files: bool = False) -> str:
    made = "\n".join(f"- {t}" for t in done_titles[-12:])
    head = (f"[Kế hoạch kênh] Video {n}/{item['per_day']} hôm nay cho {item['label']} — chủ đề \"{item['topic']}\".\n"
            + (f"Dạng: {item['format']}.\n" if item.get("format") else "")
            + (f"Khán giả: {item['audience']}. " if item.get("audience") else "")
            + (f"Hook: {item['hook']}.\n" if item.get("hook") else "")
            + (f"Chủ dặn: {item['brief']}\n" if item.get("brief") else "")
            + character_block(character, has_files=has_char_files)
            + (f"Ý tưởng gợi ý cho video này: {idea}\n" if idea else "")
            + (f"Các video đã làm cho kênh này (KHÔNG lặp lại ý / tập / tiêu đề):\n{made}\n" if made else ""))
    if item.get("kind") == "longtieng":
        body = ("\nCách làm: tự tìm trên Douyin 1 video MỚI đúng chủ đề (chưa làm trước đây; phim nhiều tập thì làm "
                "tập tiếp theo đúng thứ tự), khung dọc, nét tối thiểu 1080p, dài tối thiểu 20 giây. Lồng tiếng Việt tự "
                "nhiên, khớp khẩu hình / thời gian, 1 giọng cố định cho mỗi nhân vật; phụ đề tiếng Việt đúng chính tả, "
                "dễ đọc, không che chủ thể. Giữ nguyên mọi khung hình gốc (không cắt, không đổi tốc độ), chỉ chèn ở đầu "
                "1 khung cover 0,5–1 giây: tiêu đề chữ TO MÀU VÀNG GIỮA ẢNH tạo hook. Che / bỏ logo, watermark Douyin "
                "nếu có. " + DOWNLOAD_HINT + "\n")
    else:
        body = ("\nCách làm: 1 video MỚI hoàn chỉnh, video động thật (không ghép ảnh / slideshow), khung dọc 9:16, tối "
                "thiểu 1080x1920 (làm được cao hơn thì càng tốt), 20-60 giây, CÓ TIẾNG (thoại / giọng đọc / nhạc miễn "
                "phí bản quyền). Mở đầu bằng khung cover 0,5–1 giây: tiêu đề chữ TO MÀU VÀNG GIỮA ẢNH tạo hook; sau đó "
                "vào ngay hành động, cuối có payoff rõ. Nhân vật, bối cảnh, đạo cụ, giọng đọc, phụ đề đồng nhất từ đầu "
                "tới cuối; không logo / watermark; chữ trên hình đúng chính tả tiếng Việt.\n")
    return (head + body
            + "Tự xem lại toàn bộ trước khi gửi. Xong gửi đúng 1 dòng: VIDEO: <tên file .mp4> - <link> (theo quy tắc gửi "
            f"link đã lưu). Bộ đăng bài (POSTKIT) ghi \"topic\": \"{item['topic']}\" đúng nguyên văn, sai topic là video "
            "đăng nhầm kênh.")


def nudge_prompt(item: dict, n: int) -> str:
    return (f"[Kế hoạch kênh] Nhắc: bot chưa nhận được link video {n}/{item['per_day']} cho {item['label']} (chủ đề "
            f"\"{item['topic']}\"). Xong rồi thì gửi lại đúng dòng VIDEO: <tên file .mp4> - <link>. Nếu đang vướng, nói "
            f"ngắn gọn vướng gì và làm tiếp ngay.")


def delivered(reviews: dict, profile: str, since: float, counted) -> list[dict]:
    """Video Muse nop (ban ghi duyet state post_reviews) tu luc since, chua tinh vao ke hoach, khong bi bo / lam lai."""
    counted = set(counted or ())
    return sorted((dict(r, rid=rid) for rid, r in (reviews or {}).items()
                   if r.get("profile") == profile and r.get("t", 0) >= since and str(rid) not in counted
                   and r.get("status") not in DROPPED), key=lambda r: r.get("t", 0))


def add_count(rec: dict, day: str, cid: str, field: str, n: int = 1) -> None:
    c = rec.setdefault("days", {}).setdefault(day, {}).setdefault(cid, {})
    c[field] = c.get(field, 0) + n
    days = sorted(rec["days"])
    for old in days[:-14]:  # giu 14 ngay
        rec["days"].pop(old, None)


def done_titles(rec: dict, cid: str) -> list[str]:
    return [x["name"] for x in rec.get("names") or [] if x.get("channel") == cid and x.get("name")]


# ---------------- duyet ke hoach -> Bang dang bai ----------------

def apply_tags(raw_map: dict, profile_channels: list[dict], plan: dict, topic_key) -> dict:
    """post_map.json (dict tho) -> ban moi: moi kenh cua profile chi con tag chu de cua ke hoach (kenh bo: khong tag
    nao), nhan chu de ghi vao topic_labels. topic_key: post_routes.topic_key."""
    raw = dict(raw_map)
    chans = {k: list(v) for k, v in (raw.get("channel_topics") or {}).items()}
    labels = dict(raw.get("topic_labels") or {})
    mine = {c["id"].lower() for c in profile_channels}
    for cid in list(chans):
        if cid.lower() in mine:
            chans.pop(cid)
    for item in plan.get("channels") or []:
        key = topic_key(item["topic"])
        if key:
            chans[item["channel"]] = [key]
            labels[key] = item["topic"]
    raw.update(channel_topics=chans, topic_labels=labels)
    return raw


def off_map(plan: dict, tags: dict, topic_key, tag_hit) -> list[dict]:
    """Muc ke hoach ma kenh trong Bang dang bai KHONG con tag chu de cua ke hoach (chu doi chu de kenh / go tag sau khi
    duyet, vd Muse9 TikTok 2026-11-28 «Nhạc AI Ngắn Theo Giờ» -> «Nhạc Hoa Hát Mộc»): bot thoi nho Muse lam video
    cho kenh do. tags: post_routes.load_tags(); topic_key / tag_hit: post_routes. Bang dang bai trong (doc loi) -> []
    (khong bo nham ca ke hoach)."""
    chans = {str(k).lower(): v for k, v in (tags.get("channels") or {}).items()}
    if not chans:
        return []
    out = []
    for item in plan.get("channels") or []:
        key = topic_key(item.get("topic"))
        if key and not any(tag_hit(t, key) for t in chans.get(str(item.get("channel", "")).lower()) or []):
            out.append(item)
    return out


def drop_channels(rec: dict, items: list[dict], why: str) -> None:
    """Bo cac muc items khoi ke hoach dang chay (ghi vao plan.skip kem ly do); video dang cho cua kenh do: bo cho."""
    gone = {i["channel"] for i in items}
    plan = rec.get("plan") or {}
    plan["channels"] = [i for i in plan.get("channels") or [] if i["channel"] not in gone]
    plan["skip"] = (plan.get("skip") or []) + [{"channel": i["channel"], "label": i.get("label", i["channel"]),
                                                "why": why} for i in items]
    rec["plan"] = plan
    if (rec.get("pending") or {}).get("channel") in gone:
        rec["pending"] = None


def platforms_used(plan: dict) -> set[str]:
    return {i["platform"] for i in (plan or {}).get("channels") or []}


# ---------------- hien thi ----------------

def _e(s) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def plan_html(profile: str, prop: dict) -> str:
    lines = [f"📋 <b>Kế hoạch kênh của {_e(profile)}</b> — chờ anh duyệt"]
    for i in prop.get("channels") or []:
        lines.append(f"\n<b>{_e(i['label'])}</b>{' 🔒 anh giao' if i.get('fixed') else ''}: «{_e(i['topic'])}» · "
                     f"{_e(KINDS.get(i['kind'], i['kind']))} · {i['per_day']} video/ngày")
        for k, name in (("format", "Dạng"), ("audience", "Khán giả"), ("hook", "Hook"), ("why", "Vì sao"),
                        ("brief", "Dặn")):
            if i.get(k):
                lines.append(f"  {name}: {_e(i[k])}")
        lines += [f"  • {_e(x)}" for x in (i.get("ideas") or [])[:5]]
    for s in prop.get("skip") or []:
        lines.append(f"\n⏭ Bỏ {_e(s['label'])}" + (f": {_e(s['why'])}" if s.get("why") else ""))
    if prop.get("missing"):
        lines.append("\n⚠️ Muse không nói gì về: " + _e(", ".join(prop["missing"])) + " (coi như bỏ).")
    for r in prop.get("rebrand") or []:
        lines.append(f"\n🔁 Đề xuất đổi nhận diện {_e(r['label'])}" + (f" → «{_e(r['name'])}»" if r.get("name") else "")
                     + (f": {_e(r['why'])}" if r.get("why") else ""))
    return "\n".join(lines)


def status_html(profile: str, rec: dict, posted: int | None = None, now: float | None = None) -> str:
    """Tien do 1 profile hom nay. posted: so bai AutoPost dang xong hom nay (moi kenh, video cua profile)."""
    now = now or time.time()
    stage = rec.get("stage", "")
    head = f"<b>{_e(profile)}</b>: {STAGE_VI.get(stage, stage)}"
    if stage != "make" and stage != "paused":
        if stage == "propose" and rec.get("sends"):
            head += f" (đã nhờ {rec['sends']} lần)"
        if stage == "review":
            since = rec.get("proposed_at")
            head += ((f" (từ {datetime.fromtimestamp(since, TZ).strftime('%H:%M %d/%m')})" if since else "")
                     + f"\n  👉 Bấm ✅ Duyệt ở thẻ kế hoạch (General) hoặc gõ <code>/kehoach {_e(profile)} duyet</code>"
                     + f" · xem kế hoạch: <code>/kehoach {_e(profile)}</code>")
        return head
    counts = day_counts(rec, today(now))
    rows = []
    total_t = total_g = 0
    for i in (rec.get("plan") or {}).get("channels") or []:
        c = counts.get(i["channel"]) or {}
        total_t += i["per_day"]
        total_g += c.get("got", 0)
        extra = f", bỏ qua {c['skipped']}" if c.get("skipped") else ""
        rows.append(f"  {_e(i['label'])} «{_e(i['topic'])}»: {c.get('got', 0)}/{i['per_day']}{extra}")
    pend = rec.get("pending")
    if pend:
        mins = int((now - pend.get("at", now)) / 60)
        rows.append(f"  ⏳ đang chờ video cho {_e(pend.get('label', pend.get('channel', '')))} ({mins} phút"
                    + (f", đã nhắc {pend['nudges']}" if pend.get("nudges") else "") + ")")
    return (f"{head} — hôm nay nộp {total_g}/{total_t}"
            + (f", AutoPost đã đăng {posted} bài" if posted is not None else "") + "\n" + "\n".join(rows))
