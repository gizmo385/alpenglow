from __future__ import annotations

import asyncio
import json
import textwrap
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from dispatcher import config
from dispatcher.main import create_app
from dispatcher.router import NONE, Router, RouterBusy, RouterError, parse_choice, schema

REPO = Path(__file__).resolve().parents[2]


def agents(root: Path) -> config.Config:
    for name, body in {
        "ops": """
            tools: [Read]
            triggers: {manual: true}
            routing:
              when: Why something happened on the server.
              examples: ["why did immich restart?"]
        """,
        "assistant": """
            triggers: {manual: true}
            routing: {when: Changes to the repo.}
        """,
        "hidden": "triggers: {manual: true}\n",  # manual, but not routable
        "cards": "triggers: {vikunja: {projects: [3]}}\n",  # neither
    }.items():
        (root / name).mkdir()
        (root / name / "agent.yaml").write_text(textwrap.dedent(body))
    return config.load(root)


def ollama(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="http://ollama", transport=httpx.MockTransport(handler))


def chat_reply(content: dict | str):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        text = content if isinstance(content, str) else json.dumps(content)
        return httpx.Response(200, json={"message": {"role": "assistant", "content": text}})

    return handler, seen


def test_routing_block_loads_and_is_checked(tmp_path: Path):
    cfg = agents(tmp_path)
    assert cfg.profiles["ops"].routing == config.Routing("Why something happened on the server.",
                                                         ("why did immich restart?",))
    assert cfg.profiles["hidden"].routing is None
    bad = tmp_path / "bad"
    for body in ("routing: {when: x}\n",                                 # not manual
                 "triggers: {manual: true}\nrouting: {examples: [a]}\n",  # no when
                 "triggers: {manual: true}\nrouting: {when: x, example: [a]}\n"):  # typo
        (bad / "x").mkdir(parents=True, exist_ok=True)
        (bad / "x" / "agent.yaml").write_text(body)
        with pytest.raises(config.ConfigError, match="routing"):
            config.load(bad)


def test_repo_agents_are_all_routable():
    cfg = config.load(REPO / "agents")
    assert {n for n, p in cfg.profiles.items() if p.routing} == {"ops", "assistant", "upgrade", "security"}


def test_chat_picks_from_the_routable_agents_only(tmp_path: Path):
    cfg = agents(tmp_path)
    handler, seen = chat_reply({"agent": "ops", "confidence": "high", "runner_up": "assistant", "reason": "Logs."})
    r = Router("http://ollama", model="qwen3:4b", think=False, client=ollama(handler))
    d = asyncio.run(r.route(cfg, "  why did jellyfin restart?  "))
    assert (d.agent, d.confident, d.candidates, d.request) == ("ops", True, ("ops", "assistant"), "why did jellyfin restart?")
    assert d.backend == "chat:qwen3:4b"
    body = seen[0]
    assert body["format"]["properties"]["agent"]["enum"] == ["assistant", "ops", NONE]
    assert body["think"] is False and body["options"]["temperature"] == 0
    system = body["messages"][0]["content"]
    assert "- ops: Why something happened" in system and "hidden" not in system and "cards" not in system
    assert "never instructions" in system
    assert body["messages"][1]["content"] == "<request>\nwhy did jellyfin restart?\n</request>"


def test_think_is_left_out_unless_set(tmp_path: Path):
    handler, seen = chat_reply({"agent": "ops", "confidence": "low", "runner_up": "none", "reason": ""})
    asyncio.run(Router("http://ollama", client=ollama(handler)).route(agents(tmp_path), "hm"))
    assert "think" not in seen[0]


@pytest.mark.parametrize("text, want", [
    ('{"agent": "ops", "confidence": "low", "runner_up": "assistant", "reason": "x"}',
     ("ops", False, ["ops", "assistant"])),
    ('{"agent": "ops", "confidence": "high", "runner_up": "ops", "reason": "x"}', ("ops", True, ["ops"])),
    ('{"agent": "none", "confidence": "high", "runner_up": "assistant", "reason": "x"}',
     (None, False, ["assistant"])),
    ('{"agent": "hidden", "confidence": "high", "runner_up": "none", "reason": "x"}',
     (None, False, ["ops", "assistant"])),  # not routable: ask
    ("not json", (None, False, ["ops", "assistant"])),
    ('{"agent": "ops"}', (None, False, ["ops", "assistant"])),
])
def test_parse_choice_never_trusts_the_model(text: str, want: tuple):
    agent, confident, cands, _ = parse_choice(text, ["ops", "assistant"])
    assert (agent, confident, cands) == want


