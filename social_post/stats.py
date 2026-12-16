# -*- coding: utf-8 -*-
"""Thong ke hieu qua kenh + N bai gan nhat cua 1 profile (lenh /thongke va bao cao 8h / 20h cua bot).

  python stats.py --profile Muse8 [--limit 10] [--only tiktok,youtube,fanpage]

Kenh lay tu data\\post_map.json (TikTok handle, YouTube handle, cac Trang Facebook cua profile). Doc tren 1 tab rieng
cua trinh duyet FoxProfile (dong khi xong), trong luc doc ghi data\\browser_busy_<profile>.json de AutoPost khong
dang chen vao.
  TikTok   : TikTok Studio > Bai dang (luot xem / thich / binh luan tung bai) + trang @handle (follower, tong tim).
  YouTube  : YouTube Studio > Noi dung, tab Video + Shorts (luot xem / binh luan / thich) + Tong quan (nguoi dang ky,
             luot xem + gio xem 28 ngay). Tai khoan nhieu kenh: chuyen kenh nhu youtube_post.py.
  Facebook : Meta Business Suite > Noi dung > Da dang (luot xem / cam xuc / binh luan / chia se) + Trang chu
             (nguoi theo doi).
Gio dang tren Studio / Business Suite theo mui gio trinh duyet -> doi ve gio may (GMT+7).

Ghi 1 dong vao data\\stats\\<profile>.jsonl va in "STATS_JSON: {...}".
Ma thoat: 0 = doc duoc it nhat 1 nen tang, 1 = loi het, 5 = FoxProfile chua san sang.
Kiem chung 2026-11-13 tren Muse8 (Studio TikTok tieng Anh, YouTube / Business Suite tieng Viet).
"""

import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import net_slot
from fanpage_jobs import DATA_DIR, LOG_DIR
from fox_common import (EXIT_ERROR, EXIT_FOX_UNAVAILABLE, EXIT_OK, FoxError, FoxSession, FoxUnavailable,
                        close_work_tab, eval_retry, launch_with_retry, log, open_work_tab, renew_work_tab,
                        save_shot, wait_for)

STATS_DIR = DATA_DIR / "stats"
POST_MAP = DATA_DIR / "post_map.json"
EVENTS_FILE = DATA_DIR / "auto_post_events.jsonl"
KEEP_LINES = 120  # so lan do giu lai moi profile (~2 thang voi 2 lan / ngay)
STATS_SLOT_WAIT = 8 * 60  # cho AutoPost tai len xong toi da bay nhieu giay (net_slot)
LOCAL_TZ = timezone(timedelta(hours=7))

TT_STUDIO = "https://www.tiktok.com/tiktokstudio/content"
YT_STUDIO = "https://studio.youtube.com/channel/{cid}"
FB_POSTS = "https://business.facebook.com/latest/posts/published_posts?asset_id={id}"
FB_HOME = "https://business.facebook.com/latest/home?asset_id={id}"

MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                      "dec"], 1)}


# ---------------- so, ngay ----------------

def num(text):
    """'1.234' / '1,2K' / '3,4 N' / '1,2 Tr' / '‑‑' -> so (None neu khong doc duoc)."""
    t = str(text or "").strip().replace(" ", " ").replace("\xa0", " ")
    m = re.match(r"^([\d.,]+)\s*(k|n|m|tr|b|tỷ|ty)?\b", t, re.I)
    if not m:
        return None
    digits, unit = m.group(1), (m.group(2) or "").lower()
    if unit:
        value = float(digits.replace(",", "."))  # co don vi: dau , / . la phan thap phan
        return int(round(value * {"k": 1e3, "n": 1e3, "m": 1e6, "tr": 1e6, "b": 1e9, "tỷ": 1e9, "ty": 1e9}[unit]))
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", digits):  # phan cach hang nghin
        return int(re.sub(r"[.,]", "", digits))
    try:
        value = float(digits.replace(",", "."))
    except ValueError:
        return None
    return int(value) if value.is_integer() else value


