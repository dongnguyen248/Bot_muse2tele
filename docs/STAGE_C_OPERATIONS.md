# Stage C — Operations Guide & Rollback Runbook

Stage C wires the **Unified AI Channel Manager** Telegram command interface and optional `DailyManagementReportScheduler` into `muse_telebot/muse_telebot.py` while keeping **`orchestrator_owner = "legacy"`** and **all automation flags `false`**.

## 1. Safe Default Configuration

Location (optional): `social_manager/data/channel_manager.json` (template: [channel_manager.example.json](../social_manager/channel_manager.example.json)).

| Flag / Setting | Default | Effect |
| :--- | :--- | :--- |
| `orchestrator_owner` | `"legacy"` | Authoritative owner in `social_manager.db` `settings` table. Legacy `auto_post.py` remains the only publishing owner. |
| `content_strategy_enabled` | `false` | Enables PR1/PR2 alternating daily strategy flag. |
| `video_automation_enabled` | `false` | Enables automated video generation flag. |
| `analytics_enabled` | `false` | Required together with `daily_report_scheduler_enabled` to run scheduled management reports. |
| `daily_report_scheduler_enabled` | `false` | Starts `DailyManagementReportScheduler` at bot startup (one-shot daemon thread, stopped cleanly on exit). |
| `timezone` | `"Asia/Ho_Chi_Minh"` | Reporting timezone. |
| `report_time` | `"20:00"` | Daily report trigger time (separate from legacy `/thongke` 08:00/20:00). |

## 2. Integrated Commands (Zero Duplicates)

- **Overview & Ops:** `/dashboard`, `/health` (read-only), `/cm_help`
- **Content Strategy:** `/strategy_today`, `/strategy_history`, `/strategy_status`
- **Content Automation:** `/content_status`, `/content_history`, `/content_retry <job_id>`, `/content_resolve <job_id> <completed|failed|retry>`
- **Analytics & Actions:** `/daily_report`, `/analytics [tiktok|youtube|facebook]`, `/insights`, `/ai_actions`, `/action_history`
- **Sources:** existing `/nguon` (preserved verbatim in `muse_telebot.py`) + `/nguon_list`, `/nguon_check`, `/nguon_stats`, `/nguon_delete`
- **Publishing Reconciliation:** `/publishing_pending`, `/publishing_status <id>`, `/publishing_resolve <id> <uncertain|published|failed|pending> <evidence>`
- **Legacy Preserved:** `/help`, `/thongke`, `/growth_report`, `/hieuqua`, and all Social Manager commands.

## 3. Rollback Procedure (Stage C)

1. Restore previous `muse_telebot/muse_telebot.py`, `social_manager/channel_manager_telegram.py`, and `social_manager/storage.py` from the timestamped backup under `/opt/Muse2Tele/backups/`.
2. Restart **only** `muse_telebot.py`.
3. Do **not** overwrite live `social_manager.db` unless integrity check fails (all Stage C changes are strictly additive and backward-compatible).

## 4. Future Stage D Checklist (Requires Separate Explicit Approval)

1. Confirm `/health` reports `SQLite integrity: ok`, `Publishing queue: empty` (no active/uncertain jobs), and zero `orchestrator_leases`.
2. Verify `auto_post_status.json` `current` is empty and `net_slot.json` is absent.
3. Stop legacy `auto_post.py` or keep it idle, then atomically switch `orchestrator_owner` to `"channel_manager"` via `UnifiedChannelManager.set_owner("channel_manager", actor="owner")`.
4. Enable feature flags one at a time, monitoring `/health`, `/dashboard`, and `/daily_report`.
5. Keep `social_post/*_post.py` adapters intact and rollback by returning `orchestrator_owner` to `"legacy"`.
