# -*- coding: utf-8 -*-
"""Comprehensive automated tests for Analytics & Daily Channel Management Report."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from social_manager.analytics import (
    AnalyticsService,
    AnalyticsStore,
    diagnose_facebook_auth,
    load_analytics_config,
)
from social_manager.analytics_telegram import ANALYTICS_COMMANDS, register_analytics_handlers, split_html_message
from social_manager.content_strategy import ContentStrategyScheduler
from social_manager.storage import SocialStore


def _make_fake_bot():
    handlers = {}
    replies = []

    class FakeBot:
        def message_handler(self, commands=None, **_kw):
            def deco(fn):
                for c in (commands or []):
                    handlers[c] = fn
                return fn
            return deco

        def reply_to(self, m, text, **_kw):
            replies.append((m.text, text))

    return FakeBot(), handlers, replies


def _msg(text: str, user_id: int = 1):
    return SimpleNamespace(text=text, from_user=SimpleNamespace(id=user_id))


def test_import_safety_and_disabled_default():
    before_threads = threading.active_count()
    cfg = load_analytics_config()
    assert cfg["enabled"] is False
    assert cfg["timezone"] == "Asia/Ho_Chi_Minh"
    assert cfg["report_time"] == "20:00"
    assert threading.active_count() == before_threads


def test_db_migration_coexists_with_social_store_and_pr2(tmp_path: Path):
    db = tmp_path / "social_manager.db"
    SocialStore(db)
    ContentStrategyScheduler(db)
    s1 = AnalyticsStore(db)
    s2 = AnalyticsStore(db)  # idempotent repeat init
    assert s1.get_latest_daily_report() is None
    assert s2.get_latest_daily_report() is None


def test_historical_metric_persistence_and_window_separation(tmp_path: Path):
    db = tmp_path / "analytics.db"
    svc = AnalyticsService(db_path=db)
    snap = {
        "at": "2026-12-23T20:00:00+07:00",
        "profile": "Lieu Nhu Yen",
        "platforms": [
            {
                "platform": "youtube",
                "account": "dailyhomefit",
                "followers": 120,
                "views_28d": 5400,
                "watch_hours_28d": 42.5,
                "posts": [
                    {"id": "yt1", "title": "Squat form", "at": "2026-12-22T10:00", "views": 300, "likes": 20, "comments": 3},
                ],
            }
        ],
    }
    res = svc.ingest_snapshot(snap, video_categories={"yt1": "fitness"})
    assert res["metrics_saved"] == 2  # recent_posts + 28d kept separate
    assert res["videos_saved"] == 1
    recent = svc.store.list_platform_metrics(platform="youtube", metric_window="recent_posts")
    w28 = svc.store.list_platform_metrics(platform="youtube", metric_window="28d")
    assert len(recent) == 1 and recent[0]["total_views"] == 300
    assert len(w28) == 1 and w28[0]["total_views"] == 5400 and w28[0]["watch_hours"] == 42.5


def test_missing_metrics_stored_as_null_not_zero(tmp_path: Path):
    db = tmp_path / "analytics.db"
    svc = AnalyticsService(db_path=db)
    svc.ingest_snapshot({
        "at": "2026-12-23T20:00:00+07:00",
        "profile": "Lieu Nhu Yen",
        "platforms": [
            {
                "platform": "tiktok",
                "account": "lny",
                "followers": None,
                "posts": [{"id": "tt1", "title": "No shares", "views": None, "likes": 5, "comments": None}],
            }
        ],
    })
    m = svc.store.list_platform_metrics(platform="tiktok")[0]
    assert m["followers"] is None
    assert m["total_views"] is None
    assert m["comments"] is None
    assert m["shares"] is None
    assert m["likes"] == 5
    # Verify upsert never overwrites non-null historical views with None
    svc.store.upsert_video_performance(
        internal_video_id="v1", platform="tiktok", platform_video_id="tt2",
        views=100, last_collected_at="2026-12-22T20:00:00+07:00",
    )
    svc.store.upsert_video_performance(
        internal_video_id="v1", platform="tiktok", platform_video_id="tt2",
        views=None, last_collected_at="2026-12-23T20:00:00+07:00",
    )
    v = [x for x in svc.store.list_videos() if x["platform_video_id"] == "tt2"][0]
    assert v["views"] == 100


def test_facebook_auth_failure_diagnosis_and_platform_isolation(tmp_path: Path):
    d1 = diagnose_facebook_auth("RuntimeError: chua dang nhap Facebook / Business Suite")
    assert d1["status"] == "session_expired" and d1["requires_owner_action"] is True
    d2 = diagnose_facebook_auth("checkpoint", url="https://www.facebook.com/checkpoint/?next")
    assert d2["status"] == "checkpoint_required" and d2["severity"] == "Critical"
    d3 = diagnose_facebook_auth("khong doc duoc bang bai viet")
    assert d3["status"] == "blank_or_timeout"

    db = tmp_path / "analytics.db"
    svc = AnalyticsService(db_path=db)
    svc.ingest_snapshot({
        "at": "2026-12-23T20:00:00+07:00",
        "profile": "Lieu Nhu Yen",
        "platforms": [
            {"platform": "tiktok", "account": "lny", "followers": 50, "posts": [{"id": "t1", "views": 200, "likes": 15, "comments": 2}]},
            {"platform": "fanpage", "account": "123", "error": "RuntimeError: chua dang nhap Facebook / Business Suite"},
        ],
    })
    rep, created = svc.build_daily_report(report_date="2026-12-23", videos_published_today=1)
    assert created is True
    assert rep["overall_status"] == "Warning"
    assert rep["platform_status"]["tiktok"]["status"] == "ok"
    assert rep["platform_status"]["fanpage"]["status"] == "session_expired"
    assert any("Facebook / Business Suite" in x for x in rep["owner_attention"])
    for sec in ("1. Executive Summary", "2. Platform Performance", "3. Video Performance",
                "4. Community Management", "5. AI Insights", "6. AI Action Plan",
                "7. Operational Issues", "8. Owner Attention"):
        assert sec in rep["report_html"]


def test_duplicate_daily_report_prevention_and_versioning(tmp_path: Path):
    db = tmp_path / "analytics.db"
    svc = AnalyticsService(db_path=db)
    r1, c1 = svc.build_daily_report(report_date="2026-12-23")
    r2, c2 = svc.build_daily_report(report_date="2026-12-23")
    r3, c3 = svc.build_daily_report(report_date="2026-12-23", allow_new_version=True)
    assert c1 is True and r1["version"] == 1
    assert c2 is False and r2["id"] == r1["id"]
    assert c3 is True and r3["version"] == 2


def test_timezone_and_period_over_period_comparison(tmp_path: Path):
    db = tmp_path / "analytics.db"
    svc = AnalyticsService(db_path=db)
    # Previous 7d snapshot (UTC converted to VN inside compare_period)
    svc.store.record_platform_metric(
        profile="Lieu Nhu Yen", platform="tiktok", metric_window="recent_posts",
        collected_at="2026-12-13T13:00:00+00:00", followers=100, total_views=1000, engagement_rate=4.0, posts_count=5,
    )
    # Current 7d snapshot
    svc.store.record_platform_metric(
        profile="Lieu Nhu Yen", platform="tiktok", metric_window="recent_posts",
        collected_at="2026-12-22T13:00:00+00:00", followers=125, total_views=1600, engagement_rate=5.5, posts_count=6,
    )
    comp = svc.compare_period("tiktok", period="7d", now=datetime(2026, 12, 23, 13, 0, tzinfo=timezone.utc))
    assert comp["status"] == "ok"
    assert comp["followers"]["delta"] == 25.0
    assert comp["total_views"]["delta"] == 600.0
    # Missing comparison period returns insufficient_data
    empty = svc.compare_period("youtube", period="7d", now=datetime(2026, 12, 23, 13, 0, tzinfo=timezone.utc))
    assert empty["status"] == "insufficient_data"


def test_insights_facts_vs_hypotheses_and_action_tracking(tmp_path: Path):
    db = tmp_path / "analytics.db"
    svc = AnalyticsService(db_path=db, config={**load_analytics_config(), "min_sample_size": 5})
    for i in range(2):
        svc.store.upsert_video_performance(
            internal_video_id=f"lp{i}", platform="tiktok", platform_video_id=f"lp{i}",
            category="life_philosophy", views=300, last_collected_at="2026-12-23T19:00:00+07:00",
        )
        svc.store.upsert_video_performance(
            internal_video_id=f"fit{i}", platform="tiktok", platform_video_id=f"fit{i}",
            category="fitness", views=150, last_collected_at="2026-12-23T19:00:00+07:00",
        )
    insights = svc.generate_insights("2026-12-23")
    cat_ins = [x for x in insights if x["insight_type"] == "category_performance"][0]
    assert cat_ins["is_hypothesis"] is True  # small sample (<5) => labeled hypothesis
    assert cat_ins["confidence"] == "low"

    aid, created = svc.store.record_action(
        action_key="act:hook:2026-12-23", action_type="test_hook",
        description="Test 3s reflective opening hook", reason="Trailing category avg views",
        insight_id=cat_ins["id"], target_platform="tiktok",
    )
    aid2, created2 = svc.store.record_action(
        action_key="act:hook:2026-12-23", action_type="test_hook", description="dup",
    )
    assert created is True and created2 is False and aid == aid2
    updated = svc.store.update_action_status(aid, "executed", execution_result="queued for next run")
    assert updated["execution_status"] == "executed" and updated["executed_at"] != ""


def test_experiments_guard_against_insufficient_data(tmp_path: Path):
    db = tmp_path / "analytics.db"
    store = AnalyticsStore(db)
    eid, created = store.create_experiment(
        name="hook_style_v1",
        hypothesis="Question hooks lift 7d avg views",
        variable="opening_hook",
        baseline_metrics={"avg_views": 200},
        min_sample_size=5,
    )
    assert created is True
    early = store.evaluate_experiment(eid, test_metrics={"avg_views": 500}, sample_size=2)
    assert early["result"] == "insufficient_data" and early["status"] == "running"
    final = store.evaluate_experiment(eid, test_metrics={"avg_views": 260}, sample_size=6)
    assert final["result"] == "positive" and final["status"] == "completed"


def test_telegram_commands_and_restart_recovery(tmp_path: Path):
    db = tmp_path / "analytics.db"
    svc = AnalyticsService(db_path=db)
    svc.ingest_snapshot({
        "at": "2026-12-23T20:00:00+07:00",
        "profile": "Lieu Nhu Yen",
        "platforms": [{"platform": "tiktok", "account": "lny", "followers": 80, "posts": [{"id": "t1", "views": 400, "likes": 30, "comments": 4}]}],
    })
    svc.build_daily_report(report_date="2026-12-23")
    svc.store.record_action(action_key="a1", action_type="collect_analytics", description="Run daily collection", execution_status="executed")

    # Simulate restart by instantiating fresh AnalyticsService on the same DB
    restarted_svc = AnalyticsService(db_path=db)
    sched = ContentStrategyScheduler(db_path=db)
    bot, handlers, replies = _make_fake_bot()
    register_analytics_handlers(bot, restarted_svc, is_admin_fn=lambda u: u.id == 1, strategy_scheduler=sched, profile_name="Lieu Nhu Yen")

    expected_cmds = {c for c, _ in ANALYTICS_COMMANDS}
    assert expected_cmds.issubset(set(handlers.keys()))

    # Non-admin blocked
    handlers["daily_report"](_msg("/daily_report", user_id=999))
    assert "Only administrators" in replies[-1][1]

    handlers["daily_report"](_msg("/daily_report"))
    assert "DAILY CHANNEL MANAGEMENT REPORT" in replies[-1][1]

    handlers["analytics"](_msg("/analytics tiktok"))
    assert "TIKTOK" in replies[-1][1]

    handlers["insights"](_msg("/insights"))
    assert len(replies[-1][1]) > 0

    handlers["ai_actions"](_msg("/ai_actions"))
    assert "collect_analytics" in replies[-1][1]

    handlers["action_history"](_msg("/action_history"))
    assert "Run daily collection" in replies[-1][1]

    handlers["strategy_status"](_msg("/strategy_status"))
    assert "disabled" in replies[-1][1]


def test_m1_reingest_idempotent_and_dedup_migration(tmp_path: Path):
    import json
    import sqlite3

    db = tmp_path / "m1.db"
    stats_dir = tmp_path / "social_data" / "stats"
    stats_dir.mkdir(parents=True)
    snap = {
        "at": "2026-12-23T20:00:00+07:00",
        "profile": "Lieu Nhu Yen",
        "platforms": [
            {"platform": "tiktok", "account": "lny", "followers": 100, "posts": [{"id": "t1", "views": 250, "likes": 10, "comments": 2}]}
        ],
    }
    (stats_dir / "lny.jsonl").write_text(json.dumps(snap) + "\n", encoding="utf-8")

    svc = AnalyticsService(db_path=db, social_data_dir=tmp_path / "social_data")
    svc.ingest_stats_dir()
    svc.ingest_stats_dir()  # repeat ingestion must NOT duplicate
    rows = svc.store.list_platform_metrics(platform="tiktok", metric_window="recent_posts")
    assert len(rows) == 1

    # Different observation timestamp remains distinct
    snap2 = {**snap, "at": "2026-12-24T20:00:00+07:00"}
    svc.ingest_snapshot(snap2)
    assert len(svc.store.list_platform_metrics(platform="tiktok", metric_window="recent_posts")) == 2

    # Legacy DB with pre-existing duplicate rows migrates safely and archives extras
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        """CREATE TABLE platform_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile TEXT NOT NULL, platform TEXT NOT NULL, account_id TEXT NOT NULL DEFAULT '',
            account_name TEXT NOT NULL DEFAULT '', metric_window TEXT NOT NULL, collected_at TEXT NOT NULL,
            collection_status TEXT NOT NULL DEFAULT 'ok', source TEXT NOT NULL DEFAULT 'stats_py_jsonl',
            followers INTEGER, total_views INTEGER, likes INTEGER, comments INTEGER, shares INTEGER,
            watch_hours REAL, engagement_rate REAL, posts_count INTEGER, error_message TEXT NOT NULL DEFAULT '',
            raw_meta_json TEXT NOT NULL DEFAULT '{}'
        )"""
    )
    for fv in (90, 95):
        conn.execute(
            "INSERT INTO platform_metrics(profile, platform, account_id, metric_window, collected_at, source, followers) VALUES('p','tiktok','a','recent_posts','2026-12-20T20:00','stats_py_jsonl',?)",
            (fv,),
        )
    conn.commit()
    conn.close()

    migrated = AnalyticsStore(legacy_db)
    kept = migrated.list_platform_metrics(platform="tiktok", metric_window="recent_posts")
    assert len(kept) == 1 and kept[0]["followers"] == 95
    conn = sqlite3.connect(str(legacy_db))
    archived = conn.execute("SELECT COUNT(*) FROM platform_metrics_duplicates_archive").fetchone()[0]
    conn.close()
    assert archived == 1


def test_m2_tiktok_lifetime_never_contaminates_recent_posts(tmp_path: Path):
    db = tmp_path / "m2.db"
    svc = AnalyticsService(db_path=db)
    svc.ingest_snapshot({
        "at": "2026-12-23T20:00:00+07:00",
        "profile": "Lieu Nhu Yen",
        "platforms": [
            {
                "platform": "tiktok",
                "account": "lny",
                "followers": 80,
                "total_likes": 9999,
                "posts": [{"id": "t1", "views": 100, "likes": None, "comments": 1}],
            }
        ],
    })
    recent = svc.store.list_platform_metrics(platform="tiktok", metric_window="recent_posts")
    lifetime = svc.store.list_platform_metrics(platform="tiktok", metric_window="lifetime")
    assert len(recent) == 1 and recent[0]["likes"] is None
    assert len(lifetime) == 1 and lifetime[0]["likes"] == 9999


def test_m3_and_l1_checkpoint_precedence_blank_and_critical_severity(tmp_path: Path):
    # Checkpoint takes precedence even if URL contains 'login' or has_c_user=False
    d_cp = diagnose_facebook_auth(
        "chua dang nhap",
        url="https://www.facebook.com/login/?next=https://www.facebook.com/checkpoint/",
        has_c_user=False,
    )
    assert d_cp["status"] == "checkpoint_required" and d_cp["severity"] == "Critical"
    d_blank = diagnose_facebook_auth("", url="https://business.facebook.com/latest/home", body_text="")
    assert d_blank["status"] == "blank_or_timeout"

    db = tmp_path / "l1.db"
    svc = AnalyticsService(db_path=db)
    svc.ingest_snapshot({
        "at": "2026-12-23T20:00:00+07:00",
        "profile": "Lieu Nhu Yen",
        "platforms": [
            {"platform": "fanpage", "account": "123", "error": "Facebook checkpoint: xac minh tai khoan"},
            {"platform": "tiktok", "account": "lny", "followers": 50, "posts": [{"id": "t1", "views": 120, "likes": 10, "comments": 1}]},
        ],
    })
    rep, _ = svc.build_daily_report(report_date="2026-12-23")
    assert rep["overall_status"] == "Critical"
    assert any(i["severity"] == "Critical" and "no_retry" in i["recovery_status"] for i in rep["unresolved_issues"])
    assert any("Do NOT retry" in x for x in rep["owner_attention"])


def test_m4_split_html_message_preserves_tags_entities_and_unicode():
    body = "<b>" + ("Tiếng Việt &amp; fitness " * 120) + "</b>\n" + ("<code>item &lt;1&gt;</code>\n" * 60)
    chunks = split_html_message(body, limit=500)
    assert len(chunks) > 1
    for c in chunks:
        assert len(c) <= 500
        assert c.count("<b>") == c.count("</b>")
        assert c.count("<code>") == c.count("</code>")
        # Must not end with an unclosed tag or broken entity
        assert not c.rstrip().endswith("&am") and not c.rstrip().endswith("<b")


def test_m5_action_state_transitions_and_evidence(tmp_path: Path):
    import pytest

    db = tmp_path / "m5.db"
    store = AnalyticsStore(db)
    aid, _ = store.record_action(action_key="act:1", action_type="test_hook", description="Try question hook")

    # Cannot jump directly planned -> verified or verify without evidence
    with pytest.raises(ValueError):
        store.update_action_status(aid, "verified", execution_result="evidence")
    with pytest.raises(ValueError):
        store.update_action_status(aid, "verified", execution_result="")

    store.update_action_status(aid, "executed", execution_result="applied to next job")
    # Cannot move executed -> planned
    with pytest.raises(ValueError):
        store.update_action_status(aid, "planned")
    # Cannot verify without evidence
    with pytest.raises(ValueError):
        store.update_action_status(aid, "verified", execution_result="   ")

    verified = store.update_action_status(aid, "verified", execution_result="avg_views +18% over n=6")
    assert verified["execution_status"] == "verified"
    # Terminal state cannot be overwritten
    with pytest.raises(ValueError):
        store.update_action_status(aid, "failed", error_info="late failure")


def test_l2_partial_post_counts_recorded_and_shown_in_report(tmp_path: Path):
    import json

    db = tmp_path / "l2.db"
    svc = AnalyticsService(db_path=db)
    svc.ingest_snapshot({
        "at": "2026-12-23T20:00:00+07:00",
        "profile": "Lieu Nhu Yen",
        "platforms": [
            {
                "platform": "youtube",
                "account": "dhf",
                "followers": 30,
                "posts": [
                    {"id": "y1", "views": 100, "likes": 10, "comments": 1},
                    {"id": "y2", "views": None, "likes": None, "comments": 0},
                ],
            }
        ],
    })
    m = svc.store.list_platform_metrics(platform="youtube", metric_window="recent_posts")[0]
    meta = json.loads(m["raw_meta_json"])
    assert meta["partial"] is True
    assert meta["total_posts"] == 2 and meta["views_count"] == 1 and meta["likes_count"] == 1
    rep, _ = svc.build_daily_report(report_date="2026-12-23")
    assert "partial: 1/2 views" in rep["report_html"]
