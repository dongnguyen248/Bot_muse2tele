# -*- coding: utf-8 -*-
"""
Nguon video tham khao hang ngay (YouTube, TikTok, Facebook) cho Muse che do doc lap:
- Nguoi dung gui link kenh / trang / video qua lenh /nguon <url>.
- Moi ngay bot tu lay 1 video chua tham khao tu danh sach link, trich noi dung / phu de (+ video mau nho neu co),
  gui Muse kem Nhan vat co dinh de sang tao 1 video MOI hoan toan (khong reup) va tu dong dang len cac kenh hien tai.
"""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import channel_plan

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
WORK_HOURS = (6, 22)
GIVEUP_SECONDS = 4 * 3600
MAX_USED_IDS = 300
MAX_SAMPLE_BYTES = 45 * 1024 * 1024

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
VTT_TAG_RE = re.compile(r"<[^>]+>")
VTT_TIME_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3}\s*-->")


def today(now: float | None = None) -> str:
    return datetime.fromtimestamp(now or time.time()).strftime("%Y-%m-%d")


def in_work_hours(now: float | None = None) -> bool:
    hour = datetime.fromtimestamp(now or time.time()).hour
    return WORK_HOURS[0] <= hour < WORK_HOURS[1]


def extract_urls(text: str) -> list[str]:
    out: list[str] = []
    for raw in URL_RE.findall(text or ""):
        u = raw.rstrip(".,);]")
        if u and u not in out:
            out.append(u)
    return out


def platform_of(url: str) -> str:
    low = (url or "").lower()
    if "youtube.com" in low or "youtu.be" in low:
        return "youtube"
    if "tiktok.com" in low:
        return "tiktok"
    if "facebook.com" in low or "fb.watch" in low:
        return "facebook"
    return "web"


def _make_ref_id(plat: str, raw_id: str, url: str) -> str:
    key = (raw_id or "").strip() or hashlib.sha1((url or "").encode("utf-8")).hexdigest()[:12]
    return f"{plat}:{key}"


def _entry_url(plat: str, entry: dict[str, Any], fallback_url: str) -> str:
    u = str(entry.get("webpage_url") or entry.get("url") or "").strip()
    if u.startswith("http"):
        return u
    vid = str(entry.get("id") or "").strip()
    if plat == "youtube" and vid:
        return f"https://www.youtube.com/watch?v={vid}"
    return fallback_url


def list_candidates(
    url: str,
    limit: int = 10,
    cookiefile: str | None = None,
) -> list[dict[str, Any]]:
    """Liet ke toi da `limit` video moi nhat tu 1 link kenh / trang / video qua yt-dlp."""
    import yt_dlp

    plat = platform_of(url)
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "playlistend": limit,
        "ignoreerrors": True,
        "socket_timeout": 20,
    }
    if cookiefile:
        opts["cookiefile"] = cookiefile

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not isinstance(info, dict):
        return []

    raw_entries = info.get("entries")
    entries = [e for e in raw_entries if isinstance(e, dict)] if raw_entries is not None else [info]
    out: list[dict[str, Any]] = []
    for e in entries:
        e_url = _entry_url(plat, e, url)
        vid = str(e.get("id") or "").strip()
        # Bo qua sub-playlist / tab kenh (vd YouTube /videos tab tra entry khong phai video)
        if e.get("_type") in ("playlist", "url_transparent") and not vid:
            continue
        title = str(e.get("title") or "").strip()
        dur = e.get("duration")
        out.append({
            "ref_id": _make_ref_id(plat, vid, e_url),
            "platform": plat,
            "id": vid,
            "title": title or e_url,
            "url": e_url,
            "duration": int(dur) if isinstance(dur, (int, float)) else 0,
        })
        if len(out) >= limit:
            break
    return out


def pick_next_candidate(
    urls: list[str],
    used_ids: list[str] | set[str],
    cursor: int = 0,
    limit: int = 10,
    cookie_fn: Callable[[], str | None] | None = None,
) -> tuple[dict[str, Any] | None, int]:
    """Chon 1 video chua tham khao theo vong tron qua danh sach URL nguon."""
    if not urls:
        return None, 0
    seen = set(used_ids or ())
    n = len(urls)
    cookiefile: str | None = None
    for offset in range(n):
        idx = (cursor + offset) % n
        src_url = urls[idx]
        cands: list[dict[str, Any]] = []
        try:
            cands = list_candidates(src_url, limit=limit, cookiefile=cookiefile)
        except Exception:
            cands = []
        if not cands and cookie_fn is not None and cookiefile is None:
            try:
                cookiefile = cookie_fn()
            except Exception:
                cookiefile = None
            if cookiefile:
                try:
                    cands = list_candidates(src_url, limit=limit, cookiefile=cookiefile)
                except Exception:
                    cands = []
        for cand in cands:
            if cand["ref_id"] not in seen:
                return cand, (idx + 1) % n
    return None, cursor % n


