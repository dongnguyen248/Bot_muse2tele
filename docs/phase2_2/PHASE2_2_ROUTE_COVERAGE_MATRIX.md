# Phase 2.2 — Route Coverage Matrix

| Publishing Path | Policy Guard Applied | Bypass Closed? | Evidence |
|---|---|---|---|
| `MasterDailyCoordinator.execute_campaign` | `PublishingPolicyGuard` | Yes (Phase 2.1) | `test_a1_route_mismatch_and_qa_failure_block_publishing` |
| `StageDOrchestratorLoop` / `UnifiedChannelManager` | `PublishingPolicyGuard` | Yes (Phase 2.1) | `social_manager/unified_orchestrator.py` |
| `PublishingManager.publish_content` | `PublishingPolicyGuard` | Yes (Phase 2.1) | `test_publishing_manager_blocks_mismatch_before_executor` |
| Legacy A1 (`auto_review.check_route_policy` / `review_auto_approve`) | `PublishingPolicyGuard` | Yes (Phase 2.1) | `test_auto_review_check_route_policy_blocks_a1_mismatch` |
| Manual Telegram Review Card (`review_card_decide`) | `PublishingPolicyGuard` + `audit_policy_decision` | Yes (Phase 2.2) | `test_manual_review_card_validates_before_mutating_state` |
| Legacy `auto_post.py` (`run_script`) | `enforce_cli_policy_guard` (all jobs) | Yes (Phase 2.2) | `test_auto_post_policy_check_blocks_mismatches_and_skips_readonly`, `test_auto_post_run_script_returns_12_without_spawning_subprocess` |
| Direct CLI `fanpage_post.py` (`main`) | `enforce_cli_policy_guard` (all jobs) | Yes (Phase 2.2) | `test_direct_cli_blocks_missing_or_mismatched_topic_exit_12[fanpage_post.py]` |
| Direct CLI `fb_personal_post.py` (`main`) | `enforce_cli_policy_guard` | Yes (Phase 2.2) | `test_direct_cli_blocks_missing_or_mismatched_topic_exit_12[fb_personal_post.py]` |
| Direct CLI `tiktok_post.py` (`main`) | `enforce_cli_policy_guard` | Yes (Phase 2.2) | `test_direct_cli_blocks_missing_or_mismatched_topic_exit_12[tiktok_post.py]` |
| Direct CLI `youtube_post.py` (`main`) | `enforce_cli_policy_guard` | Yes (Phase 2.2) | `test_direct_cli_blocks_missing_or_mismatched_topic_exit_12[youtube_post.py]` |
| Direct Python import of `*_post.py:run()` / `publish_video()` | Not guarded at inner function level | Documented caveat | Out of scope for CLI boundary |
