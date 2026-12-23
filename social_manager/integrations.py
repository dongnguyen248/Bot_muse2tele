# -*- coding: utf-8 -*-
"""
Honest platform adapters.
- Uses official APIs ONLY when configured with valid credentials.
- Never bypasses CAPTCHA/MFA/platform restrictions.
- Never pretends an unsupported operation succeeded (always returns explicit manual_required).
"""

from __future__ import annotations

import os
from typing import Any

import requests


class PlatformAdapter:
    platform: str = "generic"

    def can_publish_reply(self) -> tuple[bool, str]:
        return False, "manual_required: no authorized publishing API configured"

    def publish_reply(self, external_comment_id: str, reply_text: str) -> dict[str, Any]:
        ok, why = self.can_publish_reply()
        return {"ok": False, "method": "manual", "note": why}

    def fetch_recent_comments(self, external_id: str, limit: int = 20) -> tuple[list[dict[str, Any]], str]:
        return [], f"manual_required: {self.platform} comment fetch not configured"


class FacebookPageAdapter(PlatformAdapter):
    platform = "fanpage"

    def __init__(self, access_token: str | None = None) -> None:
        self.access_token = (access_token if access_token is not None else os.environ.get("FB_PAGE_ACCESS_TOKEN", "")).strip()

    def can_publish_reply(self) -> tuple[bool, str]:
        if self.access_token:
            return True, "facebook_graph_api"
        return False, "manual_required: FB_PAGE_ACCESS_TOKEN not configured"

    def publish_reply(self, external_comment_id: str, reply_text: str) -> dict[str, Any]:
        ok, why = self.can_publish_reply()
        if not ok:
            return {"ok": False, "method": "manual", "note": why}
        if not external_comment_id or external_comment_id.startswith("local:"):
            return {"ok": False, "method": "manual", "note": "missing external Facebook comment id"}
        try:
            resp = requests.post(
                f"https://graph.facebook.com/v20.0/{external_comment_id}/comments",
                data={"message": reply_text, "access_token": self.access_token},
                timeout=15,
            )
            if 200 <= resp.status_code < 300:
                return {"ok": True, "method": "graph_api", "note": f"HTTP {resp.status_code}", "data": resp.json()}
            return {"ok": False, "method": "graph_api", "note": f"Graph API HTTP {resp.status_code}: {resp.text[:160]}"}
        except Exception as exc:
            return {"ok": False, "method": "graph_api", "note": f"Graph API error: {exc}"}


class YouTubeAdapter(PlatformAdapter):
    platform = "youtube"

    def __init__(self, api_key: str | None = None) -> None:
        self.api_key = (api_key if api_key is not None else os.environ.get("YOUTUBE_API_KEY", "")).strip()

    def can_publish_reply(self) -> tuple[bool, str]:
        return False, "manual_required: YouTube comment reply requires OAuth2 authorization"


class TikTokAdapter(PlatformAdapter):
    platform = "tiktok"

    def can_publish_reply(self) -> tuple[bool, str]:
        return False, "manual_required: TikTok standard accounts do not expose a public comment-reply API"


class FacebookPersonalAdapter(PlatformAdapter):
    platform = "fb_personal"

    def can_publish_reply(self) -> tuple[bool, str]:
        return False, "manual_required: Meta does not provide a public comment API for personal profiles"


def get_adapter(platform: str) -> PlatformAdapter:
    return {
        "fanpage": FacebookPageAdapter(),
        "youtube": YouTubeAdapter(),
        "tiktok": TikTokAdapter(),
        "fb_personal": FacebookPersonalAdapter(),
    }.get(platform, PlatformAdapter())