def parse_when(text, browser_now):
    """Ngay gio tren Studio / Business Suite ('Nov 12, 10:06 AM', '12 Tháng 11 10:07', '12 thg 11, 2026') ->
    (datetime gio trinh duyet khong mui gio, co gio phut hay khong) hoac None."""
    t = " ".join(str(text or "").split())
    hour = minute = 0
    has_time = False
    tm = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM|SA|CH)?", t, re.I)
    if tm:
        hour, minute, ampm = int(tm.group(1)), int(tm.group(2)), (tm.group(3) or "").upper()
        if ampm in ("PM", "CH") and hour < 12:
            hour += 12
        if ampm in ("AM", "SA") and hour == 12:
            hour = 0
        has_time = True
        t = t[:tm.start()] + " " + t[tm.end():]
    year = None
    ym = re.search(r"\b(20\d{2})\b", t)
    if ym:
        year = int(ym.group(1))
        t = t[:ym.start()] + " " + t[ym.end():]
    month = None
    mm = re.search(r"(?:tháng|thg)\s*(\d{1,2})", t, re.I)
    if mm:
        month = int(mm.group(1))
        t = t[:mm.start()] + " " + t[mm.end():]
    else:
        mm = re.search(r"\b([A-Za-z]{3})[a-z]*\b", t)
        if mm and mm.group(1).lower() in MONTHS:
            month = MONTHS[mm.group(1).lower()]
            t = t[:mm.start()] + " " + t[mm.end():]
    dm = re.search(r"\b(\d{1,2})\b", t)
    if not month or not dm:
        if re.search(r"hôm nay|today", t, re.I):
            d = browser_now
        elif re.search(r"hôm qua|yesterday", t, re.I):
            d = browser_now - timedelta(days=1)
        else:
            return None
        return d.replace(hour=hour, minute=minute, second=0, microsecond=0), has_time
    try:
        when = datetime(year or browser_now.year, month, int(dm.group(1)), hour, minute)
    except ValueError:
        return None
    if not year and when - browser_now > timedelta(days=2):  # 'Dec 30' doc vao thang 1 -> nam truoc
        when = when.replace(year=when.year - 1)
    return when, has_time


def to_local(when, offset_min):
    """Gio trinh duyet (getTimezoneOffset = offset_min) -> chuoi gio may GMT+7."""
    if not when:
        return ""
    dt, has_time = when
    utc = dt + timedelta(minutes=offset_min)
    local = utc.replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ)
    return local.strftime("%Y-%m-%dT%H:%M") if has_time else dt.strftime("%Y-%m-%d")


class Clock:
    """Mui gio cua trinh duyet (Camoufox gia mui gio theo proxy) de doi gio dang ve GMT+7."""

    def __init__(self, fb):
        self.offset = int(eval_retry(fb, "() => new Date().getTimezoneOffset()") or 0)
        self.now = (datetime.now(timezone.utc) - timedelta(minutes=self.offset)).replace(tzinfo=None)

    def local(self, text):
        return to_local(parse_when(text, self.now), self.offset)


# ---------------- nhan bai tu lich su AutoPost ----------------

def load_events(profile):
    """Su kien 'done' cua profile (auto_post_events.jsonl): de gan ten file / caption cho bai tren kenh."""
    out = []
    try:
        lines = EVENTS_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("profile") == profile and e.get("result") == "done":
            out.append(e)
    return out


def match_event(events, target, at, video_id=""):
    """Su kien AutoPost ung voi bai: YouTube theo ma video; con lai theo gio dang (lech <= 10 phut)."""
    cands = [e for e in events if e.get("target") == target]
    if video_id:
        for e in cands:
            if video_id in (e.get("detail") or ""):
                return e
    if not at or "T" not in at:
        return None
    try:
        t = datetime.fromisoformat(at)
    except ValueError:
        return None
    best, gap = None, timedelta(minutes=10)
    for e in cands:
        try:
            d = abs(datetime.fromisoformat(e["at"][:16]) - t)
        except (KeyError, ValueError):
            continue
        if d <= gap:
            best, gap = e, d
    return best


