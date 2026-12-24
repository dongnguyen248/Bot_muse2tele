# -*- coding: utf-8 -*-
"""Phan tich so lieu stats.py -> tin Telegram (HTML) cho bao cao hieu qua 8h / 20h va lenh /thongke cua bot.

So voi lan do truoc (data\\stats\\<profile>.jsonl, cach it nhat MIN_GAP_HOURS): follower tang / giam, luot xem moi
cua tung bai, bai dang len, bai 0 view qua lau, ty le tuong tac, nen tang nao keo view tot nhat, video TikTok mat
caption (mo ta chi la ten file).

  python stats_report.py Muse8      # in bao cao tu 2 lan do gan nhat da luu (thu nghiem, khong can trinh duyet)
"""

import html
import json
import re
import sys
from datetime import datetime

from fanpage_jobs import DATA_DIR  # khong import stats.py: no keo theo foxprofile_client vao tien trinh bot

STATS_DIR = DATA_DIR / "stats"

MIN_GAP_HOURS = 3       # lan do truoc de so sanh: cach lan nay it nhat chung nay gio (bo qua lan chay tay sat nhau)
ZERO_VIEW_HOURS = 6     # bai dang qua chung nay gio ma van 0 view -> canh bao
ENGAGE_MIN_VIEWS = 20   # du luot xem moi tinh ty le tuong tac
TITLE_CHARS = 34
PLATFORM = {"tiktok": ("🎵", "TikTok"), "youtube": ("▶️", "YouTube"), "fanpage": ("📘", "Facebook")}
SHORT = {"tiktok": "TT", "youtube": "YT", "fanpage": "FB"}


def stats_path(profile):  # giong stats.stats_path
    return STATS_DIR / (re.sub(r"[^\w\-]+", "_", profile) + ".jsonl")


def load_history(profile):
    path = stats_path(profile)
    out = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        pass
    return out


def previous(profile, snap):
    """Lan do da luu gan nhat truoc `snap` va cach it nhat MIN_GAP_HOURS (khong co thi lan gan nhat truoc do)."""
    now = datetime.fromisoformat(snap["at"])
    older = [s for s in load_history(profile) if s.get("at") and datetime.fromisoformat(s["at"]) < now]
    far = [s for s in older if (now - datetime.fromisoformat(s["at"])).total_seconds() >= MIN_GAP_HOURS * 3600]
    return (far or older or [None])[-1]


def fmt(n):
    if n is None:
        return "–"
    if isinstance(n, float) and not n.is_integer():
        return f"{n:.1f}".replace(".", ",")
    n = int(n)
    if abs(n) >= 1_000_000:
        return f"{n / 1e6:.1f}".rstrip("0").rstrip(".").replace(".", ",") + "M"
    if abs(n) >= 10_000:
        return f"{n / 1e3:.1f}".rstrip("0").rstrip(".").replace(".", ",") + "K"
    return f"{n:,}".replace(",", ".")


def delta(now, before):
    if now is None or before is None:
        return ""
    d = now - before
    if not d:
        return " (=)"
    return f" ({'+' if d > 0 else '−'}{fmt(abs(d))})"


def esc(s):
    return html.escape(str(s or ""), quote=False)


def short_title(p):
    t = " ".join((p.get("title") or p.get("file") or "(không có mô tả)").split())
    return t if len(t) <= TITLE_CHARS else t[:TITLE_CHARS - 1].rstrip() + "…"


def when(p):
    at = p.get("at") or ""
    try:
        d = datetime.fromisoformat(at)
    except ValueError:
        return "?"
    return d.strftime("%d/%m %H:%M") if "T" in at else d.strftime("%d/%m")


def _looks_like_slug(title):
    """True neu tieu de giong ten file/slug (vd 'quiet-discipline-builds-lasting-freedom')."""
    t = str(title or "").strip().rstrip("…")
    if len(t) < 12 or any(c.isspace() for c in t):
        return False
    return bool(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+){2,}-?", t))


def is_caption_lost(p, platform=""):
    if p.get("caption_lost"):
        return True
    if platform in ("tiktok", "youtube"):
        return _looks_like_slug(p.get("title"))
    return False


def age_hours(p, now):
    at = p.get("at") or ""
    if "T" not in at:
        return None  # chi co ngay (khong co gio): tranh bao nham bai moi dang la > 6 gio
    try:
        return (now - datetime.fromisoformat(at)).total_seconds() / 3600
    except ValueError:
        return None


