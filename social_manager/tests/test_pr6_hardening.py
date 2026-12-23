# -*- coding: utf-8 -*-
"""PR6 Hardening regression tests covering PR6-H1, H2, M1, M2, M3, and L2."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from social_manager.channel_manager_telegram import register_channel_manager_handlers
from social_manager.publishing_manager import (
    FoxProfileSubprocessExecutor,
    PublishingManager,
    build_fanpage_plan,
    build_legacy_command,
    write_fanpage_plan,
)
from social_manager.source_manager import (
    SourceManager,
    is_short_url,
    safe_resolve_canonical_url,
    validate_safe_url,
)
from social_manager.unified_orchestrator import UnifiedChannelManager, read_orchestrator_owner

SOCIAL_POST_DIR = Path(__file__).resolve().parent.parent.parent / "social_post"
if str(SOCIAL_POST_DIR) not in sys.path:
    sys.path.insert(0, str(SOCIAL_POST_DIR))
import auto_post  # noqa: E402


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

        def callback_query_handler(self, **_kw):
            return lambda fn: fn

        def reply_to(self, _m, text, **_kw):
            replies.append(text)

    types_mod = SimpleNamespace(
        InlineKeyboardMarkup=lambda: SimpleNamespace(row=lambda *a: None),
        InlineKeyboardButton=lambda text, callback_data="": (text, callback_data),
    )
    return FakeBot(), handlers, replies, types_mod


# ---------------- PR6-H1: Shared single-orchestrator ownership ----------------

def test_h1_shared_ownership_blocks_both_sides_and_active_jobs(tmp_path: Path):
    db = tmp_path / "h1.db"
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path)

    # Default: legacy owns it
    assert um.get_owner() == "legacy"
    assert auto_post._legacy_owns_scheduler(db) is True
    assert um.run_daily_cycle("Lieu Nhu Yen")["status"] == "blocked_legacy_owner"

    # Active publishing job blocks ownership transfer
    job, _ = um.publisher.ensure_job("cnt:active", "fanpage", profile="Lieu Nhu Yen")
    with um.publisher._immediate_tx() as conn:
        conn.execute("UPDATE publishing_jobs SET status='publishing' WHERE publishing_job_id=?", (job["publishing_job_id"],))
    with pytest.raises(ValueError, match="active_publishing_jobs_present"):
        um.set_owner("channel_manager", actor="owner")

    # Finish job -> transfer succeeds and persists across restart
    with um.publisher._immediate_tx() as conn:
        conn.execute("UPDATE publishing_jobs SET status='published' WHERE publishing_job_id=?", (job["publishing_job_id"],))
    um.set_owner("channel_manager", actor="owner")
    assert read_orchestrator_owner(db) == "channel_manager"
    assert auto_post._legacy_owns_scheduler(db) is False

    # Corrupt DB fails closed for BOTH schedulers
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"NOT A SQLITE DATABASE")
    assert read_orchestrator_owner(corrupt) == "error"
    assert auto_post._legacy_owns_scheduler(corrupt) is False


# ---------------- PR6-H2: Concrete publishing adapter executor ----------------

def test_h2_fanpage_plan_cli_args_and_subprocess_executor(tmp_path: Path):
    plan = build_fanpage_plan(page="Daily Home Fit", video_file="/v/a.mp4", video_caption="Hi")
    plan_file = write_fanpage_plan(plan, tmp_path / "plan.json")
    assert json.loads(plan_file.read_text(encoding="utf-8"))[0]["page"] == "Daily Home Fit"

    # Raw MP4 rejected for fanpage --plan
    with pytest.raises(ValueError, match="fanpage_jobs JSON"):
        build_legacy_command("fanpage", profile="Lieu Nhu Yen", video_path="/v/a.mp4")

    fb_cmd = build_legacy_command("fanpage", profile="Lieu Nhu Yen", plan_path=str(plan_file), only_pages=["Daily Home Fit"], no_post=True)
    assert fb_cmd[:5] == ["fanpage_post.py", "--profile", "Lieu Nhu Yen", "--plan", str(plan_file)]
    assert "--no-post" in fb_cmd

    tt_cmd = build_legacy_command("tiktok", profile="Lieu Nhu Yen", video_path="/v/a.mp4", expect_account="lny", caption_file="/v/c.txt")
    assert "--expect-account" in tt_cmd and "--caption-file" in tt_cmd

    yt_cmd = build_legacy_command("youtube", profile="Lieu Nhu Yen", video_path="/v/a.mp4", expect_channel="dhf", title="T", thumbs=["a.jpg", "b.jpg"], caption_file="/v/c.txt")
    assert "--expect-channel" in yt_cmd and "--title" in yt_cmd and "--thumbs" in yt_cmd and "--caption-file" in yt_cmd

    # Executor: success + net_slot release
    events = []

    def ok_run(argv, **kw):
        assert kw["shell"] is False
        events.append(("run", argv[1]))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    ex = FoxProfileSubprocessExecutor(
        tmp_path,
        run_fn=ok_run,
        acquire_slot_fn=lambda who: (events.append(("acq", who)), "tok")[1],
        release_slot_fn=lambda tok: events.append(("rel", tok)),
    )
    res_ok = ex({"platform": "tiktok", "profile": "P", "video_path": "/v/a.mp4"})
    assert res_ok["ok"] is True and res_ok["status"] == "published"
    assert events[0][0] == "acq" and events[-1] == ("rel", "tok")

    # Timeout -> uncertain (and net_slot still released!)
    events.clear()

    def timeout_run(_argv, **_kw):
        raise subprocess.TimeoutExpired(cmd="x", timeout=1)

    ex_to = FoxProfileSubprocessExecutor(
        tmp_path,
        run_fn=timeout_run,
        acquire_slot_fn=lambda _w: "tok",
        release_slot_fn=lambda tok: events.append(("rel", tok)),
    )
    res_to = ex_to({"platform": "youtube", "profile": "P", "video_path": "/v/a.mp4"})
    assert res_to["status"] == "uncertain" and events == [("rel", "tok")]

    # Known pre-submit exit code -> failed; ambiguous exit 1 -> uncertain (R2-M1)
    ex_pre = FoxProfileSubprocessExecutor(tmp_path, run_fn=lambda *_a, **_k: SimpleNamespace(returncode=2, stdout="", stderr="missing"))
    assert ex_pre({"platform": "tiktok", "profile": "P", "video_path": "/v/a.mp4"})["status"] == "failed"
    ex_amb = FoxProfileSubprocessExecutor(tmp_path, run_fn=lambda *_a, **_k: SimpleNamespace(returncode=1, stdout="", stderr="boom"))
    assert ex_amb({"platform": "tiktok", "profile": "P", "video_path": "/v/a.mp4"})["status"] == "uncertain"


# ---------------- PR6-M1 & M2: SSRF, IPv4-mapped IPv6 & Short URLs ----------------

def test_m1_and_m2_ssrf_redirects_and_short_urls(tmp_path: Path):
    for u in (
        "http://[::ffff:127.0.0.1]/secret",
        "http://[::ffff:10.0.0.1]/internal",
        "https://example.com:8090/video",
        "http://169.254.169.254/latest/meta-data/",
    ):
        ok, why = validate_safe_url(u)
        assert ok is False and why != ""

    # Redirect to private IP blocked
    can, err = safe_resolve_canonical_url(
        "https://vm.tiktok.com/ZM123/",
        fetch_fn=lambda _u: (302, "http://127.0.0.1/admin", ""),
    )
    assert can == "" and "unsafe_redirect" in err

    # Too many redirects blocked
    can2, err2 = safe_resolve_canonical_url(
        "https://vm.tiktok.com/ZM123/",
        fetch_fn=lambda _u: (302, "https://vm.tiktok.com/next/", ""),
    )
    assert can2 == "" and err2 == "too_many_redirects"

    # Short URLs recognized and deduplicated via canonical redirect
    assert is_short_url("https://vm.tiktok.com/ZM123/") is True
    assert is_short_url("https://fb.watch/abc/") is True
    assert is_short_url("https://www.youtube.com/watch?v=VIDEO123") is False

    sm = SourceManager(tmp_path / "m2.db")
    full = sm.add_source("https://www.tiktok.com/@user/video/7400999888777666555")
    assert full["created"] is True
    short_dup = sm.add_source(
        "https://vm.tiktok.com/ZM999/",
        fetch_fn=lambda u: (302, "https://www.tiktok.com/@user/video/7400999888777666555", "") if "vm.tiktok.com" in u else (200, "", ""),
    )
    assert short_dup["ok"] is True and short_dup["created"] is False
    assert short_dup["source"]["id"] == full["source"]["id"]

    # Unresolvable short URL -> needs_manual_resolution (never silently inserted!)
    manual = sm.add_source(
        "https://fb.watch/unresolved123/",
        fetch_fn=lambda _u: (0, "", "network_disabled"),
    )
    assert manual["ok"] is False and manual["status"] == "needs_manual_resolution"
    assert sm.stats()["total"] == 1


# ---------------- PR6-M3: Reconciliation workflow & Telegram commands ----------------

def test_m3_reconciliation_and_telegram_commands(tmp_path: Path):
    db = tmp_path / "m3.db"
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path)
    job, _ = um.publisher.ensure_job("cnt:9", "fanpage", profile="Lieu Nhu Yen")
    jid = job["publishing_job_id"]
    with um.publisher._immediate_tx() as conn:
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        conn.execute("UPDATE publishing_jobs SET status='publishing', updated_at=? WHERE publishing_job_id=?", (old_ts, jid))

    stale = um.publisher.find_stale_publishing_jobs(stale_after_seconds=3600)
    assert len(stale) == 1 and stale[0]["publishing_job_id"] == jid

    bot, handlers, replies, types_mod = _make_fake_bot()
    register_channel_manager_handlers(
        bot,
        orch=um.social,
        strategy=um.strategy,
        analytics=um.analytics,
        is_admin_fn=lambda u: u.id == 1,
        types_mod=types_mod,
        profile_name="Lieu Nhu Yen",
        source_manager=um.sources,
        publishing_manager=um.publisher,
    )

    handlers["publishing_pending"](SimpleNamespace(text="/publishing_pending", from_user=SimpleNamespace(id=1)))
    assert jid in replies[-1]

    # Unauthorized blocked
    handlers["publishing_resolve"](SimpleNamespace(text=f"/publishing_resolve {jid} uncertain crash", from_user=SimpleNamespace(id=999)))
    assert "Chỉ admin" in replies[-1]

    # publishing -> uncertain -> published (audited)
    handlers["publishing_resolve"](SimpleNamespace(text=f"/publishing_resolve {jid} uncertain worker_crashed", from_user=SimpleNamespace(id=1)))
    assert um.publisher.get_job(jid)["status"] == "uncertain"

    with pytest.raises(ValueError):
        um.publisher.reconcile_job(jid, "published", resolved_by="1", evidence_note="")

    handlers["publishing_resolve"](SimpleNamespace(text=f"/publishing_resolve {jid} published https://fb.com/post/9", from_user=SimpleNamespace(id=1)))
    assert um.publisher.get_job(jid)["status"] == "published"
    assert len(um.publisher.list_reconciliation_log(jid)) == 2


# ---------------- PR6-L2: Legacy /nguon multi-URL & /nguon chay ----------------

def test_l2_nguon_multi_url_and_chay(tmp_path: Path):
    db = tmp_path / "l2.db"
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path)
    chay_calls = []
    bot, handlers, replies, types_mod = _make_fake_bot()
    register_channel_manager_handlers(
        bot,
        orch=um.social,
        strategy=um.strategy,
        analytics=um.analytics,
        is_admin_fn=lambda u: u.id == 1,
        types_mod=types_mod,
        profile_name="Lieu Nhu Yen",
        source_manager=um.sources,
        run_reference_fn=lambda: (chay_calls.append(1), "Started 1 reference run")[1],
    )

    # Multi-URL message with one duplicate variant
    msg = "/nguon https://youtu.be/MULTI12345 https://www.youtube.com/watch?v=MULTI12345&utm_source=x https://www.youtube.com/watch?v=OTHER67890"
    handlers["nguon"](SimpleNamespace(text=msg, from_user=SimpleNamespace(id=1)))
    assert "SUCCESS: Reference source added." in replies[-1]
    assert "WARNING: Source already exists." in replies[-1]
    assert um.sources.stats()["total"] == 2

    # /nguon chay
    handlers["nguon"](SimpleNamespace(text="/nguon chay", from_user=SimpleNamespace(id=1)))
    assert chay_calls == [1] and "Started 1 reference run" in replies[-1]
