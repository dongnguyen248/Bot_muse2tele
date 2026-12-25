# -*- coding: utf-8 -*-
"""
Phase 2 — ONE MASTER BRAIN / FOUR MUSE WORKERS / ONE VIDEO PER DAY.

Design guarantees:
- Reuses existing SQLite WAL database (`social_manager/data/social_manager.db`).
- Zero new message brokers (no Redis/RabbitMQ/Kafka) and zero second Telegram bot.
- Disabled by default; importing starts zero threads, browser calls, or Muse calls.
- Global daily uniqueness key: `master:daily:<YYYY-MM-DD>` (Asia/Ho_Chi_Minh).
  Worker identity is an attribute of the campaign, NOT part of its uniqueness key.
- Canonical strategy (Lieu Nhu Yen) is strictly decoupled from worker browser sessions
  and credentials. Never copies cookies, tokens, or passwords between workers.
- Persistent atomic round-robin worker selection across 4 execution accounts.
  ONLY positively verified AVAILABLE workers may be selected. UNKNOWN != AVAILABLE.
- Fail-closed Video QA and Topic-to-Channel Route Guard before publishing.
  Blocks the known A1 mismatch (`life-philosophy` -> `daily-home-fit`).
- Zero blind retries on UNCERTAIN generation or UNCERTAIN publishing.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

from .publishing_guard import PublishingPolicyGuard
from .video_qa import validate_video_qa

PHASE2_SCHEMA_VERSION = 2
PHASE2_REQUIRED_TABLES = (
    "master_daily_campaigns",
    "muse_worker_registry",
    "master_rotation_state",
)

MIGRATION_HISTORY_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);
"""

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "social_manager.db"
DEFAULT_STRATEGY_CONFIG_PATH = Path(__file__).resolve().parent / "data" / "content_strategy.json"
DEFAULT_WORKER_REGISTRY_PATH = Path(__file__).resolve().parent / "data" / "worker_registry.json"

WORKER_STATES = (
    "AVAILABLE",
    "EXHAUSTED",
    "UNKNOWN",
    "OFFLINE",
    "DISABLED",
    "BUSY",
    "ERROR",
)

CAMPAIGN_STATES = (
    "PLANNED",
    "RESERVED",
    "GENERATING",
    "GENERATED",
    "QA_PASSED",
    "QA_REJECTED",
    "PUBLISHING",
    "PUBLISHED",
    "PARTIALLY_PUBLISHED",
    "BLOCKED",
    "FAILED",
    "UNCERTAIN",
)

REQUIRED_CHARACTER_FIELDS = (
    "character_id",
    "display_name",
    "appearance",
    "voice_style",
    "tone",
    "prompt_template",
)

