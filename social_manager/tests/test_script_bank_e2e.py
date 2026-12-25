# -*- coding: utf-8 -*-
"""
End-to-end integration tests for Script Bank, OpenAI text adapter (mocked),
WeeklyScriptBankScheduler startup/shutdown guardrails, and MasterDailyCoordinator
script reservation lifecycle. Zero real OpenAI or Muse credits used.
"""

from __future__ import annotations

import json
import sqlite3
import types
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from social_manager.master_strategy import MasterDailyCoordinator, apply_phase2_migrations
from social_manager.script_bank import (
    ScriptBank,
    WeeklyScriptBankScheduler,
    build_openai_script_generator,
    build_template_script_generator,
    check_script_bank_schema,
    init_script_bank_schema,
)

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def test_check_schema_never_creates_tables_implicitly(tmp_path: Path) -> None:
    db = tmp_path / "empty.db"
    sqlite3.connect(str(db)).close()
    res = check_script_bank_schema(db)
    assert res["ready"] is False
    assert res["status"] == "SCRIPT_BANK_MIGRATION_REQUIRED"
    assert "script_bank" in res["missing_tables"]
    assert "script_bank_weekly_runs" in res["missing_tables"]

    # Confirm tables were NOT created implicitly
    c = sqlite3.connect(str(db))
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    c.close()
    assert "script_bank" not in tables
    assert "script_bank_weekly_runs" not in tables


def test_openai_generator_returns_none_without_credentials(monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    gen = build_openai_script_generator({"canonical_character": {"display_name": "Lieu Nhu Yen"}})
    assert gen is None


def test_openai_generator_with_mock_client_populates_both_categories(tmp_path: Path) -> None:
    db = tmp_path / "oai.db"
    init_script_bank_schema(db)
    bank = ScriptBank(db)

    class _FakeResponses:
        def create(self, model: str, input: str):
            assert model == "gpt-6-luna"
            assert "Lieu Nhu Yen" in input
            # Extract count=7
            payload = [
                {"title": f"Title {i}", "script_text": f"Body text for prompt hash {hash(input) % 10000} item {i}"}
                for i in range(7)
            ]
            return types.SimpleNamespace(output_text=json.dumps(payload))

    fake_client = types.SimpleNamespace(responses=_FakeResponses())
    gen = build_openai_script_generator(
        {"canonical_character": {"display_name": "Lieu Nhu Yen", "tone": "calm"}},
        client_factory=lambda: fake_client,
    )
    assert gen is not None

    sched = WeeklyScriptBankScheduler(bank, generator_fn=gen, target_min=7)
    mon_0700 = datetime(2026, 12, 28, 7, 0, tzinfo=VN_TZ)
    res = sched.run_once(now=mon_0700)
    assert res["status"] == "COMPLETED"
    assert bank.count_unused("fitness") == 7
    assert bank.count_unused("life_philosophy") == 7


def test_master_coordinator_reserves_consumes_and_locks_uncertain_script(tmp_path: Path) -> None:
    db = tmp_path / "e2e.db"
    apply_phase2_migrations(db)
    init_script_bank_schema(db)
    bank = ScriptBank(db)
    bank.add_script("fitness", "Fit Ep 1", "Unique fitness routine script body.")
    bank.add_script("life_philosophy", "Life Ep 1", "Unique life philosophy script body.")

    coord = MasterDailyCoordinator(db_path=db, script_bank=bank)
    coord.register_workers([{"worker_id": "worker-1", "profile": "Lieu Nhu Yen", "enabled": True}])
    coord.update_worker_health("worker-1", browser_status="ONLINE", quota_status="AVAILABLE")

    now = datetime(2026, 12, 25, 8, 0, tzinfo=VN_TZ)
    # Create one global campaign for fitness
    with coord._immediate_tx() as conn:
        conn.execute(
            """
            INSERT INTO master_daily_campaigns(
                campaign_id, business_date, correlation_id, strategy_id, strategy_version,
                character_id, category, topic, prompt,
                selected_worker_id, selected_profile, state, created_at, updated_at
            ) VALUES (
                'master:daily:2026-12-25', '2026-12-25', 'corr-1', 'lieu-nhu-yen-master', '1.0.0',
                'lieu_nhu_yen_v1', 'fitness', 'Squat', 'p',
                'worker-1', 'Lieu Nhu Yen', 'RESERVED', ?, ?
            )
            """,
            (now.isoformat(), now.isoformat()),
        )

    seen_scripts: list[str] = []
    fake_video = tmp_path / "vid.mp4"
    fake_video.write_bytes(b"fake-video-bytes")

    res = coord.execute_campaign(
        "2026-12-25",
        dispatch_fn=lambda camp: (
            seen_scripts.append(camp.get("script_text", ""))
            or {"status": "uncertain", "reason": "timeout"}
        ),
        now=now,
    )
    assert res["status"] == "UNCERTAIN"
    assert seen_scripts == ["Unique fitness routine script body."]
    # Script MUST be locked as UNCERTAIN (not released back to UNUSED)
    assert bank.count_unused("fitness") == 0
    assert bank.count_unused("life_philosophy") == 1


def test_muse_telebot_startup_wires_weekly_scheduler_without_auto_ddl() -> None:
    src = (REPO_ROOT / "muse_telebot" / "muse_telebot.py").read_text(encoding="utf-8")
    assert "SCRIPT_BANK_MIGRATION_REQUIRED" in src
    assert "check_script_bank_schema(" in src
    assert "WeeklyScriptBankScheduler(" in src
    assert "build_template_script_generator(" in src
    assert "weekly_script_bank_scheduler.stop(" in src
    # Must NOT require OpenAI API or call init_script_bank_schema implicitly at startup
    assert "build_openai_script_generator(" not in src
    assert "init_script_bank_schema(" not in src


def test_template_script_generator_requires_no_openai_key(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    db = tmp_path / "tpl.db"
    init_script_bank_schema(db)
    bank = ScriptBank(db)
    gen = build_template_script_generator(
        {"canonical_character": {"character_id": "lieu_nhu_yen_v1", "display_name": "Lieu Nhu Yen"}}
    )
    sched = WeeklyScriptBankScheduler(bank, generator_fn=gen, target_min=7)
    mon_0700 = datetime(2026, 12, 28, 7, 0, tzinfo=VN_TZ)
    res = sched.run_once(now=mon_0700)
    assert res["status"] == "COMPLETED"
    assert bank.count_unused("fitness") == 7
    assert bank.count_unused("life_philosophy") == 7

    # Honestly tagged as template_plan (never falsely claimed AI-generated)
    c = sqlite3.connect(str(db))
    sources = {r[0] for r in c.execute("SELECT DISTINCT source FROM script_bank")}
    bodies = [r[0] for r in c.execute("SELECT script_text FROM script_bank")]
    c.close()
    assert sources == {"template_plan"}
    assert all("TEMPLATE_PLAN" in b and "Lieu Nhu Yen" in b for b in bodies)
