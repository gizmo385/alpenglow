"""Running agents on another provider's models, through a LiteLLM gateway.

Jobs always run Claude Code, which speaks Anthropic's Messages API. For
profiles selecting ``provider: litellm``, the agent's egress proxy relays that API to a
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
- WebSearch depends on the provider and gateway configuration.
- Claude Code's price estimate is discarded for gateway jobs. Egress sets
  x-litellm-session-id and strips job-supplied x-litellm-* headers. Poll
  for delayed spend logs by exact session, independently of CLI usage.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from .config import MODEL_NAME, ConfigError, Profile, model_name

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


def token_count(usage: dict, *fields: str) -> int | None:
    values = [usage.get(key) for key in fields]
    if all(type(n) is int and n >= 0 for n in values):
        total = sum(values)
        if total < 2**63:
            return total
    return None


def provider_basis(model: str) -> str | None:
    provider = model.partition("/")[0]
    if provider == "chatgpt":
        return "subscription"
    if provider in ("ollama", "ollama_chat"):
        return "local"
    return None


@dataclass(frozen=True)
class GatewayUsage:
    # No basis means no matching calls yet. A matched call can be unpriced.
    cost_usd: float | None = None
    cost_basis: str | None = None
    total_tokens: int | None = None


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

    def targets(self, profile: Profile) -> set[str]:
        """Resolve every selectable model and the implicit background calls."""
        aliases = dict(self.models)
        if profile.background_model:
            aliases["haiku"] = profile.background_model
        missing = []
        targets = set()
        if "haiku" not in aliases:
            missing.append("haiku (background calls)")
        else:
            targets.add(aliases["haiku"])
        for model in dict.fromkeys((profile.model or "sonnet", *profile.models)):
            alias = model.lower().removesuffix("[1m]")
            if alias not in (*ALIASES, "opusplan"):
                targets.add(model)
                continue
            for key in (("opus", "sonnet") if alias == "opusplan" else (alias,)):
                if key in aliases:
                    targets.add(aliases[key])
                else:
                    missing.append(key)
        if missing:
            raise ConfigError(f"{profile.name}: MODEL_GATEWAY_MODELS missing " + ", ".join(missing))
        return targets

    async def available_models(self, transport: httpx.AsyncBaseTransport | None = None) -> list[str]:
        """Only disclose valid model IDs accessible to the inference key."""
        try:
            async with httpx.AsyncClient(timeout=4, transport=transport) as client:
                response = await client.get(self.url + "/v1/models", headers={"Authorization": f"Bearer {self.key}"})
                response.raise_for_status()
                rows = response.json()["data"]
                if not isinstance(rows, list):
                    raise ValueError
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as err:
            raise ConfigError("Cannot load LiteLLM models. Check the gateway and virtual key.") from err
        return sorted({row["id"] for row in rows if isinstance(row, dict)
                       and isinstance(row.get("id"), str) and MODEL_NAME.fullmatch(row["id"])})

    def job_env(self, model: str | None = None, background: str | None = None) -> dict[str, str]:
        """An agent's explicit background selection overrides the shared Haiku mapping."""
        aliases = dict(self.models)
        if background:
            aliases["haiku"] = background
        return {
            "ENABLE_TOOL_SEARCH": "false",
            **({"ANTHROPIC_MODEL": aliases["sonnet"]} if model is None else {}),
            **{f"ANTHROPIC_DEFAULT_{alias.upper()}_MODEL": target for alias, target in aliases.items()},
        }

    async def run_usage(
        self, run_id: str, since: dt.datetime, until: dt.datetime | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> GatewayUsage | None:
        """Return a complete session snapshot, or None when the lookup fails."""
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
        tokens = 0
        complete_tokens = True
        bases = set()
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
                            count = token_count(row, "total_tokens")
                            if count is None:
                                count = token_count(row, "prompt_tokens", "completion_tokens")
                            if count is None:
                                complete_tokens = False
                            else:
                                tokens += count
                            # Subscription and local models can have synthetic prices.
                            provider = row.get("custom_llm_provider")
                            basis = provider_basis(str(provider)) if provider else (
                                provider_basis(str(row.get("model"))) or provider_basis(str(row.get("model_group")))
                            )
                            spend = row.get("spend")
                            if basis:
                                bases.add(basis)
                            elif type(spend) in (int, float) and spend > 0:
                                total += spend
                                bases.add("api")
                            else:
                                bases.add("unknown")
                    if page >= pages:
                        break
                if not math.isfinite(total) or tokens >= 2**63:
                    raise ValueError("invalid spend total")
        except (httpx.HTTPError, ValueError, TypeError, KeyError, OverflowError) as err:
            log.warning("run %s: couldn't read its cost from the gateway: %s", run_id, err)
            return None
        if not bases:
            return GatewayUsage()
        basis = next(iter(bases)) if len(bases) == 1 else "mixed"
        return GatewayUsage(total or None, basis, tokens if complete_tokens else None)

def gateway_for(profile: Profile, gateway: Gateway | None) -> Gateway | None:
    """Never fall back to another provider, even if a key is missing."""
    if profile.provider == "anthropic":
        return None
    if profile.provider != "litellm" or gateway is None:
        raise ConfigError(f"{profile.name}: configure LiteLLM before selecting it")
    return gateway


def validate_providers(profiles: dict[str, Profile], gateway: Gateway | None, token: str) -> None:
    for profile in profiles.values():
        if gateway_for(profile, gateway):
            gateway.targets(profile)
        elif not token:
            raise ConfigError(f"{profile.name}: CLAUDE_CODE_OAUTH_TOKEN isn't set")
