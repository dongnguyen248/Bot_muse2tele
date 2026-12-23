# -*- coding: utf-8 -*-
"""Stage D.11.2 regression tests — auto_post.py standby heartbeat & watchdog compatibility."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

import auto_post


def _init_owner_db(db_path: Path, owner: str) -> Path:
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
    conn.execute("INSERT OR REPLACE INTO settings(key, value, updated_at) VALUES('orchestrator_owner', ?, 'now')", (json.dumps(owner),))
    conn.commit()
    conn.close()
    return db_path


def test_a_non_legacy_owner_updates_standby_heartbeat_without_scanning(tmp_path, monkeypatch):
    status_file = tmp_path / "auto_post_status.json"
    db = _init_owner_db(tmp_path / "sm.db", "channel_manager")
    monkeypatch.setattr(auto_post, "STATUS_FILE", status_file)
    monkeypatch.setattr(auto_post, "SOCIAL_MANAGER_DB", db)
    monkeypatch.setattr(auto_post, "DRY_RUN", False)

    scanned = []
    monkeypatch.setattr(auto_post, "enabled_profiles", lambda: scanned.append("called") or [])
    monkeypatch.setattr(auto_post, "process_profile", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not publish")))

    auto_post.scan(dry=False)

    assert scanned == []
    data = json.loads(status_file.read_text(encoding="utf-8"))
    assert data["current"] == ""
    assert data["mode"] == "standby"
    assert isinstance(data["pid"], int)
    datetime.fromisoformat(data["at"])


def test_b_legacy_owner_proceeds_with_normal_scan(tmp_path, monkeypatch):
    status_file = tmp_path / "auto_post_status.json"
    db = _init_owner_db(tmp_path / "sm.db", "legacy")
    monkeypatch.setattr(auto_post, "STATUS_FILE", status_file)
    monkeypatch.setattr(auto_post, "SOCIAL_MANAGER_DB", db)
    monkeypatch.setattr(auto_post, "DRY_RUN", False)

    scanned = []
    monkeypatch.setattr(auto_post, "enabled_profiles", lambda: scanned.append("called") or [])
    monkeypatch.setattr(auto_post, "load_state", lambda: {})
    monkeypatch.setattr(auto_post, "save_state", lambda _s: None)
    monkeypatch.setattr(auto_post, "load_control", lambda: {})
    monkeypatch.setattr(auto_post, "take_retries", lambda _c: [])

    auto_post.scan(dry=False)

    assert scanned == ["called"]
    data = json.loads(status_file.read_text(encoding="utf-8"))
    assert "mode" not in data


def test_c_standby_heartbeat_timestamp_advances(tmp_path, monkeypatch):
    status_file = tmp_path / "auto_post_status.json"
    db = _init_owner_db(tmp_path / "sm.db", "channel_manager")
    monkeypatch.setattr(auto_post, "STATUS_FILE", status_file)
    monkeypatch.setattr(auto_post, "SOCIAL_MANAGER_DB", db)
    monkeypatch.setattr(auto_post, "DRY_RUN", False)

    auto_post.write_status("", standby=True)
    d1 = json.loads(status_file.read_text(encoding="utf-8"))
    assert d1["mode"] == "standby" and d1["current"] == ""
    assert datetime.fromisoformat(d1["at"])


def test_d_heartbeat_write_failure_logs_and_stays_fail_closed(tmp_path, monkeypatch):
    db = _init_owner_db(tmp_path / "sm.db", "channel_manager")
    monkeypatch.setattr(auto_post, "SOCIAL_MANAGER_DB", db)
    monkeypatch.setattr(auto_post, "DRY_RUN", False)

    logs = []
    monkeypatch.setattr(auto_post, "log", lambda msg: logs.append(str(msg)))

    def fail_write(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(auto_post, "_write_json", fail_write)
    monkeypatch.setattr(auto_post, "enabled_profiles", lambda: (_ for _ in ()).throw(AssertionError("must not scan")))

    auto_post.scan(dry=False)
    assert any("khong ghi duoc heartbeat" in m for m in logs)
