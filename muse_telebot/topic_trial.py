# -*- coding: utf-8 -*-
"""
Thu chu de (topic trial): moi Muse tu chon 1 chu de, lam N video / ngay (mac dinh 5) dang len cac kenh cua no trong
Bang dang bai; sau 1 ngay ma TONG luot xem lo video do < min_views (1000) VA khong co follower moi tren nen tang nao
thi bot reset Muse va bat Muse chon chu de khac. Phan logic thuan (khong goi Telegram / trinh duyet) de test duoc;
muse_telebot.py lo phan chay (gui tin Muse, reset, rebrand tai cho, thu so lieu).

File dieu khien (chu / Claude sua, bot doc moi vong doi soat): muse_telebot/topic_trials.json
  {"profiles": ["Muse2", ...],     # profile dang thu chu de (bo ten = dung thu, giu nguyen kenh)
   "videos_per_day": 5, "min_views": 1000, "eval_hours": 24,
   "days_ahead": 0,                # lam truoc video cho bao nhieu ngay toi (0 = chi lam trong ngay; 2 = luon co
                                   # san lo cho 2 ngay toi, AutoPost dang dan theo max_per_day + khung gio)
   "wipe_on_start": true,          # lan dau: xoa het bai cu tren Trang / YouTube / TikTok trong Bang dang bai
   "rebrand": true}                # lan dau: doi nhan dien kenh co san (ten chung); doi chu de: chi doi anh + tieu su
State bot: state["topic_trials"][profile] = ban ghi (xem new_record).

Vong doi 1 profile:
  setup  -> (tat Tu dong dang) reset Muse [+ xoa bai cu lan dau] -> topic
  topic  -> nho Muse chon chu de (khoi CHUDE <ma> + JSON) -> brand
  brand  -> /rebrand che do "trial" (sua kenh co san, khong tao kenh moi) -> make
  make   -> lo video trong ngay: nho Muse lam tung video (1 video / lan), bot tu duyet sau QC; du N video -> lo moi
            vao ngay hom sau. Moi lo duoc cham khi den han (eval_at) -> dat: giu chu de; truot: setup (doi chu de)
"""

import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONTROL_FILE = HERE / "topic_trials.json"
TZ = timezone(timedelta(hours=7))

DEFAULTS = {"profiles": [], "videos_per_day": 5, "min_views": 1000, "eval_hours": 24, "days_ahead": 0,
            "wipe_on_start": True, "rebrand": True}
MARK = "CHUDE"
STAGES = ("setup", "topic", "brand", "make", "stopped")
TOPIC_RESEND_SECONDS = 30 * 60
TOPIC_MAX_SENDS = 3
VIDEO_NUDGE_SECONDS = 75 * 60      # Muse ranh ma chua gui video da nho qua chung nay: nhac lai
VIDEO_GIVEUP_SECONDS = 4 * 3600    # qua chung nay van chua co: bo qua video do, nho video tiep (lo khong ket mai)
VIDEO_MAX_NUDGES = 2
LAST_POST_GRACE_HOURS = 12         # bai cuoi cua lo phai dang duoc it nhat chung nay gio truoc khi cham
EVAL_CAP_HOURS = 48                # lo bat dau qua chung nay gio thi cham voi nhung gi da dang
DROPPED = ("bo", "lam_lai", "tu_choi")


# ---------------- cau hinh ----------------

def load_control(path: Path = CONTROL_FILE) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    cfg = {**DEFAULTS, **{k: v for k, v in raw.items() if k in DEFAULTS}}
    cfg["profiles"] = [str(p).strip() for p in cfg["profiles"] or [] if str(p).strip()]
    for k in ("videos_per_day", "min_views", "eval_hours"):
        try:
            cfg[k] = max(1, int(cfg[k]))
        except (TypeError, ValueError):
            cfg[k] = DEFAULTS[k]
    try:
        cfg["days_ahead"] = min(7, max(0, int(cfg["days_ahead"])))
    except (TypeError, ValueError):
        cfg["days_ahead"] = 0
    return cfg


def save_control(cfg: dict, path: Path = CONTROL_FILE) -> None:
    path.write_text(json.dumps({k: cfg.get(k, v) for k, v in DEFAULTS.items()}, ensure_ascii=False, indent=1) + "\n",
                    encoding="utf-8")


def new_code(prefix: str = "C") -> str:
    return prefix + format(int(time.time() * 1000) % 0xFFFFFF, "06X")


