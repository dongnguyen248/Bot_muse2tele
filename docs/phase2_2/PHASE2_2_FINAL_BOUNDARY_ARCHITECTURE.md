# Phase 2.2 — Final Boundary Architecture

```mermaid
flowchart TD
    A["MasterDailyCoordinator"] --> G["PublishingPolicyGuard (social_manager/publishing_guard.py)"]
    B["StageDOrchestratorLoop"] --> G
    C["PublishingManager / FoxProfile"] --> G
    D["Legacy A1 / auto_review"] --> G
    E["Manual Review Card (review_card_decide)"] --> G
    F["Legacy auto_post.py (run_script)"] --> H["enforce_cli_policy_guard()"]
    I["Direct CLI (*_post.py main())"] --> H
    H --> G
    G --> L["audit_policy_decision() -> policy_audit.jsonl"]
    G -->|"ALLOWED"| P["External Publishing Action"]
    G -->|"BLOCKED (exit 12 / preserved card)"| X["Stop — No External Action"]
```

## Single Policy Engine
All entrypoints reuse `PublishingPolicyGuard.validate()` from `social_manager/publishing_guard.py`. No second policy engine or message broker was introduced.

## Fail-Closed Guarantees
- Missing/empty topic: `BLOCKED: missing_topic` (never inferred from profile name).
- Missing destination: `BLOCKED: missing_destination`.
- Unknown destination in `channel_topics`: `BLOCKED: unknown_channel_mapping`.
- Missing/unreadable `post_map.json`: `BLOCKED: policy_unavailable`.
- `life-philosophy -> daily-home-fit`: `BLOCKED: topic_route_mismatch`.
- Audit records never contain tokens, cookies, passwords, secrets, or API keys.
