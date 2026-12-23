# -*- coding: utf-8 -*-
"""PR6 Round 3 regression tests — R2-H1 atomic fencing & R2-M1 safe exit classification."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from social_manager.publishing_manager import (
    FoxProfileSubprocessExecutor,
    PublishingManager,
    classify_exit_code,
)
from social_manager.unified_orchestrator import UnifiedChannelManager

SOCIAL_POST_DIR = Path(__file__).resolve().parent.parent.parent / "social_post"
if str(SOCIAL_POST_DIR) not in sys.path:
    sys.path.insert(0, str(SOCIAL_POST_DIR))
import auto_post  # noqa: E402


# ---------------- R2-H1: Atomic legacy upload lease & fencing ----------------

def test_r2_h1_lease_blocks_transfer_and_owner_switch_blocks_upload(tmp_path: Path):
    db = tmp_path / "r3.db"
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path)
    assert um.get_owner() == "legacy"
    assert um.get_epoch() == 0

    # 1) Legacy acquires upload lease -> ownership transfer MUST be refused
    lease = auto_post._acquire_legacy_upload_lease("Lieu Nhu Yen/v1.mp4 -> fanpage", db_path=db)
    assert lease and lease != "no_db_legacy"
    with pytest.raises(ValueError, match="active_owner_leases_present"):
        um.set_owner("channel_manager", actor="owner")

    # 2) Release lease -> transfer succeeds and bumps epoch
    auto_post._release_legacy_upload_lease(lease, db_path=db)
    um.set_owner("channel_manager", actor="owner")
    assert um.get_owner() == "channel_manager"
    assert um.get_epoch() == 1

    # 3) Legacy MUST NOT acquire a new upload lease after ownership switched
    blocked_lease = auto_post._acquire_legacy_upload_lease("Lieu Nhu Yen/v2.mp4 -> tiktok", db_path=db)
    assert blocked_lease == ""


def test_r2_h1_legacy_status_and_net_slot_block_transfer(tmp_path: Path):
    db = tmp_path / "r3_files.db"
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path)

    # Active auto_post_status.json `current` blocks transfer
    status_file = tmp_path / "auto_post_status.json"
    status_file.write_text(json.dumps({"current": "Lieu Nhu Yen/a.mp4 -> fanpage"}), encoding="utf-8")
    with pytest.raises(ValueError, match="legacy_active_job"):
        um.set_owner("channel_manager", actor="owner")

    # Corrupt auto_post_status.json fails closed
    status_file.write_text("{bad json", encoding="utf-8")
    with pytest.raises(ValueError, match="legacy_status_unreadable"):
        um.set_owner("channel_manager", actor="owner")
    status_file.unlink()

    # Active net_slot.json blocks transfer
    slot_file = tmp_path / "net_slot.json"
    slot_file.write_text(json.dumps({"who": "auto_post"}), encoding="utf-8")
    with pytest.raises(ValueError, match="net_slot_active"):
        um.set_owner("channel_manager", actor="owner")
    slot_file.unlink()

    # Clean state -> transfer succeeds
    um.set_owner("channel_manager", actor="owner")
    assert um.get_owner() == "channel_manager"


def test_r2_h1_cross_process_lease_vs_ownership_transfer(tmp_path: Path):
    """Real OS subprocess race: legacy lease acquire vs set_owner('channel_manager')."""
    db = str(tmp_path / "mp_fence.db")
    data_dir = str(tmp_path)
    UnifiedChannelManager(db_path=db, social_data_dir=data_dir)

    legacy_code = f"""
import sys
sys.path.insert(0, {str(SOCIAL_POST_DIR)!r})
from pathlib import Path
import auto_post
lid = auto_post._acquire_legacy_upload_lease('mp-test', db_path=Path({db!r}))
print('LEASE:' + ('OK' if lid else 'BLOCKED'))
"""
    switch_code = f"""
from social_manager.unified_orchestrator import UnifiedChannelManager
um = UnifiedChannelManager(db_path={db!r}, social_data_dir={data_dir!r})
try:
    um.set_owner('channel_manager', actor='owner')
    print('SWITCH:OK')
except ValueError as e:
    print('SWITCH:BLOCKED')
"""
    p1 = subprocess.Popen([sys.executable, "-c", legacy_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([sys.executable, "-c", switch_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    o1, e1 = p1.communicate(timeout=15)
    o2, e2 = p2.communicate(timeout=15)
    assert not e1.strip() and not e2.strip(), f"stderr: {e1} | {e2}"
    # Both MUST NOT simultaneously succeed!
    assert not (o1.strip() == "LEASE:OK" and o2.strip() == "SWITCH:OK"), f"Both succeeded: {o1.strip()} / {o2.strip()}"


# ---------------- R2-M1: Safe exit code classification ----------------

@pytest.mark.parametrize("code,expected_status", [
    (0, "published"),
    (2, "failed"),   # EXIT_NO_FILE
    (3, "failed"),   # EXIT_NOT_LOGGED_IN
    (4, "failed"),   # EXIT_WRONG_PAGE
    (5, "failed"),   # EXIT_FOX_UNAVAILABLE
    (6, "failed"),   # EXIT_WRONG_ACCOUNT / EXIT_COOLDOWN
    (7, "failed"),   # EXIT_DAILY_LIMIT (YouTube)
    (10, "failed"),  # EXIT_DRYRUN_REQUIRED
    (8, "uncertain"),   # EXIT_UNCERTAIN
    (1, "uncertain"),   # EXIT_ERROR (ambiguous)
    (42, "uncertain"),  # unknown nonzero
])
def test_r2_m1_exit_code_classification_and_retry_block(tmp_path: Path, code: int, expected_status: str):
    res = classify_exit_code(code, f"out-{code}")
    assert res["status"] == expected_status

    pm = PublishingManager(tmp_path / "m1.db")
    ex = FoxProfileSubprocessExecutor(
        tmp_path,
        run_fn=lambda *_a, **_k: SimpleNamespace(returncode=code, stdout="", stderr=f"err-{code}"),
    )
    job = pm.execute_job(f"cnt:{code}", "tiktok", ex, profile="P", video_path="/v/a.mp4")
    assert job["status"] == expected_status
    if expected_status == "uncertain":
        assert pm.retry_failed_job(job["publishing_job_id"]) is None
    elif expected_status == "failed":
        assert pm.retry_failed_job(job["publishing_job_id"])["status"] == "pending"