def label_posts(posts, events, target):
    for p in posts:
        e = match_event(events, target, p.get("at"), p.get("id") if target == "youtube" else "")
        if e:
            p["file"] = e.get("file", "")
            cap = " ".join((e.get("caption") or "").split())
            if cap and (not p.get("title") or p.get("generic_title")):
                p["title"] = cap[:150]
            if target == "tiktok" and p.get("title"):  # TikTok giu mo ta = ten file -> caption da mat
                stem = Path(p["file"]).stem
                p["caption_lost"] = p["title"].strip() == stem
        if p.pop("generic_title", None) and not e:
            p["title"] = ""  # 'No description' / 'Thuoc phim cua ban': bao cao ghi "(khong co mo ta)"


# ---------------- TikTok ----------------

TT_ROWS_JS = r"""() => [...document.querySelectorAll('[data-tt="components_PostTable_Absolute"]')].map(r => {
  const a = r.querySelector('a[data-tt="components_PostInfoCell_a"]') || r.querySelector('a[href*="/video/"]');
  const d = r.querySelector('[data-tt="components_PublishStageLabel_TUXText"]');
  const leaves = [...r.querySelectorAll('*')].filter(e => e.children.length === 0)
    .map(e => (e.textContent || '').trim()).filter(Boolean);
  const nums = leaves.filter(x => /^[\d.,]+\s*[KMBkmb]?$/.test(x));
  const priv = leaves.find(x => /^(Everyone|Mọi người|Friends|Bạn bè|Only me|Chỉ mình tôi|Followers)$/i.test(x)) || '';
  const t = r.querySelector('[data-tt="components_PostInfoCell_TUXText"]');  // bai "No description": khong co link
  const dur = leaves.find(x => /^\d{1,2}:\d{2}(:\d{2})?$/.test(x)) || '';
  return {href: a ? a.href : '', title: (a || t || {textContent: ''}).textContent.trim(),
          date: d ? d.textContent.trim() : '', dur, privacy: priv, nums: nums.slice(-3)};
}).filter(r => r.href || r.date)"""
TT_SCROLL_JS = r"""() => { const rows = document.querySelectorAll('[data-tt="components_PostTable_Absolute"]');
  if (!rows.length) return false; rows[rows.length - 1].scrollIntoView({block: 'end'}); window.scrollBy(0, 400);
  return true; }"""


def tiktok_rows(fb, limit):
    """Bang Bai dang nap them khi cuon (dong co the bi tai su dung) -> cuon va gom theo link / gio dang."""
    found, stale = {}, 0
    for _ in range(12):
        before = len(found)
        for r in eval_retry(fb, TT_ROWS_JS) or []:
            found.setdefault(r["href"] or f"{r['date']}|{r['dur']}", r)
        if len(found) >= limit:
            break
        stale = stale + 1 if len(found) == before else 0
        if stale >= 2 or not eval_retry(fb, TT_SCROLL_JS):
            break
        time.sleep(1.5)
    return list(found.values())

TT_PROFILE_JS = r"""() => { const g = k => { const e = document.querySelector('[data-e2e="' + k + '"]');
  return e ? e.textContent.trim() : null; };
  return {followers: g('followers-count'), likes: g('likes-count'), name: g('user-title'),
          missing: !!document.querySelector('[data-e2e="user-page-empty"], [data-e2e="no-user"]')}; }"""


