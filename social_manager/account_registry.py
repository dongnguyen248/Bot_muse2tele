# -*- coding: utf-8 -*-
"""
Reuses existing Muse2Tele account registry (social_post/data/post_map.json,
fb_personal.json, fb_cooldown.json, auto_post_status.json) — NO duplicate registry!
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .policy_engine import PLATFORM_CAPABILITIES

ROOT_DIR = Path(__file__).resolve().parent.parent
SOCIAL_DATA = ROOT_DIR / "social_post" / "data"


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


class AccountRegistry:
    """Read-only view over existing Muse2Tele social account configurations."""

    def __init__(self, data_dir: Path | str | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else SOCIAL_DATA

    def list_accounts(self) -> list[dict[str, Any]]:
        post_map = _read_json(self.data_dir / "post_map.json", {})
        fb_personal = _read_json(self.data_dir / "fb_personal.json", {})
        cooldowns = _read_json(self.data_dir / "fb_cooldown.json", {})
        profiles = post_map.get("profiles") if isinstance(post_map, dict) else {}
        out: list[dict[str, Any]] = []

        for profile, cfg in (profiles or {}).items():
            if not isinstance(cfg, dict):
                continue
            cd = cooldowns.get(profile) if isinstance(cooldowns, dict) else None
            cd_msg = str(cd.get("until") or cd.get("reason") or "active") if isinstance(cd, dict) else ""

            for page in cfg.get("fanpages") or []:
                pid = str(page.get("id") or "").strip()
                if pid:
                    out.append({
                        "account_id": f"fanpage:{pid}",
                        "profile": profile,
                        "platform": "fanpage",
                        "handle": page.get("name") or pid,
                        "external_id": pid,
                        "cooldown": cd_msg,
                        "capabilities": PLATFORM_CAPABILITIES["fanpage"],
                    })
            tt = str(cfg.get("tiktok") or "").strip()
            if tt:
                out.append({
                    "account_id": f"tiktok:{tt}",
                    "profile": profile,
                    "platform": "tiktok",
                    "handle": f"@{tt.lstrip('@')}",
                    "external_id": tt,
                    "cooldown": "",
                    "capabilities": PLATFORM_CAPABILITIES["tiktok"],
                })
            yt = str(cfg.get("youtube") or "").strip()
            if yt:
                out.append({
                    "account_id": f"youtube:{yt}",
                    "profile": profile,
                    "platform": "youtube",
                    "handle": f"@{yt.lstrip('@')}",
                    "external_id": yt,
                    "cooldown": "",
                    "capabilities": PLATFORM_CAPABILITIES["youtube"],
                })
            fbp = fb_personal.get(profile) if isinstance(fb_personal, dict) else None
            if isinstance(fbp, dict) and fbp.get("enabled"):
                out.append({
                    "account_id": f"fb_personal:{profile.lower()}",
                    "profile": profile,
                    "platform": "fb_personal",
                    "handle": f"{profile} (Personal, {fbp.get('privacy', 'only_me')})",
                    "external_id": profile,
                    "cooldown": cd_msg,
                    "capabilities": PLATFORM_CAPABILITIES["fb_personal"],
                })
        return out

    def get_account(self, account_id: str) -> dict[str, Any] | None:
        for acc in self.list_accounts():
            if acc["account_id"] == account_id or acc["profile"].lower() == account_id.lower():
                return acc
        return None

    def autopost_health(self) -> dict[str, Any]:
        return _read_json(self.data_dir / "auto_post_status.json", {})
