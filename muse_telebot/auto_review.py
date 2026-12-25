# -*- coding: utf-8 -*-
"""
Tu duyet dang theo chu de / tag (2026-11-21): chu duyet 1 lan theo chu de (nut "Duyet + tu duyet chu de nay" tren the
duyet) -> video sau cung chu de / tag tu duyet neu DIEM BOT dat nguong; duoi nguong van gui the duyet tay kem ly do.

Quy tac (state chung "auto_rules" {ma: rule}):
  {"id": "A1", "profile": "Muse2" | "*", "label": "Long Tâm", "match": ["long-tam", "long-tam-*", "#longtam"],
   "exclude": ["*-review"], "min": 8, "on": true, "at": ..., "count": 0, "last": ...}
Mau (match / exclude), so tren CHU DE cua bo dang bai (post_kit "topic", chuan hoa topic_key) va HASHTAG:
  "long-tam"        dung chu de do
  "long-tam*"       chu de bat dau bang long-tam (mo rong: "*" bat ky, "?" 1 ky tu)
  "*"               moi video cua profile do (ke ca video khong ghi chu de)
  "#longtam"        video co hashtag nay (khong phan biet hoa thuong / dau)
Mo rong = them mau / dung "*"; thu hep = bo mau, them mau loai tru (exclude), nang diem nguong.

Diem bot (0-10) do tren may (ffmpeg, khong gui video di dau): loi nang (khong tieng, khong hinh, khung trong den /
trang, trung file / ten video da duyet) -> 0; tru diem: ngan, do phan giai thap, fps thap, tieng nho, it hashtag.
2026-11-27 theo quy chuan video q3 cua chu (video_standard.py): duoi 20 giay, canh ngan duoi 1080 px, video ngang deu
bi tru diem; quy tac moi mac dinh 10/10 (Muse da tu cham truoc khi nop) -> video lech chuan ve the duyet tay.
"""

import fnmatch
import re
import unicodedata

DEFAULT_MIN = 10  # 2026-11-27: chu nang len 10/10 (truoc 8)
SCORE_MAX = 10


def topic_key(raw) -> str:
    """'Long Tâm 3D!' -> 'long-tam-3d' (giong post_routes.topic_key)."""
    flat = unicodedata.normalize("NFKD", str(raw or "").replace("đ", "d").replace("Đ", "D"))
    flat = "".join(c for c in flat if not unicodedata.combining(c)).lower()
    return "-".join(re.findall(r"[a-z0-9]+", flat))


def tag_key(raw) -> str:
    """'#LongTâm' -> 'longtam'."""
    return topic_key(str(raw or "").lstrip("#")).replace("-", "")


def norm_pattern(raw) -> str:
    """Chuan hoa 1 mau nguoi go: giu '#' dau (hashtag) va '*' / '?' (mo rong)."""
    raw = str(raw or "").strip()
    if not raw:
        return ""
    if raw.startswith("#"):
        key = tag_key(raw)
        return "#" + key if key else ""
    parts = re.split(r"([*?])", raw)
    out = "".join(p if p in ("*", "?") else topic_key(p) for p in parts)
    out = re.sub(r"-*([*?])-*", r"\1", out)  # "long tam *" -> "long-tam*"
    return out.strip("-")


def _hit(pattern, topic, tags) -> bool:
    if not pattern:
        return False
    if pattern.startswith("#"):
        return pattern[1:] in tags
    if pattern == "*":  # moi video cua profile, ke ca bo dang bai khong ghi chu de
        return True
    return bool(topic) and fnmatch.fnmatchcase(topic, pattern)


def matches(rule, profile, topic, hashtags=()) -> bool:
    """Video (profile nguon, chu de bo dang bai, hashtag) thuoc quy tac?"""
    if not rule.get("on", True):
        return False
    if rule.get("profile", "*") not in ("*", profile):
        return False
    t = topic_key(topic)
    tags = {tag_key(h) for h in hashtags or [] if tag_key(h)}
    if not any(_hit(p, t, tags) for p in rule.get("match") or []):
        return False
    return not any(_hit(p, t, tags) for p in rule.get("exclude") or [])


def find_rule(rules, profile, topic, hashtags=()):
    """Quy tac khop (uu tien quy tac rieng cua profile, roi mau cu the hon = it '*' hon). Khong co -> None."""
    hits = [r for r in (rules or {}).values() if matches(r, profile, topic, hashtags)]
    if not hits:
        return None

    def rank(r):
        stars = min((p.count("*") for p in r.get("match") or [] if _hit(p, topic_key(topic),
                                                                          {tag_key(h) for h in hashtags or []})),
                    default=9)
        return (r.get("profile") == "*", stars, -int(r.get("min") or DEFAULT_MIN))
    return sorted(hits, key=rank)[0]


