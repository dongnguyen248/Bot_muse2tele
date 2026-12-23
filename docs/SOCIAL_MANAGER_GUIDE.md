# Muse2Tele — AI Social Media Growth & Account Care (`social_manager`)

## 1. Architecture (reuses existing Muse2Tele)
`social_manager/` extends the existing system without creating a second video pipeline, publishing scheduler, account registry, or Telegram bot:

- **`storage.py`**: Persistent SQLite database (`social_manager/data/social_manager.db`, WAL mode) for account policies, comments, reply queue, discovery posts, engagement queue, persistent tasks, audit log, and audience FAQs.
- **`account_registry.py`**: Read-only view over existing `social_post/data/post_map.json`, `fb_personal.json`, `fb_cooldown.json`, and `auto_post_status.json`.
- **`policy_engine.py`**: Global & per-account pause/resume, `AUTO_REPLY_MODE` (`DISABLED`, `SUGGEST_ONLY`, `APPROVAL_REQUIRED`, `AUTO_REPLY_APPROVED_CATEGORIES`), category-level safety (escalated categories **never** auto-reply), rate limits, and honest platform capability matrix.
- **`reply_engine.py`**: Bilingual (Vietnamese & English) classifier covering all 13 categories (`positive_feedback`, `general_question`, `fitness_question`, `workout_routine_request`, `exercise_technique_question`, `info_request`, `negative_feedback`, `complaint`, `medical_or_injury`, `spam`, `scam`, `dangerous_misinformation`, `sensitive_harmful`) with an evidence-based fitness knowledge base and duplicate-hash rotation.
- **`integrations.py`**: Honest adapters (`FacebookPageAdapter` uses Graph API only when `FB_PAGE_ACCESS_TOKEN` is set; otherwise `manual_required`). Never bypasses CAPTCHA/MFA/platform rules.
- **`community.py`**: `CommunityDiscoveryAgent` (filters irrelevant/spam posts, scores relevance & discussion value, public `yt-dlp` YouTube search) + `CommunityEngagementAgent` (dedup, policy checks, mandatory approval queue → `manual_ready`).
- **`growth.py`**: `GrowthOptimizerAgent` (reads real `social_post/data/stats/*.jsonl` — never fabricates metrics) + `AudienceIntelligenceAgent` (persistent FAQ & sentiment summaries).
- **`orchestrator.py`**: Unified orchestrator + persistent retryable task queue (`run_due_tasks`) + daily report generator.
- **`telegram_ui.py`**: All Telegram commands & inline approval buttons attached to the existing `@Muse_dong_bot`.

## 2. Honest Platform Limitations
| Platform | Read Comments | Auto-Reply | Community Comment | Analytics |
|---|---|---|---|---|
| Facebook Page | Graph API (if `FB_PAGE_ACCESS_TOKEN` set) or manual | Graph API (if token set) or manual | Manual approval | `stats.py` JSONL |
| Facebook Personal | Manual only | Manual only | Manual only | Manual only |
| YouTube | Data API v3 (if `YOUTUBE_API_KEY` set) or manual | OAuth2 required (manual fallback) | Manual approval | `stats.py` JSONL |
| TikTok | Manual only | Manual only | Manual only | `stats.py` JSONL |

## 3. Configuration (env vars, optional)
- `FB_PAGE_ACCESS_TOKEN`: optional official Facebook Page Graph API token to enable automated publishing of approved low-risk replies.
- `YOUTUBE_API_KEY`: optional YouTube Data API v3 key.
- Existing `TELEGRAM_BOT_TOKEN`, `FOXPROFILE_*`, `data/fb_personal.json`, `data/daily_upload_schedule.json` continue unchanged.

## 4. Telegram Commands
- Account & pause: `/social`, `/accounts`, `/account_status`, `/pause_account <id>`, `/resume_account <id>`, `/pause_all`, `/resume_all`
- Comments & replies: `/comments`, `/unanswered`, `/reply_queue`, `/approve_reply <id>`, `/reject_reply <id>`, `/auto_reply_settings <account_id> <mode> [cat1,cat2]`
- Community: `/fitness_discovery [query]`, `/engagement_queue`, `/generate_comment <post_id> <account_id>`, `/approve_comment <id>`, `/reject_comment <id>`, `/engagement_status`
- Growth & reports: `/analytics`, `/growth_report`, `/top_content`, `/content_insights`, `/audience_insights`, `/daily_report`

## 5. Verification & Deployment
Run tests:
```bash
python -m pytest social_manager/tests/test_social_manager.py -v
```
Restart `muse_telebot.py` via watchdog on VPS:
```bash
python3 /opt/Muse2Tele/watchdog.py restart bot
```
