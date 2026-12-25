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
import json
import os
import sqlite3
import threading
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
CREATE TABLE IF NOT EXISTS script_bank_weekly_runs (
    period_key TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    owner_id TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    report_json TEXT NOT NULL DEFAULT '{}',
    error_detail TEXT NOT NULL DEFAULT ''
);
"""


def _now_vn(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(VN_TZ)
    return now.astimezone(VN_TZ) if now.tzinfo else now.replace(tzinfo=VN_TZ)


def _norm_sha(text: str) -> str:
    normalized = " ".join((text or "").strip().lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def init_script_bank_schema(db_path: Path | str | None = None) -> None:
    """Explicitly creates script_bank tables and index (idempotent)."""
    p = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    try:
        conn.executescript(_SCRIPT_BANK_DDL)
        conn.commit()
    finally:
        conn.close()


def check_script_bank_schema(db_path: Path | str | None = None) -> dict[str, Any]:
    """
    Strictly read-only check for Script Bank schema readiness.
    NEVER creates tables implicitly.
    """
    p = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    required = ("script_bank", "script_bank_weekly_runs")
    if not p.is_file():
        return {"ready": False, "status": "SCRIPT_BANK_MIGRATION_REQUIRED", "missing_tables": list(required)}
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    missing = [t for t in required if t not in existing]
    if missing:
        return {"ready": False, "status": "SCRIPT_BANK_MIGRATION_REQUIRED", "missing_tables": missing}
    return {"ready": True, "status": "READY", "missing_tables": []}


def build_template_script_generator(
    canonical_strategy: dict[str, Any] | None = None,
) -> Callable[[str, int], list[dict[str, str]]]:
    """
    Deterministic, zero-OpenAI, zero-cost content-plan & Muse prompt generator.
    Reuses the canonical Lieu Nhu Yen strategy and category seed themes.
    Explicitly labeled as `template_plan` (NEVER claimed to be AI-generated prose).
    """
    strat = canonical_strategy or {}
    char_cfg = strat.get("canonical_character") if isinstance(strat.get("canonical_character"), dict) else {}
    char_id = str(char_cfg.get("character_id") or "lieu_nhu_yen_v1")
    char_name = str(char_cfg.get("display_name") or "Lieu Nhu Yen")
    appearance = str(char_cfg.get("appearance") or "Consistent locked Lieu Nhu Yen appearance.")
    voice_style = str(char_cfg.get("voice_style") or "Calm, warm, clear, natural pacing.")
    tone = str(char_cfg.get("tone") or "calm, reflective, grounded, authentic storytelling.")
    target_dur = int(strat.get("target_duration_seconds") or 30)
    cats_cfg = strat.get("categories") if isinstance(strat.get("categories"), dict) else {}

    default_themes: dict[str, list[str]] = {
        "fitness": [
            "30-second beginner bodyweight squat form check (no equipment)",
            "Low-impact side-step cardio to boost energy without jumping",
            "Wall push-up progression for beginners building upper-body control",
            "Glute bridge activation: slowing down the top pause",
            "Standing core stability routine for posture and balance",
            "Quick morning shoulder mobility flow for desk workers",
            "Beginner reverse lunge control and knee alignment check",
        ],
        "life_philosophy": [
            "Quiet discipline builds lasting freedom",
            "Outgrowing comparison by measuring who you were six months ago",
            "Not every opinion deserves a reaction: protecting mental clarity",
            "How small unglamorous habits quietly reshape the direction of a year",
            "Patience is active steadiness, not passive waiting",
            "Choosing calm boundaries without guilt or anger",
            "Consistency on ordinary days matters more than bursts of intensity",
        ],
    }

    def _generate(category: str, count: int) -> list[dict[str, str]]:
        if count <= 0:
            return []
        cat_key = str(category or "").strip().lower()
        cat_meta = cats_cfg.get(cat_key) if isinstance(cats_cfg.get(cat_key), dict) else {}
        seeds = list(cat_meta.get("seed_themes") or [])
        for fallback in default_themes.get(cat_key, [f"{cat_key} daily focus"]):
            if fallback not in seeds:
                seeds.append(fallback)
        label = str(cat_meta.get("topic_label") or cat_key)
        out: list[dict[str, str]] = []
        for idx in range(count):
            theme = seeds[idx % len(seeds)]
            cycle = (idx // len(seeds)) + 1
            title = theme if cycle == 1 else f"{theme} (variation {cycle})"
            body = (
                f"[TEMPLATE_PLAN | Master Strategy: {cat_key}] Create 1 NEW vertical video "
                f"(9:16, 1080x1920, ~{target_dur}s) featuring canonical character {char_name} ({char_id}). "
                f"Topic: {label} — {title}. "
                f"Appearance: {appearance} Voice: {voice_style} Tone: {tone} "
                f"Note: deterministic template plan (no external LLM used)."
            )
            out.append({"title": title, "script_text": body, "source": "template_plan"})
        return out

    return _generate


def build_openai_script_generator(
    canonical_strategy: dict[str, Any] | None = None,
    *,
    model: str | None = None,
    client_factory: Callable[[], Any] | None = None,
) -> Callable[[str, int], list[dict[str, str]]] | None:
    """
    Adapts the repository's existing OpenAI Responses API (`muse_telebot/khach.py`)
    for TEXT-ONLY weekly script generation (zero Muse video credits).

    Returns None when credentials (`OPENAI_API_KEY`) or the `openai` package are
    unavailable (unless a mock `client_factory` is explicitly injected for tests).
    """
    if client_factory is None and not os.environ.get("OPENAI_API_KEY"):
        return None

    chosen_model = str(model or os.environ.get("OPENAI_SCRIPT_MODEL") or "gpt-6-luna").strip()
    strat = canonical_strategy or {}
    char_cfg = strat.get("canonical_character") if isinstance(strat.get("canonical_character"), dict) else {}
    char_name = str(char_cfg.get("display_name") or "Lieu Nhu Yen")
    char_tone = str(char_cfg.get("tone") or "calm, reflective, grounded")

    def _get_client() -> Any:
        if client_factory is not None:
            return client_factory()
        import openai  # lazy import so missing optional package never breaks bot startup

        return openai.OpenAI(timeout=60, max_retries=2)

    def _generate(category: str, count: int) -> list[dict[str, str]]:
        if count <= 0:
            return []
        client = _get_client()
        prompt = (
            f"Generate {count} distinct short-video text scripts for category '{category}' "
            f"using canonical character '{char_name}' (tone: {char_tone}). "
            f"Return strictly a JSON array of objects with keys 'title' and 'script_text'."
        )
        resp = client.responses.create(model=chosen_model, input=prompt)
        raw_text = str(getattr(resp, "output_text", "") or "").strip()
        if not raw_text:
            return []
        parsed = json.loads(raw_text)
        if not isinstance(parsed, list):
            return []
        out: list[dict[str, str]] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            body = str(item.get("script_text") or "").strip()
            if title and body:
                out.append({"title": title, "script_text": body})
        return out

    return _generate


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
                source=str(item.get("source") or "weekly_refill"),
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


def format_weekly_report(report: dict[str, Any]) -> str:
    """Renders a concise Telegram-ready report from actual DB counts."""
    status = str(report.get("status") or "UNKNOWN").upper()
    period = str(report.get("period_key") or "?")
    lines = [f"Weekly Script Bank Refill ({period}): {status}"]
    if status == "MISSING_PROVIDER":
        lines.append("Reason: No text-generation provider configured (Muse video credits NOT consumed).")
        return "\n".join(lines)
    if report.get("error"):
        lines.append(f"Error: {report['error']}")
    cats = report.get("categories") or {}
    for cat, stats in cats.items():
        if not isinstance(stats, dict):
            continue
        ok_flag = "OK" if stats.get("meets_target") else "SHORT"
        lines.append(
            f"- {cat}: before={stats.get('unused_before', 0)}, after={stats.get('unused_after', 0)}, "
            f"added={stats.get('added', 0)}, dup={stats.get('duplicates', 0)}, target={stats.get('target_min', 7)} [{ok_flag}]"
        )
    return "\n".join(lines)


class WeeklyScriptBankScheduler:
    """
    Background scheduler for Monday 07:00 Asia/Ho_Chi_Minh Script Bank refill.
    Follows the same daemon-thread pattern as DailyManagementReportScheduler:
      - At-most-once per ISO week (`period_key`), persisted in `script_bank_weekly_runs`.
      - Atomic BEGIN IMMEDIATE claim prevents concurrent double execution.
      - Safe catch-up after downtime (if Monday 07:00 VN was missed).
      - Honest MISSING_PROVIDER reporting when no text-generation provider is configured.
    """

    def __init__(
        self,
        bank: ScriptBank,
        *,
        generator_fn: Callable[[str, int], list[dict[str, str]]] | None = None,
        notify_fn: Callable[[str], Any] | None = None,
        categories: tuple[str, ...] = ("fitness", "life_philosophy"),
        target_min: int = DEFAULT_TARGET_MIN_SCRIPTS,
        poll_interval_seconds: float = 60.0,
        owner_id: str = "",
    ) -> None:
        self.bank = bank
        self.generator_fn = generator_fn
        self.notify_fn = notify_fn
        self.categories = tuple(categories)
        self.target_min = int(target_min)
        self.poll_interval_seconds = max(1.0, float(poll_interval_seconds))
        self.owner_id = owner_id or f"weekly-sb-{uuid.uuid4().hex[:8]}"
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def period_key(now: datetime | None = None) -> str:
        """ISO week key in Asia/Ho_Chi_Minh, e.g. '2026-W53'."""
        dt = _now_vn(now)
        iso_year, iso_week, _ = dt.isocalendar()
        return f"{iso_year}-W{iso_week:02d}"

    @staticmethod
    def is_refill_due(now: datetime | None = None) -> bool:
        """
        True from Monday 07:00 Asia/Ho_Chi_Minh onward within the ISO week
        (enables safe catch-up after downtime). False Monday 00:00–06:59 VN.
        """
        dt = _now_vn(now)
        if dt.weekday() == 0:
            return dt.hour > 7 or (dt.hour == 7 and dt.minute >= 0)
        return True  # Tue-Sun catch-up if current ISO week has no COMPLETED run

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def recover_stale_running(self, max_age_minutes: int = 30, now: datetime | None = None) -> int:
        """Marks stale interrupted RUNNING claims as FAILED so safe retry can proceed."""
        cur_dt = _now_vn(now)
        recovered = 0
        with self.bank._immediate_tx() as conn:
            rows = conn.execute(
                "SELECT period_key, started_at FROM script_bank_weekly_runs WHERE status='RUNNING'"
            ).fetchall()
            for row in rows:
                try:
                    started = datetime.fromisoformat(row["started_at"])
                    if started.tzinfo is None:
                        started = started.replace(tzinfo=VN_TZ)
                    age_min = (cur_dt - started.astimezone(VN_TZ)).total_seconds() / 60.0
                except ValueError:
                    age_min = float(max_age_minutes) + 1.0
                if age_min >= max_age_minutes:
                    conn.execute(
                        "UPDATE script_bank_weekly_runs SET status='FAILED', finished_at=?, error_detail='recovered_stale_running' WHERE period_key=?",
                        (cur_dt.isoformat(timespec="seconds"), row["period_key"]),
                    )
                    recovered += 1
        return recovered

    def _claim_period(self, pkey: str, now: datetime) -> tuple[bool, str]:
        ts = _now_vn(now).isoformat(timespec="seconds")
        with self.bank._immediate_tx() as conn:
            row = conn.execute(
                "SELECT status FROM script_bank_weekly_runs WHERE period_key=?",
                (pkey,),
            ).fetchone()
            if row:
                st = str(row["status"]).upper()
                if st == "COMPLETED":
                    return False, "already_completed"
                if st == "RUNNING":
                    return False, "already_running"
                conn.execute(
                    "UPDATE script_bank_weekly_runs SET status='RUNNING', owner_id=?, started_at=?, finished_at='', error_detail='' WHERE period_key=?",
                    (self.owner_id, ts, pkey),
                )
                return True, "claimed_retry"
            conn.execute(
                "INSERT INTO script_bank_weekly_runs(period_key, status, owner_id, started_at) VALUES (?, 'RUNNING', ?, ?)",
                (pkey, self.owner_id, ts),
            )
            return True, "claimed_new"

    def _finalize_period(self, pkey: str, status: str, report: dict[str, Any], error_detail: str = "", now: datetime | None = None) -> None:
        ts = _now_vn(now).isoformat(timespec="seconds")
        with self.bank._immediate_tx() as conn:
            conn.execute(
                "UPDATE script_bank_weekly_runs SET status=?, finished_at=?, report_json=?, error_detail=? WHERE period_key=?",
                (status, ts, json.dumps(report, ensure_ascii=False), error_detail[:500], pkey),
            )

    def run_once(self, now: datetime | None = None, *, force: bool = False) -> dict[str, Any]:
        dt = _now_vn(now)
        pkey = self.period_key(dt)
        if not force and not self.is_refill_due(dt):
            return {"status": "not_due", "period_key": pkey}

        claimed, reason = self._claim_period(pkey, dt)
        if not claimed:
            return {"status": reason, "period_key": pkey}

        if self.generator_fn is None:
            report = {"status": "MISSING_PROVIDER", "period_key": pkey, "categories": {}}
            self._finalize_period(pkey, "MISSING_PROVIDER", report, "no_text_generator_configured", now=dt)
            if self.notify_fn:
                self.notify_fn(format_weekly_report(report))
            return report

        try:
            raw_cats = self.bank.refill_all_categories(
                self.generator_fn,
                categories=self.categories,
                target_min=self.target_min,
                now=dt,
            )
            cats_out: dict[str, dict[str, Any]] = {}
            all_meet = True
            for cat, stats in raw_cats.items():
                after_db = self.bank.count_unused(cat)
                meets = after_db >= self.target_min
                if not meets:
                    all_meet = False
                cats_out[cat] = {
                    **stats,
                    "unused_after": after_db,
                    "target_min": self.target_min,
                    "meets_target": meets,
                }
            final_status = "COMPLETED" if all_meet else "FAILED"
            report = {
                "status": final_status,
                "period_key": pkey,
                "categories": cats_out,
                "all_meet_target": all_meet,
            }
            self._finalize_period(pkey, final_status, report, "" if all_meet else "below_target_after_refill", now=dt)
            if self.notify_fn:
                self.notify_fn(format_weekly_report(report))
            return report
        except Exception as exc:
            report = {"status": "FAILED", "period_key": pkey, "error": type(exc).__name__, "categories": {}}
            self._finalize_period(pkey, "FAILED", report, f"{type(exc).__name__}: {exc}", now=dt)
            if self.notify_fn:
                self.notify_fn(format_weekly_report(report))
            return report

    def start(self) -> bool:
        """Starts the single background scheduler thread (idempotent)."""
        if self.is_running():
            return False
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="WeeklyScriptBankScheduler", daemon=True)
        self._thread.start()
        return True

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.recover_stale_running()
                self.run_once()
            except Exception:
                pass
            self._stop_event.wait(self.poll_interval_seconds)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
