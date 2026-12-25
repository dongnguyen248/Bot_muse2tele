# Phase 2.2 — Direct CLI Guard (`social_post/*_post.py`)

## Shared Helper
Added to `social_manager/publishing_guard.py`:
- `EXIT_POLICY_BLOCKED = 12`
- `DEFAULT_POLICY_AUDIT_LOG = social_manager/data/policy_audit.jsonl`
- `audit_policy_decision(...)` — secret-free JSONL event logger.
- `resolve_topic_from_kit(media_path)` — read-only adjacent `.kit.json` reader.
- `enforce_cli_policy_guard(...)` — shared fail-closed guard used by both `auto_post.py` and all four CLI scripts.

## Scripts Updated
| Script | Flag Added | Skipped Read-Only Modes | Multi-Job Handling | Exit Code on Block |
|---|---|---|---|---|
| `fanpage_post.py` | `--topic` | `--login`, `--list-pages`, `--no-post` | Validates **all** jobs in `--plan` JSON | `12` |
| `fb_personal_post.py` | `--topic` | `--dry-run` / `--no-post` | Single media item | `12` |
| `tiktok_post.py` | `--topic` | `--check-account`, `--no-post` | Single video | `12` |
| `youtube_post.py` | `--topic` | `--list-channels`, `--thumbs-only`, `--no-post` | Single video | `12` |

## Honest Caveat
`fb_personal_post.py` still calls `load_fb_personal_config(a.profile)` (read-only local config lookup) prior to running `enforce_cli_policy_guard()`. It does not open a browser or attempt publishing before the guard check.
