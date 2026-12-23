# -*- coding: utf-8 -*-
"""PR6 tests — Unified AI Channel Manager, Publishing Manager & Source Deduplication."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from social_manager.channel_manager_telegram import register_channel_manager_handlers
from social_manager.publishing_manager import (
    PLATFORM_ADAPTER_INFO,
    PublishingManager,
    build_legacy_command,
)
from social_manager.source_manager import (
    SourceManager,
    extract_platform_content_id,
    normalize_url,
    validate_safe_url,
)
from social_manager.unified_orchestrator import UnifiedChannelManager


# ---------------- Source Management & Deduplication ----------------

def test_youtube_url_variants_deduplicate_to_one_record(tmp_path: Path):
    sm = SourceManager(tmp_path / "pr6.db")
    urls = [
        "https://www.youtube.com/watch?v=VIDEO123ABC&utm_source=tg&si=xyz",
        "https://youtu.be/VIDEO123ABC?t=10",
        "https://www.youtube.com/shorts/VIDEO123ABC?feature=share",
        "https://www.youtube.com/embed/VIDEO123ABC#player",
    ]
    r0 = sm.add_source(urls[0], title="Morning mobility")
    assert r0["ok"] is True and r0["created"] is True
    for u in urls[1:]:
        r = sm.add_source(u)
        assert r["ok"] is True and r["created"] is False
        assert r["source"]["id"] == r0["source"]["id"]
        assert "same_platform_content_id" in r["reason"]
    assert sm.stats()["total"] == 1


def test_tiktok_and_facebook_variants_deduplicate(tmp_path: Path):
    sm = SourceManager(tmp_path / "pr6.db")
    tt1 = sm.add_source("https://www.tiktok.com/@creator/video/7400123456789012345?_r=1&utm_medium=share")
    tt2 = sm.add_source("https://m.tiktok.com/video/7400123456789012345/")
    assert tt1["created"] is True and tt2["created"] is False
    assert tt1["source"]["id"] == tt2["source"]["id"]

    fb1 = sm.add_source("https://www.facebook.com/watch/?v=123456789012&fbclid=abc")
    fb2 = sm.add_source("https://www.facebook.com/reel/123456789012/")
    assert fb1["created"] is True and fb2["created"] is False
    assert fb1["source"]["id"] == fb2["source"]["id"]


def test_ssrf_and_invalid_url_protection(tmp_path: Path):
    bad_urls = [
        "",
        "ftp://example.com/video.mp4",
        "file:///etc/passwd",
        "http://localhost:8090/api/v1/health",
        "http://127.0.0.1/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://192.168.1.5/router",
        "https://user:pass@example.com/video",
        "not-a-url",
    ]
    sm = SourceManager(tmp_path / "pr6.db")
    for u in bad_urls:
        ok, why = validate_safe_url(u)
        assert ok is False and why != ""
        res = sm.add_source(u)
        assert res["ok"] is False and res["created"] is False
    assert sm.stats()["total"] == 0


def test_concurrent_source_submissions_create_one_record(tmp_path: Path):
    sm = SourceManager(tmp_path / "pr6.db")
    barrier = threading.Barrier(4)
    results = []
    lock = threading.Lock()

    def worker(i: int):
        barrier.wait()
        u = f"https://youtu.be/CONCUR12345?utm_campaign=c{i}"
        r = sm.add_source(u)
        with lock:
            results.append(r)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert sum(1 for r in results if r["created"] is True) == 1
    assert sm.stats()["total"] == 1


def test_source_usage_tracking_and_soft_delete(tmp_path: Path):
    sm = SourceManager(tmp_path / "pr6.db")
    s1 = sm.add_source("https://www.youtube.com/watch?v=FIRST123456", title="First")["source"]
    s2 = sm.add_source("https://www.youtube.com/watch?v=SECND123456", title="Second")["source"]

    _, u1 = sm.record_usage(s1["id"], "job:2026-12-23", "content:1")
    _, u_dup = sm.record_usage(s1["id"], "job:2026-12-23", "content:1")
    assert u1 is True and u_dup is False

    # Least-used active source should be s2 now
    picked = sm.pick_next_source()
    assert picked["id"] == s2["id"]

    # Soft delete keeps usage history intact
    deact = sm.deactivate_source(s1["id"])
    assert deact["source_status"] == "inactive"
    assert len(sm.list_sources()) == 1
    assert len(sm.list_usage(source_id=s1["id"])) == 1


# ---------------- Publishing Manager & Adapter Compatibility ----------------

def test_publishing_manager_adapters_partial_failure_and_uncertain(tmp_path: Path):
    assert PLATFORM_ADAPTER_INFO["fanpage"]["script"] == "social_post/fanpage_post.py"
    assert PLATFORM_ADAPTER_INFO["tiktok"]["script"] == "social_post/tiktok_post.py"
    assert PLATFORM_ADAPTER_INFO["youtube"]["script"] == "social_post/youtube_post.py"
    assert "tiktok_post.py" in build_legacy_command("tiktok", profile="P", video_path="/v/a.mp4", caption="Hi")
    assert "youtube_post.py" in build_legacy_command("youtube", profile="P", video_path="/v/a.mp4", expect_channel="@ch")
    assert "fanpage_post.py" in build_legacy_command("fanpage", profile="P", video_path="/v/plan.json")

    pm = PublishingManager(tmp_path / "pr6.db")

    def fake_exec(job):
        if job["platform"] == "fanpage":
            return {"ok": True, "url": "https://fb.com/post/1"}
        if job["platform"] == "tiktok":
            return {"ok": False, "status": "failed", "error": "rate_limit"}
        raise TimeoutError("network dropped mid-upload")

    res = pm.publish_content("cnt:1", ["fanpage", "tiktok", "youtube"], fake_exec, profile="Lieu Nhu Yen", video_path="/v/1.mp4")
    assert res["fanpage"]["status"] == "published" and res["fanpage"]["published_url"] == "https://fb.com/post/1"
    assert res["tiktok"]["status"] == "failed"
    assert res["youtube"]["status"] == "uncertain"

    # Re-running never duplicates published or uncertain
    calls = []
    res2 = pm.publish_content("cnt:1", ["fanpage", "tiktok", "youtube"], lambda j: (calls.append(j["platform"]), {"ok": True})[1])
    assert calls == []
    assert res2["fanpage"]["skipped"] is True and res2["youtube"]["skipped"] is True

    # Explicit retry allowed ONLY for confirmed `failed`
    assert pm.retry_failed_job("pub:cnt:1:youtube") is None
    assert pm.retry_failed_job("pub:cnt:1:fanpage") is None
    retried = pm.retry_failed_job("pub:cnt:1:tiktok")
    assert retried["status"] == "pending"


# ---------------- Unified Orchestrator & Telegram /nguon* ----------------

def test_unified_orchestrator_ownership_guard_and_end_to_end(tmp_path: Path):
    db = tmp_path / "pr6.db"
    cfg = {
        "enabled": True,
        "max_concurrent_jobs": 1,
        "stale_running_seconds": 3600,
        "max_attempts": 3,
        "retry_backoff_seconds": 0,
        "max_qa_attempts": 2,
        "rotation_start_date": "2026-12-23",
        "rotation": ["life_philosophy", "fitness"],
        "daily_window_hours": [0, 24],
        "platforms": ["fanpage", "tiktok", "youtube"],
        "categories": {
            "life_philosophy": {"enabled": True, "topic_label": "Life Philosophy", "seed_themes": ["Quiet discipline"]},
            "fitness": {"enabled": True, "topic_label": "Daily Home Fit", "seed_themes": ["Wall push-ups"]},
        },
    }
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path, strategy_config=cfg)
    assert um.get_owner() == "legacy"
    blocked = um.run_daily_cycle("Lieu Nhu Yen", now=datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc))
    assert blocked["status"] == "blocked_legacy_owner" and blocked["ran"] is False

    um.sources.add_source("https://www.youtube.com/watch?v=REF12345678", title="Calm hook reference")
    um.set_owner("channel_manager", actor="owner")
    out = um.run_daily_cycle(
        "Lieu Nhu Yen",
        now=datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc),
        character_block="Fixed character X",
        dispatch_fn=lambda _j: True,
        qa_fn=lambda _p: (True, "ok"),
        video_path="/v/out.mp4",
        publish_fn=lambda j: {"ok": True, "url": f"https://example.com/{j['platform']}/1"},
    )
    assert out["ran"] is True
    assert out["source_used"]["title"] == "Calm hook reference"
    assert all(out["publish_results"][p]["status"] == "published" for p in ("fanpage", "tiktok", "youtube"))
    summary = um.dashboard_summary("Lieu Nhu Yen")
    assert summary["orchestrator_owner"] == "channel_manager"
    assert summary["source_stats"]["total_usages"] == 1


def test_telegram_nguon_commands_dedup_and_auth(tmp_path: Path):
    db = tmp_path / "tg.db"
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path)
    handlers = {}
    replies = []

    class FakeBot:
        def message_handler(self, commands=None, **_kw):
            def deco(fn):
                for c in (commands or []):
                    handlers[c] = fn
                return fn
            return deco

        def callback_query_handler(self, **_kw):
            return lambda fn: fn

        def reply_to(self, m, text, **_kw):
            replies.append(text)

    types_mod = SimpleNamespace(
        InlineKeyboardMarkup=lambda: SimpleNamespace(row=lambda *a: None),
        InlineKeyboardButton=lambda text, callback_data="": (text, callback_data),
    )
    regs = register_channel_manager_handlers(
        FakeBot(),
        orch=um.social,
        strategy=um.strategy,
        analytics=um.analytics,
        is_admin_fn=lambda u: u.id == 1,
        types_mod=types_mod,
        profile_name="Lieu Nhu Yen",
        source_manager=um.sources,
    )
    assert len(regs) == len(set(regs))
    for cmd in ("nguon", "nguon_list", "nguon_check", "nguon_stats", "nguon_delete"):
        assert cmd in handlers

    handlers["nguon"](SimpleNamespace(text="/nguon https://youtu.be/ABC123456", from_user=SimpleNamespace(id=999)))
    assert "Chỉ admin" in replies[-1]

    handlers["nguon"](SimpleNamespace(text="/nguon https://youtu.be/ABC123456", from_user=SimpleNamespace(id=1)))
    assert "SUCCESS: Reference source added." in replies[-1]

    handlers["nguon"](SimpleNamespace(text="/nguon https://www.youtube.com/watch?v=ABC123456&utm_source=x", from_user=SimpleNamespace(id=1)))
    assert "WARNING: Source already exists." in replies[-1]

    handlers["nguon_check"](SimpleNamespace(text="/nguon_check https://www.youtube.com/shorts/ABC123456", from_user=SimpleNamespace(id=1)))
    assert "WARNING: Source already exists." in replies[-1]

    handlers["nguon_stats"](SimpleNamespace(text="/nguon_stats", from_user=SimpleNamespace(id=1)))
    assert "active=1" in replies[-1]

    handlers["nguon_delete"](SimpleNamespace(text="/nguon_delete 1", from_user=SimpleNamespace(id=1)))
    assert "tạm ngưng" in replies[-1]