def new_rule(rules, profile, label, patterns, min_score=DEFAULT_MIN, now=0.0):
    """Them quy tac moi vao rules (dict), tra quy tac. Ma A<n> tang dan."""
    n = max([int(k[1:]) for k in rules if re.fullmatch(r"A\d+", k)] or [0]) + 1
    rid = f"A{n}"
    rules[rid] = {"id": rid, "profile": profile or "*", "label": str(label or "")[:60],
                  "match": [p for p in dict.fromkeys(norm_pattern(x) for x in patterns) if p], "exclude": [],
                  "min": clamp_min(min_score), "on": True, "at": now, "count": 0}
    return rules[rid]


def clamp_min(value):
    try:
        v = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return DEFAULT_MIN
    v = max(0.0, min(float(SCORE_MAX), v))
    return int(v) if v == int(v) else v


def edit_rule(rule, action, args):
    """Sua quy tac theo lenh /tuduyet <ma> <action> <args>. Tra cau bao (chu) hoac raise ValueError."""
    pats = [norm_pattern(a) for a in args]
    pats = [p for p in pats if p]
    if action in ("them", "rong", "add"):
        if not pats:
            raise ValueError("Thiếu mẫu chủ đề / #tag để thêm.")
        rule["match"] = list(dict.fromkeys((rule.get("match") or []) + pats))
        rule["exclude"] = [x for x in rule.get("exclude") or [] if x not in pats]
        return f"Mở rộng: thêm {', '.join(pats)}"
    if action in ("bo", "xoamau", "del"):
        if not pats:
            raise ValueError("Thiếu mẫu cần bỏ.")
        left = [x for x in rule.get("match") or [] if x not in pats]
        if not left:
            raise ValueError("Quy tắc phải còn ít nhất 1 mẫu (muốn dừng hẳn thì dùng tat / xoa).")
        rule["match"] = left
        return f"Thu hẹp: bỏ {', '.join(pats)}"
    if action in ("tru", "loai", "exclude"):
        if not pats:
            raise ValueError("Thiếu mẫu loại trừ.")
        rule["exclude"] = list(dict.fromkeys((rule.get("exclude") or []) + pats))
        return f"Thu hẹp: loại trừ {', '.join(pats)}"
    if action in ("botru", "unexclude"):
        rule["exclude"] = [x for x in rule.get("exclude") or [] if x not in pats]
        return f"Bỏ loại trừ {', '.join(pats)}"
    if action in ("diem", "nguong", "min"):
        if not args:
            raise ValueError("Thiếu điểm ngưỡng (0-10).")
        rule["min"] = clamp_min(args[0])
        return f"Ngưỡng điểm: {rule['min']}/10"
    if action in ("profile", "nguon"):
        if not args:
            raise ValueError("Thiếu tên profile (hoặc * cho mọi profile).")
        rule["profile"] = args[0]
        return f"Áp dụng cho: {'mọi profile' if args[0] == '*' else args[0]}"
    if action in ("ten", "label"):
        rule["label"] = " ".join(args)[:60]
        return f"Đổi tên: {rule['label']}"
    if action in ("tat", "off"):
        rule["on"] = False
        return "Tạm tắt"
    if action in ("bat", "on"):
        rule["on"] = True
        return "Bật lại"
    raise ValueError(f"Không hiểu thao tác \"{action}\".")


def rule_text(rule) -> str:
    """1 dong mo ta quy tac (chu tron)."""
    bits = [f"{rule['id']}{'' if rule.get('on', True) else ' (TẮT)'}: {rule.get('label') or rule['match'][0]}",
            f"profile {rule.get('profile') or '*'}",
            "khớp " + ", ".join(rule.get("match") or []),
            f"điểm ≥ {rule.get('min', DEFAULT_MIN)}"]
    if rule.get("exclude"):
        bits.append("trừ " + ", ".join(rule["exclude"]))
    if rule.get("count"):
        bits.append(f"đã tự duyệt {rule['count']}")
    return " · ".join(bits)


# ---------- diem bot ----------

MIN_SECONDS = 20         # quy chuan q3: video ngan hon: -2 (duoi 10 giay: -3)
MIN_SHORT_SIDE = 1080    # quy chuan q3: canh ngan duoi 1080 px: -2 (duoi 720: -3, duoi 480: -4)
MIN_FPS = 20
QUIET_DB = -35.0         # am luong trung binh nho hon: -1
MIN_HASHTAGS = 3