def key(pl):
    return (pl.get("platform"), str(pl.get("account") or ""))


def engagement(p):
    return sum(p.get(k) or 0 for k in ("likes", "comments", "shares"))


def platform_block(pl, old, now, notes):
    """Khoi 1 kenh: so lieu kenh + 10 bai. Ghi nhan xet vao notes. Tra (text, dong tom tat, so lieu cho so sanh)."""
    icon, name = PLATFORM.get(pl["platform"], ("•", pl["platform"]))
    label = f"{name} " + (esc(pl.get("name")) if pl.get("name") else f"@{esc(pl.get('account'))}")
    if pl.get("error"):
        notes.append(f"❌ Không đọc được {name}: {esc(pl['error'][:120])}")
        return f"{icon} <b>{label}</b>\n❌ {esc(pl['error'][:150])}", f"{SHORT.get(pl['platform'])} lỗi", None
    posts = pl.get("posts") or []
    old_posts = {p.get("id"): p for p in (old or {}).get("posts") or []}
    lines = [f"{icon} <b><a href=\"{esc(pl.get('url'))}\">{label}</a></b>"]
    head = [f"👥 {fmt(pl.get('followers'))}{delta(pl.get('followers'), (old or {}).get('followers'))}"]
    if pl.get("total_likes") is not None:
        head.append(f"❤️ tổng {fmt(pl['total_likes'])}{delta(pl['total_likes'], (old or {}).get('total_likes'))}")
    if pl.get("views_28d") is not None:
        head.append(f"👁 28 ngày {fmt(pl['views_28d'])}")
    if pl.get("watch_hours_28d"):
        head.append(f"⏱ {fmt(pl['watch_hours_28d'])} giờ xem")
    lines.append(" · ".join(head))
    if pl.get("warning"):
        lines.append(f"⚠️ {esc(pl['warning'])}")
    if not posts:
        lines.append("<i>Chưa có bài nào.</i>")
        return "\n".join(lines), f"{SHORT[pl['platform']]} 👥{fmt(pl.get('followers'))} · 0 bài", None

    # Deduplicate unique content so duplicate uploads never inflate unique-video averages.
    unique_posts, seen_norm = [], set()
    dup_uploads = 0
    for p in posts:
        norm_t = " ".join((p.get("title") or "").lower().split())
        if len(norm_t) >= 15 and norm_t in seen_norm:
            dup_uploads += 1
            continue
        if len(norm_t) >= 15:
            seen_norm.add(norm_t)
        unique_posts.append(p)
    unique_views = [p.get("views") for p in unique_posts if p.get("views") is not None]
    avg_unique = round(sum(unique_views) / len(unique_views), 1) if unique_views else None

    views = [p.get("views") for p in posts if p.get("views") is not None]
    total = sum(views)
    gained = sum(max(0, (p.get("views") or 0) - (old_posts[p["id"]].get("views") or 0))
                 for p in posts if p.get("id") in old_posts and p.get("views") is not None and old_posts[p["id"]].get("views") is not None)
    new_posts = [p for p in posts if old and p.get("id") not in old_posts]
    gained += sum(p.get("views") or 0 for p in new_posts if p.get("views") is not None)
    eng = sum(engagement(p) for p in posts)
    header_cnt = f"{len(unique_posts)} bài duy nhất" + (f" (+{dup_uploads} trùng)" if dup_uploads else "")
    stat = f"{header_cnt}: 👁 {fmt(total) if views else '–'}"
    if old:
        stat += f" (+{fmt(gained)} từ lần trước)"
    stat += f" · TB {fmt(avg_unique)}/bài · 💬 {fmt(sum(p['comments'] for p in posts if p.get('comments') is not None)) if any(p.get('comments') is not None for p in posts) else '–'}"
    if any(p.get("likes") is not None for p in posts):
        stat += f" · ❤️ {fmt(sum(p['likes'] for p in posts if p.get('likes') is not None))}"
    lines.append(stat)
    for i, p in enumerate(posts, 1):
        d = ""
        if p.get("id") in old_posts and p.get("views") is not None:
            g = (p.get("views") or 0) - (old_posts[p["id"]].get("views") or 0)
            d = f" <b>+{fmt(g)}</b>" if g > 0 else ""
        elif old:
            d = " 🆕"
        title = esc(short_title(p))
        if p.get("url"):
            title = f"<a href=\"{esc(p['url'])}\">{title}</a>"
        bits = [f"👁{fmt(p.get('views'))}{d}"]
        if p.get("likes") is not None:
            bits.append(f"❤️{fmt(p['likes'])}")
        bits.append(f"💬{fmt(p.get('comments'))}")
        if p.get("shares"):
            bits.append(f"↗️{fmt(p['shares'])}")
        flag = " ⚠️mất caption" if is_caption_lost(p, pl["platform"]) else ""
        lines.append(f"{i}. <code>{when(p)}</code> {' '.join(bits)} · {title}{flag}")

    # ---- nhan xet ----
    best = max(posts, key=lambda p: p.get("views") or 0)
    if (best.get("views") or 0) > 0:
        notes.append(f"🏆 {name}: bài nhiều view nhất là “{esc(short_title(best))}” ({fmt(best['views'])} 👁)")
    gains = [((p.get("views") or 0) - (old_posts[p["id"]].get("views") or 0), p)
             for p in posts if p.get("id") in old_posts]
    if gains:
        g, mover = max(gains, key=lambda x: x[0])
        if g > 0 and mover is not best:
            notes.append(f"📈 {name}: “{esc(short_title(mover))}” đang lên (+{fmt(g)} 👁 từ lần trước)")
    stuck = [p for p in posts if (p.get("views") or 0) == 0 and (age_hours(p, now) or 0) >= ZERO_VIEW_HOURS]
    if stuck:
        notes.append(f"🧊 {name}: {len(stuck)}/{len(posts)} bài đăng hơn {ZERO_VIEW_HOURS} giờ vẫn 0 view — kiểm tra "
                     "bài có bị hạn chế / ẩn, hoặc đổi giờ đăng, hook 3 giây đầu, hashtag")
    lost = [p for p in posts if is_caption_lost(p, pl["platform"])]
    if lost:
        studio = "TikTok Studio" if pl["platform"] == "tiktok" else ("YouTube Studio" if pl["platform"] == "youtube" else "Studio")
        notes.append(f"⚠️ {name}: {len(lost)} video mất caption/tiêu đề (đang dùng tên file/slug) — sửa mô tả "
                     f"và hashtag trong {studio}, tiêu đề ảnh hưởng mạnh tới phân phối")
    title_counts = {}
    for p in posts:
        norm_t = " ".join((p.get("title") or "").lower().split())
        if len(norm_t) >= 15:
            title_counts[norm_t] = title_counts.get(norm_t, 0) + 1
    dup_groups = sum(1 for c in title_counts.values() if c >= 2)
    if dup_groups:
        notes.append(f"🔁 {name}: phát hiện {dup_groups} nội dung bị đăng trùng tiêu đề — kiểm tra và ẩn/xoá bài trùng "
                     "để tránh loãng view")
    if total >= ENGAGE_MIN_VIEWS:
        notes.append(f"💬 {name}: tỷ lệ tương tác {fmt(round(eng * 100 / total, 1))}% "
                     f"({'tốt' if eng / total >= 0.05 else 'thấp, nên thêm câu hỏi / CTA kêu gọi bình luận'})")
    if old and pl.get("followers") is not None and old.get("followers") is not None:
        df = pl["followers"] - old["followers"]
        if df:
            notes.append(f"{'🎉' if df > 0 else '📉'} {name}: {'+' if df > 0 else '−'}{abs(df)} người theo dõi từ lần trước")
    if new_posts:
        notes.append(f"🆕 {name}: {len(new_posts)} bài mới từ lần trước")
    summary = f"{SHORT[pl['platform']]} 👥{fmt(pl.get('followers'))} 👁{fmt(total) if views else '–'}" + (f"(+{fmt(gained)})" if old else "")
    return "\n".join(lines), summary, {"platform": name, "avg": avg_unique or 0, "gained": gained,
                                       "posts": len(unique_posts), "duplicates": dup_uploads, "best": best}


