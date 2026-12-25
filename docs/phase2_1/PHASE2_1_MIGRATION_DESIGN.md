# Phase 2.1 — Explicit Database Migration Design

- **Removed implicit DDL:** `MasterDailyCoordinator.__init__(db_path, auto_migrate=False)` no longer creates tables on normal bot startup.
- **Schema version:** `PHASE2_SCHEMA_VERSION = 2`
- **Tracked in:** `schema_migrations(version PRIMARY KEY, name, applied_at)`.
- **Explicit helpers:**
  - `check_phase2_schema(db_path)` — strictly read-only (`mode=ro`), returns `READY` or `MIGRATION_REQUIRED` + `missing_tables`.
  - `apply_phase2_migrations(db_path)` — atomic `BEGIN IMMEDIATE` transaction creating `schema_migrations`, `master_daily_campaigns`, `muse_worker_registry`, `master_rotation_state` + post-migration `PRAGMA integrity_check`.
- **CLI:**
  ```bash
  python -m social_manager.master_strategy status --db /opt/Muse2Tele/social_manager/data/social_manager.db
  python -m social_manager.master_strategy migrate --db /opt/Muse2Tele/social_manager/data/social_manager.db
  ```
- **Missing schema behavior:** `plan_and_reserve_daily_campaign()` and `readiness_snapshot()` explicitly return `MIGRATION_REQUIRED` without mutating DB.
- **Backup before prod migration:** SQLite online `.backup` API to `/opt/Muse2Tele/backups/`.
- **Rollback:** Code revert only; 3 additive tables + `schema_migrations` remain safely unused.