MASTER_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS master_daily_campaigns (
    campaign_id TEXT PRIMARY KEY,
    business_date TEXT NOT NULL UNIQUE,
    correlation_id TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    strategy_version TEXT NOT NULL,
    character_id TEXT NOT NULL,
    selected_worker_id TEXT NOT NULL DEFAULT '',
    selected_profile TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL DEFAULT '',
    intended_platforms_json TEXT NOT NULL DEFAULT '[]',
    skipped_workers_json TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL DEFAULT 'PLANNED',
    asset_path TEXT NOT NULL DEFAULT '',
    asset_sha256 TEXT NOT NULL DEFAULT '',
    qa_status TEXT NOT NULL DEFAULT 'not_started',
    qa_notes TEXT NOT NULL DEFAULT '',
    route_guard_status TEXT NOT NULL DEFAULT 'not_checked',
    route_guard_reason TEXT NOT NULL DEFAULT '',
    publish_results_json TEXT NOT NULL DEFAULT '{}',
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 2,
    failure_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS muse_worker_registry (
    worker_id TEXT PRIMARY KEY,
    profile TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    browser_status TEXT NOT NULL DEFAULT 'UNKNOWN',
    quota_status TEXT NOT NULL DEFAULT 'UNKNOWN',
    health_state TEXT NOT NULL DEFAULT 'UNKNOWN',
    lease_campaign_id TEXT NOT NULL DEFAULT '',
    lease_acquired_at TEXT NOT NULL DEFAULT '',
    last_attempted_at TEXT NOT NULL DEFAULT '',
    last_succeeded_at TEXT NOT NULL DEFAULT '',
    cooldown_until TEXT NOT NULL DEFAULT '',
    failure_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS master_rotation_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_worker_id TEXT NOT NULL DEFAULT '',
    last_campaign_id TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
"""


def now_vn_iso(now: datetime | None = None) -> str:
    dt = (now.astimezone(VN_TZ) if (now and now.tzinfo) else (now.replace(tzinfo=VN_TZ) if now else datetime.now(VN_TZ)))
    return dt.isoformat(timespec="seconds")


def business_date_vn(now: datetime | None = None, tz_name: str = "Asia/Ho_Chi_Minh") -> str:
    tz = ZoneInfo(tz_name)
    dt = (now.astimezone(tz) if (now and now.tzinfo) else (now.replace(tzinfo=tz) if now else datetime.now(tz)))
    return dt.strftime("%Y-%m-%d")


def global_daily_job_key(day: str) -> str:
    """Global daily uniqueness key — worker identity is NEVER part of this key."""
    return f"master:daily:{str(day).strip()}"


def file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------- Canonical Master Strategy Validation ----------


def validate_master_strategy(raw: Any) -> dict[str, Any]:
    """
    Validates the canonical Lieu Nhu Yen master strategy config.
    Returns `{status, valid, enabled, errors, config}` where status is one of:
      `valid_enabled` | `valid_disabled` | `invalid`.
    """
    errors: list[str] = []
    if not isinstance(raw, dict):
        return {"status": "invalid", "valid": False, "enabled": False, "errors": ["config_must_be_object"], "config": {}}

    for req in ("strategy_id", "version", "timezone", "daily_limit", "rotation", "platforms"):
        if raw.get(req) in (None, "", []):
            errors.append(f"missing_required_field:{req}")

    if raw.get("daily_limit") != 1:
        errors.append("daily_limit_must_equal_1")

    tz_name = str(raw.get("timezone") or "")
    if tz_name:
        try:
            ZoneInfo(tz_name)
        except Exception:
            errors.append(f"invalid_timezone:{tz_name}")

    char = raw.get("canonical_character")
    if not isinstance(char, dict):
        errors.append("missing_required_field:canonical_character")
    else:
        for cf in REQUIRED_CHARACTER_FIELDS:
            if not str(char.get(cf) or "").strip():
                errors.append(f"missing_character_field:{cf}")

    cats = raw.get("categories")
    if not isinstance(cats, dict) or not cats:
        errors.append("missing_required_field:categories")
    else:
        for rcat in (raw.get("rotation") or []):
            if rcat not in cats:
                errors.append(f"rotation_category_undefined:{rcat}")

    # Forbid embedding secrets in tracked/shared strategy JSON
    forbidden_keys = {"password", "cookies", "session_token", "api_key", "telegram_bot_token"}
    lower_keys = {str(k).lower() for k in raw.keys()}
    leaked = sorted(forbidden_keys & lower_keys)
    if leaked:
        errors.append(f"forbidden_secret_fields:{','.join(leaked)}")

    if errors:
        return {"status": "invalid", "valid": False, "enabled": False, "errors": errors, "config": {}}

    enabled = bool(raw.get("enabled", False))
    return {
        "status": "valid_enabled" if enabled else "valid_disabled",
        "valid": True,
        "enabled": enabled,
        "errors": [],
        "config": dict(raw),
    }


def load_master_strategy(path: Path | str | None = None) -> dict[str, Any]:
    p = Path(path) if path is not None else DEFAULT_STRATEGY_CONFIG_PATH
    if not p.is_file():
        return {
            "status": "missing",
            "valid": False,
            "enabled": False,
            "path": str(p),
            "errors": [f"config_file_not_found:{p.name}"],
            "config": {},
        }
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {
            "status": "invalid",
            "valid": False,
            "enabled": False,
            "path": str(p),
            "errors": [f"config_parse_error:{type(exc).__name__}"],
            "config": {},
        }
    res = validate_master_strategy(raw)
    res["path"] = str(p)
    return res


def build_canonical_prompt(strategy: dict[str, Any], category: str, topic: str) -> str:
    """Renders the canonical Lieu Nhu Yen prompt regardless of which worker executes."""
    char = strategy["canonical_character"]
    tmpl = str(char["prompt_template"])
    return tmpl.format(
        character_name=char["display_name"],
        character_id=char["character_id"],
        appearance=char["appearance"],
        voice_style=char["voice_style"],
        tone=char["tone"],
        category=category,
        topic=topic,
        target_duration=int(strategy.get("target_duration_seconds") or 30),
    )


# ---------- Fail-Closed Topic-to-Channel Route Guard ----------


def validate_publishing_route(
    category: str,
    destinations: dict[str, list[str]],
    channel_topics: dict[str, list[str]],
) -> tuple[bool, str]:
    """
    Fail-closed guard delegating to shared PublishingPolicyGuard.
    Never mutates post_map.json or A1 config.
    """
    verdict = PublishingPolicyGuard.validate(
        content_category=category,
        destination=destinations,
        channel_topic_mapping=channel_topics,
    )
    if verdict["allowed"]:
        return True, verdict["reason_code"]
    return False, f"{verdict['reason_code']}:{verdict['detail']}"


# ---------- Explicit Versioned Database Migrations (Phase 2.1) ----------


def check_phase2_schema(db_path: Path | str | None = None) -> dict[str, Any]:
    """
    Strictly read-only schema check. NEVER creates or modifies tables.
    Returns `{ready, status, schema_version, missing_tables}`.
    """
    p = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    if not p.is_file():
        return {
            "ready": False,
            "status": "MIGRATION_REQUIRED",
            "schema_version": 0,
            "missing_tables": list(PHASE2_REQUIRED_TABLES),
        }
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5.0)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        missing = [t for t in PHASE2_REQUIRED_TABLES if t not in tables]
        ver = 0
        if "schema_migrations" in tables:
            row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
            ver = int(row[0] or 0) if row else 0
        ready = (len(missing) == 0)
        return {
            "ready": ready,
            "status": "READY" if ready else "MIGRATION_REQUIRED",
            "schema_version": ver,
            "missing_tables": missing,
        }
    except Exception as exc:
        return {
            "ready": False,
            "status": "MIGRATION_REQUIRED",
            "schema_version": 0,
            "missing_tables": list(PHASE2_REQUIRED_TABLES),
            "error": f"{type(exc).__name__}:{exc}",
        }
    finally:
        if conn is not None:
            conn.close()


def apply_phase2_migrations(db_path: Path | str | None = None) -> dict[str, Any]:
    """
    Explicit, atomic, idempotent Phase 2 schema migration.
    NEVER invoked automatically during normal bot startup.
    """
    p = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    ts = now_vn_iso()
    conn = sqlite3.connect(str(p), timeout=15.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(MIGRATION_HISTORY_SQL.strip())
        for stmt in MASTER_SCHEMA_SQL.strip().split(";"):
            s = stmt.strip()
            if s:
                conn.execute(s)
        conn.execute(
            "INSERT OR IGNORE INTO master_rotation_state(id, last_worker_id, last_campaign_id, updated_at) "
            "VALUES (1, '', '', ?)",
            (ts,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
            (PHASE2_SCHEMA_VERSION, "phase2_four_muse_workers_master", ts),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    # Verify integrity after migration
    vcon = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5.0)
    try:
        integrity = vcon.execute("PRAGMA integrity_check;").fetchone()[0]
    finally:
        vcon.close()
    state = check_phase2_schema(p)
    return {**state, "integrity_check": integrity, "applied_at": ts}


# ---------- Master Daily Coordinator & Worker Pool ----------


class MasterDailyCoordinator:
    """
    Authoritative SQLite-backed coordinator implementing:
      - Global daily uniqueness (`master:daily:<YYYY-MM-DD>`)
      - Persistent atomic round-robin worker selection across 4 Muse accounts
      - Explicit worker health (UNKNOWN != AVAILABLE)
      - Canonical strategy injection independent of worker identity
      - Fail-closed QA + topic route guard before multi-platform publishing
      - Crash-safe recovery without blind regeneration or republishing
    """

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        auto_migrate: bool = False,
        script_bank: Any | None = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
        self.script_bank = script_bank
        self._lock = threading.Lock()
        # Phase 2.1: NEVER implicitly create tables on normal startup unless explicitly opted in.
        if auto_migrate:
            apply_phase2_migrations(self.db_path)

    def schema_status(self) -> dict[str, Any]:
        return check_phase2_schema(self.db_path)

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=15000;")
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    # ---------- Worker Registry ----------

    def register_workers(self, workers: list[dict[str, Any]], now: datetime | None = None) -> None:
        ts = now_vn_iso(now)
        with self._immediate_tx() as conn:
            for w in workers:
                wid = str(w["worker_id"]).strip()
                prof = str(w["profile"]).strip()
                enabled = 1 if w.get("enabled", True) else 0
                conn.execute(
                    """
                    INSERT INTO muse_worker_registry(worker_id, profile, enabled, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(worker_id) DO UPDATE SET
                        profile=excluded.profile,
                        enabled=excluded.enabled,
                        updated_at=excluded.updated_at
                    """,
                    (wid, prof, enabled, ts),
                )

    def update_worker_health(
        self,
        worker_id: str,
        *,
        browser_status: str | None = None,
        quota_status: str | None = None,
        last_error: str | None = None,
        cooldown_until: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        ts = now_vn_iso(now)
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM muse_worker_registry WHERE worker_id=?", (worker_id,)).fetchone()
            if not row:
                return None
            b_st = str(browser_status if browser_status is not None else row["browser_status"]).upper()
            q_st = str(quota_status if quota_status is not None else row["quota_status"]).upper()
            err = str(last_error if last_error is not None else row["last_error"])
            cd = str(cooldown_until if cooldown_until is not None else row["cooldown_until"])
            health = self._derive_health(bool(row["enabled"]), b_st, q_st, str(row["lease_campaign_id"]), cd, ts)
            conn.execute(
                """
                UPDATE muse_worker_registry
                SET browser_status=?, quota_status=?, health_state=?, last_error=?, cooldown_until=?, updated_at=?
                WHERE worker_id=?
                """,
                (b_st, q_st, health, err, cd, ts, worker_id),
            )
            return dict(conn.execute("SELECT * FROM muse_worker_registry WHERE worker_id=?", (worker_id,)).fetchone())

    @staticmethod
    def _derive_health(
        enabled: bool,
        browser_status: str,
        quota_status: str,
        lease_campaign_id: str,
        cooldown_until: str,
        now_iso: str,
    ) -> str:
        if not enabled:
            return "DISABLED"
        if lease_campaign_id:
            return "BUSY"
        if cooldown_until and cooldown_until > now_iso:
            return "ERROR"
        if browser_status == "OFFLINE":
            return "OFFLINE"
        if quota_status == "EXHAUSTED":
            return "EXHAUSTED"
        if quota_status in ("ERROR", "CHECK_ERROR", "SESSION_ERROR") or browser_status == "ERROR":
            return "ERROR"
        # UNKNOWN != AVAILABLE: ONLY positively verified online + available is eligible!
        if browser_status == "ONLINE" and quota_status in ("AVAILABLE", "CONFIRMED_AVAILABLE", "RECOVERY_CONFIRMED"):
            return "AVAILABLE"
        return "UNKNOWN"

    def list_workers(self) -> list[dict[str, Any]]:
        with self._immediate_tx() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM muse_worker_registry ORDER BY worker_id").fetchall()]

    def get_campaign(self, business_date: str) -> dict[str, Any] | None:
        with self._immediate_tx() as conn:
            r = conn.execute("SELECT * FROM master_daily_campaigns WHERE business_date=?", (business_date,)).fetchone()
            return dict(r) if r else None

    # ---------- Topic Rotation ----------

    @staticmethod
    def select_category_and_topic(strategy: dict[str, Any], day: str, used_topics: set[str]) -> tuple[str, str]:
        rotation = [str(c) for c in (strategy.get("rotation") or [])]
        anchor = date.fromisoformat(str(strategy.get("rotation_start_date") or day))
        cur = date.fromisoformat(day)
        idx = max(0, (cur - anchor).days) % len(rotation)
        cat = rotation[idx]
        seeds = list((strategy.get("categories") or {}).get(cat, {}).get("seed_themes") or [])
        topic = next((t for t in seeds if t not in used_topics), seeds[idx % len(seeds)] if seeds else cat)
        return cat, topic

    # ---------- Atomic Global Daily Plan + Round-Robin Worker Reserve ----------

    def plan_and_reserve_daily_campaign(
        self,
        strategy_result: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """
        Atomically creates AT MOST ONE daily campaign per Asia/Ho_Chi_Minh date
        (`master:daily:<YYYY-MM-DD>`) and reserves the next eligible AVAILABLE worker
        using persistent round-robin rotation.
        """
        schema = self.schema_status()
        if not schema["ready"]:
            return {
                "status": "MIGRATION_REQUIRED",
                "reason": "missing_tables:" + ",".join(schema.get("missing_tables") or []),
                "campaign": None,
            }
        if not strategy_result.get("valid"):
            return {
                "status": "BLOCKED",
                "reason": "invalid_or_missing_strategy:" + ",".join(strategy_result.get("errors") or []),
                "campaign": None,
            }
        if not strategy_result.get("enabled"):
            return {"status": "BLOCKED", "reason": "strategy_disabled", "campaign": None}

        cfg = strategy_result["config"]
        tz_name = str(cfg.get("timezone") or "Asia/Ho_Chi_Minh")
        day = business_date_vn(now, tz_name)
        cid = global_daily_job_key(day)
        ts = now_vn_iso(now)

        with self._immediate_tx() as conn:
            existing = conn.execute("SELECT * FROM master_daily_campaigns WHERE business_date=?", (day,)).fetchone()
            if existing:
                return {"status": "EXISTING", "reason": "daily_campaign_already_exists", "campaign": dict(existing)}

            used_rows = conn.execute("SELECT topic FROM master_daily_campaigns WHERE topic != ''").fetchall()
            used_topics = {str(r["topic"]) for r in used_rows}
            category, topic = self.select_category_and_topic(cfg, day, used_topics)
            prompt = build_canonical_prompt(cfg, category, topic)
            corr = f"ct-{day.replace('-', '')}-{uuid.uuid4().hex[:6]}"
            char_id = str(cfg["canonical_character"]["character_id"])
            platforms = list(cfg.get("platforms") or [])

            # Round-robin worker scan
            workers = [dict(r) for r in conn.execute("SELECT * FROM muse_worker_registry ORDER BY worker_id").fetchall()]
            rot = conn.execute("SELECT last_worker_id FROM master_rotation_state WHERE id=1").fetchone()
            last_wid = str(rot["last_worker_id"] if rot else "")
            if workers and last_wid:
                ids = [w["worker_id"] for w in workers]
                if last_wid in ids:
                    start = (ids.index(last_wid) + 1) % len(workers)
                    ordered = workers[start:] + workers[:start]
                else:
                    ordered = workers
            else:
                ordered = workers

            skipped: list[dict[str, str]] = []
            selected: dict[str, Any] | None = None
            for w in ordered:
                h = self._derive_health(
                    bool(w["enabled"]),
                    str(w["browser_status"]).upper(),
                    str(w["quota_status"]).upper(),
                    str(w["lease_campaign_id"]),
                    str(w["cooldown_until"]),
                    ts,
                )
                if h == "AVAILABLE":
                    selected = w
                    break
                skipped.append({"worker_id": w["worker_id"], "profile": w["profile"], "reason": h})

            if selected is None:
                conn.execute(
                    """
                    INSERT INTO master_daily_campaigns(
                        campaign_id, business_date, correlation_id, strategy_id, strategy_version,
                        character_id, selected_worker_id, selected_profile, category, topic, prompt,
                        intended_platforms_json, skipped_workers_json, state, failure_reason, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, '', '', ?, ?, ?, ?, ?, 'BLOCKED', 'no_eligible_worker', ?, ?)
                    """,
                    (
                        cid, day, corr, str(cfg["strategy_id"]), str(cfg["version"]), char_id,
                        category, topic, prompt, json.dumps(platforms), json.dumps(skipped), ts, ts,
                    ),
                )
                row = dict(conn.execute("SELECT * FROM master_daily_campaigns WHERE campaign_id=?", (cid,)).fetchone())
                return {"status": "BLOCKED", "reason": "no_eligible_worker", "skipped": skipped, "campaign": row}

            # Atomically reserve worker + persist rotation + create campaign
            conn.execute(
                """
                UPDATE muse_worker_registry
                SET lease_campaign_id=?, lease_acquired_at=?, health_state='BUSY', last_attempted_at=?, updated_at=?
                WHERE worker_id=?
                """,
                (cid, ts, ts, ts, selected["worker_id"]),
            )
            conn.execute(
                "UPDATE master_rotation_state SET last_worker_id=?, last_campaign_id=?, updated_at=? WHERE id=1",
                (selected["worker_id"], cid, ts),
            )
            conn.execute(
                """
                INSERT INTO master_daily_campaigns(
                    campaign_id, business_date, correlation_id, strategy_id, strategy_version,
                    character_id, selected_worker_id, selected_profile, category, topic, prompt,
                    intended_platforms_json, skipped_workers_json, state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RESERVED', ?, ?)
                """,
                (
                    cid, day, corr, str(cfg["strategy_id"]), str(cfg["version"]), char_id,
                    selected["worker_id"], selected["profile"], category, topic, prompt,
                    json.dumps(platforms), json.dumps(skipped), ts, ts,
                ),
            )
            row = dict(conn.execute("SELECT * FROM master_daily_campaigns WHERE campaign_id=?", (cid,)).fetchone())
            return {"status": "RESERVED", "reason": "selected_eligible_worker", "skipped": skipped, "campaign": row}

    def release_worker_lease(
        self,
        worker_id: str,
        campaign_id: str,
        *,
        succeeded: bool = False,
        quota_status: str | None = None,
        last_error: str = "",
        now: datetime | None = None,
    ) -> None:
        ts = now_vn_iso(now)
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM muse_worker_registry WHERE worker_id=?", (worker_id,)).fetchone()
            if not row or str(row["lease_campaign_id"]) != campaign_id:
                return
            q_st = str(quota_status if quota_status is not None else row["quota_status"]).upper()
            health = self._derive_health(bool(row["enabled"]), str(row["browser_status"]).upper(), q_st, "", str(row["cooldown_until"]), ts)
            last_ok = ts if succeeded else str(row["last_succeeded_at"])
            fails = 0 if succeeded else int(row["failure_count"]) + 1
            conn.execute(
                """
                UPDATE muse_worker_registry
                SET lease_campaign_id='', lease_acquired_at='', quota_status=?, health_state=?,
                    last_succeeded_at=?, failure_count=?, last_error=?, updated_at=?
                WHERE worker_id=?
                """,
                (q_st, health, last_ok, fails, last_error, ts, worker_id),
            )

    # ---------- End-to-End Execution Pipeline (Mock/Real Adapter Safe) ----------

    def execute_campaign(
        self,
        business_date: str,
        *,
        dispatch_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        qa_fn: Callable[[str], tuple[bool, str]] | None = None,
        destinations: dict[str, list[str]] | None = None,
        channel_topics: dict[str, list[str]] | None = None,
        publish_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """
        Executes a RESERVED campaign strictly through:
          RESERVED -> GENERATING -> GENERATED -> QA_PASSED -> PUBLISHING -> PUBLISHED.
        Refuses blind retry on UNCERTAIN, refuses publishing without QA + Route Guard.
        """
        ts = now_vn_iso(now)
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM master_daily_campaigns WHERE business_date=?", (business_date,)).fetchone()
            if not row:
                return {"status": "NOT_FOUND"}
            camp = dict(row)

        if camp["state"] in ("BLOCKED", "UNCERTAIN", "PUBLISHED", "QA_REJECTED", "FAILED"):
            return {"status": camp["state"], "campaign": camp}
        if camp["state"] in ("GENERATING", "PUBLISHING"):
            # Crash recovery: NEVER blindly regenerate or republish!
            with self._immediate_tx() as conn:
                conn.execute(
                    "UPDATE master_daily_campaigns SET state='UNCERTAIN', failure_reason=?, updated_at=? WHERE campaign_id=?",
                    (f"interrupted_in_{camp['state']}_requires_reconciliation", ts, camp["campaign_id"]),
                )
                camp = dict(conn.execute("SELECT * FROM master_daily_campaigns WHERE campaign_id=?", (camp["campaign_id"],)).fetchone())
            return {"status": "UNCERTAIN", "campaign": camp}

        # Step 5: Generate (only from RESERVED)
        if camp["state"] == "RESERVED":
            if dispatch_fn is None:
                return {"status": "RESERVED", "reason": "no_dispatch_fn", "campaign": camp}
            reserved_script: dict[str, Any] | None = None
            if self.script_bank is not None:
                reserved_script = self.script_bank.reserve_next(camp["category"], camp["campaign_id"], now=now)
                if reserved_script is not None:
                    camp["script_id"] = reserved_script["script_id"]
                    camp["script_text"] = reserved_script["script_text"]
            with self._immediate_tx() as conn:
                conn.execute(
                    "UPDATE master_daily_campaigns SET state='GENERATING', updated_at=? WHERE campaign_id=? AND state='RESERVED'",
                    (ts, camp["campaign_id"]),
                )
            try:
                gen = dispatch_fn(camp) or {}
            except Exception as exc:
                if self.script_bank is not None and reserved_script is not None:
                    self.script_bank.mark_uncertain(reserved_script["script_id"], camp["campaign_id"])
                self._set_campaign(camp["campaign_id"], state="UNCERTAIN", failure_reason=f"dispatch_exception:{type(exc).__name__}", now=now)
                return {"status": "UNCERTAIN", "campaign": self.get_campaign(business_date)}

            gen_status = str(gen.get("status") or "").lower()
            if gen_status == "uncertain":
                if self.script_bank is not None and reserved_script is not None:
                    self.script_bank.mark_uncertain(reserved_script["script_id"], camp["campaign_id"])
                self._set_campaign(camp["campaign_id"], state="UNCERTAIN", failure_reason=str(gen.get("reason") or "external_uncertain"), now=now)
                return {"status": "UNCERTAIN", "campaign": self.get_campaign(business_date)}
            if gen_status == "quota_exhausted":
                if self.script_bank is not None and reserved_script is not None:
                    self.script_bank.release_reservation(reserved_script["script_id"], camp["campaign_id"])
                self.release_worker_lease(camp["selected_worker_id"], camp["campaign_id"], succeeded=False, quota_status="EXHAUSTED", last_error="quota_exhausted", now=now)
                self._set_campaign(camp["campaign_id"], state="FAILED", failure_reason="external_quota_exhausted", now=now)
                return {"status": "FAILED", "campaign": self.get_campaign(business_date)}
            if gen_status != "completed" or not gen.get("video_path"):
                if self.script_bank is not None and reserved_script is not None:
                    self.script_bank.release_reservation(reserved_script["script_id"], camp["campaign_id"])
                self.release_worker_lease(camp["selected_worker_id"], camp["campaign_id"], succeeded=False, last_error=str(gen.get("reason") or "generation_failed"), now=now)
                self._set_campaign(
                    camp["campaign_id"],
                    state="FAILED",
                    failure_reason=str(gen.get("reason") or "generation_failed"),
                    retry_count=int(camp["retry_count"]) + 1,
                    now=now,
                )
                return {"status": "FAILED", "campaign": self.get_campaign(business_date)}

            if self.script_bank is not None and reserved_script is not None:
                self.script_bank.mark_consumed(reserved_script["script_id"], camp["campaign_id"], now=now)
            vpath = str(gen["video_path"])
            sha = str(gen.get("media_sha256") or "") or (file_sha256(vpath) if Path(vpath).is_file() else "")
            self._set_campaign(camp["campaign_id"], state="GENERATED", asset_path=vpath, asset_sha256=sha, now=now)
            self.release_worker_lease(camp["selected_worker_id"], camp["campaign_id"], succeeded=True, now=now)
            camp = self.get_campaign(business_date) or camp

        # Step 6: Fail-closed Video QA
        if camp["state"] == "GENERATED":
            checker = qa_fn or validate_video_qa
            qa_ok, qa_notes = checker(camp["asset_path"])
            if not qa_ok:
                self._set_campaign(camp["campaign_id"], state="QA_REJECTED", qa_status="failed", qa_notes=str(qa_notes), failure_reason=f"qa_failed:{qa_notes}", now=now)
                return {"status": "QA_REJECTED", "campaign": self.get_campaign(business_date)}
            self._set_campaign(camp["campaign_id"], state="QA_PASSED", qa_status="passed", qa_notes=str(qa_notes), now=now)
            camp = self.get_campaign(business_date) or camp

        # Step 7: Fail-closed Topic-to-Channel Route Guard
        if camp["state"] == "QA_PASSED":
            r_ok, r_reason = validate_publishing_route(
                camp["category"],
                destinations or {},
                channel_topics or {},
            )
            if not r_ok:
                self._set_campaign(
                    camp["campaign_id"],
                    state="BLOCKED",
                    route_guard_status="blocked",
                    route_guard_reason=r_reason,
                    failure_reason=r_reason,
                    now=now,
                )
                return {"status": "BLOCKED", "reason": r_reason, "campaign": self.get_campaign(business_date)}
            self._set_campaign(camp["campaign_id"], route_guard_status="passed", route_guard_reason=r_reason, now=now)
            if publish_fn is None:
                return {"status": "QA_PASSED", "campaign": self.get_campaign(business_date)}

            # Step 8: Publish the SAME approved asset to each destination (idempotent)
            self._set_campaign(camp["campaign_id"], state="PUBLISHING", now=now)
            results: dict[str, Any] = json.loads(camp["publish_results_json"] or "{}")
            has_uncertain = False
            has_failed = False
            has_published = False
            for plat, ids in (destinations or {}).items():
                for dest_id in (ids or []):
                    pkey = f"{plat}:{dest_id}"
                    prev = results.get(pkey) or {}
                    if prev.get("status") in ("published", "uncertain"):
                        if prev["status"] == "published":
                            has_published = True
                        else:
                            has_uncertain = True
                        continue
                    try:
                        pr = publish_fn({
                            "campaign_id": camp["campaign_id"],
                            "correlation_id": camp["correlation_id"],
                            "platform": plat,
                            "destination": dest_id,
                            "video_path": camp["asset_path"],
                            "media_sha256": camp["asset_sha256"],
                            "category": camp["category"],
                            "topic": camp["topic"],
                        }) or {}
                    except Exception as exc:
                        pr = {"status": "uncertain", "error": f"{type(exc).__name__}:{exc}"}
                    st_p = str(pr.get("status") or "uncertain").lower()
                    results[pkey] = {**pr, "status": st_p}
                    if st_p == "published":
                        has_published = True
                    elif st_p == "uncertain":
                        has_uncertain = True
                    else:
                        has_failed = True

            if has_uncertain:
                final_state = "UNCERTAIN"
            elif has_published and has_failed:
                final_state = "PARTIALLY_PUBLISHED"
            elif has_published:
                final_state = "PUBLISHED"
            else:
                final_state = "FAILED"

            self._set_campaign(camp["campaign_id"], state=final_state, publish_results_json=json.dumps(results), now=now)
            return {"status": final_state, "publish_results": results, "campaign": self.get_campaign(business_date)}

        return {"status": camp["state"], "campaign": camp}

    def _set_campaign(self, campaign_id: str, *, now: datetime | None = None, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = now_vn_iso(now)
        cols = ", ".join(f"{k}=?" for k in fields.keys())
        vals = list(fields.values()) + [campaign_id]
        with self._immediate_tx() as conn:
            conn.execute(f"UPDATE master_daily_campaigns SET {cols} WHERE campaign_id=?", vals)

    def readiness_snapshot(self, strategy_result: dict[str, Any]) -> dict[str, Any]:
        """Honest readiness summary for /health and daily report (no false ACTIVE)."""
        schema = self.schema_status()
        if not schema["ready"]:
            return {
                "schema_status": "MIGRATION_REQUIRED",
                "missing_tables": schema.get("missing_tables") or [],
                "strategy_status": strategy_result.get("status"),
                "strategy_enabled": bool(strategy_result.get("enabled")),
                "strategy_valid": bool(strategy_result.get("valid")),
                "strategy_errors": list(strategy_result.get("errors") or []),
                "workers_total": 0,
                "workers_eligible": [],
                "workers": [],
            }
        workers = self.list_workers()
        eligible = [w["worker_id"] for w in workers if w["health_state"] == "AVAILABLE"]
        return {
            "schema_status": "READY",
            "schema_version": schema.get("schema_version", 0),
            "strategy_status": strategy_result.get("status"),
            "strategy_enabled": bool(strategy_result.get("enabled")),
            "strategy_valid": bool(strategy_result.get("valid")),
            "strategy_errors": list(strategy_result.get("errors") or []),
            "workers_total": len(workers),
            "workers_eligible": eligible,
            "workers": [
                {
                    "worker_id": w["worker_id"],
                    "profile": w["profile"],
                    "health_state": w["health_state"],
                    "browser_status": w["browser_status"],
                    "quota_status": w["quota_status"],
                }
                for w in workers
            ],
        }


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Phase 2 Master Strategy explicit DB migration tool")
    ap.add_argument("command", choices=("status", "migrate"))
    ap.add_argument("--db", default=str(DEFAULT_DB_PATH), help="Path to SQLite database")
    args = ap.parse_args()
    res = check_phase2_schema(args.db) if args.command == "status" else apply_phase2_migrations(args.db)
    print(json.dumps(res, indent=2, ensure_ascii=False))
