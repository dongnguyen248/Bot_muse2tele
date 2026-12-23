# -*- coding: utf-8 -*-
"""
Stage D.7-R1 — Persistent One-Job Canary Execution Guard.

Provides an atomic, restart-safe, multi-process-safe SQLite guard that limits
Stage D live canary execution to strictly `max_jobs=1` until the owner
explicitly disarms or arms a new canary ID.

Safety guarantees:
- Stored in SQLite (`canary_guards`) using `BEGIN IMMEDIATE` transactions.
- Re-claiming the *same* `job_key` after a bot restart is idempotent and does
  NOT count as a second job.
- Attempting to claim any *different* `job_key` is rejected.
- Once marked terminal (`completed`, `failed`, `uncertain`, `disarmed`), ALL
  new claims are rejected forever until explicitly re-armed with a new ID.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "social_manager.db"

CANARY_TERMINAL_STATES = frozenset({"completed", "failed", "uncertain", "disarmed"})
CANARY_STATES = frozenset({"armed", "active", *CANARY_TERMINAL_STATES})

CANARY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS canary_guards (
    canary_id TEXT PRIMARY KEY,
    profile TEXT NOT NULL,
    state TEXT NOT NULL,
    max_jobs INTEGER NOT NULL DEFAULT 1,
    claimed_count INTEGER NOT NULL DEFAULT 0,
    claimed_job_key TEXT NOT NULL DEFAULT '',
    armed_by TEXT NOT NULL DEFAULT 'owner',
    failure_reason TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    armed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT NOT NULL DEFAULT ''
);
"""

_CANARY_MIGRATION_COLUMNS = (
    ("failure_reason", "TEXT NOT NULL DEFAULT ''"),
)


def _now_iso() -> str:
    return datetime.now(VN_TZ).isoformat(timespec="seconds")


