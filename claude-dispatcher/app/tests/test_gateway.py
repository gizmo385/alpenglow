"""Running agents through a LiteLLM gateway (dispatcher/gateway.py)."""

import asyncio
import datetime as dt
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from dispatcher.config import Profile
from dispatcher.gateway import Gateway, GatewayUsage, parse_models, session_id
from dispatcher.jobs import container_options


def gateway(**kw) -> Gateway:
    return Gateway(**{"url": "https://llm.example.com", "key": "sk-litellm", "spend_key": "sk-admin", **kw})


def test_off_without_a_url():
    assert Gateway.from_env({}) is None
    assert Gateway.from_env({"MODEL_GATEWAY_URL": "  "}) is None


def test_from_env():
    g = Gateway.from_env({
        "MODEL_GATEWAY_URL": "https://llm.example.com/",
        "MODEL_GATEWAY_KEY": "sk-litellm",
        "MODEL_GATEWAY_MODELS": "opus=gpt-5, sonnet=gpt-5,haiku=openai/gpt-5-mini",
    })
    assert g.url == "https://llm.example.com"
    assert g.spend_key is None
    assert g.models == {"opus": "gpt-5", "sonnet": "gpt-5", "haiku": "openai/gpt-5-mini"}
    # Keys stay out of logs.
    assert "sk-litellm" not in repr(g)


@pytest.mark.parametrize("env", [
    {"MODEL_GATEWAY_URL": "https://llm.example.com"},  # no key
    {"MODEL_GATEWAY_URL": "https://llm.example.com", "MODEL_GATEWAY_KEY": "k", "MODEL_GATEWAY_MODELS": "opus=a,opus=b"},
    {"MODEL_GATEWAY_URL": "llm.example.com", "MODEL_GATEWAY_KEY": "k"},
    {"MODEL_GATEWAY_URL": "https://llm.example.com/litellm", "MODEL_GATEWAY_KEY": "k"},
    {"MODEL_GATEWAY_URL": "https://llm.example.com", "MODEL_GATEWAY_KEY": "k", "MODEL_GATEWAY_MODELS": "gpt=gpt-5"},
    {"MODEL_GATEWAY_URL": "https://llm.example.com", "MODEL_GATEWAY_KEY": "k", "MODEL_GATEWAY_MODELS": "opus"},
    {"MODEL_GATEWAY_URL": "https://llm.example.com", "MODEL_GATEWAY_KEY": "k", "MODEL_GATEWAY_MODELS": "opus=a b"},
])
def test_bad_settings_refused(env):
    with pytest.raises(ValueError):
        Gateway.from_env(env)


def test_parse_models_empty():
    assert parse_models("") == {}
    assert parse_models(" , ") == {}


def test_job_env_behind_a_gateway():
    env = container_options(Profile(name="ops"), "run-token", "img", gateway=gateway(models={"sonnet": "gpt-5"}))[
        "environment"]
    assert env["ANTHROPIC_AUTH_TOKEN"] == "run-token"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert env["ANTHROPIC_MODEL"] == "gpt-5"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "gpt-5"
    # Held-back tools (brokers, WebSearch) never reach a non-Anthropic model.
    assert env["ENABLE_TOOL_SEARCH"] == "false"
    assert env["ANTHROPIC_BASE_URL"].endswith("/anthropic")
    # Neither key ever reaches the job.
    assert "sk-litellm" not in json.dumps(env) and "sk-admin" not in json.dumps(env)


def test_job_env_without_a_gateway():
    env = container_options(Profile(name="ops"), "run-token", "img")["environment"]
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "run-token"
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    assert not any(k.startswith("ANTHROPIC_DEFAULT_") for k in env)
    assert "ENABLE_TOOL_SEARCH" not in env


def spend_logs(pages: list[list[dict]], seen: list | None = None, status: int = 200):
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if status != 200:
            return httpx.Response(status, json={"error": "nope"})
        page = int(parse_qs(urlsplit(str(request.url)).query)["page"][0])
        return httpx.Response(200, json={"data": pages[page - 1], "total_pages": len(pages), "page": page})
    return httpx.MockTransport(handle)


SINCE = dt.datetime(2026, 12, 23, 7, 0, tzinfo=dt.UTC)
UNTIL = dt.datetime(2026, 12, 23, 7, 10, tzinfo=dt.UTC)


def test_run_usage_adds_up_the_runs_calls():
    sid = session_id("0123456789ab")
    seen = []
    pages = [
        [{"session_id": sid, "spend": 0.25}, {"session_id": sid, "spend": 0.5},
         # The search matches session ids that contain ours; not this run's.
         {"session_id": sid + "-other", "spend": 9.0}],
        [{"session_id": sid, "spend": 1}, {"session_id": sid, "spend": None}, {"session_id": sid, "spend": True}],
    ]
    cost = asyncio.run(gateway().run_usage("0123456789ab", SINCE, UNTIL, transport=spend_logs(pages, seen)))
    assert cost == GatewayUsage(1.75, "mixed")
    assert len(seen) == 2
    first = seen[0]
    assert first.url.path == "/spend/logs/v2"
    assert first.headers["authorization"] == "Bearer sk-admin"
    q = parse_qs(first.url.query.decode())
    assert q["session_id"] == [sid]
    assert q["start_date"] == ["2026-12-23 06:55:00"]
    assert q["end_date"] == ["2026-12-23 07:15:00"]


def test_run_usage_empty_when_nothing_logged_yet():
    assert asyncio.run(gateway().run_usage("0123456789ab", SINCE, UNTIL, transport=spend_logs([[]]))) == GatewayUsage()


def test_run_usage_unknown_on_errors_or_without_a_spend_key():
    assert asyncio.run(gateway().run_usage("0123456789ab", SINCE, UNTIL, transport=spend_logs([[]], status=403))) is None
    seen = []
    no_key = gateway(spend_key=None)
    assert asyncio.run(no_key.run_usage("0123456789ab", SINCE, UNTIL, transport=spend_logs([[]], seen))) is None
    assert seen == []
