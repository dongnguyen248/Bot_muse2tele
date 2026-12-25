# Phase 2 — Rollback Plan

1. **Feature flag rollback (fastest):** Set `"enabled": false` in `social_manager/data/content_strategy.json` (or remove the file) and restart only `muse_telebot.py`. Strategy immediately reverts to `valid_disabled` / `missing` (zero jobs created).
2. **Code rollback:** Revert `social_manager/unified_orchestrator.py` and `muse_telebot/muse_telebot.py` from timestamped pre-deploy backup and remove `social_manager/master_strategy.py`; restart only `muse_telebot.py`.
3. **Additive migration rollback:** New tables (`master_daily_campaigns`, `muse_worker_registry`, `master_rotation_state`) are strictly additive and do not alter any existing tables. Rollback requires **no** database restore — leave tables empty/ignored for forensic audit.
4. **Recovery guidance:** Any campaign in `UNCERTAIN` state requires explicit manual check before re-enabling or clearing leases. Never delete `publishing_jobs`, `posted_history.json`, or FoxProfile browser profiles.
