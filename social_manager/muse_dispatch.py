# -*- coding: utf-8 -*-
"""
Stage D.6 — Real Muse Dispatch Adapter.

Wraps the existing `muse_telebot.py` Muse submission contract:
    ok, result = muse_sync.send(chat, prompt, seen=seen, files=attach)
    if ok:
        relay(chat, tg_target(chat["tg"]), seen)

Safety guarantees:
- Reuses existing authenticated Muse session (`chat_lookup_fn`).
- Reuses existing fixed character (`character_fn`, `character_files_fn`) — never creates a new character.
- Atomic SQLite claim (`muse_dispatch_log`, `BEGIN IMMEDIATE`) BEFORE calling `muse_sync.send()`
  guarantees a daily `job_key` is NEVER submitted to Muse twice, even across restarts.
- Confirmed `ok=False` -> `failed` (returns False).
- Exception during `muse_sync.send()` -> `uncertain` (re-raised; NEVER blindly retried).
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "social_manager.db"

DISPATCH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS muse_dispatch_log (
    job_key TEXT PRIMARY KEY,
    profile TEXT NOT NULL,
    status TEXT NOT NULL,
    character_ref TEXT NOT NULL DEFAULT '',
    files_count INTEGER NOT NULL DEFAULT 0,
    result_summary TEXT NOT NULL DEFAULT '',
    dispatched_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(VN_TZ).isoformat(timespec="seconds")


class MuseDispatchAdapter:
    """Persistent, duplicate-safe adapter over the existing `muse_sync.send` workflow."""

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        chat_lookup_fn: Callable[[str], dict[str, Any] | None],
        muse_send_fn: Callable[..., tuple[bool, Any]],
        character_fn: Callable[[str], dict[str, Any]] | None = None,
        character_files_fn: Callable[[str], list[str]] | None = None,
        relay_fn: Callable[[dict[str, Any], set[Any]], None] | None = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.chat_lookup_fn = chat_lookup_fn
        self.muse_send_fn = muse_send_fn
        self.character_fn = character_fn
        self.character_files_fn = character_files_fn
        self.relay_fn = relay_fn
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
            conn.execute(DISPATCH_SCHEMA_SQL.strip())

    def get_record(self, job_key: str) -> dict[str, Any] | None:
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM muse_dispatch_log WHERE job_key=?", (job_key,)).fetchone()
        return dict(row) if row else None

    def _claim(self, job_key: str, profile: str, character_ref: str, files_count: int) -> bool:
        ts = _now_iso()
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO muse_dispatch_log(
                       job_key, profile, status, character_ref, files_count,
                       result_summary, dispatched_at, updated_at
                   ) VALUES(?, ?, 'submitting', ?, ?, '', ?, ?)""",
                (job_key, profile, character_ref[:200], int(files_count), ts, ts),
            )
            return cur.rowcount == 1

    def _update(self, job_key: str, status: str, summary: str = "") -> None:
        with self._immediate_tx() as conn:
            conn.execute(
                "UPDATE muse_dispatch_log SET status=?, result_summary=?, updated_at=? WHERE job_key=?",
                (status, str(summary or "")[:400], _now_iso(), job_key),
            )

    def __call__(self, job: dict[str, Any]) -> bool:
        """Dispatch callback compatible with `ContentStrategyScheduler.dispatch_next(fn)`."""
        job_key = str(job.get("job_key") or "").strip()
        profile = str(job.get("profile") or "").strip()
        prompt = str(job.get("prompt") or "").strip()
        if not job_key or not profile or not prompt:
            return False

        chat = self.chat_lookup_fn(profile)
        if not chat:
            logger.warning("MuseDispatchAdapter: no mapped chat found for profile=%s", profile)
            return False

        char_rec = (self.character_fn(profile) or {}) if self.character_fn else {}
        char_files = list((self.character_files_fn(profile) or [])) if self.character_files_fn else []
        char_ref = str(job.get("character_ref") or char_rec.get("description") or "")[:200]

        if not self._claim(job_key, profile, char_ref, len(char_files)):
            logger.info("MuseDispatchAdapter: job_key=%s already claimed; skipping duplicate send.", job_key)
            return False

        seen: set[Any] = set()
        send_kw: dict[str, Any] = {"seen": seen}
        if char_files:
            send_kw["files"] = char_files

        try:
            ok, result = self.muse_send_fn(chat, prompt, **send_kw)
        except Exception as exc:
            self._update(job_key, "uncertain", f"{type(exc).__name__}: {exc}")
            raise

        if not ok:
            self._update(job_key, "failed", str(result))
            return False

        self._update(job_key, "dispatched", str(result))
        if self.relay_fn is not None:
            try:
                self.relay_fn(chat, seen)
            except Exception:
                logger.exception("MuseDispatchAdapter relay failed for job_key=%s (dispatch succeeded).", job_key)
        return True
