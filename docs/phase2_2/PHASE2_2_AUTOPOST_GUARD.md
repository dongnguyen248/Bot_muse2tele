# Phase 2.2 — Legacy `auto_post.py` Guard

## File Modified
- `social_post/auto_post.py` (`_check_policy_before_subprocess`, `run_script`)

## Behavior
1. Every call to `run_script(args)` invokes `_check_policy_before_subprocess(args)` **before** `subprocess.Popen`.
2. Read-only and dry-run flags bypass the publishing check: `--list-pages`, `--check-account`, `--list-channels`, `--no-post`, `--dry-run`, `--login`.
3. Non-publishing scripts (not in `fanpage_post.py`, `fb_personal_post.py`, `tiktok_post.py`, `youtube_post.py`) pass through untouched.
4. For `fanpage_post.py`, **every job** in the `--plan` JSON is validated individually. If any single job fails (or the plan file is missing/empty/invalid), the entire subprocess call is blocked.
5. For `tiktok_post.py`, `youtube_post.py`, and `fb_personal_post.py`, destination (`--expect-account` / `--expect-channel` / `--profile`), topic (`--topic` or adjacent `.kit.json`), and `post_map.json` `channel_topics` are validated via `enforce_cli_policy_guard()`.
6. On block, `run_script()` logs `BLOCKED (policy guard exit 12)`, sets `LAST_OUTPUT = "POLICY_BLOCKED: ..."`, returns `12` (`EXIT_POLICY_BLOCKED`), and never spawns `subprocess.Popen`.