def new_record(profile: str, cfg: dict, now: float | None = None) -> dict:
    now = now or time.time()
    return {"profile": profile, "id": new_code("S"), "stage": "setup", "started": now, "cycle": 1,
            "first": True, "wipe": bool(cfg.get("wipe_on_start")), "topic": None, "topic_code": "",
            "topic_sent": 0, "topic_sends": 0, "brand_name": "", "batches": [], "history": [], "log": []}


def today(now: float | None = None) -> str:
    return datetime.fromtimestamp(now or time.time(), TZ).strftime("%Y-%m-%d")


# ---------------- chon chu de ----------------

def tried_topics(rec: dict) -> list[str]:
    return [h["topic"] for h in rec.get("history") or [] if h.get("topic")]


def topic_prompt(code: str, profile: str, channels: list[str], tried: list[str], others: dict[str, str],
                 brand_name: str, per_day: int, min_views: int) -> str:
    """Tin nho Muse tu chon chu de. others: profile khac -> chu de dang lam (tranh trung)."""
    lines = [
        f"{MARK} {code} — Chủ giao bạn TỰ VẬN HÀNH các kênh của profile {profile}. Bạn chọn 1 CHỦ ĐỀ video ngắn, mỗi "
        f"ngày làm {per_day} video về chủ đề đó, bot đăng lên các kênh:",
        *[f"- {c}" for c in channels],
        "",
        f"Luật chấm: sau 1 ngày, nếu {per_day} video của ngày đó có TỔNG dưới {min_views} lượt xem (cộng mọi nền tảng) "
        "VÀ không kênh nào có thêm người theo dõi, bot xoá bộ nhớ của bạn và chọn chủ đề khác. Chọn chủ đề bạn tin "
        "kéo được view nhanh trên TikTok / YouTube Shorts / Facebook Reels Việt Nam.",
        "",
        "Điều kiện chủ đề:",
        "- Bạn TỰ LÀM ĐƯỢC trọn vẹn bằng công cụ của mình (ảnh, video AI, giọng đọc, nhạc miễn phí bản quyền), mỗi "
        "video 15-45 giây, khung dọc 9:16 1080x1920, có tiếng; làm đều được 5 video / ngày, mỗi video một ý mới.",
        "- Không dùng nhân vật, logo, phim, nhạc có bản quyền của người khác; không chính trị, không nội dung người "
        "lớn, không mê tín / y tế sai sự thật, trẻ em luôn an toàn.",
        "- Ưu tiên dạng đã chứng minh hợp với AI: động vật / thú cưng 3D hoặc chân thực có tính cách, hài không lời, "
        "biến hình / trước-sau, sự thật thú vị có hình minh hoạ, mẹo vặt nhanh, kể chuyện ngắn có twist.",
    ]
    if tried:
        lines.append("- KHÔNG chọn lại các chủ đề đã thử và không hiệu quả: " + "; ".join(tried))
    if others:
        lines.append("- Tránh trùng chủ đề các Muse khác đang làm: " + "; ".join(f"{p}: {t}" for p, t in others.items()))
    if brand_name:
        lines.append(f"- Tên kênh hiện tại \"{brand_name}\" GIỮ NGUYÊN (tên chung); chủ đề mới vẫn phải hợp với tên này.")
    lines += [
        "",
        f"Trả lời đúng 1 khối: dòng đầu \"{MARK} {code}\", ngay sau là JSON hợp lệ (không bọc ```):",
        f"{MARK} {code}",
        '{"topic": "tên chủ đề ngắn", "audience": "khán giả mục tiêu", "format": "dạng video, nhân vật cố định nếu '
        'có, thời lượng", "hook": "cách mở 3 giây đầu", "why": "vì sao chủ đề này kéo view", "ideas": ["ý tưởng video '
        '1", "...", "5 ý tưởng cho ngày đầu"]}',
        "Chỉ chọn chủ đề lúc này, CHƯA làm video.",
    ]
    return "\n".join(lines)


def parse_topic(text: str, code: str = "") -> dict | None:
    """Khoi 'CHUDE <ma>' + JSON trong tin Muse -> {"code", "topic", ...} | None."""
    m = re.search(MARK + r"\s+([A-Z0-9]{4,12})?", text or "", re.I)
    if not m:
        return None
    found = (m.group(1) or "").upper()
    if code and found and found != code.upper():
        return None
    start = (text or "").find("{", m.end())
    if start < 0:
        return None
    depth, end = 0, -1
    for i, ch in enumerate(text[start:], start):  # JSON dau tien (dem ngoac, bo qua ngoac trong chuoi don gian)
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end < 0:
        return None
    raw = text[start:end].replace("“", '"').replace("”", '"')
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    topic = str(data.get("topic") or "").strip()
    if not topic:
        return None
    ideas = data.get("ideas") if isinstance(data.get("ideas"), list) else []
    return {"code": found or code, "topic": topic[:120],
            **{k: str(data.get(k) or "").strip()[:400] for k in ("audience", "format", "hook", "why")},
            "ideas": [str(x).strip()[:200] for x in ideas if str(x).strip()][:10]}