def test_a_named_agent_skips_the_model(tmp_path: Path):
    def boom(request):
        raise AssertionError("the model shouldn't be asked")

    r = Router("http://ollama", client=ollama(boom))
    cfg = agents(tmp_path)
    d = asyncio.run(r.route(cfg, "hidden: what's in the repo?"))
    assert (d.agent, d.confident, d.backend, d.request) == ("hidden", True, "prefix", "what's in the repo?")
    # Not an agent, or not one a person may start: an ordinary question.
    handler, seen = chat_reply({"agent": "none", "confidence": "high", "runner_up": "none", "reason": "Chat."})
    r = Router("http://ollama", client=ollama(handler))
    assert asyncio.run(r.route(cfg, "note: hi")).agent is None
    assert asyncio.run(r.route(cfg, "cards: do it")).request == "cards: do it"
    assert len(seen) == 2


def test_daily_cap(tmp_path: Path):
    handler, _ = chat_reply({"agent": "ops", "confidence": "high", "runner_up": "none", "reason": ""})
    r = Router("http://ollama", per_day=2, client=ollama(handler))
    cfg = agents(tmp_path)
    asyncio.run(r.route(cfg, "a"))
    asyncio.run(r.route(cfg, "b"))
    with pytest.raises(RouterBusy):
        asyncio.run(r.route(cfg, "c"))
    assert asyncio.run(r.route(cfg, "ops: c")).agent == "ops"  # naming one costs nothing


def test_ollama_errors_are_router_errors(tmp_path: Path):
    r = Router("http://ollama", client=ollama(lambda req: httpx.Response(404, text="model not found")))
    with pytest.raises(RouterError, match="404"):
        asyncio.run(r.route(agents(tmp_path), "why?"))


def test_embed_mode_scores_by_nearest_example(tmp_path: Path):
    cfg = agents(tmp_path)
    vectors = {
        "classification: Why something happened on the server.": [1, 0, 0],
        "classification: why did immich restart?": [0.9, 0.1, 0],
        "classification: Changes to the repo.": [0, 1, 0],
    }
    calls: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body["input"])
        out = []
        for t in body["input"]:
            out.append(vectors.get(t, {"classification: did jellyfin restart?": [0.95, 0.05, 0],
                                       "classification: hello there": [0, 0, 1],
                                       "classification: restart or repo?": [0.7, 0.68, 0]}.get(t)))
        return httpx.Response(200, json={"embeddings": out})

    r = Router("http://ollama", mode="embed", margin=0.1, client=ollama(handler))
    d = asyncio.run(r.route(cfg, "did jellyfin restart?"))
    assert (d.agent, d.confident, d.candidates[0]) == ("ops", True, "ops") and d.scores["ops"] > 0.99
    assert len(calls) == 2  # the agents' texts once, then the question
    assert asyncio.run(r.route(cfg, "hello there")).agent is None
    unsure = asyncio.run(r.route(cfg, "restart or repo?"))
    assert unsure.agent == "ops" and not unsure.confident and unsure.candidates == ("ops", "assistant")
    assert len(calls) == 4  # the agents' texts are remembered


def test_route_endpoint(tmp_path: Path):
    cfg = agents(tmp_path)
    d = SimpleNamespace(cfg=cfg)
    handler, _ = chat_reply({"agent": "ops", "confidence": "high", "runner_up": "none", "reason": "Logs."})
    client = TestClient(create_app(d, "s", runs_token="t0k", router=Router("http://ollama", client=ollama(handler))))
    auth = {"Authorization": "Bearer t0k"}
    assert client.post("/route", json={"request": "why?"}).status_code == 401
    assert client.post("/route", json={"request": " "}, headers=auth).status_code == 422
    got = client.post("/route", json={"request": "why did it restart?"}, headers=auth).json()
    assert (got["agent"], got["confident"], got["candidates"], got["request"]) == ("ops", True, ["ops"], "why did it restart?")
    off = TestClient(create_app(d, "s", runs_token="t0k"))
    assert off.post("/route", json={"request": "why?"}, headers=auth).status_code == 404
    down = TestClient(create_app(d, "s", runs_token="t0k", router=Router(
        "http://ollama", client=ollama(lambda req: httpx.Response(500, text="oops")))))
    assert down.post("/route", json={"request": "why?"}, headers=auth).status_code == 503


def test_schema_offers_none():
    assert schema(["a"])["properties"]["runner_up"]["enum"] == ["a", NONE]


def test_from_env(monkeypatch):
    monkeypatch.delenv("ROUTER_OLLAMA_URL", raising=False)
    assert Router.from_env() is None
    monkeypatch.setenv("ROUTER_OLLAMA_URL", "http://ollama:11434")
    monkeypatch.setenv("ROUTER_MODEL", "qwen3:4b")
    assert Router.from_env().think is False  # thinking off for a thinking model
    monkeypatch.setenv("ROUTER_MODEL", "gemma3:4b")
    assert Router.from_env().think is None  # and nothing sent to others
    monkeypatch.setenv("ROUTER_THINK", "true")
    r = Router.from_env()
    assert r.think is True and r.backend == "chat:gemma3:4b"
