# -*- coding: utf-8 -*-
"""
Weekly Script Bank integration for the Autonomous Daily Channel Manager.

Provides explicit, additive SQLite persistence for reusable scripts:
  - Deduplication by SHA256 content hash.
  - Atomic BEGIN IMMEDIATE reservation bound to one global campaign_id.
  - Idempotent reservation (repeated calls for same campaign_id return same script).
  - Status lifecycle: UNUSED -> RESERVED -> CONSUMED (or back to UNUSED on pre-gen failure).
  - Weekly Monday 07:00 Asia/Ho_Chi_Minh refill check (target minimum: 7 unused scripts).

Never executes implicit DDL on import; call `init_script_bank_schema()` explicitly.
"""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
DEFAULT_TARGET_MIN_SCRIPTS = 7
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "social_manager.db"

_SCRIPT_BANK_DDL = """
CREATE TABLE IF NOT EXISTS script_bank (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    script_id TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    script_text TEXT NOT NULL,
    content_sha256 TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'UNUSED',
    campaign_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'weekly_bank',
    created_at TEXT NOT NULL,
    reserved_at TEXT NOT NULL DEFAULT '',
    consumed_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_script_bank_cat_status ON script_bank(category, status, id);
"""


def _now_vn(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(VN_TZ)
    return now.astimezone(VN_TZ) if now.tzinfo else now.replace(tzinfo=VN_TZ)


def _norm_sha(text: str) -> str:
    normalized = " ".join((text or "").strip().lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def init_script_bank_schema(db_path: Path | str | None = None) -> None:
    """Explicitly creates script_bank table and index (idempotent)."""
    p = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    try:
        conn.executescript(_SCRIPT_BANK_DDL)
        conn.commit()
    finally:
        conn.close()


class ScriptBank:
    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def add_script(
        self,
        category: str,
        title: str,
        script_text: str,
        *,
        source: str = "weekly_bank",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Inserts a script if its normalized content hash is not already present."""
        text = str(script_text or "").strip()
        if not text:
            return {"added": False, "reason": "empty_script"}
        cat = str(category or "").strip().lower()
        sha = _norm_sha(text)
        ts = _now_vn(now).isoformat(timespec="seconds")
        sid = f"scr_{uuid.uuid4().hex[:12]}"
        with self._immediate_tx() as conn:
            existing = conn.execute(
                "SELECT script_id, status FROM script_bank WHERE content_sha256=?",
                (sha,),
            ).fetchone()
            if existing:
                return {"added": False, "reason": "duplicate", "script_id": existing["script_id"]}
            conn.execute(
                """
                INSERT INTO script_bank(
                    script_id, category, title, script_text, content_sha256, status, source, created_at
                ) VALUES (?, ?, ?, ?, ?, 'UNUSED', ?, ?)
                """,
                (sid, cat, str(title or "").strip(), text, sha, source, ts),
            )
        return {"added": True, "script_id": sid, "content_sha256": sha, "status": "UNUSED"}

    def count_unused(self, category: str | None = None) -> int:
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            if category:
                row = conn.execute(
                    "SELECT COUNT(*) FROM script_bank WHERE category=? AND status='UNUSED'",
                    (str(category).strip().lower(),),
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) FROM script_bank WHERE status='UNUSED'").fetchone()
            return int(row[0] if row else 0)
        finally:
            conn.close()

    def reserve_next(
        self,
        category: str,
        campaign_id: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """
        Atomically reserves one UNUSED script for `campaign_id`.
        Idempotent: if `campaign_id` already reserved/consumed a script, returns it.
        """
        cat = str(category or "").strip().lower()
        cid = str(campaign_id or "").strip()
        ts = _now_vn(now).isoformat(timespec="seconds")
        with self._immediate_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM script_bank WHERE campaign_id=? ORDER BY id LIMIT 1",
                (cid,),
            ).fetchone()
            if existing:
                if existing["category"] != cat:
                    raise ValueError(
                        f"Campaign {cid} already holds script for category '{existing['category']}', not '{cat}'"
                    )
                return dict(existing)
            row = conn.execute(
                "SELECT * FROM script_bank WHERE category=? AND status='UNUSED' ORDER BY id LIMIT 1",
                (cat,),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE script_bank SET status='RESERVED', campaign_id=?, reserved_at=? WHERE id=?",
                (cid, ts, row["id"]),
            )
            updated = conn.execute("SELECT * FROM script_bank WHERE id=?", (row["id"],)).fetchone()
            return dict(updated) if updated else None

    def mark_consumed(self, script_id: str, campaign_id: str, *, now: datetime | None = None) -> bool:
        ts = _now_vn(now).isoformat(timespec="seconds")
        with self._immediate_tx() as conn:
            cur = conn.execute(
                "UPDATE script_bank SET status='CONSUMED', consumed_at=? WHERE script_id=? AND campaign_id=? AND status='RESERVED'",
                (ts, script_id, campaign_id),
            )
            return cur.rowcount == 1

    def release_reservation(self, script_id: str, campaign_id: str) -> bool:
        """Releases RESERVED back to UNUSED only before generation enters UNCERTAIN state."""
        with self._immediate_tx() as conn:
            cur = conn.execute(
                "UPDATE script_bank SET status='UNUSED', campaign_id='', reserved_at='' WHERE script_id=? AND campaign_id=? AND status='RESERVED'",
                (script_id, campaign_id),
            )
            return cur.rowcount == 1

    def mark_uncertain(self, script_id: str, campaign_id: str) -> bool:
        """Marks a RESERVED script as UNCERTAIN so blind release/reuse is blocked until reconciled."""
        with self._immediate_tx() as conn:
            cur = conn.execute(
                "UPDATE script_bank SET status='UNCERTAIN' WHERE script_id=? AND campaign_id=? AND status='RESERVED'",
                (script_id, campaign_id),
            )
            return cur.rowcount == 1

    def reconcile_uncertain(
        self, script_id: str, campaign_id: str, outcome: str, *, now: datetime | None = None
    ) -> bool:
        """Explicitly reconciles UNCERTAIN -> CONSUMED or UNUSED."""
        out = str(outcome or "").strip().upper()
        if out not in ("CONSUMED", "UNUSED"):
            raise ValueError(f"Unsupported reconciliation outcome: {outcome}")
        ts = _now_vn(now).isoformat(timespec="seconds")
        with self._immediate_tx() as conn:
            if out == "CONSUMED":
                cur = conn.execute(
                    "UPDATE script_bank SET status='CONSUMED', consumed_at=? WHERE script_id=? AND campaign_id=? AND status='UNCERTAIN'",
                    (ts, script_id, campaign_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE script_bank SET status='UNUSED', campaign_id='', reserved_at='' WHERE script_id=? AND campaign_id=? AND status='UNCERTAIN'",
                    (script_id, campaign_id),
                )
            return cur.rowcount == 1

    def refill_all_categories(
        self,
        generator_fn: Callable[[str, int], list[dict[str, str]]],
        *,
        categories: tuple[str, ...] = ("fitness", "life_philosophy"),
        target_min: int = DEFAULT_TARGET_MIN_SCRIPTS,
        now: datetime | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Refills every official category independently to `target_min` unused scripts."""
        return {
            cat: self.refill_if_needed(cat, generator_fn, target_min=target_min, now=now)
            for cat in categories
        }

    @staticmethod
    def is_weekly_refill_window(now: datetime | None = None) -> bool:
        """True on Mondays at or after 07:00 Asia/Ho_Chi_Minh."""
        dt = _now_vn(now)
        return dt.weekday() == 0 and (dt.hour > 7 or (dt.hour == 7 and dt.minute >= 0))

    def refill_if_needed(
        self,
        category: str,
        generator_fn: Callable[[str, int], list[dict[str, str]]],
        *,
        target_min: int = DEFAULT_TARGET_MIN_SCRIPTS,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Generates only enough scripts to restore unused count to `target_min`."""
        current = self.count_unused(category)
        needed = max(0, int(target_min) - current)
        if needed == 0:
            return {"category": category, "unused_before": current, "needed": 0, "added": 0}
        candidates = generator_fn(category, needed) or []
        added = 0
        duplicates = 0
        for item in candidates:
            res = self.add_script(
                category,
                str(item.get("title") or ""),
                str(item.get("script_text") or ""),
                source="weekly_refill",
                now=now,
            )
            if res.get("added"):
                added += 1
            elif res.get("reason") == "duplicate":
                duplicates += 1
        return {
            "category": category,
            "unused_before": current,
            "needed": needed,
            "added": added,
            "duplicates": duplicates,
            "unused_after": self.count_unused(category),
        }