def clean_subtitles(raw_text: str, max_chars: int = 1500) -> str:
    """Chuyen file VTT/SRT thanh van ban thuan gon nhe."""
    lines: list[str] = []
    last = ""
    for raw in (raw_text or "").splitlines():
        s = VTT_TAG_RE.sub("", raw).strip()
        if not s or s.upper().startswith("WEBVTT") or s.startswith("Kind:") or s.startswith("Language:"):
            continue
        if s.isdigit() or VTT_TIME_RE.match(s) or "-->" in s:
            continue
        if s != last:
            lines.append(s)
            last = s
    joined = " ".join(lines)
    joined = re.sub(r"\s+", " ", joined).strip()
    return joined[:max_chars]


def fetch_reference_brief(
    candidate: dict[str, Any],
    work_dir: Path,
    cookiefile: str | None = None,
    download_sample: bool = True,
) -> dict[str, Any]:
    """Lay tieu de, mo ta, phu de (va tuy chon video mau gon) cua 1 video tham khao."""
    import yt_dlp

    work_dir.mkdir(parents=True, exist_ok=True)
    url = candidate["url"]
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", candidate.get("ref_id") or "ref")[:48]
    outtmpl = str(work_dir / f"{stem}.%(ext)s")

    meta_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": ["vi", "en", "zh-Hans", "zh"],
        "outtmpl": outtmpl,
        "socket_timeout": 25,
    }
    if cookiefile:
        meta_opts["cookiefile"] = cookiefile

    info: dict[str, Any] = {}
    try:
        with yt_dlp.YoutubeDL(meta_opts) as ydl:
            got = ydl.extract_info(url, download=True)
            if isinstance(got, dict):
                info = got
    except Exception:
        info = {}

    transcript = ""
    for sub in sorted(work_dir.glob(f"{stem}*.vtt")) + sorted(work_dir.glob(f"{stem}*.srt")):
        try:
            transcript = clean_subtitles(sub.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            transcript = ""
        if transcript:
            break

    sample_video: Path | None = None
    dur = info.get("duration") or candidate.get("duration") or 0
    if download_sample and (not dur or float(dur) <= 180):
        dl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "format": "mp4[filesize<45M]/best[ext=mp4][filesize<45M]/worst[ext=mp4]",
            "outtmpl": outtmpl,
            "socket_timeout": 30,
        }
        if cookiefile:
            dl_opts["cookiefile"] = cookiefile
        try:
            with yt_dlp.YoutubeDL(dl_opts) as ydl:
                ydl.download([url])
            for mp4 in sorted(work_dir.glob(f"{stem}*.mp4")):
                if mp4.is_file() and 0 < mp4.stat().st_size <= MAX_SAMPLE_BYTES:
                    sample_video = mp4
                    break
        except Exception:
            sample_video = None

    title = str(info.get("title") or candidate.get("title") or url).strip()
    desc = str(info.get("description") or "").strip()[:800]
    return {
        "ref_id": candidate["ref_id"],
        "platform": candidate.get("platform") or platform_of(url),
        "title": title,
        "url": url,
        "description": desc,
        "transcript": transcript,
        "sample_video": sample_video,
    }


def build_reference_prompt(
    profile: str,
    brief: dict[str, Any],
    topic: str,
    channels_label: str = "",
    character: dict[str, Any] | None = None,
    has_char_files: bool = False,
) -> str:
    """Tao prompt cho Muse tham khao video nguon de sang tao 1 video MOI voi nhan vat co dinh."""
    target_txt = f" cho {channels_label}" if channels_label else ""
    topic_txt = f" — chủ đề \"{topic}\"" if topic else ""
    parts = [
        f"[Nguồn tham khảo hằng ngày] Làm 1 video MỚI hôm nay{target_txt}{topic_txt}.",
        channel_plan.character_block(character, has_files=has_char_files).rstrip(),
        "",
        "Video tham khảo (CHỈ tham khảo ý tưởng, hook mở đầu, nhịp dẫn — TUYỆT ĐỐI KHÔNG copy hay reup video gốc):",
        f"- Nguồn ({brief.get('platform', 'web')}): {brief.get('url', '')}",
        f"- Tiêu đề gốc: {brief.get('title', '')}",
    ]
    if brief.get("description"):
        parts.append(f"- Mô tả gốc: {brief['description']}")
    if brief.get("transcript"):
        parts.append(f"- Nội dung / lời thoại gốc: {brief['transcript']}")
    if brief.get("sample_video"):
        parts.append("- Có đính kèm video mẫu để tham khảo nhịp dựng và bố cục (phải quay/tạo lại hoàn toàn mới theo nhân vật cố định của bạn).")

    parts += [
        "",
        "Yêu cầu thành phẩm:",
        "- 1 video MỚI hoàn chỉnh, video động thật (không ghép ảnh/slideshow), khung dọc 9:16 tối thiểu 1080x1920, dài 20–60 giây, CÓ TIẾNG và phụ đề rõ nét.",
        "- 0–3 giây đầu là HOOK gây tò mò (học cách mở bài của video tham khảo nhưng viết lời và hình ảnh mới theo nhân vật cố định của kênh).",
        "- Không logo / watermark; tự xem lại trước khi gửi.",
        "Xong gửi đúng 1 dòng: VIDEO: <tên file .mp4> - <link> (theo quy tắc gửi link đã lưu)."
        + (f" Bộ đăng bài (POSTKIT) ghi \"topic\": \"{topic}\" đúng nguyên văn." if topic else ""),
    ]
    return "\n".join(parts)
