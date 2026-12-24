"""Dispatcher accounting and model selection without a live provider."""

import asyncio
import datetime as dt
from dataclasses import replace
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import httpx

from dispatcher.config import Config, ConfigError, Profile, allows_model, load_agent
from dispatcher.gateway import MAX_PAGES, Gateway, GatewayUsage
from dispatcher.jobs import JobResult, Runner, container_options, job_network, parse_output, proxy_name
from dispatcher.main import Dispatcher, create_app
from dispatcher.store import CostCheck

URL = "https://llm.example.com"
START = dt.datetime(2026, 12, 23, tzinfo=dt.UTC)
MODELS = {"haiku": "small", "sonnet": "openai/gpt-5"}
OPS = Profile(name="ops", provider="litellm")


def dispatcher(gateway, store, profile=OPS):
    runner = SimpleNamespace(gateway=gateway, token="direct", run=Mock())
    return Dispatcher(Config({profile.name: profile}), None, runner, 10, 1, store)


def after(seconds):
    return START + dt.timedelta(seconds=seconds)


def snapshot(cost):
    return GatewayUsage(cost, "api") if cost else GatewayUsage()


def check(seconds, previous=None, finished=START):
    return CostCheck("run", START, finished, previous, after(seconds))


class GatewayDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_window_including_repeated_empty_and_partial_totals(self):
        for answers in ([0, 0, 0.4, 0.9], [0.4, 0.4, 0.4, 0.9]):
            store = Mock()
            d = dispatcher(Gateway(URL, "key", "spend", MODELS), store)
            with patch.object(Gateway, "run_usage", side_effect=map(snapshot, answers)):
                previous = None
                for seconds, cost, due in zip((20, 60, 180, 480), answers, (60, 180, 480, None)):
                    row = check(seconds, previous)
                    await d.settle_cost(row)
                    store.record_cost.assert_called_with(row, snapshot(cost), after(due) if due else None)
                    previous = cost

    async def test_running_and_empty_checks_remain_provisional(self):
        store = Mock()
        d = dispatcher(Gateway(URL, "key", "spend", MODELS), store)
        running = check(900, finished=None)
        with patch.object(Gateway, "run_usage", side_effect=map(snapshot, [0.2, 0, 0])):
            await d.settle_cost(running)
            await d.settle_cost(check(480))
            await d.settle_cost(check(3600))
        self.assertEqual(store.record_cost.call_args_list, [
            call(running, snapshot(0.2), after(960)), call(check(480), snapshot(0), after(780)), call(check(3600), snapshot(0), None),
        ])

    async def test_spend_and_tokens_are_independent(self):
        gateway = Gateway(URL, "key", "spend", MODELS)
        for fields, expected in [
            ({"model": "chatgpt/gpt-6.2-sol", "spend": 0.03}, GatewayUsage(None, "subscription", 12)),
            ({"model": "gpt-6.2-sol", "model_group": "chatgpt/gpt-6.2-sol", "spend": 0.03},
             GatewayUsage(None, "subscription", 12)),
            ({"custom_llm_provider": "chatgpt", "spend": 0}, GatewayUsage(None, "subscription", 12)),
            ({"model": "ollama_chat/qwen3:4b", "spend": 0}, GatewayUsage(None, "local", 12)),
            ({"model": "openai/gpt-5", "spend": 0.2}, GatewayUsage(0.2, "api", 12)),
            ({"spend": 0}, GatewayUsage(None, "unknown", 12)),
            ({}, GatewayUsage(None, "unknown", 12)),
        ]:
            body = {"total_pages": 1, "data": [
                {"session_id": "alpenglow-run-run", "prompt_tokens": 10, "completion_tokens": 2, **fields},
                {"session_id": "alpenglow-run-run2", "spend": 1, "total_tokens": 5},
            ]}
            transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
            usage = await gateway.run_usage("run", START, transport=transport)
            self.assertEqual(usage, expected)
            store = Mock()
            with patch.object(Gateway, "run_usage", return_value=usage):
                await dispatcher(gateway, store).settle_cost(check(480))
            store.record_cost.assert_called_once_with(check(480), expected, None)

    async def test_cli_tokens_without_spend_access(self):
        d = dispatcher(Gateway(URL, "key", models=MODELS), Mock())
        d.runner.run.return_value = parse_output(json.dumps({
            "result": "ok", "total_cost_usd": 0.03, "modelUsage": {"chatgpt/gpt-6.2-sol": {}},
            "usage": {"input_tokens": 5635, "output_tokens": 41, "cache_read_input_tokens": 2334},
        }))
        result = await d._run_job(OPS, "run", "prompt", "dashboard")
        self.assertEqual(result.total_tokens, 8010)
        self.assertIsNone(result.cost_usd)
        self.assertEqual(result.cost_basis, "subscription")
        self.assertIsNone(parse_output('{"result":"ok","usage":{"input_tokens":true,"output_tokens":3}}').total_tokens)

    async def test_incomplete_spend_pages_are_retryable(self):
        gateway = Gateway(URL, "key", "spend", MODELS)
        rows = [{"session_id": "alpenglow-run-run", "spend": 0.4}]
        for body in ({}, {"data": rows, "total_pages": MAX_PAGES + 1}):
            transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
            with self.assertLogs("dispatcher.gateway", level="WARNING"):
                self.assertIsNone(await gateway.run_usage("run", START, transport=transport))

    async def test_periodic_recovery_retries_failed_final_lookup_and_database_errors(self):
        store = Mock()
        d = dispatcher(Gateway(URL, "key", "spend", MODELS), store)
        rows = [check(t, 0.4) for t in range(480, 540, 10)]
        store.due_costs.side_effect = [OSError("database unavailable"), *([row] for row in rows)]
        store.record_cost.side_effect = [OSError("write failed"), None]
        # Failed lookups and writes leave the run due on the next sweep.
        with (patch.object(Gateway, "run_usage", side_effect=[None, TimeoutError(), *map(snapshot, [0, 0.2, 0.8, 0.9])]),
              patch("asyncio.sleep", side_effect=[None] * len(rows) + [asyncio.CancelledError()]),
              self.assertLogs("dispatcher", level="ERROR"),
              self.assertRaises(asyncio.CancelledError)):
            await d.recover_costs()
        self.assertEqual(store.record_cost.call_args_list, [call(rows[-2], snapshot(0.8), None), call(rows[-1], snapshot(0.9), None)])
        self.assertEqual(store.due_costs.call_args_list, [call(URL)] * 7)

    async def test_sweep_waits_for_slow_lookup_and_reaches_every_due_run(self):
        store = Mock()
        d = dispatcher(Gateway(URL, "key", "spend", MODELS), store)
        rows = [CostCheck(str(i), START, START, None, after(480)) for i in range(5)]
        store.due_costs.return_value = rows
        started, release = asyncio.Event(), asyncio.Event()

        async def lookup(run_id, since):
            if run_id == "0":
                started.set()
                await release.wait()
            return snapshot(0.2)

        with (patch.object(Gateway, "run_usage", side_effect=lookup) as gateway,
              patch("asyncio.sleep", side_effect=asyncio.CancelledError)):
            worker = asyncio.create_task(d.recover_costs())
            await asyncio.wait_for(started.wait(), 1)
            store.due_costs.assert_called_once_with(URL)
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await worker
        store.due_costs.assert_called_once_with(URL)
        self.assertCountEqual(gateway.await_args_list, [call(row.id, START) for row in rows])
        self.assertCountEqual(store.record_cost.call_args_list, [call(row, snapshot(0.2), None) for row in rows])

    async def test_lifespan_starts_and_cancels_recovery(self):
        d = dispatcher(Gateway(URL, "key", "spend", MODELS), Mock())
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def worker():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        d.recover_costs = AsyncMock(side_effect=worker)
        app = create_app(d)
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(started.wait(), 1)
        self.assertTrue(stopped.is_set())
        d.recover_costs.assert_awaited_once()

    async def test_billable_runner_exception(self):
        store = Mock()
        d = dispatcher(Gateway(URL, "key", "spend", MODELS), store)

        def timeout(*args, **kwargs):
            store.mark_cost_pending.assert_called_once_with("run", URL)
            raise TimeoutError("after model calls")

        d.runner.run.side_effect = timeout
        with self.assertRaisesRegex(TimeoutError, "after model calls"):
            await d._run_job(OPS, "run", "prompt", "dashboard")
        store.record_cost.assert_not_called()

    async def test_registration_failure_prevents_untracked_spend(self):
        store = Mock()
        store.mark_cost_pending.side_effect = OSError("database unavailable")
        d = dispatcher(Gateway(URL, "key", "spend", MODELS), store)
        with self.assertRaises(OSError):
            await d._run_job(OPS, "run", "prompt", "dashboard")
        d.runner.run.assert_not_called()

    async def test_returned_error_uses_gateway_cost(self):
        store = Mock()
        d = dispatcher(Gateway(URL, "key", "spend", MODELS), store)
        d.runner.run.return_value = JobResult("failed", True, cost_usd=7)
        result = await d._run_job(OPS, "run", "prompt", "dashboard")
        self.assertTrue(result.is_error)
        self.assertIsNone(result.cost_usd)
        store.mark_cost_pending.assert_called_once_with("run", URL)

    async def test_without_accounting(self):
        for gateway, expected in ((None, 7), (Gateway(URL, "key", None, MODELS), None)):
            store = Mock()
            profile = replace(OPS, provider="anthropic") if gateway is None else OPS
            d = dispatcher(gateway, store, profile)
            app = create_app(d)
            async with app.router.lifespan_context(app):
                d.runner.run.return_value = JobResult("failed", True, cost_usd=7)
                result = await d._run_job(profile, "run", "prompt", "dashboard")
            self.assertEqual(result.cost_usd, expected)
            store.mark_cost_pending.assert_not_called()
            store.due_costs.assert_not_called()

    def test_background_mapping_even_with_explicit_provider_model(self):
        profile = replace(OPS, model="openai/gpt-5")
        with self.assertRaisesRegex(ConfigError, "haiku.*background"):
            dispatcher(Gateway(URL, "key", models={"opus": "large"}), Mock(), profile)
        gateway = Gateway(URL, "key", models={"haiku": "openai/small"})
        dispatcher(gateway, Mock(), profile)
        env = container_options(profile, "run-token", "img", run_id="run", gateway=gateway)["environment"]
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "openai/small")
        self.assertNotIn("ANTHROPIC_MODEL", env)
        with self.assertRaisesRegex(ConfigError, "opus.*sonnet"):
            gateway.targets(replace(OPS, model="opusplan"))

    def test_missing_aliases_on_start_and_reload(self):
        with self.assertRaisesRegex(ConfigError, "haiku.*background"):
            dispatcher(Gateway(URL, "key", models={"sonnet": "gpt"}), Mock())
        with self.assertRaisesRegex(ConfigError, "sonnet"):
            dispatcher(Gateway(URL, "key", models={"haiku": "small"}), Mock())
        d = dispatcher(Gateway(URL, "key", models=MODELS), Mock())
        with self.assertRaisesRegex(ConfigError, "fable.*opus"):
            d.reload(Config({"ops": OPS, "other": replace(OPS, name="other", model="fable", models=("opus[1m]",))}))
        self.assertEqual(d.cfg.profiles, {"ops": OPS})

    def test_stale_session_choice_cannot_bypass_reloaded_allowlist(self):
        store = Mock()
        store.get_session.return_value = SimpleNamespace(profile="ops", model="opus", provider="anthropic")
        d = dispatcher(Gateway(URL, "key", models=MODELS), store,
                       Profile(name="ops", sessions=True, manual=True, models=("sonnet",)))
        run, status, why = d.accept_manual("ops", "continue", "user", session_id="session")
        self.assertIsNone(run)
        self.assertEqual(status, 422)
        self.assertIn("opus", why)

    def test_provider_names_and_allowlist(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "ops"
            folder.mkdir()
            path = folder / "agent.yaml"
            path.write_text("provider: litellm\nmodel: openai/gpt-5\nmodels: [openai/gpt-5-mini, 'sonnet[1m]']\n")
            profile, _ = load_agent(folder, {})
            dispatcher(Gateway(URL, "key", models=MODELS), Mock(), profile)
            self.assertTrue(allows_model(profile, "openai/gpt-5"))
            self.assertTrue(allows_model(profile, "openai/gpt-5-mini"))
            self.assertFalse(allows_model(profile, "openai/other"))
            for bad in ("provider: invalid", "background_model: chatgpt/gpt", "models: [chatgpt/gpt]",
                        "model: qwen3:4b", "model: --flag", "model: 5", "models: [false]", "models: ['a b']"):
                path.write_text(bad)
                with self.assertRaises(ValueError):
                    load_agent(folder, {})

    async def test_reload_preserves_accepted_provider_and_accounting(self):
        store = Mock()
        direct = Profile(name="ops")
        gateway = Gateway(URL, "virtual", "spend")
        d = dispatcher(gateway, store, direct)
        d.runner.run.return_value = JobResult("ok", False, cost_usd=1)
        selected = replace(OPS, model="chatgpt/gpt", background_model="qwen3:4b")
        self.assertEqual(d.reload(Config({"ops": selected})), ["ops"])
        original = await d._run_job(direct, "old", "prompt", "dashboard")
        self.assertEqual((original.cost_basis, original.cost_usd), ("estimate", 1))
        store.mark_cost_pending.assert_not_called()
        changed = await d._run_job(selected, "new", "prompt", "dashboard")
        self.assertIsNone(changed.cost_usd)
        store.mark_cost_pending.assert_called_once_with("new", URL)
        with self.assertRaisesRegex(ConfigError, "configure LiteLLM"):
            dispatcher(None, store, selected)

    def test_proxy_and_job_credentials_are_isolated_across_switches(self):
        gateway = Gateway(URL, "virtual", "spend")
        client = Mock()
        from docker.errors import NotFound
        client.containers.get.side_effect = NotFound("missing")
        runner = Runner("direct", Mock(), client=client, gateway=gateway)
        direct = Profile(name="ops")
        selected = replace(OPS, model="chatgpt/gpt", background_model="qwen3:4b")
        self.assertNotEqual(proxy_name(direct), proxy_name(selected))
        self.assertNotEqual(job_network(direct), job_network(selected))
        runner.ensure_egress(direct)
        runner.ensure_egress(selected)
        a, b = [c.kwargs["environment"] for c in client.containers.create.call_args_list]
        self.assertEqual(a["MODEL_TOKEN"], "direct")
        self.assertNotIn("MODEL_UPSTREAM", a)
        self.assertNotIn("MODEL_GATEWAY", a)
        self.assertEqual(b["MODEL_TOKEN"], "virtual")
        self.assertEqual(b["MODEL_UPSTREAM"], URL)
        self.assertNotEqual(a["RUN_TOKEN_KEY"], b["RUN_TOKEN_KEY"])
        env = container_options(selected, "run-token", "img", gateway=gateway)["environment"]
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "qwen3:4b")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "run-token")
        self.assertFalse({"direct", "virtual", "spend"}.intersection(env.values()))

    def test_cannot_resume_across_providers_even_with_explicit_model(self):
        for before, after in (("litellm", "anthropic"), ("anthropic", "litellm")):
            store = Mock()
            store.get_session.return_value = SimpleNamespace(profile="ops", model=None, provider=before)
            profile = replace(OPS, provider=after, manual=True, sessions=True, models=("sonnet",))
            d = dispatcher(Gateway(URL, "key", models=MODELS), store, profile)
            run, status, why = d.accept_manual("ops", "hello", "user", "session", "sonnet")
            self.assertIsNone(run)
            self.assertEqual(status, 409)
            self.assertIn("new conversation", why)
            store.try_create.assert_not_called()

    async def test_catalogue_uses_virtual_key_and_returns_only_valid_model_ids(self):
        def handler(request):
            self.assertEqual(request.url.path, "/v1/models")
            self.assertEqual(request.headers["authorization"], "Bearer virtual")
            return httpx.Response(200, json={"data": [
                {"id": "qwen3:4b", "metadata": "private"}, {"id": "chatgpt/gpt"},
                {"id": "qwen3:4b"}, {"id": "--flag"}, {"id": 3}, {},
            ]})
        gateway = Gateway(URL, "virtual", "spend")
        self.assertEqual(await gateway.available_models(httpx.MockTransport(handler)), ["chatgpt/gpt", "qwen3:4b"])
        with self.assertRaisesRegex(ConfigError, "Cannot load"):
            await gateway.available_models(httpx.MockTransport(lambda req: httpx.Response(403)))
