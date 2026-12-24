"""Running agents on another provider's models, through a LiteLLM gateway.

Jobs always run Claude Code, which speaks Anthropic's Messages API. With
``MODEL_GATEWAY_URL`` set, each agent's egress proxy relays that API to a
LiteLLM proxy instead of ``api.anthropic.com``, and LiteLLM turns the calls
into OpenAI's (or any provider it supports) and the answers back. Tool calls
come back as ordinary ``tool_use`` blocks, so the brokers, the approvals and
the run's steps work as they do on Claude.

What changes:

- The credential is a LiteLLM key (``MODEL_GATEWAY_KEY``), not a Claude token.
  Only the egress proxies hold it, as with the Claude token; jobs still get a
  run token.
- Claude Code's model aliases (``opus``, ``sonnet``, ``haiku``) are turned into
  the gateway's model names (``MODEL_GATEWAY_MODELS``), so agents' ``model``
  and ``models`` keep working unchanged.
- Tool search is off. Claude Code normally holds back MCP tools (the
  brokers) and some built-in ones (WebSearch) until the model looks them up,
  using an Anthropic-only API feature; LiteLLM drops held-back tools when it
  translates for another provider, so the model would never see them. With
  it off every allowed tool is sent up front.
- WebSearch is a server-side tool. LiteLLM turns it into OpenAI's own web
  search; for providers without one it can run the searches itself (see
  gateway/litellm.example.yaml).
- Cost. Claude Code prices every call from its own list of Claude prices, so
  behind a gateway its ``total_cost_usd`` is wrong. The egress proxy tags each
  model call with the run's id (``x-litellm-session-id``, which a job can't
  set: the proxy drops any ``x-litellm-*`` header it sends), and once a run
  ends the dispatcher adds up what LiteLLM's spend logs say those calls cost
  (``run_cost``). LiteLLM writes spend logs in batches, so this happens in the
  background a little after the run, and the run's cost shows up then.
  Without ``MODEL_GATEWAY_SPEND_KEY`` there's no cost at all, rather than a
  wrong one.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from .config import ConfigError, Profile, model_name

log = logging.getLogger(__name__)

# Claude Code's aliases, each overridden by ANTHROPIC_DEFAULT_<ALIAS>_MODEL.
ALIASES = ("opus", "sonnet", "haiku", "fable")
# How the proxy names a run in LiteLLM's spend logs. A prefix, because the
# spend log search matches any session id that contains the text.
SESSION_PREFIX = "alpenglow-run-"
# Spend logs are looked for from a little before the run started, in case
# the clocks differ.
CLOCK_SLACK = dt.timedelta(minutes=5)
PAGE_SIZE = 1000
MAX_PAGES = 20


def session_id(run_id: str) -> str:
    """The run's id in LiteLLM's spend logs (egress-proxy.js sets the same)."""
    return SESSION_PREFIX + run_id


def parse_models(raw: str) -> dict[str, str]:
    """``MODEL_GATEWAY_MODELS``: ``alias=model`` pairs, comma-separated, e.g.
    ``opus=gpt-5,sonnet=gpt-5,haiku=gpt-5-mini``."""
    models: dict[str, str] = {}
    for part in raw.split(","):
        if not part.strip():
            continue
        alias, sep, model = (s.strip() for s in part.partition("="))
        if not sep or alias not in ALIASES:
            raise ValueError(f"MODEL_GATEWAY_MODELS: {part.strip()!r} isn't alias=model "
                             f"with an alias from {', '.join(ALIASES)}")
        if alias in models:
            raise ValueError(f"MODEL_GATEWAY_MODELS: duplicate alias {alias}")
        models[alias] = model_name(model, "MODEL_GATEWAY_MODELS")
    return models


@dataclass(frozen=True)
class Gateway:
    url: str  # LiteLLM's base URL, as both the proxies and the dispatcher reach it
    key: str = field(repr=False)  # for model calls; only the egress proxies get it
    spend_key: str | None = field(default=None, repr=False)  # reads spend logs
    models: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        parts = urlsplit(self.url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
            raise ValueError("MODEL_GATEWAY_URL must be an http(s) URL without credentials")
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            # The proxy relays /v1/... onto the host as it is.
            raise ValueError("MODEL_GATEWAY_URL must have no path, query or fragment")
        if not self.key:
            raise ValueError("MODEL_GATEWAY_KEY isn't set")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Gateway | None:
        """The gateway from the environment, or None to call Anthropic directly."""
        env = os.environ if env is None else env
        url = (env.get("MODEL_GATEWAY_URL") or "").strip()
        if not url:
            return None
        return cls(
            url=url.rstrip("/"),
            key=(env.get("MODEL_GATEWAY_KEY") or "").strip(),
            spend_key=(env.get("MODEL_GATEWAY_SPEND_KEY") or "").strip() or None,
            models=parse_models(env.get("MODEL_GATEWAY_MODELS") or ""),
        )

    def validate_models(self, profiles: dict[str, Profile]) -> None:
        """Claude Code also calls Haiku in the background, independently of --model."""
        missing = []
        if "haiku" not in self.models:
            missing.append("haiku (background calls)")
        for name, profile in profiles.items():
            for model in dict.fromkeys((profile.model or "sonnet", *profile.models)):
                alias = model.lower().removesuffix("[1m]")
                # Claude Code's opusplan switches from Opus to Sonnet after planning.
                required = ("opus", "sonnet") if alias == "opusplan" else (alias,)
                for key in required:
                    if key in ALIASES and key not in self.models:
                        missing.append(f"{key} ({name})")
        if missing:
            raise ConfigError("MODEL_GATEWAY_MODELS missing " + ", ".join(missing))

    def job_env(self, model: str | None = None) -> dict[str, str]:
        """What a job needs on top of the usual: each alias's gateway model,
        and every tool sent up front (see above)."""
        return {
            "ENABLE_TOOL_SEARCH": "false",
            # Pin the implicit default validated above, even if the CLI changes its default.
            **({"ANTHROPIC_MODEL": self.models["sonnet"]} if model is None else {}),
            **{f"ANTHROPIC_DEFAULT_{alias.upper()}_MODEL": model for alias, model in self.models.items()},
        }

    async def run_cost(
        self, run_id: str, since: dt.datetime, until: dt.datetime | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> float | None:
        """What LiteLLM recorded the run's model calls as costing, in USD, or
        None if it can't be read (no spend key, or LiteLLM didn't answer).
        Zero means no call of the run is in the spend logs yet."""
        if not self.spend_key:
            return None
        until = until or dt.datetime.now(dt.UTC)
        fmt = "%Y-%m-%d %H:%M:%S"
        params = {
            "session_id": session_id(run_id),
            # UTC, as LiteLLM reads them.
            "start_date": (since - CLOCK_SLACK).astimezone(dt.UTC).strftime(fmt),
            "end_date": (until + CLOCK_SLACK).astimezone(dt.UTC).strftime(fmt),
            "page_size": str(PAGE_SIZE),
        }
        want = session_id(run_id)
        total = 0.0
        try:
            async with httpx.AsyncClient(
                base_url=self.url, transport=transport, timeout=30,
                headers={"Authorization": f"Bearer {self.spend_key}"},
            ) as client:
                for page in range(1, MAX_PAGES + 1):
                    reply = await client.get("/spend/logs/v2", params={**params, "page": str(page)})
                    reply.raise_for_status()
                    body = reply.json()
                    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
                        raise ValueError("invalid spend log page")
                    pages = int(body["total_pages"])
                    if pages > MAX_PAGES or pages < 0:
                        raise ValueError("spend log page count outside supported range")
                    for row in body["data"]:
                        # The search matches session ids containing ours; count
                        # only this run's.
                        if isinstance(row, dict) and row.get("session_id") == want:
                            spend = row.get("spend")
                            if isinstance(spend, (int, float)) and not isinstance(spend, bool):
                                total += float(spend)
                    if page >= pages:
                        break
                if not math.isfinite(total):
                    raise ValueError("invalid spend total")
        except (httpx.HTTPError, ValueError, TypeError, KeyError, OverflowError) as err:
            log.warning("run %s: couldn't read its cost from the gateway: %s", run_id, err)
            return None
        return total