def profile_report(snap, prev=None):
    """-> (tin HTML cua profile [co the dai > 4000, bot tu chia], dong tom tat, danh sach bai noi bat)."""
    now = datetime.fromisoformat(snap["at"])
    olds = {key(pl): pl for pl in (prev or {}).get("platforms") or []}
    blocks, summary, notes, compare = [], [], [], []
    if snap.get("error"):
        notes.append(f"❌ {esc(snap['error'])}")
    for pl in snap.get("platforms") or []:
        text, line, cmp = platform_block(pl, olds.get(key(pl)), now, notes)
        blocks.append(text)
        summary.append(line)
        if cmp:
            compare.append(cmp)
    if len(compare) >= 2:
        compare.sort(key=lambda c: c["avg"], reverse=True)
        top, low = compare[0], compare[-1]
        if top["avg"] > low["avg"]:
            notes.insert(0, f"📊 {top['platform']} kéo view tốt nhất (TB {fmt(round(top['avg'], 1))} 👁/bài), "
                            f"{low['platform']} thấp nhất (TB {fmt(round(low['avg'], 1))}) — ưu tiên định dạng / "
                            f"giờ đăng của {top['platform']}")
    since = ""
    if prev:
        hours = (now - datetime.fromisoformat(prev["at"])).total_seconds() / 3600
        since = f" · so với {hours:.0f} giờ trước"
    head = f"📊 <b>{esc(snap['profile'])}</b> — {now:%H:%M %d/%m}{since}"
    text = head + "\n\n" + "\n\n".join(blocks)
    if notes:
        text += "\n\n💡 <b>Nhận xét</b>\n" + "\n".join(f"• {n}" for n in notes)
    tops = [dict(c["best"], profile=snap["profile"], platform=c["platform"]) for c in compare
            if (c["best"].get("views") or 0) > 0]
    return text, f"<b>{esc(snap['profile'])}</b>: " + (" · ".join(summary) or "không có kênh"), tops


