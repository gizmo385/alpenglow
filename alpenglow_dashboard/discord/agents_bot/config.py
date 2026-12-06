"""Settings, all from the environment (../README.md has the list)."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    bot_token: str
    guild_id: int | None
    dispatcher_url: str
    dispatcher_token: str
    dashboard_url: str
    identity_token: str
    public_url: str  # the dashboard as people reach it, for links
    # The dashboard's Apply to server for the bot; empty: no Apply button.
    apply_token: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        def need(name: str) -> str:
            value = os.environ.get(name, "").strip()
            if not value:
                raise SystemExit(f"{name} isn't set (see alpenglow_dashboard/discord/README.md)")
            return value

        guild = os.environ.get("DISCORD_GUILD_ID", "").strip()
        return cls(
            bot_token=need("DISCORD_BOT_TOKEN"),
            guild_id=int(guild) if guild else None,
            dispatcher_url=os.environ.get("DISPATCHER_URL", "http://claude-dispatcher:8080").rstrip("/"),
            dispatcher_token=need("DISCORD_API_TOKEN"),
            dashboard_url=os.environ.get("DASHBOARD_URL", "http://alpenglow_dashboard:8080").rstrip("/"),
            identity_token=need("DISCORD_IDENTITY_TOKEN"),
            public_url=os.environ.get("DASHBOARD_PUBLIC_URL", "https://acbc.house").rstrip("/"),
            apply_token=os.environ.get("DISCORD_APPLY_TOKEN", "").strip(),
        )
