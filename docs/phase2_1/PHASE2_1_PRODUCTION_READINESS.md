# Phase 2.1 — Production Readiness

- **Classification:** **`PARTIALLY IMPLEMENTED`** (automated guard paths covered & explicit migrations complete; manual Telegram card click, standby `auto_post.py`, and direct CLI adapters remain open follow-ups).
- **Production changes made:** **NONE** (Phase 1B unchanged on `vcn-dongnguyen`).
- **Remaining operational prerequisites:**
  1. Wire `PublishingPolicyGuard` into manual Telegram Review Card click & legacy `auto_post.py` if full universal coverage is required.
  2. Resolve production `A1` cross-topic routing on `dacdong.na` (`life-philosophy` → `daily-home-fit`).
  3. Positively verify `CONFIRMED_AVAILABLE` quota on ≥1 Muse worker (`0/4` currently confirmed).
  4. Review/merge PR, run explicit migration on VPS (`python -m social_manager.master_strategy migrate`), create & enable `social_manager/data/content_strategy.json`, deploy selectively.