def tiktok_stats(fb, handle, limit, events):
    from tiktok_post import ACCOUNT_JS, dismiss_popups
    handle = handle.lstrip("@")
    out = {"platform": "tiktok", "account": handle, "url": f"https://www.tiktok.com/@{handle}"}
    fb.navigate(TT_STUDIO, wait_until="domcontentloaded")
    empty_js = "() => /No posts yet|Chưa có bài đăng|Upload first video|Tải lên video đầu tiên/i.test(document.body.innerText)"
    if not wait_for(lambda: eval_retry(fb, TT_ROWS_JS) or eval_retry(fb, empty_js) or "login" in fb.url(), 40):
        dismiss_popups(fb)
        if not eval_retry(fb, TT_ROWS_JS):
            raise RuntimeError("TikTok Studio khong hien danh sach bai dang")
    if "login" in fb.url():
        raise RuntimeError("chua dang nhap TikTok")
    current = str(eval_retry(fb, ACCOUNT_JS) or "").strip().lstrip("@").lower()
    if current and current != handle.lower():
        raise RuntimeError(f"TikTok dang dang nhap @{current}, khong phai @{handle}")
    time.sleep(2)  # bang nap dan
    clock = Clock(fb)
    posts = []
    for r in tiktok_rows(fb, limit)[:limit]:
        vid = re.search(r"/video/(\d+)", r["href"])
        n = r["nums"] if len(r["nums"]) >= 3 else [None, None, None]
        title = r["title"]
        posts.append({"id": vid.group(1) if vid else f"{r['date']}|{r['dur']}", "url": r["href"], "title": title,
                      "generic_title": title in ("", "No description", "Không có mô tả"),
                      "at": clock.local(r["date"]), "privacy": r["privacy"],
                      "views": num(n[0]), "likes": num(n[1]), "comments": num(n[2])})
    label_posts(posts, events, "tiktok")
    out["posts"] = posts
    fb.navigate(out["url"], wait_until="domcontentloaded")
    prof = {}
    wait_for(lambda: prof.update(eval_retry(fb, TT_PROFILE_JS)) or prof.get("followers") is not None, 25)
    out["followers"] = num(prof.get("followers"))
    out["total_likes"] = num(prof.get("likes"))
    return out


# ---------------- YouTube ----------------

YT_ROWS_JS = r"""() => [...document.querySelectorAll('ytcp-video-row')].map(r => {
  const cell = k => { const e = r.querySelector('.tablecell-' + k); return e ? e.innerText.replace(/\s+/g, ' ').trim() : ''; };
  const a = r.querySelector('a[href*="/video/"]'); const m = a && a.href.match(/\/video\/([\w-]{6,})/);
  const t = r.querySelector('#video-title');
  return {id: m ? m[1] : '', title: t ? t.innerText.trim() : '', date: cell('date'), visibility: cell('visibility'),
          views: cell('views'), comments: cell('comments'), likes: cell('likes')};
}).filter(r => r.id)"""


def yt_open(fb, url, cid, handle):
    from youtube_post import switch_channel
    for attempt in range(2):
        fb.navigate(url, wait_until="domcontentloaded")
        time.sleep(4)
        cur = fb.url()
        if "accounts.google.com" in cur:
            raise RuntimeError("chua dang nhap Google")
        if f"/channel/{cid}" in cur:
            return
        if attempt or not switch_channel(fb, handle):
            raise RuntimeError(f"tai khoan khong quan ly kenh @{handle}")
        log(f"Da chuyen sang kenh @{handle}")


def yt_likes(text):
    """Cot 'Luot thich' cua Studio: '100,0% 3 lượt thích' / '—' -> so luot thich."""
    m = re.search(r"([\d.,]+\s*[KkNnMm]?)\s*(lượt thích|likes?)", text or "", re.I)
    return num(m.group(1)) if m else None


