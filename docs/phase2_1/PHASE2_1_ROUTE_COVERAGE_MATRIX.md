# Phase 2.1 — Route Coverage Matrix

| Publishing Path | Guard Location | Test | Bypass Possible? | Result |
| :--- | :--- | :--- | :---: | :---: |
| **`MasterDailyCoordinator.execute_campaign()`** | `social_manager/master_strategy.py` → `PublishingPolicyGuard` | `test_a1_route_mismatch_and_qa_failure_block_publishing` | **NO** | **COVERED** |
| **`StageDOrchestratorLoop` / `run_daily_cycle()`** | `social_manager/unified_orchestrator.py` → `publish_content(..., enforce_route_guard=True)` | `test_publishing_manager_blocks_mismatch_before_executor` | **NO** | **COVERED** |
| **`PublishingManager.publish_content()`** | `social_manager/publishing_manager.py` → `PublishingPolicyGuard` | `test_publishing_manager_blocks_mismatch_before_executor` | **NO** (when guard enabled or mapping passed) | **COVERED** |
| **Legacy `A1` (`review_auto_approve` / `auto_review.py`)** | `muse_telebot/muse_telebot.py:8924` + `muse_telebot/auto_review.py:252` | `test_auto_review_check_route_policy_blocks_a1_mismatch` | **NO** (fails closed; leaves `.review.json` intact) | **COVERED** |
| **Manual Telegram Review Card click** | Not wired yet in callback handler | — | **YES** | **OPEN (Non-automated owner click)** |
| **Legacy `social_post/auto_post.py`** | Currently **`standby`** (`orchestrator_owner="channel_manager"`) | — | **YES** (if switched back to `legacy`) | **OPEN (Standby only)** |
| **Direct CLI `social_post/*_post.py`** | Low-level adapters have no topic guard | — | **YES** (direct shell invocation) | **OPEN (Out-of-band CLI)** |
