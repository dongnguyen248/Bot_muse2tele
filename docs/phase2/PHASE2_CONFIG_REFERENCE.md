# Phase 2 — Configuration Reference

## 1. Master Strategy Config
- **Production path:** `social_manager/data/content_strategy.json`
- **Tracked template (disabled by default):** `social_manager/content_strategy.example.json`
- **Required fields:** `strategy_id`, `version`, `enabled`, `timezone` (`Asia/Ho_Chi_Minh`), `daily_limit` (must equal `1`), `rotation`, `platforms`, `categories`, `canonical_character` (`character_id`, `display_name`, `appearance`, `voice_style`, `tone`, `prompt_template`).
- **Validation statuses:** `valid_enabled` | `valid_disabled` | `missing` | `invalid`.

## 2. Worker Registry Config
- **Tracked template:** `social_manager/worker_registry.example.json`
- Defines the 4 interchangeable execution accounts (`worker-1`: `Lieu Nhu Yen`, `worker-2`: `dacdong.na`, `worker-3`: `dacdong.hcm`, `worker-4`: `dtaolaixe`).
- **Zero credentials stored in JSON:** Browser sessions, cookies, and proxies stay exclusively inside FoxProfile `camoufox_data/`.

## 3. Secret-Handling Rules
- `validate_master_strategy()` explicitly rejects forbidden keys (`password`, `cookies`, `session_token`, `api_key`, `telegram_bot_token`).
- Never commit live `content_strategy.json` or `worker_registry.json` containing environment-specific settings.

## 4. Production Enablement (Owner-Controlled Only)
Example files do **not** auto-enable production. To enable after separately approved deployment:
1. Copy `content_strategy.example.json` → `social_manager/data/content_strategy.json`.
2. Confirm canonical `Lieu Nhu Yen` details & destination topic mapping.
3. Explicitly set `"enabled": true` and category `"enabled": true`.
4. Confirm at least 1 worker has positively verified `AVAILABLE` quota & online browser.