def yt_dashboard(text):
    body = text.replace("\t", "\n")
    m = re.search(r"Số người đăng ký hiện tại|Current subscribers", body)
    body = body[m.start():] if m else body  # khung "Hieu suat video moi nhat" phia tren cung co "So luot xem"

    def after(labels):
        for lab in labels:
            m = re.search(re.escape(lab) + r"\s*\n\s*([\d.,]+\s*(?:K|N|M|Tr)?)", body, re.I)
            if m:
                return num(m.group(1))
        return None
    return {"followers": after(["Số người đăng ký hiện tại", "Current subscribers"]),
            "views_28d": after(["Số lượt xem", "Views"]),
            "watch_hours_28d": after(["Thời gian xem (giờ)", "Watch time (hours)"])}


def youtube_stats(fb, handle, limit, events):
    from youtube_post import channel_id_of
    handle = handle.lstrip("@")
    out = {"platform": "youtube", "account": handle, "url": f"https://www.youtube.com/@{handle}"}
    cid = channel_id_of(fb, handle)
    base = YT_STUDIO.format(cid=cid)
    yt_open(fb, base, cid, handle)
    text = {}
    wait_for(lambda: text.update(t=eval_retry(fb, "() => document.body.innerText")) or
             re.search(r"Số người đăng ký hiện tại|Current subscribers", text.get("t") or ""), 30)
    out.update(yt_dashboard(text.get("t") or ""))
    rows = []
    for tab in ("upload", "short"):
        yt_open(fb, f"{base}/videos/{tab}", cid, handle)
        got = []
        wait_for(lambda: got.extend(eval_retry(fb, YT_ROWS_JS)) or got, 20)
        if not got:  # tab trong (chua co Shorts) -> khong co dong nao
            body = eval_retry(fb, "() => document.body.innerText") or ""
            if not re.search(r"Không có nội dung|No content|Tải video lên|Upload videos", body):
                time.sleep(3)
                got = eval_retry(fb, YT_ROWS_JS) or []
        for r in got[:limit]:
            r["short"] = tab == "short"
            rows.append(r)
    clock = Clock(fb)
    posts = []
    for r in rows:
        if re.search(r"Bản nháp|Draft", r["date"]) or not re.search(r"\d", r["date"]):
            continue
        posts.append({"id": r["id"], "url": f"https://youtu.be/{r['id']}", "title": r["title"],
                      "at": clock.local(r["date"]), "short": r["short"], "visibility": r["visibility"],
                      "views": num(r["views"]), "comments": num(r["comments"]), "likes": yt_likes(r["likes"])})
    label_posts(posts, events, "youtube")  # co gio dang chinh xac tu AutoPost -> sap xep dung hon
    for p in posts:
        e = match_event(events, "youtube", "", p["id"])
        if e:
            p["at"] = e["at"][:16]
    posts.sort(key=lambda p: p["at"] or "", reverse=True)
    out["posts"] = posts[:limit]
    out["channel_id"] = cid
    return out


# ---------------- Facebook (Business Suite) ----------------

FB_TABLE_JS = r"""() => {
  const hs = [...document.querySelectorAll('[role=columnheader]')].map(h => h.innerText.replace(/​/g, '').trim());
  const rows = [...document.querySelectorAll('[role=row]')].map(r =>
    [...r.querySelectorAll('[role=cell],[role=gridcell]')].map(c => c.innerText.replace(/​/g, '').replace(/\s+/g, ' ').trim()))
    .filter(c => c.length > 3);
  return {hs, rows};
}"""

FB_COLS = {  # khoa -> nhan cot (tieng Viet / tieng Anh), so khop chinh xac
    "title": ["Tiêu đề", "Title"],
    "date": ["Ngày đăng", "Date published", "Publish time"],
    "views": ["Lượt xem", "Views"],
    "viewers": ["Người xem", "Viewers"],
    "reach": ["Số người tiếp cận", "Reach"],
    "interactions": ["Lượt tương tác", "Interactions", "Engagement"],
    "likes": ["Lượt thích và cảm xúc", "Reactions", "Likes and reactions"],
    "comments": ["Bình luận", "Comments"],
    "shares": ["Lượt chia sẻ", "Shares"],
    "follows": ["Lượt theo dõi", "Follows"],
}
FB_GENERIC = re.compile(r"^(Thước phim của bạn|Your reel|Bài viết này không có văn bản|This post has no text)", re.I)