def overview(results, slot=""):
    """Tin tong: 1 dong / profile + top bai nhieu view. results: [(profile, line, tops)]."""
    lines = [f"📊 <b>Báo cáo hiệu quả kênh</b> {esc(slot)}".rstrip(), ""]
    lines += [line for _, line, _ in results]
    tops = sorted((t for _, _, ts in results for t in ts), key=lambda t: t.get("views") or 0, reverse=True)[:5]
    if tops:
        lines += ["", "🏆 <b>Bài nhiều view nhất (10 bài gần nhất mỗi kênh)</b>"]
        for t in tops:
            title = esc(short_title(t))
            if t.get("url"):
                title = f"<a href=\"{esc(t['url'])}\">{title}</a>"
            lines.append(f"• {fmt(t.get('views'))} 👁 — {esc(t['profile'])} {t['platform']}: {title}")
    lines += ["", "<i>👥 người theo dõi · 👁 tổng view 10 bài gần nhất (+ tăng từ lần đo trước). Chi tiết từng "
                  "profile ở các tin sau.</i>"]
    return "\n".join(lines)


def report_profiles():
    """Profile co it nhat 1 kenh trong data\\post_map.json (theo thu tu ten)."""
    try:
        pm = json.loads((DATA_DIR / "post_map.json").read_text(encoding="utf-8")).get("profiles") or {}
    except (OSError, ValueError):
        return []
    has = [p for p, c in pm.items() if c.get("tiktok") or c.get("youtube") or c.get("fanpages")]
    return sorted(has, key=lambda p: [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", p)])


def parse_output(out):
    """Dong 'STATS_JSON: {...}' cuoi cung trong output cua stats.py (None neu khong co)."""
    for line in reversed((out or "").splitlines()):
        if line.startswith("STATS_JSON: "):
            try:
                return json.loads(line[len("STATS_JSON: "):])
            except ValueError:
                return None
    return None


def split_message(text, limit=3900):
    """Chia tin dai theo doan (dong trong) de khong cat ngang the HTML."""
    parts, cur = [], ""
    for block in text.split("\n\n"):
        if len(block) > limit:  # 1 khoi qua dai: chia theo dong
            for line in block.split("\n"):
                if len(cur) + len(line) + 1 > limit:
                    parts.append(cur)
                    cur = ""
                cur += ("\n" if cur else "") + line
            continue
        if len(cur) + len(block) + 2 > limit:
            parts.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + block
    if cur:
        parts.append(cur)
    return parts


if __name__ == "__main__":
    hist = load_history(sys.argv[1])
    if not hist:
        sys.exit("Chua co lan do nao (chay stats.py truoc)")
    t, line, tops = profile_report(hist[-1], previous(sys.argv[1], hist[-1]))
    print(overview([(sys.argv[1], line, tops)]))
    print("-" * 40)
    print(t)
