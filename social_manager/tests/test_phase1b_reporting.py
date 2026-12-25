# -*- coding: utf-8 -*-
"""
Phase 1B-3 — Isolated unit & Phase 0 backup tests for daily report publication
metrics and read-only /health shadow warnings.

NEVER touches production DB.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from social_manager.analytics import AnalyticsService
from social_manager.channel_manager_telegram import collect_shadow_health_warnings

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
PHASE0_BACKUP_DIR = Path(
    os.environ.get(
        "PHASE0_BACKUP_DIR",
        r"C:\Users\dacdo\.gemini\antigravity\brain\ea826ea5-2e89-4cc5-a8bf-20b735300415\scratch\phase0_backup",
    )
)
VALID_SHA_A = "a" * 64
VALID_SHA_B = "b" * 64


def _make_db(tmp_path: Path, rows: list[tuple]) -> Path:
    db = tmp_path / "test_social_manager.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """
        CREATE TABLE publishing_jobs (
            publishing_job_id TEXT PRIMARY KEY,
            content_id TEXT NOT NULL,
            platform TEXT NOT NULL,
            profile TEXT NOT NULL DEFAULT '',
            video_path TEXT NOT NULL DEFAULT '',
            media_sha256 TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            published_url TEXT NOT NULL DEFAULT '',
            published_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.executemany(
        """
        INSERT INTO publishing_jobs(
            publishing_job_id, content_id, platform, profile,
            video_path, media_sha256, status, published_url, published_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()
    conn.close()
    return db


def _svc(tmp_path: Path, db_path: Path) -> AnalyticsService:
    return AnalyticsService(db_path=db_path, social_data_dir=tmp_path)


def test_phase0_backup_real_counts(tmp_path: Path) -> None:
    src = PHASE0_BACKUP_DIR / "social_manager.db"
    if not src.is_file():
        pytest.skip("Phase 0 backup snapshot not present in scratch dir")
    db = tmp_path / "phase0_copy.db"
    shutil.copy2(src, db)
    svc = _svc(tmp_path, db)

    m23 = svc.compute_publication_metrics("2026-12-23", db_path=db)
    assert m23["status"] == "ok"
    assert m23["source_coverage"] == "publishing_jobs_only"
    assert m23["covers_legacy_or_external_paths"] is False
    assert m23["platform_posts_published"] == 0
    assert m23["unique_profile_platform_media"] == 0
    assert m23["unique_videos_published"] == 0
    assert m23["confirmed_unique_videos"] == 0
    assert m23["inferred_video_groups"] == 0
    assert m23["duplicate_publication_records"] == 0

    m24 = svc.compute_publication_metrics("2026-12-24", db_path=db)
    assert m24["status"] == "ok"
    assert m24["source_coverage"] == "publishing_jobs_only"
    assert m24["covers_legacy_or_external_paths"] is False
    assert m24["platform_posts_published"] == 6
    assert m24["unique_profile_platform_media"] == 3
    assert m24["unique_videos_published"] == 1
    assert m24["confirmed_unique_videos"] == 1
    assert m24["inferred_video_groups"] == 0
    assert m24["duplicate_publication_records"] == 3
    assert m24["published_url_recorded_count"] == 2
    assert m24["publisher_reported_count"] == 4
    assert len(m24["multiple_published_urls_per_media"]) == 1
    assert set(m24["multiple_published_urls_per_media"][0]["urls"]) == {
        "https://youtu.be/zJCd7Bol_LQ",
        "https://youtu.be/S8z066xLmCI",
    }


def test_zero_publication_records_returns_zero_not_none(tmp_path: Path) -> None:
    db = _make_db(tmp_path, [
        ("j1", "c1", "tiktok", "P1", "v1.mp4", VALID_SHA_A, "failed", "", "2026-12-23T10:00:00+07:00"),
        ("j2", "c2", "youtube", "P1", "v2.mp4", VALID_SHA_B, "pending", "", "2026-12-23T10:00:00+07:00"),
    ])
    m = _svc(tmp_path, db).compute_publication_metrics("2026-12-23", db_path=db)
    assert m["status"] == "ok"
    assert m["platform_posts_published"] == 0
    assert m["unique_videos_published"] == 0
    assert m["duplicate_publication_records"] == 0


def test_same_sha_different_content_id_and_different_urls(tmp_path: Path) -> None:
    db = _make_db(tmp_path, [
        ("j1", "review_9", "youtube", "Lieu Nhu Yen", "vid.mp4", VALID_SHA_A, "published", "https://youtu.be/one", "2026-12-24T08:51:01+07:00"),
        ("j2", "daily_24", "youtube", "Lieu Nhu Yen", "vid.mp4", VALID_SHA_A, "published", "https://youtu.be/two", "2026-12-24T09:13:12+07:00"),
    ])
    m = _svc(tmp_path, db).compute_publication_metrics("2026-12-24", db_path=db)
    assert m["platform_posts_published"] == 2
    assert m["unique_profile_platform_media"] == 1
    assert m["unique_videos_published"] == 1
    assert m["duplicate_publication_records"] == 1
    assert len(m["multiple_published_urls_per_media"]) == 1


def test_missing_published_url_labeled_publisher_reported(tmp_path: Path) -> None:
    db = _make_db(tmp_path, [
        ("j1", "c1", "tiktok", "P1", "v.mp4", VALID_SHA_A, "published", "", "2026-12-24T12:00:00+07:00"),
        ("j2", "c1", "youtube", "P1", "v.mp4", VALID_SHA_A, "published", "https://youtu.be/abc", "2026-12-24T12:01:00+07:00"),
    ])
    m = _svc(tmp_path, db).compute_publication_metrics("2026-12-24", db_path=db)
    assert m["published_url_recorded_count"] == 1
    assert m["publisher_reported_count"] == 1
    assert "independently_verified_count" not in m
    assert "duplicate_external_urls" not in m


def test_naive_explicit_and_midnight_boundary_timestamps(tmp_path: Path) -> None:
    db = _make_db(tmp_path, [
        # Naive VN time on 2026-12-24
        ("j1", "c1", "tiktok", "P1", "v1.mp4", VALID_SHA_A, "published", "", "2026-12-24T00:00:00"),
        # 2026-12-23T17:00:00Z == 2026-12-24T00:00:00+07:00 (belongs to 2026-12-24!)
        ("j2", "c2", "youtube", "P1", "v2.mp4", VALID_SHA_B, "published", "https://youtu.be/x", "2026-12-23T17:00:00Z"),
        # 2026-12-23T16:59:59Z == 2026-12-23T23:59:59+07:00 (belongs to 2026-12-23!)
        ("j3", "c3", "fanpage", "P1", "v3.mp4", "c" * 64, "published", "", "2026-12-23T16:59:59Z"),
        # Explicit +07:00 on 2026-12-24 23:59:59
        ("j4", "c4", "fanpage", "P1", "v4.mp4", "d" * 64, "published", "", "2026-12-24T23:59:59+07:00"),
    ])
    svc = _svc(tmp_path, db)
    m23 = svc.compute_publication_metrics("2026-12-23", db_path=db)
    m24 = svc.compute_publication_metrics("2026-12-24", db_path=db)
    assert m23["platform_posts_published"] == 1
    assert m24["platform_posts_published"] == 3


def test_db_query_failure_returns_none(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.db"
    m = _svc(tmp_path, missing).compute_publication_metrics("2026-12-24", db_path=missing)
    assert m["status"] == "unavailable"
    assert m["platform_posts_published"] is None
    assert m["unique_videos_published"] is None
    assert m["duplicate_publication_records"] is None

    # DB without publishing_jobs table
    empty_db = tmp_path / "empty.db"
    sqlite3.connect(str(empty_db)).close()
    m2 = _svc(tmp_path, empty_db).compute_publication_metrics("2026-12-24", db_path=empty_db)
    assert m2["status"] == "unavailable"
    assert m2["platform_posts_published"] is None


def test_invalid_or_empty_media_sha256_marks_partial(tmp_path: Path) -> None:
    db = _make_db(tmp_path, [
        ("j1", "c1", "tiktok", "P1", "clip.mp4", "", "published", "", "2026-12-24T10:00:00+07:00"),
        ("j2", "c2", "tiktok", "P1", "clip2.mp4", "not-a-sha", "published", "", "2026-12-24T10:05:00+07:00"),
        ("j3", "c3", "tiktok", "P1", "valid.mp4", VALID_SHA_A, "published", "", "2026-12-24T10:10:00+07:00"),
    ])
    m = _svc(tmp_path, db).compute_publication_metrics("2026-12-24", db_path=db)
    assert m["status"] == "ok"
    assert m["partial_data"] is True
    assert m["invalid_or_missing_sha_rows"] == 2
    assert m["platform_posts_published"] == 3
    assert m["confirmed_unique_videos"] == 1
    assert m["inferred_video_groups"] == 2
    assert m["unique_videos_published"] == 1


def test_source_coverage_metadata_explicit_on_error(tmp_path: Path) -> None:
    missing = tmp_path / "nope.db"
    m = _svc(tmp_path, missing).compute_publication_metrics("2026-12-24", db_path=missing)
    assert m["status"] == "unavailable"
    assert m["source_coverage"] == "publishing_jobs_only"
    assert m["covers_legacy_or_external_paths"] is False
    assert m["confirmed_unique_videos"] is None
    assert m["inferred_video_groups"] is None


def test_daily_report_renders_new_metrics_without_mutating_jobs(tmp_path: Path) -> None:
    src = PHASE0_BACKUP_DIR / "social_manager.db"
    if not src.is_file():
        pytest.skip("Phase 0 backup snapshot not present in scratch dir")
    db = tmp_path / "phase0_report_copy.db"
    shutil.copy2(src, db)
    svc = _svc(tmp_path, db)
    rep, _created = svc.build_daily_report(
        report_date="2026-12-24",
        now=datetime(2026, 12, 24, 20, 0, 0, tzinfo=VN_TZ),
        allow_new_version=True,
    )
    assert "scope=publishing_jobs_only" in rep["report_html"]
    assert "posts=6" in rep["report_html"]
    assert "unique_combo=3" in rep["report_html"]
    assert "confirmed_videos=1" in rep["report_html"]
    assert "inferred_groups=0" in rep["report_html"]
    assert "duplicates=3" in rep["report_html"]
    assert "url_recorded=2" in rep["report_html"]
    assert "publisher_reported=4" in rep["report_html"]

    # Confirm publishing_jobs count unchanged (13)
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    cnt = con.execute("SELECT COUNT(*) FROM publishing_jobs").fetchone()[0]
    con.close()
    assert cnt == 13


def test_shadow_health_warnings_against_phase0_backup(tmp_path: Path) -> None:
    src_db = PHASE0_BACKUP_DIR / "social_manager.db"
    src_pm = PHASE0_BACKUP_DIR / "legacy" / "social_post" / "data" / "post_map.json"
    src_bs = PHASE0_BACKUP_DIR / "legacy" / "muse_telebot" / "muse_telebot_state.json"
    if not (src_db.is_file() and src_pm.is_file() and src_bs.is_file()):
        pytest.skip("Phase 0 backup snapshot not present in scratch dir")

    db = tmp_path / "phase0_health.db"
    shutil.copy2(src_db, db)
    warnings = collect_shadow_health_warnings(
        db_path=db,
        post_map_path=src_pm,
        bot_state_path=src_bs,
        configured_profiles=["Lieu Nhu Yen", "dacdong.na", "dacdong.hcm", "dtaolaixe"],
        online_profiles={"Lieu Nhu Yen", "dacdong.hcm", "dtaolaixe"},
        now=datetime(2026, 12, 25, 11, 20, 0, tzinfo=VN_TZ),
    )
    codes = {w["code"] for w in warnings}
    assert "a1_topic_channel_mismatch" in codes
    assert "nguon_split_brain" in codes
    assert "profile_health:exhausted" in codes
    assert "profile_health:profile_offline" in codes
    assert "profile_health:unknown" in codes

    for w in warnings:
        assert w.get("observed_at")
        assert "last_checked_at" in w
        assert w.get("data_freshness") in ("fresh", "stale", "unknown")
        assert w.get("source_of_evidence")


def _make_quota_db(tmp_path: Path, quota_rows: list[tuple[str, str, str]]) -> Path:
    db = tmp_path / "quota_test.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """
        CREATE TABLE muse_quota_monitor_state (
            profile TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT '',
            evidence TEXT NOT NULL DEFAULT '',
            last_checked_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.executemany(
        "INSERT INTO muse_quota_monitor_state(profile, status, evidence, last_checked_at) VALUES (?, ?, ?, ?)",
        quota_rows,
    )
    conn.commit()
    conn.close()
    return db


def test_w1_confirmed_available_fresh_no_warning(tmp_path: Path) -> None:
    db = _make_quota_db(tmp_path, [("P1", "CONFIRMED_AVAILABLE", "ok", "2026-12-25T10:00:00+07:00")])
    warnings = collect_shadow_health_warnings(
        db_path=db,
        post_map_path=tmp_path / "missing_pm.json",
        bot_state_path=tmp_path / "missing_bs.json",
        configured_profiles=["P1"],
        online_profiles={"P1"},
        now=datetime(2026, 12, 25, 12, 0, 0, tzinfo=VN_TZ),
    )
    assert warnings == []


def test_w1_confirmed_available_stale_emits_warning(tmp_path: Path) -> None:
    db = _make_quota_db(tmp_path, [("P1", "CONFIRMED_AVAILABLE", "ok", "2026-12-23T09:00:00+07:00")])
    warnings = collect_shadow_health_warnings(
        db_path=db,
        post_map_path=tmp_path / "missing_pm.json",
        bot_state_path=tmp_path / "missing_bs.json",
        configured_profiles=["P1"],
        online_profiles={"P1"},
        now=datetime(2026, 12, 25, 12, 0, 0, tzinfo=VN_TZ),
    )
    assert len(warnings) == 1
    w = warnings[0]
    assert w["code"] == "profile_health:confirmed_available_stale"
    assert w["severity"] == "warning"
    assert w["browser_status"] == "online"
    assert w["quota_status"] == "confirmed_available"
    assert w["quota_data_freshness"] == "stale"
    assert w["quota_last_checked_at"] == "2026-12-23T09:00:00+07:00"
    assert "NOT currently confirmed" in w["message"]


def test_w1_exhausted_fresh_and_stale(tmp_path: Path) -> None:
    db = _make_quota_db(tmp_path, [
        ("P_FRESH", "EXHAUSTED", "limit", "2026-12-25T10:00:00+07:00"),
        ("P_STALE", "EXHAUSTED", "limit", "2026-12-22T10:00:00+07:00"),
    ])
    warnings = collect_shadow_health_warnings(
        db_path=db,
        post_map_path=tmp_path / "missing_pm.json",
        bot_state_path=tmp_path / "missing_bs.json",
        configured_profiles=["P_FRESH", "P_STALE"],
        online_profiles={"P_FRESH", "P_STALE"},
        now=datetime(2026, 12, 25, 12, 0, 0, tzinfo=VN_TZ),
    )
    by_prof = {w["profile"]: w for w in warnings}
    assert by_prof["P_FRESH"]["quota_status"] == "exhausted"
    assert by_prof["P_FRESH"]["quota_data_freshness"] == "fresh"
    assert by_prof["P_FRESH"]["quota_last_checked_at"] == "2026-12-25T10:00:00+07:00"
    assert by_prof["P_STALE"]["quota_status"] == "exhausted"
    assert by_prof["P_STALE"]["quota_data_freshness"] == "stale"
    assert by_prof["P_STALE"]["quota_last_checked_at"] == "2026-12-22T10:00:00+07:00"


def test_w2a_browser_offline_preserves_quota_unknown_and_exhausted(tmp_path: Path) -> None:
    db = _make_quota_db(tmp_path, [
        ("P_UNK", "AVAILABLE_UNVERIFIED", "banner_absent", "2026-12-25T11:00:00+07:00"),
        ("P_EXH", "EXHAUSTED", "limit", "2026-12-25T11:00:00+07:00"),
    ])
    warnings = collect_shadow_health_warnings(
        db_path=db,
        post_map_path=tmp_path / "missing_pm.json",
        bot_state_path=tmp_path / "missing_bs.json",
        configured_profiles=["P_UNK", "P_EXH"],
        online_profiles=set(),  # both offline
        now=datetime(2026, 12, 25, 12, 0, 0, tzinfo=VN_TZ),
    )
    by_prof = {w["profile"]: w for w in warnings}
    assert by_prof["P_UNK"]["browser_status"] == "offline"
    assert by_prof["P_UNK"]["quota_status"] == "unknown"
    assert by_prof["P_UNK"]["classification"] == "profile_offline"
    assert by_prof["P_EXH"]["browser_status"] == "offline"
    assert by_prof["P_EXH"]["quota_status"] == "exhausted"
    assert by_prof["P_EXH"]["classification"] == "profile_offline"


def test_w2_online_profiles_none_reports_browser_unknown(tmp_path: Path) -> None:
    db = _make_quota_db(tmp_path, [("P1", "EXHAUSTED", "limit", "2026-12-25T10:00:00+07:00")])
    warnings = collect_shadow_health_warnings(
        db_path=db,
        post_map_path=tmp_path / "missing_pm.json",
        bot_state_path=tmp_path / "missing_bs.json",
        configured_profiles=["P1"],
        online_profiles=None,
        now=datetime(2026, 12, 25, 12, 0, 0, tzinfo=VN_TZ),
    )
    assert len(warnings) == 1
    assert warnings[0]["browser_status"] == "unknown"
    assert warnings[0]["quota_status"] == "exhausted"


def test_w2_health_survives_shadow_collector_exception(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import types
    import social_manager.channel_manager_telegram as cmt
    from social_manager.content_strategy import ContentStrategyScheduler
    from social_manager.orchestrator import SocialOrchestrator

    db = tmp_path / "health_exc.db"
    orch = SocialOrchestrator(db_path=db, social_data_dir=tmp_path)
    strat = ContentStrategyScheduler(db_path=db, config={"enabled": False})
    ana = AnalyticsService(db_path=db, social_data_dir=tmp_path)

    handlers: dict[str, object] = {}
    replies: list[str] = []

    class FakeBot:
        def message_handler(self, commands=None):
            def deco(fn):
                for c in (commands or []):
                    handlers[c] = fn
                return fn
            return deco

        def reply_to(self, m, text, **kwargs):
            replies.append(str(text))

        def send_message(self, chat_id, text, **kwargs):
            replies.append(str(text))

    def boom(**kwargs):
        raise RuntimeError("simulated shadow collector failure")

    monkeypatch.setattr(cmt, "collect_shadow_health_warnings", boom)

    cmt.register_channel_manager_handlers(
        FakeBot(),
        orch=orch,
        strategy=strat,
        analytics=ana,
        is_admin_fn=lambda m: True,
        types_mod=types.SimpleNamespace(),
        config={"muse_profiles": ["P1"]},
        include_social_base=False,
    )
    msg = types.SimpleNamespace(
        text="/health",
        from_user=types.SimpleNamespace(id=1),
        chat=types.SimpleNamespace(id=1),
    )
    handlers["health"](msg)
    joined = "\n".join(replies)
    assert "Health: OK" in joined
    assert "shadow_observability_status=unavailable" in joined
    assert "RuntimeError" in joined


def test_w1_browser_unknown_quota_confirmed_fresh_emits_warning(tmp_path: Path) -> None:
    db = _make_quota_db(tmp_path, [("P1", "CONFIRMED_AVAILABLE", "ok", "2026-12-25T10:00:00+07:00")])
    warnings = collect_shadow_health_warnings(
        db_path=db,
        post_map_path=tmp_path / "missing_pm.json",
        bot_state_path=tmp_path / "missing_bs.json",
        configured_profiles=["P1"],
        online_profiles=None,
        now=datetime(2026, 12, 25, 12, 0, 0, tzinfo=VN_TZ),
    )
    assert len(warnings) == 1
    w = warnings[0]
    assert w["code"] == "profile_health:browser_unknown"
    assert w["browser_status"] == "unknown"
    assert w["quota_status"] == "confirmed_available"
    assert w["quota_data_freshness"] == "fresh"


def test_w1_browser_offline_quota_confirmed_fresh_emits_offline_warning(tmp_path: Path) -> None:
    db = _make_quota_db(tmp_path, [("P1", "CONFIRMED_AVAILABLE", "ok", "2026-12-25T10:00:00+07:00")])
    warnings = collect_shadow_health_warnings(
        db_path=db,
        post_map_path=tmp_path / "missing_pm.json",
        bot_state_path=tmp_path / "missing_bs.json",
        configured_profiles=["P1"],
        online_profiles=set(),
        now=datetime(2026, 12, 25, 12, 0, 0, tzinfo=VN_TZ),
    )
    assert len(warnings) == 1
    w = warnings[0]
    assert w["code"] == "profile_health:profile_offline"
    assert w["severity"] == "warning"
    assert w["browser_status"] == "offline"
    assert w["quota_status"] == "confirmed_available"
    assert w["quota_data_freshness"] == "fresh"


def test_w2_online_profiles_fn_callback_variants(tmp_path: Path) -> None:
    import types
    import social_manager.channel_manager_telegram as cmt
    from social_manager.content_strategy import ContentStrategyScheduler
    from social_manager.orchestrator import SocialOrchestrator

    def run_health(online_cb):
        db = tmp_path / "cb.db"
        if not db.exists():
            c = sqlite3.connect(str(db))
            c.execute(
                "CREATE TABLE muse_quota_monitor_state ("
                "profile TEXT PRIMARY KEY, status TEXT, evidence TEXT, last_checked_at TEXT)"
            )
            c.execute(
                "INSERT INTO muse_quota_monitor_state VALUES (?, ?, ?, ?)",
                ("P1", "CONFIRMED_AVAILABLE", "ok", datetime.now(VN_TZ).isoformat(timespec="seconds")),
            )
            c.commit()
            c.close()
        orch = SocialOrchestrator(db_path=db, social_data_dir=tmp_path)
        strat = ContentStrategyScheduler(db_path=db, config={"enabled": False})
        ana = AnalyticsService(db_path=db, social_data_dir=tmp_path)
        handlers: dict[str, object] = {}
        replies: list[str] = []

        class FakeBot:
            def message_handler(self, commands=None):
                def deco(fn):
                    for cmd in (commands or []):
                        handlers[cmd] = fn
                    return fn
                return deco

            def reply_to(self, m, text, **kwargs):
                replies.append(str(text))

            def send_message(self, chat_id, text, **kwargs):
                replies.append(str(text))

        cmt.register_channel_manager_handlers(
            FakeBot(),
            orch=orch,
            strategy=strat,
            analytics=ana,
            is_admin_fn=lambda m: True,
            types_mod=types.SimpleNamespace(),
            config={"muse_profiles": ["P1"]},
            online_profiles_fn=online_cb,
            include_social_base=False,
        )
        msg = types.SimpleNamespace(text="/health", from_user=types.SimpleNamespace(id=1), chat=types.SimpleNamespace(id=1))
        handlers["health"](msg)
        return "\n".join(replies)

    # 1. Callback returns known online set {"P1"} -> no browser_unknown warning for P1
    out_online = run_health(lambda: {"P1"})
    assert "Health: OK" in out_online
    assert "profile_health:browser_unknown" not in out_online

    # 2. Callback returns None -> browser_unknown emitted
    out_none = run_health(lambda: None)
    assert "Health: OK" in out_none
    assert "profile_health:browser_unknown" in out_none

    # 3. Callback raises -> /health survives with shadow_observability_status=unavailable
    def raise_cb():
        raise ValueError("snapshot unavailable")

    out_err = run_health(raise_cb)
    assert "Health: OK" in out_err
    assert "shadow_observability_status=unavailable" in out_err
    assert "ValueError" in out_err


def test_daily_report_executive_summary_single_label_and_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = PHASE0_BACKUP_DIR / "social_manager.db"
    if not src.is_file():
        pytest.skip("Phase 0 backup snapshot not present in scratch dir")
    db = tmp_path / "phase0_fmt_copy.db"
    shutil.copy2(src, db)
    svc = _svc(tmp_path, db)

    rep, _ = svc.build_daily_report(
        report_date="2026-12-24",
        now=datetime(2026, 12, 24, 20, 0, 0, tzinfo=VN_TZ),
        allow_new_version=True,
    )
    html_out = rep["report_html"]
    assert html_out.count("Videos published today:") == 1
    assert html_out.count("Publication details:") == 1
    assert "• Videos published today: 1\n• Publication details: scope=publishing_jobs_only," in html_out

    # Query failure still renders unavailable cleanly without Publication details line
    def fail_metrics(*args, **kwargs):
        return {
            "status": "unavailable",
            "source": "publishing_jobs",
            "source_coverage": "publishing_jobs_only",
            "covers_legacy_or_external_paths": False,
            "platform_posts_published": None,
            "unique_profile_platform_media": None,
            "unique_videos_published": None,
            "confirmed_unique_videos": None,
            "inferred_video_groups": None,
            "duplicate_publication_records": None,
            "published_url_recorded_count": None,
            "publisher_reported_count": None,
            "multiple_published_urls_per_media": [],
            "partial_data": True,
            "unparseable_timestamp_rows": 0,
            "invalid_or_missing_sha_rows": 0,
            "error": "query_error:simulated",
        }

    monkeypatch.setattr(svc, "compute_publication_metrics", fail_metrics)
    rep_err, _ = svc.build_daily_report(
        report_date="2026-12-24",
        now=datetime(2026, 12, 24, 20, 5, 0, tzinfo=VN_TZ),
        allow_new_version=True,
    )
    err_html = rep_err["report_html"]
    assert err_html.count("Videos published today:") == 1
    assert "Publication details:" not in err_html
    assert "• Videos published today: N/A" in err_html