def score(info, blanks, sound, kit, duplicate=""):
    """Diem bot tu so do (info = video_sample.probe, blanks = blank_spans, sound = has_sound). Tra (diem, [ly do])."""
    if not info:
        return 0, ["bot không đo được video (thiếu ffmpeg / file lỗi)"]
    reasons, minus = [], 0.0
    if duplicate:
        return 0, [duplicate]
    if not info.get("width"):
        return 0, ["file không có hình"]
    if not sound:
        return 0, ["video không có tiếng"]
    if blanks:
        return 0, ["có khung trống đen / trắng"]
    dur = info.get("duration") or 0
    if dur and dur < MIN_SECONDS:
        minus += 3 if dur < 10 else 2
        reasons.append(f"ngắn ({dur:.0f} giây, chuẩn tối thiểu {MIN_SECONDS} giây)")
    side = min(info.get("width") or 0, info.get("height") or 0)
    if side and side < 480:
        minus += 4
        reasons.append(f"độ phân giải thấp ({info['width']}x{info['height']})")
    elif side and side < 720:
        minus += 3
        reasons.append(f"độ phân giải dưới 720p ({info['width']}x{info['height']})")
    elif side and side < MIN_SHORT_SIDE:
        minus += 2
        reasons.append(f"độ phân giải dưới 1080p ({info['width']}x{info['height']})")
    if (info.get("width") or 0) > (info.get("height") or 0):
        minus += 2
        reasons.append(f"video ngang ({info['width']}x{info['height']}), chuẩn là dọc 9:16")
    if info.get("fps") and info["fps"] < MIN_FPS:
        minus += 1
        reasons.append(f"fps thấp ({info['fps']:g})")
    if info.get("mean_db") is not None and info["mean_db"] < QUIET_DB:
        minus += 1
        reasons.append(f"tiếng nhỏ ({info['mean_db']:.0f} dB)")
    if len((kit or {}).get("hashtags") or []) < MIN_HASHTAGS:
        minus += 1
        reasons.append("ít hashtag")
    if not (kit or {}).get("topic"):
        minus += 1
        reasons.append("bộ đăng bài không ghi chủ đề")
    value = max(0.0, SCORE_MAX - minus)
    return (int(value) if value == int(value) else value), reasons


# ---------- bao Muse / theo doi quy tac ----------

def rules_signature(rules) -> str:
    """Dau van tay cac quy tac (bo so dem / moc thoi gian): doi -> co nguoi sua quy tac (FoxProfile, sua tay file)."""
    keep = ("id", "profile", "match", "exclude", "min", "on")
    rows = sorted(((r.get("id") or ""), repr([r.get(k) for k in keep])) for r in rules or [] if isinstance(r, dict))
    return "|".join(f"{i}={v}" for i, v in rows)


def wait_note(name, rid, topic="", rule=None, score_value=None, reasons=()) -> str:
    """Tin bot nhan Muse khi video KHONG tu duyet ma vao the duyet tay (2026-11-29: Muse1 bao 'da gui' trong khi 6
    video Tieu Pham nam cho chu duyet ca ngay vi diem 8 < nguong 10 -- Muse khong he biet)."""
    head = (f"[Bot báo trạng thái] Video \"{name}\"" + (f" (chủ đề «{topic}»)" if topic else "")
            + f" đã vào hàng đợi nhưng CHƯA ĐĂNG: đang chờ chủ duyệt tay thẻ #{rid} trên Telegram.")
    if rule and score_value is not None:
        why = "; ".join(reasons) or "không rõ"
        body = (f" Điểm bot {score_value}/10, thấp hơn ngưỡng tự duyệt {rule.get('min', DEFAULT_MIN)}/10 của quy tắc "
                f"{rule.get('id')}: {why}. Video sau cùng chủ đề hãy khắc phục các điểm này để được tự đăng.")
    else:
        body = (" Chủ đề này chưa có quy tắc tự duyệt nên video nào cũng phải chờ chủ duyệt tay.")
    return (head + body + " Khi được hỏi về video này hãy báo đúng là đang chờ chủ duyệt (chủ duyệt xong AutoPost mới "
            "đăng theo lịch), đừng báo là đã đăng. Không cần làm lại hay gửi lại video này trừ khi chủ yêu cầu; chỉ "
            "cần trả lời ngắn là đã nhận.")


def check_route_policy(topic: str, destinations: dict | None, channel_topics: dict | None) -> dict:
    """
    Phase 2.1: Fail-closed route-to-topic policy check for legacy A1 & manual review cards.
    Delegates to shared social_manager.publishing_guard.PublishingPolicyGuard.
    """
    from social_manager.publishing_guard import PublishingPolicyGuard

    return PublishingPolicyGuard.validate(
        content_category=str(topic or ""),
        destination=destinations,
        channel_topic_mapping=channel_topics,
    )
