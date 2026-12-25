# Phase 2 — Gap Analysis

| Audit Finding | Actual Source Root Cause | Fix Implemented (Branch Only) | Remaining Issue / Production Action |
| :--- | :--- | :--- | :--- |
| **Content strategy effectively disabled** | `muse_telebot.py:106` called `UnifiedChannelManager()` without `strategy_config`, and `social_manager/data/content_strategy.json` does not exist on VPS → `enabled: False` | `UnifiedChannelManager` now calls `load_master_strategy()`, validates schema, exposes `strategy_config_result`, and logs exact status on startup | Owner must review & create production `content_strategy.json` explicitly |
| **`poll_interval_seconds` ignored** | `muse_telebot.py:15127` did not pass `interval_seconds` to `StageDOrchestratorLoop` (defaulted to `300s`) | Passed `interval_seconds=float(cm_config.get("poll_interval_seconds") or 300.0)` | Will apply on approved future deploy |
| **Profile-scoped daily key** | Legacy `content_strategy_jobs` used `<profile>:daily:<YYYY-MM-DD>` | Added `master_daily_campaigns` with global key `master:daily:<YYYY-MM-DD>` and `UNIQUE(business_date)` | Rollout requires additive table creation on approved deploy |
| **No persistent worker registry** | No table tracked `worker_id`, lease, cooldown, health across restarts | Added `muse_worker_registry` + `master_rotation_state` + atomic `BEGIN IMMEDIATE` round-robin | Populate 4 workers with real readiness checks during rollout |
| **A1 cross-topic mismatch** | `post_map.json` `A1` (`dacdong.na`/`life-philosophy`) routes to `daily-home-fit` with no guard | Added fail-closed `validate_publishing_route()` blocking cross-topic publishes | Legacy `A1` in production `post_map.json` remains untouched (owner decision) |
| **Silent no-op loop startup** | Log only printed `StageDOrchestratorLoop started` | Startup log now includes `interval`, `strategy_status`, and `strategy_errors` | Deploy required |
