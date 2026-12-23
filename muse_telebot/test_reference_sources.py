# -*- coding: utf-8 -*-
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import reference_sources as rs


def test_extract_urls_and_platform():
    txt = "Them https://www.youtube.com/@FitLab, https://www.tiktok.com/@abc123) va https://www.facebook.com/DailyHomeFit/."
    urls = rs.extract_urls(txt)
    assert urls == [
        "https://www.youtube.com/@FitLab",
        "https://www.tiktok.com/@abc123",
        "https://www.facebook.com/DailyHomeFit/",
    ]
    assert [rs.platform_of(u) for u in urls] == ["youtube", "tiktok", "facebook"]


def test_pick_next_candidate_round_robin_skips_used(monkeypatch):
    data = {
        "https://yt/1": [
            {"ref_id": "youtube:a1", "platform": "youtube", "id": "a1", "title": "A1", "url": "u1", "duration": 30},
            {"ref_id": "youtube:a2", "platform": "youtube", "id": "a2", "title": "A2", "url": "u2", "duration": 40},
        ],
        "https://tt/2": [
            {"ref_id": "tiktok:b1", "platform": "tiktok", "id": "b1", "title": "B1", "url": "u3", "duration": 25},
        ],
    }
    monkeypatch.setattr(rs, "list_candidates", lambda url, limit=10, cookiefile=None: data.get(url, []))

    c1, cur1 = rs.pick_next_candidate(["https://yt/1", "https://tt/2"], ["youtube:a1"], cursor=0)
    assert c1 and c1["ref_id"] == "youtube:a2" and cur1 == 1

    c2, cur2 = rs.pick_next_candidate(["https://yt/1", "https://tt/2"], ["youtube:a1", "youtube:a2"], cursor=cur1)
    assert c2 and c2["ref_id"] == "tiktok:b1" and cur2 == 0

    c3, _ = rs.pick_next_candidate(["https://yt/1", "https://tt/2"], ["youtube:a1", "youtube:a2", "tiktok:b1"], cursor=cur2)
    assert c3 is None


def test_clean_subtitles_and_build_prompt():
    vtt = "WEBVTT\nKind: captions\n\n00:00:00.000 --> 00:00:02.000\n<c>Xin chao</c>\n\n00:00:02.000 --> 00:00:04.000\nXin chao\nTap squat ngay!\n"
    assert rs.clean_subtitles(vtt) == "Xin chao Tap squat ngay!"

    prompt = rs.build_reference_prompt(
        "Lieu Nhu Yen",
        {
            "platform": "youtube",
            "url": "https://www.youtube.com/watch?v=xyz",
            "title": "5 Phut Squat Tai Nha",
            "description": "Bai tap don gian",
            "transcript": "Xin chao Tap squat ngay!",
            "sample_video": Path("sample.mp4"),
        },
        topic="Daily Home Fit",
        channels_label="FB Daily Home Fit, TikTok @dong.nguyen648",
        character={"description": "Nu 24t ao xanh navy"},
        has_char_files=True,
    )
    assert "NHÂN VẬT CỐ ĐỊNH" in prompt
    assert "Nu 24t ao xanh navy" in prompt
    assert "KHÔNG copy hay reup" in prompt
    assert '"topic": "Daily Home Fit"' in prompt
    assert "5 Phut Squat Tai Nha" in prompt