def brand_note(topic: dict, brand_name: str, taken: list[str] = ()) -> str:
    """Dinh huong gui kem yeu cau bo nhan dien (brand_kit.prompt mode 'trial'). taken: ten kenh cac Muse khac da dung.
    Khong dua ten vi du: 2026-11-17 Muse3 va Muse9 cung chep nguyen vi du "Goc Vui Moi Ngay"."""
    t = topic.get("topic", "")
    if brand_name:
        return (f"GIỮ NGUYÊN tên kênh \"{brand_name}\" (name = \"{brand_name}\", handles và tiktok_usernames để như "
                f"cũ / []), chỉ làm ảnh đại diện, ảnh bìa, banner, tiểu sử, mô tả MỚI theo chủ đề mới: {t}.")
    avoid = [x for x in dict.fromkeys(taken) if x]
    return (f"Chủ đề đầu tiên: {t} ({topic.get('format', '')}). TÊN KÊNH phải CHUNG, không gắn chặt 1 chủ đề, vì nếu "
            f"chủ đề không hiệu quả sau 1 ngày, bot đổi chủ đề nhưng không đổi được tên (Facebook khoá 60 ngày, YouTube 2 "
            f"lần / 14 ngày). Tên phải RIÊNG, dễ nhớ, do bạn tự nghĩ (không dùng mẫu \"... Mỗi Ngày\", \"Góc ...\")"
            + (f", KHÁC HẲN tên kênh các Muse khác đang dùng: {'; '.join(avoid)}" if avoid else "")
            + ". Ảnh, tiểu sử, mô tả thì theo chủ đề này.")


# ---------------- lo video trong ngay ----------------

def norm_name(name: str) -> str:
    """Ten video chuan hoa de bat ban lam lai: bo duoi file, tien to 'duyetN_' cua hang doi va hau to '-v2' / '_v3'.
    'duyet16_capybara-di-cho-v2.mp4' == 'duyet189_capybara-di-cho.mp4' -> 'capybara-di-cho'."""
    s = re.sub(r"\.[a-z0-9]{2,4}$", "", (name or "").strip().lower())
    s = re.sub(r"^duyet\d+_", "", s)
    return re.sub(r"[-_ ]v\d+$", "", s)


def current_batch(rec: dict) -> dict | None:
    b = rec.get("batches") or []
    return b[-1] if b else None


def batch_target(batch: dict, per_day: int) -> int:
    """So video cua lo: luc mo lo (target); lo cu (truoc khi co target) = so file da co, chua co file thi per_day."""
    return int(batch.get("target") or len(batch.get("files") or []) or per_day)