def fanpage_stats(fb, page, limit, events):
    pid, name = str(page.get("id")), page.get("name") or str(page.get("id"))
    out = {"platform": "fanpage", "account": pid, "name": name, "url": f"https://www.facebook.com/{pid}"}
    fb.navigate(FB_HOME.format(id=pid), wait_until="domcontentloaded")
    text = {}
    wait_for(lambda: text.update(t=eval_retry(fb, "() => document.body.innerText")) or
             re.search(r"Người theo dõi trên Facebook|Facebook followers", text.get("t") or ""), 30)
    body = text.get("t") or ""
    if "login" in fb.url() or not body:
        raise RuntimeError("chua dang nhap Facebook / Business Suite")
    if "/checkpoint" in fb.url() or re.search(r"xác nhận bạn là người thật|confirm (?:that )?you'?re (?:a )?human",
                                               body, re.I):
        raise RuntimeError("Facebook bat xac minh tai khoan (checkpoint): mo profile, bam Tiep tuc va xac minh tay")
    m = re.search(r"(?:Người theo dõi trên Facebook|Facebook followers)\s*\n\s*([\d.,]+\s*(?:K|N|M|Tr)?)", body, re.I)
    out["followers"] = num(m.group(1)) if m else None
    if name and name not in body:
        log(f"Canh bao: Business Suite khong hien ten Trang '{name}' (co the dang mo Trang khac)")
        out["warning"] = "Business Suite có thể đang mở Trang khác"
    table = {}
    for attempt in range(2):  # Business Suite doi khi treo o trang trang (2026-11-13 Muse4) -> tai lai 1 lan
        fb.navigate(FB_POSTS.format(id=pid), wait_until="domcontentloaded")
        wait_for(lambda: table.update(eval_retry(fb, FB_TABLE_JS)) or table.get("rows"), 40)
        if table.get("hs"):
            break
        log("Business Suite chua hien bang bai viet, tai lai")
    for _ in range(8):  # so lieu nap sau bang (luc dau hien "‑‑"): doc toi khi 2 lan lien tiep giong nhau
        time.sleep(2.5)
        again = eval_retry(fb, FB_TABLE_JS) or {}
        if again == table:
            break
        table = again
    if not table.get("hs"):
        raise RuntimeError("khong doc duoc bang bai viet tren Business Suite")
    hs = table["hs"]
    idx = {k: next((i for i, h in enumerate(hs) if h in labels), None) for k, labels in FB_COLS.items()}
    clock = Clock(fb)
    posts = []
    for cells in (table.get("rows") or [])[:limit]:
        def cell(k):
            i = idx.get(k)
            return cells[i] if i is not None and i < len(cells) else ""
        title = re.sub(r"^\d{1,2}:\d{2}(:\d{2})?\s*", "", cell("title"))
        title = re.sub(r"\s*(Thước phim|Reel|Bài viết|Post|Video|Ảnh|Photo)\s+" + re.escape(name) + r".*$", "", title)
        generic = bool(FB_GENERIC.match(title))
        posts.append({"id": f"{cell('date')}|{title[:40]}", "title": "" if generic else title, "generic_title": generic,
                      "at": clock.local(cell("date")),
                      **{k: num(cell(k)) for k in ("views", "viewers", "reach", "interactions", "likes", "comments",
                                                    "shares", "follows")}})
    label_posts(posts, events, "fanpage")
    out["posts"] = posts
    return out


# ---------------- chay ----------------

def channels_of(profile):
    try:
        pm = json.loads(POST_MAP.read_text(encoding="utf-8")).get("profiles", {}).get(profile) or {}
    except (OSError, ValueError):
        pm = {}
    return pm


