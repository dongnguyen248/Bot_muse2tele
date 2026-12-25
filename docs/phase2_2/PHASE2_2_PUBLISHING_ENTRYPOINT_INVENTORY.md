# Phase 2.2 — Publishing Entrypoint Inventory

Branch: `feat/phase2-2-close-all-publishing-bypasses` (base: `190fe612c861f9dd31f55075323351b6c82dfc41`).

| # | Entrypoint | File | Guard Status |
|---|---|---|---|
| 1 | `MasterDailyCoordinator.execute_campaign` | `social_manager/master_strategy.py` | Guarded (Phase 2 / 2.1) |
| 2 | `StageDOrchestratorLoop` / `UnifiedChannelManager` | `social_manager/unified_orchestrator.py` | Guarded (Phase 2.1) |
| 3 | `PublishingManager.publish_content` / `FoxProfilePublishingCallback` | `social_manager/publishing_manager.py` | Guarded (Phase 2.1) |
| 4 | Legacy A1 / `auto_review.check_route_policy` | `muse_telebot/auto_review.py` + `muse_telebot/muse_telebot.py` (`review_auto_approve`) | Guarded (Phase 2.1) |
| 5 | Manual Telegram Review Card click handler (`review_card_decide`) | `muse_telebot/muse_telebot.py` | **Guarded (Phase 2.2)** |
| 6 | Legacy `auto_post.py` subprocess launcher (`run_script`) | `social_post/auto_post.py` | **Guarded (Phase 2.2)** |
| 7 | Direct CLI `fanpage_post.py` (`main`) | `social_post/fanpage_post.py` | **Guarded (Phase 2.2)** |
| 8 | Direct CLI `fb_personal_post.py` (`main`) | `social_post/fb_personal_post.py` | **Guarded (Phase 2.2)** |
| 9 | Direct CLI `tiktok_post.py` (`main`) | `social_post/tiktok_post.py` | **Guarded (Phase 2.2)** |
| 10 | Direct CLI `youtube_post.py` (`main`) | `social_post/youtube_post.py` | **Guarded (Phase 2.2)** |
| 11 | `delete_post.py` | `social_post/delete_post.py` | Out of scope (deletes, does not publish) |

## Honest Note on Non-CLI Python Imports
Importing low-level helper functions directly from `social_post/*_post.py` (e.g., `run()` or `publish_video()`) bypasses `main()`. Phase 2.2 closes the CLI entrypoints (`main()`) and `auto_post.run_script()`, not arbitrary internal Python function imports.