def next_batch_day(rec: dict, now: float | None = None) -> str:
    """Ngay dang cua lo tiep theo: ngay sau lo moi nhat, khong som hon hom nay."""
    now = now or time.time()
    cur, day = current_batch(rec), today(now)
    if not cur:
        return day
    nxt = (datetime.strptime(cur["day"], "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    return max(nxt, day)


def may_open_ahead(rec: dict, days_ahead: int, now: float | None = None) -> bool:
    """Lo hien tai da du video: duoc mo lo tiep (ngay next_batch_day) khi ngay do chua qua hom nay + days_ahead."""
    now = now or time.time()
    limit = (datetime.fromtimestamp(now, TZ) + timedelta(days=days_ahead)).strftime("%Y-%m-%d")
    return next_batch_day(rec, now) <= limit


def open_batch(rec: dict, topic_no: int, followers: dict, now: float | None = None, day: str = "",
               target: int = 0) -> dict:
    now = now or time.time()
    batch = {"no": len(rec.get("batches") or []) + 1, "topic_no": topic_no, "day": day or today(now), "start": now,
             "asked": 0, "ask_at": 0, "nudges": 0, "skipped": 0, "files": [], "followers0": followers,
             "eval_at": 0, "result": None}
    if target:
        batch["target"] = target
    rec.setdefault("batches", []).append(batch)
    return batch


def delivered(reviews: dict, profile: str, since: float) -> list[dict]:
    """Ban ghi duyet (state post_reviews) cua profile tao tu luc since, khong bi bo / lam lai."""
    return sorted((dict(r, rid=rid) for rid, r in (reviews or {}).items()
                   if r.get("profile") == profile and r.get("t", 0) >= since and r.get("status") not in DROPPED),
                  key=lambda r: r.get("t", 0))


def next_action(batch: dict, got: int, per_day: int, muse_idle: bool, now: float | None = None) -> str:
    """Viec tiep theo cua lo: 'ask' (nho video tiep), 'nudge', 'skip' (bo video cho qua lau), 'full', 'wait'."""
    now = now or time.time()
    if got >= per_day:
        return "full"
    if batch["asked"] - batch.get("skipped", 0) - got <= 0:  # moi video da nho deu da co: nho video tiep
        return "ask" if muse_idle else "wait"
    since = now - (batch.get("ask_at") or now)
    if since >= VIDEO_GIVEUP_SECONDS:
        return "skip"
    if muse_idle and since >= VIDEO_NUDGE_SECONDS * (batch.get("nudges", 0) + 1) and batch.get("nudges", 0) < VIDEO_MAX_NUDGES:
        return "nudge"
    return "wait"


def video_prompt(profile: str, topic: dict, n: int, per_day: int, done_titles: list[str], idea: str = "",
                 day: str = "", character: dict | None = None, has_char_files: bool = False) -> str:
    import channel_plan
    made = "\n".join(f"- {t}" for t in done_titles[-12:])
    when = "hôm nay" if not day or day == today() else "cho ngày " + "/".join(reversed(day.split("-")[1:]))
    return (
        f"[Thử chủ đề] Video {n}/{per_day} {when} — chủ đề: {topic.get('topic')}.\n"
        f"Dạng: {topic.get('format') or '-'}. Khán giả: {topic.get('audience') or '-'}. Hook: {topic.get('hook') or '-'}.\n"
        + channel_plan.character_block(character, has_files=has_char_files)
        + (f"Ý tưởng gợi ý cho video này: {idea}\n" if idea else "")
        + (f"Các video đã làm (KHÔNG lặp lại ý / tiêu đề):\n{made}\n" if made else "")
        + "\nLàm 1 video MỚI, hoàn chỉnh:\n"
        "- Khung dọc 9:16 1080x1920, dài 15-45 giây, CÓ TIẾNG (thoại / giọng đọc / nhạc / hiệu ứng miễn phí bản quyền).\n"
        "- 0-3 giây đầu là HOOK gây tò mò; giữa video có nhịp bất ngờ; cuối có payoff rõ (đủ dài để đọc / hiểu).\n"
        "- Nhân vật, bối cảnh, đạo cụ nhất quán giữa các cảnh; không logo / watermark; chữ trên hình đúng chính tả "
        "tiếng Việt.\n"
        "- Tự xem lại toàn bộ trước khi gửi; lỗi hình (tay, mặt, chữ méo) thì làm lại cảnh đó.\n"
        "Xong gửi đúng 1 dòng: VIDEO: <tên file .mp4> - <link> (theo quy tắc gửi link đã lưu). Bot tự kiểm tra rồi "
        "đăng; bộ đăng bài (tiêu đề, mô tả, cover) bot sẽ nhờ riêng sau."
    )


def nudge_prompt(n: int, per_day: int, topic: dict) -> str:
    return (f"[Thử chủ đề] Nhắc: bot chưa nhận được link video {n}/{per_day} (chủ đề {topic.get('topic')}). Nếu đã "
            f"làm xong, gửi lại đúng dòng VIDEO: <tên file .mp4> - <link>. Nếu đang vướng, nói ngắn gọn vướng gì và làm "
            f"tiếp ngay.")


# ---------------- cham lo ----------------

def posted_times(events: list[dict], profile: str, files: list[str]) -> dict[str, float]:
    """file -> luc dang thanh cong DAU TIEN (moi nen tang) trong auto_post_events."""
    want, out = set(files), {}
    for ev in events:
        if ev.get("profile") != profile or ev.get("result") != "done" or ev.get("file") not in want:
            continue
        try:
            t = datetime.fromisoformat(ev["at"]).replace(tzinfo=TZ).timestamp()
        except (KeyError, ValueError):
            continue
        out[ev["file"]] = min(out.get(ev["file"], t), t)
    return out


def eval_due_at(batch: dict, posted: dict[str, float], per_day: int, eval_hours: int) -> float:
    """Luc cham lo: 24h sau bai dau tien, nhung bai cuoi phai dang it nhat LAST_POST_GRACE_HOURS; lo chua dang du
    thi cham muon nhat sau EVAL_CAP_HOURS ke tu luc bat dau lo. 0 = chua co bai nao dang."""
    if not posted:
        return 0.0
    first, last = min(posted.values()), max(posted.values())
    if len(posted) >= per_day:
        return max(first + eval_hours * 3600, last + LAST_POST_GRACE_HOURS * 3600)
    return max(first + eval_hours * 3600, batch["start"] + EVAL_CAP_HOURS * 3600)


def followers_of(snap: dict | None) -> dict[str, int]:
    out = {}
    for p in (snap or {}).get("platforms") or []:
        if isinstance(p.get("followers"), (int, float)):
            out[p["platform"]] = int(p["followers"])
    return out


def posted_captions(events: list[dict], profile: str, files: list[str]) -> list[str]:
    """Caption cac lan dang thanh cong cua lo (moi nen tang 1 caption rieng) -> de nhan bai trong snapshot stats."""
    want = set(files)
    return [ev["caption"] for ev in events if ev.get("profile") == profile and ev.get("result") == "done"
            and ev.get("file") in want and ev.get("caption")]


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", (s or "").lower()).split())


def _caption_match(title: str, caps: list[str]) -> bool:
    t = _norm(title)[:50]
    return len(t) >= 12 and any(t in c for c in caps)


def batch_posts(posts: list[dict], files: set, caps: list[str], start: str) -> list[dict]:
    """Bai cua lo trong 1 nen tang. Bai stats.py da gan ten file: tinh neu file thuoc lo (trung file -> lay bai nhieu view
    nhat; stats doi khi gan nham file cho bai 'cap nhat anh bia'). Bai chua gan file (stats chi gan duoc mot phan): co
    caption thi nhan theo tieu de (YouTube Studio chi co NGAY theo gio My nen so gio khong dung duoc; bai 'cap nhat anh
    dai dien' cua Trang khong tinh); bai khong tieu de / khong co caption thi theo gio dang (du gio phut) sau luc bat
    dau lo."""
    by_file, out = {}, []
    for x in posts:
        f = x.get("file")
        if f:
            if f in files and int(x.get("views") or 0) >= int((by_file.get(f) or {}).get("views") or -1):
                by_file[f] = x
            continue
        title, at = x.get("title") or "", x.get("at") or ""
        if caps and _norm(title):
            ok = _caption_match(title, caps)
        else:
            ok = len(at) > 10 and at >= start
        if ok:
            out.append(x)
    return list(by_file.values()) + out


def score(batch: dict, snap: dict | None, min_views: int, captions: list[str] | None = None) -> dict:
    """So lieu lo tu snapshot stats.py: luot xem cac bai cua lo (xem batch_posts; captions = posted_captions), follower
    moi so voi luc bat dau lo. passed = views >= min_views HOAC co follower moi."""
    files = set(batch.get("files") or [])
    caps = [_norm(c) for c in captions or [] if c]
    views, posts, per = 0, 0, {}
    new_f, known = {}, followers_of(snap)
    start = datetime.fromtimestamp(batch["start"], TZ).strftime("%Y-%m-%dT%H:%M")
    for p in (snap or {}).get("platforms") or []:
        mine = batch_posts(p.get("posts") or [], files, caps, start)
        v = sum(int(x.get("views") or 0) for x in mine)
        per[p["platform"]] = {"posts": len(mine), "views": v}
        views += v
        posts += len(mine)
    for plat, n in known.items():
        before = (batch.get("followers0") or {}).get(plat)
        if before is not None:
            new_f[plat] = n - before
    gained = sum(max(0, d) for d in new_f.values())
    return {"views": views, "posts": posts, "per_platform": per, "new_followers": new_f, "gained": gained,
            "passed": views >= min_views or gained > 0, "at": time.time()}


def verdict_text(profile: str, topic: str, res: dict, min_views: int) -> str:
    plat = ", ".join(f"{k} {v['views']} view / {v['posts']} bài" for k, v in res["per_platform"].items()) or "—"
    fol = ", ".join(f"{k} {'+' if d >= 0 else ''}{d}" for k, d in res["new_followers"].items()) or "không đọc được"
    head = "✅ ĐẠT — giữ chủ đề" if res["passed"] else "❌ KHÔNG ĐẠT — reset Muse, đổi chủ đề"
    return (f"{head}\n{profile} · chủ đề: {topic}\nTổng {res['views']} lượt xem (ngưỡng {min_views}) · {plat}\n"
            f"Follower: {fol}")