def known_of(profile):
    """Kenh tai khoan cua profile quan ly theo lan quet gan nhat (check_accounts.py / fanpage_post.py --list-pages):
    {"fanpages": [{id, name}], "tiktok": handle, "youtube": [handle]}."""
    safe = re.sub(r"[^\w\-]+", "_", profile)

    def read(name):
        try:
            return json.loads((DATA_DIR / f"{name}_{safe}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    pages = read("fb_pages") or []
    tt = read("tt_account") or {}
    yt = read("yt_channels") or {}
    return {"fanpages": [{"id": str(p.get("asset_id")), "name": p.get("name") or ""} for p in pages
                         if isinstance(p, dict) and p.get("asset_id")],
            "tiktok": str(tt.get("account") or "").lstrip("@") if isinstance(tt, dict) else "",
            "youtube": [str(c.get("handle")) for c in (yt.get("channels") or []) if isinstance(c, dict) and c.get("handle")]
            if isinstance(yt, dict) else []}


def shot(fb, profile, what):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    save_shot(fb, LOG_DIR / f"{datetime.now():%Y%m%d_%H%M%S}_stats_{profile}_{what}.png")


def stats_path(profile):
    return STATS_DIR / (re.sub(r"[^\w\-]+", "_", profile) + ".jsonl")


def save(profile, snap):
    STATS_DIR.mkdir(parents=True, exist_ok=True)
    path = stats_path(profile)
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    lines = (lines + [json.dumps(snap, ensure_ascii=False)])[-KEEP_LINES:]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


MAX_PLATFORM_RETRIES = 2
RETRY_BACKOFF_SECONDS = (2, 5)


def _is_browser_crash(err: FoxError) -> bool:
    """True khi trinh duyet / Playwright driver bi tat hoac mat ket noi giua chung."""
    msg = (err.detail or "").lower()
    if err.status in (409, 422, 503, 504) and any(
        k in msg for k in ("not running", "connection closed", "driver", "did not respond", "target closed", "has been closed")
    ):
        return True
    return err.status == 409


def _recover_browser(fb) -> bool:
    """Khoi dong lai profile khi bi crash giua chung va mo lai tab lam viec."""
    try:
        if fb.is_running():
            fb.wait_ready(timeout=60)
        else:
            launch_with_retry(fb, attempts=2, timeout=180)
        open_work_tab(fb)
        return True
    except (FoxError, Exception) as exc:
        log(f"Khong khoi phuc duoc trinh duyet: {exc}")
        return False


def _run_platform_with_recovery(fb, platform, run, events):
    """Chay doc 1 nen tang; tu mo lai trinh duyet va thu lai toi da MAX_PLATFORM_RETRIES lan neu crash."""
    for attempt in range(MAX_PLATFORM_RETRIES + 1):
        try:
            r = run(fb, events)
            log(f"{platform}: {len(r.get('posts') or [])} bai, follower {r.get('followers')}")
            return r
        except FoxError as e:
            if e.status in (0, 401):
                raise
            if attempt < MAX_PLATFORM_RETRIES and _is_browser_crash(e):
                wait_s = RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)]
                log(f"{platform} gap loi trinh duyet ({e}); doi {wait_s}s roi khoi dong lai ({attempt + 1}/{MAX_PLATFORM_RETRIES})")
                time.sleep(wait_s)
                if _recover_browser(fb):
                    continue
            log(f"LOI {platform}: {e}")
            shot(fb, fb.profile, platform)
            return {"platform": platform, "error": str(e)[:200]}
        except Exception as e:
            err_msg = f"{type(e).__name__}: {e}"[:200]
            log(f"LOI {platform}: {err_msg}")
            shot(fb, fb.profile, platform)
            return {"platform": platform, "error": err_msg}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", required=True)
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--only", default="", help="tiktok,youtube,fanpage (mac dinh: moi kenh trong post_map)")
    ap.add_argument("--no-save", action="store_true")
    ap.add_argument("--all-known", action="store_true",
                    help="ca cac kenh tai khoan quan ly nhung chua co trong post_map (quet hang ngay cua bot)")
    a = ap.parse_args()
    only = {x.strip() for x in a.only.split(",") if x.strip()}
    pm = channels_of(a.profile)
    jobs = []
    if pm.get("tiktok") and (not only or "tiktok" in only):
        jobs.append(("tiktok", lambda fb, ev: tiktok_stats(fb, pm["tiktok"], a.limit, ev)))
    youtubes = [h for h in [pm.get("youtube")] + list(pm.get("youtube_more") or []) if h]
    pages = [p for p in pm.get("fanpages") or [] if p.get("id")]
    tiktok = pm.get("tiktok") or ""
    if a.all_known:
        known = known_of(a.profile)
        youtubes += [h for h in known["youtube"] if h.lower() not in {x.lower() for x in youtubes}]
        pages += [p for p in known["fanpages"] if p["id"] not in {str(x.get("id")) for x in pages}]
        tiktok = tiktok or known["tiktok"]
    if tiktok and not pm.get("tiktok") and (not only or "tiktok" in only):
        jobs.append(("tiktok", lambda fb, ev: tiktok_stats(fb, tiktok, a.limit, ev)))
    for handle in youtubes:
        if not only or "youtube" in only:
            jobs.append(("youtube", lambda fb, ev, handle=handle: youtube_stats(fb, handle, a.limit, ev)))
    for page in pages:
        if not only or "fanpage" in only:
            jobs.append(("fanpage", lambda fb, ev, page=page: fanpage_stats(fb, page, a.limit, ev)))
    snap = {"at": datetime.now().isoformat(timespec="minutes"), "profile": a.profile, "platforms": []}
    if not jobs:
        log("Profile chua gan kenh nao trong post_map.json")
        print("STATS_JSON: " + json.dumps(snap, ensure_ascii=False), flush=True)
        return EXIT_ERROR
    events = load_events(a.profile)
    # Kenh mang dung chung voi AutoPost (net_slot.py): khong doc so lieu trong luc dang tai video len. Bot cho moi
    # profile 15 phut nen chi cho toi da 8 phut, qua thi van doc (ban tai len treo lau nhu vay thuong la da hong).
    slot = net_slot.acquire(f"stats {a.profile}", STATS_SLOT_WAIT,
                            lambda h: log(f"Cho kenh mang ({h.get('who') or '?'}) toi da {STATS_SLOT_WAIT}s"))
    if not slot:
        log("Kenh mang van ban, doc so lieu luon")
    busy = DATA_DIR / f"browser_busy_{a.profile}.json"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    busy.write_text(json.dumps({"at": time.time(), "by": "stats"}), encoding="utf-8")
    try:
        with FoxSession(a.profile, need_upload=False) as fb:
            open_work_tab(fb)
            try:
                for idx, (platform, run) in enumerate(jobs):
                    if idx > 0:
                        # Dong tab cu / iframe con sot lai giua cac nen tang de tranh race condition khi dieu huong.
                        renew_work_tab(fb)
                        time.sleep(0.5)
                    log(f"Doc {platform}...")
                    r = _run_platform_with_recovery(fb, platform, run, events)
                    snap["platforms"].append(r)
            finally:
                close_work_tab(fb)
    except (FoxUnavailable, FoxError) as e:
        log(f"FoxProfile chua san sang: {e}")
        print("STATS_JSON: " + json.dumps({**snap, "error": f"FoxProfile: {e}"[:200]}, ensure_ascii=False), flush=True)
        return EXIT_FOX_UNAVAILABLE
    finally:
        busy.unlink(missing_ok=True)
        net_slot.release(slot)
    if not a.no_save:
        save(a.profile, snap)
    print("STATS_JSON: " + json.dumps(snap, ensure_ascii=False), flush=True)
    return EXIT_OK if any(not p.get("error") for p in snap["platforms"]) else EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
