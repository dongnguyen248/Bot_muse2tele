# -*- coding: utf-8 -*-
"""
Stage D.6 / D.7-R1 — Durable Real Muse Dispatch Adapter.

Wraps the existing `muse_telebot.py` Muse submission contract:
    ok, result = muse_sync.send(chat, prompt, seen=seen, files=attach)
    if ok:
        relay(chat, tg_target(chat["tg"]), seen)

Durable lifecycle:
    pending -> dispatching -> submitted -> generating -> completed / failed / uncertain

Safety guarantees:
- Reuses existing authenticated Muse session (`chat_lookup_fn`).
- Reuses existing fixed character (`character_fn`, `character_files_fn`) — never creates a new character.
- Atomic SQLite claim (`muse_dispatch_log`, `BEGIN IMMEDIATE`) BEFORE calling `muse_sync.send()`
  guarantees a daily `job_key` is NEVER submitted to Muse twice, even across restarts.
- Confirmed `ok=False` -> `failed` (returns False).
- Exception during `muse_sync.send()` -> `uncertain` (re-raised; NEVER blindly retried).
- Distinguishes request accepted (`submitted`) from video generation completed (`completed` + QA passed).
- Reconciles `uncertain` explicitly via `reconcile_dispatch()`.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

from social_manager.content_strategy import DEFAULT_TARGET_DURATION_SECONDS

logger = logging.getLogger(__name__)
VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "social_manager.db"

DISPATCH_LIFECYCLE_STATES = (
    "pending",
    "dispatching",
    "submitted",
    "generating",
    "completed",
    "failed",
    "uncertain",
    "media_unavailable",
)
DISPATCH_TERMINAL_STATES = frozenset({"completed", "failed"})

_DRAFT_MEDIA_RE = re.compile(r"(?:^|[-_\s.])(draft|preview|wip|ban[\s_-]*nhap)(?:$|[-_\s.])", re.IGNORECASE)


def is_draft_media(name_or_title: str) -> bool:
    """Returns True when an attachment filename/title identifies a draft or preview rather than a final video."""
    return bool(_DRAFT_MEDIA_RE.search(str(name_or_title or "")))


def build_continuation_prompt(
    *,
    theme: str,
    missing_scenes: list[str],
    character_block: str = "",
    original_job_key: str = "",
    original_correlation_id: str = "",
    target_duration_seconds: int = DEFAULT_TARGET_DURATION_SECONDS,
) -> str:
    """
    Builds an explicit continuation prompt (Objective C) for after the owner confirms
    the Muse weekly quota has reset. Never regenerates already-finished scenes from scratch.
    """
    dur = max(10, int(target_duration_seconds or DEFAULT_TARGET_DURATION_SECONDS))
    scenes_txt = "; ".join(str(s).strip() for s in missing_scenes if str(s).strip())
    parts = [f"[CONTINUATION — resume saved plan for '{theme}']"]
    if original_job_key or original_correlation_id:
        parts.append(f"Parent job: {original_job_key} (correlation: {original_correlation_id}).")
    parts.append(
        "Continue from the ALREADY saved voice-over and generation plan. "
        "Do NOT regenerate completed scenes from scratch."
    )
    if scenes_txt:
        parts.append(f"Finish ONLY the remaining missing scenes: {scenes_txt}.")
    parts.append(
        f"Assemble and return the single FINAL vertical video (9:16, 1080x1920, target ~{dur}s), NOT a draft preview."
    )
    if character_block.strip():
        parts.append(character_block.strip())
    return "\n\n".join(parts)

DISPATCH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS muse_dispatch_log (
    job_key TEXT PRIMARY KEY,
    profile TEXT NOT NULL,
    status TEXT NOT NULL,
    character_ref TEXT NOT NULL DEFAULT '',
    files_count INTEGER NOT NULL DEFAULT 0,
    result_summary TEXT NOT NULL DEFAULT '',
    correlation_id TEXT NOT NULL DEFAULT '',
    output_path TEXT NOT NULL DEFAULT '',
    qa_status TEXT NOT NULL DEFAULT '',
    qa_notes TEXT NOT NULL DEFAULT '',
    failure_reason TEXT NOT NULL DEFAULT '',
    parent_job_key TEXT NOT NULL DEFAULT '',
    dispatched_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_MIGRATION_COLUMNS = (
    ("correlation_id", "TEXT NOT NULL DEFAULT ''"),
    ("output_path", "TEXT NOT NULL DEFAULT ''"),
    ("qa_status", "TEXT NOT NULL DEFAULT ''"),
    ("qa_notes", "TEXT NOT NULL DEFAULT ''"),
    ("failure_reason", "TEXT NOT NULL DEFAULT ''"),
    ("parent_job_key", "TEXT NOT NULL DEFAULT ''"),
)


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
        profile_picker_fn: Callable[[dict[str, Any]], str | None] | None = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.chat_lookup_fn = chat_lookup_fn
        self.muse_send_fn = muse_send_fn
        self.character_fn = character_fn
        self.character_files_fn = character_files_fn
        self.relay_fn = relay_fn
        self.profile_picker_fn = profile_picker_fn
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
            existing_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(muse_dispatch_log)").fetchall()
            }
            for col, ddl in _MIGRATION_COLUMNS:
                if col not in existing_cols:
                    conn.execute(f"ALTER TABLE muse_dispatch_log ADD COLUMN {col} {ddl}")

    def get_record(self, job_key: str) -> dict[str, Any] | None:
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM muse_dispatch_log WHERE job_key=?", (job_key,)).fetchone()
        return dict(row) if row else None

    def list_by_status(self, statuses: tuple[str, ...] | list[str]) -> list[dict[str, Any]]:
        st = tuple(statuses)
        if not st:
            return []
        marks = ",".join("?" for _ in st)
        with self._immediate_tx() as conn:
            rows = conn.execute(
                f"SELECT * FROM muse_dispatch_log WHERE status IN ({marks}) ORDER BY updated_at ASC",
                st,
            ).fetchall()
        return [dict(r) for r in rows]

    def _claim(
        self,
        job_key: str,
        profile: str,
        character_ref: str,
        files_count: int,
        correlation_id: str,
        parent_job_key: str = "",
    ) -> bool:
        ts = _now_iso()
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO muse_dispatch_log(
                       job_key, profile, status, character_ref, files_count,
                       result_summary, correlation_id, output_path, qa_status, qa_notes,
                       failure_reason, parent_job_key, dispatched_at, updated_at
                   ) VALUES(?, ?, 'dispatching', ?, ?, '', ?, '', '', '', '', ?, ?, ?)""",
                (job_key, profile, character_ref[:200], int(files_count), correlation_id, str(parent_job_key or ""), ts, ts),
            )
            return cur.rowcount == 1

    def _update(
        self,
        job_key: str,
        status: str,
        summary: str = "",
        *,
        correlation_id: str = "",
        output_path: str = "",
        qa_status: str = "",
        qa_notes: str = "",
    ) -> None:
        with self._immediate_tx() as conn:
            conn.execute(
                """UPDATE muse_dispatch_log
                   SET status=?,
                       result_summary=CASE WHEN ?!='' THEN ? ELSE result_summary END,
                       correlation_id=CASE WHEN ?!='' THEN ? ELSE correlation_id END,
                       output_path=CASE WHEN ?!='' THEN ? ELSE output_path END,
                       qa_status=CASE WHEN ?!='' THEN ? ELSE qa_status END,
                       qa_notes=CASE WHEN ?!='' THEN ? ELSE qa_notes END,
                       updated_at=?
                   WHERE job_key=?""",
                (
                    status,
                    str(summary or "")[:400], str(summary or "")[:400],
                    correlation_id, correlation_id,
                    output_path, output_path,
                    qa_status, qa_status,
                    str(qa_notes or "")[:400], str(qa_notes or "")[:400],
                    _now_iso(),
                    job_key,
                ),
            )

    def __call__(self, job: dict[str, Any]) -> bool:
        """Dispatch callback compatible with `ContentStrategyScheduler.dispatch_next(fn)`."""
        job_key = str(job.get("job_key") or "").strip()
        profile = str(job.get("profile") or "").strip()
        if self.profile_picker_fn is not None:
            picked = self.profile_picker_fn(job)
            if not picked:
                logger.warning("MuseDispatchAdapter: no available rotating profile for job_key=%s", job_key)
                return False
            profile = str(picked).strip()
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
        corr_id = str(job.get("correlation_id") or f"muse-{uuid.uuid4().hex[:12]}")
        parent_key = str(job.get("parent_job_key") or "").strip()

        if not self._claim(job_key, profile, char_ref, len(char_files), corr_id, parent_job_key=parent_key):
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

        # Request accepted by Muse (NOT yet generation completed!).
        self._update(job_key, "submitted", str(result), correlation_id=corr_id)
        if self.relay_fn is not None:
            try:
                self.relay_fn(chat, seen)
            except Exception:
                logger.exception("MuseDispatchAdapter relay failed for job_key=%s (submission accepted).", job_key)
        return True

    def mark_generating(self, job_key: str, *, note: str = "") -> dict[str, Any] | None:
        """Transitions `submitted` -> `generating` once generation progress is observed."""
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """UPDATE muse_dispatch_log
                   SET status='generating',
                       result_summary=CASE WHEN ?!='' THEN ? ELSE result_summary END,
                       updated_at=?
                   WHERE job_key=? AND status='submitted'""",
                (str(note or "")[:400], str(note or "")[:400], _now_iso(), job_key),
            )
            if cur.rowcount != 1:
                row = conn.execute("SELECT * FROM muse_dispatch_log WHERE job_key=?", (job_key,)).fetchone()
                return dict(row) if row else None
            return dict(conn.execute("SELECT * FROM muse_dispatch_log WHERE job_key=?", (job_key,)).fetchone())

    def complete_generation(
        self,
        job_key: str,
        video_path: str,
        *,
        qa_fn: Callable[[str], tuple[bool, str]] | None = None,
    ) -> dict[str, Any] | None:
        """
        Records a finished video file and runs QA before transitioning to `completed`.
        - Missing file or QA failure -> `failed` (never eligible for publishing).
        """
        rec = self.get_record(job_key)
        if not rec:
            return None
        if rec["status"] not in ("submitted", "generating"):
            return rec

        vp = Path(str(video_path or ""))
        if not vp.is_file() or vp.stat().st_size == 0:
            self._update(job_key, "failed", "missing_or_empty_video", output_path=str(vp), qa_status="failed", qa_notes="output file missing or empty")
            return self.get_record(job_key)

        if qa_fn is None:
            from .video_qa import validate_video_qa
            qa_checker: Callable[[str], tuple[bool, str]] = validate_video_qa
        else:
            qa_checker = qa_fn
        try:
            qa_ok, qa_note = qa_checker(str(vp))
            qa_ok = bool(qa_ok)
        except Exception as exc:
            qa_ok = False
            qa_note = f"qa_exception:{type(exc).__name__}:{exc}"
        final_status = "completed" if qa_ok else "failed"
        qa_st = "passed" if qa_ok else "failed"
        self._update(
            job_key,
            final_status,
            f"generation_{final_status}: {qa_note}",
            output_path=str(vp),
            qa_status=qa_st,
            qa_notes=str(qa_note),
        )
        return self.get_record(job_key)

    def mark_external_failure(
        self,
        job_key: str,
        reason: str,
        *,
        note: str = "",
        output_path: str = "",
    ) -> dict[str, Any] | None:
        """
        Records a confirmed external failure (e.g. `external_quota_exhausted`) without
        overwriting correlation_id, dispatched_at, or prior history, and without classifying
        a confirmed failure as `uncertain`.
        """
        clean_reason = str(reason or "").strip()[:120]
        if not clean_reason:
            raise ValueError("reason is required for mark_external_failure")
        summary = f"{clean_reason}: {note}" if note else clean_reason
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM muse_dispatch_log WHERE job_key=?", (job_key,)).fetchone()
            if not row:
                return None
            if row["status"] == "completed":
                raise ValueError("Cannot mark an already completed dispatch as failed")
            conn.execute(
                """UPDATE muse_dispatch_log
                   SET status='failed',
                       failure_reason=?,
                       result_summary=?,
                       output_path=CASE WHEN ?!='' THEN ? ELSE output_path END,
                       updated_at=?
                   WHERE job_key=?""",
                (clean_reason, summary[:400], output_path, output_path, _now_iso(), job_key),
            )
            return dict(conn.execute("SELECT * FROM muse_dispatch_log WHERE job_key=?", (job_key,)).fetchone())

    def reconcile_dispatch(
        self,
        job_key: str,
        new_status: str,
        *,
        note: str,
        output_path: str = "",
        qa_fn: Callable[[str], tuple[bool, str]] | None = None,
    ) -> dict[str, Any] | None:
        """Explicit owner/operator reconciliation of `uncertain` or `dispatching` records."""
        target = str(new_status or "").strip().lower()
        if target not in ("submitted", "generating", "completed", "failed"):
            raise ValueError(f"Invalid reconcile target status '{new_status}'")
        if not str(note or "").strip():
            raise ValueError("note is required to reconcile a dispatch record")
        qa_st, qa_notes = "", ""
        if target == "completed":
            out_p = Path(str(output_path or "").strip())
            if not str(output_path or "").strip() or not out_p.is_file() or out_p.stat().st_size <= 0:
                raise ValueError("reconcile to 'completed' requires an existing non-empty output_path")
            if qa_fn is None:
                from .video_qa import validate_video_qa
                qa_checker: Callable[[str], tuple[bool, str]] = validate_video_qa
            else:
                qa_checker = qa_fn
            qa_ok, qa_msg = qa_checker(str(out_p))
            if not qa_ok:
                raise ValueError(f"reconcile to 'completed' rejected by QA: {qa_msg}")
            qa_st, qa_notes = "passed", str(qa_msg)[:400]
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM muse_dispatch_log WHERE job_key=?", (job_key,)).fetchone()
            if not row:
                return None
            if row["status"] not in ("uncertain", "dispatching"):
                raise ValueError(f"Can only reconcile 'uncertain' or 'dispatching', got '{row['status']}'")
            conn.execute(
                """UPDATE muse_dispatch_log
                   SET status=?,
                       result_summary=?,
                       output_path=CASE WHEN ?!='' THEN ? ELSE output_path END,
                       qa_status=CASE WHEN ?!='' THEN ? ELSE qa_status END,
                       qa_notes=CASE WHEN ?!='' THEN ? ELSE qa_notes END,
                       updated_at=?
                   WHERE job_key=?""",
                (target, f"reconciled: {note}"[:400], output_path, output_path, qa_st, qa_st, qa_notes, qa_notes, _now_iso(), job_key),
            )
            return dict(conn.execute("SELECT * FROM muse_dispatch_log WHERE job_key=?", (job_key,)).fetchone())