class CanaryGuard:
    """SQLite-backed atomic one-job canary execution guard."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=20.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def _init_db(self) -> None:
        with self._immediate_tx() as conn:
            conn.execute(CANARY_SCHEMA_SQL.strip())
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(canary_guards)").fetchall()}
            for col, ddl in _CANARY_MIGRATION_COLUMNS:
                if col not in cols:
                    conn.execute(f"ALTER TABLE canary_guards ADD COLUMN {col} {ddl}")

    def arm(
        self,
        canary_id: str,
        profile: str,
        *,
        max_jobs: int = 1,
        armed_by: str = "owner",
        note: str = "",
    ) -> dict[str, Any]:
        """Arms a new canary slot. Refuses to overwrite an existing ID or overlap an active canary."""
        cid = str(canary_id or "").strip()
        prof = str(profile or "").strip()
        if not cid or not prof:
            raise ValueError("canary_id and profile are required")
        limit = int(max_jobs)
        if limit != 1:
            raise ValueError("canary guard strictly enforces max_jobs=1")
        ts = _now_iso()
        with self._immediate_tx() as conn:
            existing = conn.execute("SELECT * FROM canary_guards WHERE canary_id=?", (cid,)).fetchone()
            if existing:
                raise ValueError(f"canary_id '{cid}' already exists in state '{existing['state']}'")
            active = conn.execute(
                "SELECT canary_id, state FROM canary_guards WHERE profile=? AND state IN ('armed','active') LIMIT 1",
                (prof,),
            ).fetchone()
            if active:
                raise ValueError(
                    f"profile '{prof}' already has open canary '{active['canary_id']}' ({active['state']})"
                )
            conn.execute(
                """INSERT INTO canary_guards(
                       canary_id, profile, state, max_jobs, claimed_count, claimed_job_key,
                       armed_by, note, armed_at, updated_at, closed_at
                   ) VALUES(?, ?, 'armed', 1, 0, '', ?, ?, ?, ?, '')""",
                (cid, prof, str(armed_by or "owner"), str(note or "")[:400], ts, ts),
            )
            return dict(conn.execute("SELECT * FROM canary_guards WHERE canary_id=?", (cid,)).fetchone())

    def try_claim(self, canary_id: str, job_key: str) -> dict[str, Any]:
        """
        Atomically checks/claims `job_key` under `canary_id`.
        - Same `job_key` after restart while `active` -> allowed=True, already_claimed=True.
        - First claim while `armed` and `claimed_count < max_jobs` -> allowed=True, already_claimed=False.
        - Terminal state or different `job_key` -> allowed=False.
        """
        cid = str(canary_id or "").strip()
        jk = str(job_key or "").strip()
        if not cid or not jk:
            return {"allowed": False, "reason": "missing_canary_id_or_job_key"}
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM canary_guards WHERE canary_id=?", (cid,)).fetchone()
            if not row:
                return {"allowed": False, "reason": "canary_not_found"}
            state = str(row["state"])
            claimed_key = str(row["claimed_job_key"] or "")
            claimed_cnt = int(row["claimed_count"])
            max_jobs = int(row["max_jobs"])
            if state in CANARY_TERMINAL_STATES:
                return {"allowed": False, "reason": f"canary_terminal_{state}", "guard": dict(row)}
            if state == "active" and claimed_key == jk:
                return {"allowed": True, "already_claimed": True, "guard": dict(row)}
            if state == "armed" and claimed_cnt < max_jobs and not claimed_key:
                ts = _now_iso()
                conn.execute(
                    """UPDATE canary_guards
                       SET state='active', claimed_count=claimed_count+1, claimed_job_key=?, updated_at=?
                       WHERE canary_id=? AND state='armed' AND claimed_count < max_jobs""",
                    (jk, ts, cid),
                )
                updated = dict(conn.execute("SELECT * FROM canary_guards WHERE canary_id=?", (cid,)).fetchone())
                return {"allowed": True, "already_claimed": False, "guard": updated}
            return {"allowed": False, "reason": "canary_limit_reached", "guard": dict(row)}

    def mark_terminal(
        self,
        canary_id: str,
        status: str,
        *,
        note: str = "",
        failure_reason: str = "",
    ) -> dict[str, Any] | None:
        """Locks the canary permanently in a terminal state (`completed`, `failed`, `uncertain`, `disarmed`)."""
        st = str(status or "").strip().lower()
        if st not in CANARY_TERMINAL_STATES:
            raise ValueError(f"Invalid terminal canary status '{status}'")
        reason = str(failure_reason or "").strip()[:120]
        ts = _now_iso()
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM canary_guards WHERE canary_id=?", (canary_id,)).fetchone()
            if not row:
                return None
            if row["state"] in CANARY_TERMINAL_STATES:
                return dict(row)
            conn.execute(
                """UPDATE canary_guards
                   SET state=?,
                       failure_reason=CASE WHEN ?!='' THEN ? ELSE failure_reason END,
                       note=CASE WHEN ?!='' THEN ? ELSE note END,
                       updated_at=?,
                       closed_at=?
                   WHERE canary_id=?""",
                (st, reason, reason, str(note or "")[:400], str(note or "")[:400], ts, ts, canary_id),
            )
            return dict(conn.execute("SELECT * FROM canary_guards WHERE canary_id=?", (canary_id,)).fetchone())

    def disarm(self, canary_id: str, *, disarmed_by: str = "owner", note: str = "") -> dict[str, Any] | None:
        """Manual safe disarm — prevents any future claims on this canary ID."""
        full_note = f"disarmed_by={disarmed_by}" + (f": {note}" if note else "")
        return self.mark_terminal(canary_id, "disarmed", note=full_note)

    def get(self, canary_id: str) -> dict[str, Any] | None:
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM canary_guards WHERE canary_id=?", (canary_id,)).fetchone()
        return dict(row) if row else None

    def get_latest(self, profile: str = "") -> dict[str, Any] | None:
        with self._immediate_tx() as conn:
            if profile:
                row = conn.execute(
                    "SELECT * FROM canary_guards WHERE profile=? ORDER BY armed_at DESC, rowid DESC LIMIT 1",
                    (profile,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM canary_guards ORDER BY armed_at DESC, rowid DESC LIMIT 1"
                ).fetchone()
        return dict(row) if row else None
