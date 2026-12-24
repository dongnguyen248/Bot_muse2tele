# -*- coding: utf-8 -*-
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stats_report as sr


def test_slug_detection_flags_tiktok_and_youtube_without_events():
    assert sr._looks_like_slug("quiet-discipline-builds-lasting-freedom") is True
    assert sr._looks_like_slug("quiet-discipline-builds-lasting-f…") is True
    assert sr._looks_like_slug("20-Second Wall Push-Up Workout") is False
    assert sr._looks_like_slug("Low-impact cardio with zero jumping") is False

    now = datetime(2026, 12, 24, 7, 15)
    for plat in ("tiktok", "youtube"):
        notes = []
        pl = {
            "platform": plat,
            "account": "acct",
            "url": "https://example.com",
            "followers": 5,
            "posts": [
                {"id": "1", "title": "quiet-discipline-builds-lasting-freedom", "at": "2026-12-24T06:50", "views": 10, "comments": 0}
            ],
        }
        txt, _, _ = sr.platform_block(pl, None, now, notes)
        assert "⚠️mất caption" in txt
        assert any("mất caption/tiêu đề" in n for n in notes)


def test_duplicate_title_warning_and_date_only_zero_view_suppression():
    now = datetime(2026, 12, 24, 7, 15)
    notes = []
    pl = {
        "platform": "youtube",
        "account": "Fitnesstrainer-u9o",
        "url": "https://youtube.com/@Fitnesstrainer-u9o",
        "followers": 5,
        "posts": [
            {"id": "1", "title": "quiet-discipline-builds-lasting-freedom", "at": "2026-12-24", "views": 0, "comments": 0},
            {"id": "2", "title": "quiet-discipline-builds-lasting-freedom", "at": "2026-12-24", "views": 14, "comments": 0},
            {"id": "3", "title": "20-Second Wall Push-Up Workout", "at": "2026-12-21T10:01", "views": 64, "comments": 0},
        ],
    }
    txt, _, _ = sr.platform_block(pl, None, now, notes)
    assert any("🔁" in n and "đăng trùng tiêu đề" in n for n in notes)
    # Date-only '2026-12-24' should NOT trigger false '> 6 giờ vẫn 0 view' warning
    assert not any("🧊" in n for n in notes)
    assert "⚠️mất caption" in txt


def test_exact_timestamp_older_than_6h_with_zero_views_still_warns():
    now = datetime(2026, 12, 24, 15, 0)
    notes = []
    pl = {
        "platform": "youtube",
        "account": "Fitnesstrainer-u9o",
        "url": "https://youtube.com/@Fitnesstrainer-u9o",
        "followers": 5,
        "posts": [
            {"id": "1", "title": "20-Second Standing Core Workout", "at": "2026-12-24T07:00", "views": 0, "comments": 0},
        ],
    }
    sr.platform_block(pl, None, now, notes)
    assert any("🧊" in n and "1/1" in n for n in notes)
