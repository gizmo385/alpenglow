"""Check the deployed gateway against the dispatcher defaults without a provider."""

import unittest
from pathlib import Path

import yaml

from dispatcher.config import load
from dispatcher.gateway import Gateway, gateway_for

ROOT = Path(__file__).resolve().parents[3]
SERVICE = ROOT / "litellm"
DISPATCHER = ROOT / "claude-dispatcher"


# Agents moved to LiteLLM in the agent editor; the rest stay on Anthropic.
LITELLM_AGENTS = {"security", "upgrade"}


class LiteLLMServiceTests(unittest.TestCase):
    def assert_provider(self, profile, gateway):
        if profile.name in LITELLM_AGENTS:
            self.assertEqual(profile.provider, "litellm")
            self.assertIs(gateway_for(profile, gateway), gateway)
        else:
            self.assertEqual(profile.provider, "anthropic")
            self.assertIsNone(gateway_for(profile, gateway))
        self.assertTrue(gateway.targets(profile))

    def test_opt_in_example_matches_service_and_all_agents(self):
        lines = (DISPATCHER / ".env.example").read_text().splitlines()
        self.assertFalse(any(line.startswith("MODEL_GATEWAY_") for line in lines))
        defaults = dict(line[1:].split("=", 1) for line in lines if line.startswith("#MODEL_GATEWAY_"))
        gateway = Gateway.from_env({**defaults, "MODEL_GATEWAY_KEY": "unused"})
        for profile in load(DISPATCHER / "agents").profiles.values():
            self.assert_provider(profile, gateway)
        self.assertEqual(gateway.models, dict.fromkeys(("opus", "sonnet", "haiku"), "chatgpt/gpt-6.2-sol"))
        service = yaml.safe_load((SERVICE / "compose.yaml").read_text())["services"]["litellm"]
        self.assertEqual(service["environment"]["PROXY_BASE_URL"], gateway.url)
        self.assertEqual("https://" + service["labels"]["caddy.@litellm.host"], gateway.url)
        # ChatGPT models live in the UI-managed database, outside config.yaml.
        self.assertEqual(service["environment"]["STORE_MODEL_IN_DB"].lower(), "true")
        self.assertNotIn("ports", service)
        self.assertIn("./config.yaml:/app/config.yaml:ro", service["volumes"])

    def test_alternate_names_and_background_mapping(self):
        config = yaml.safe_load((SERVICE / "config.yaml").read_text())
        self.assertIn("qwen3:4b", {entry["model_name"] for entry in config["model_list"]})
        gateway = Gateway.from_env({
            "MODEL_GATEWAY_URL": "https://ai.acbc.house", "MODEL_GATEWAY_KEY": "unused",
            "MODEL_GATEWAY_MODELS": "opus=chatgpt/gpt-6.2-sol,sonnet=chatgpt/gpt-6.1-terra,haiku=qwen3:4b",
        })
        for profile in load(DISPATCHER / "agents").profiles.values():
            self.assert_provider(profile, gateway)
        self.assertEqual(gateway.job_env()["ANTHROPIC_MODEL"], "chatgpt/gpt-6.1-terra")
        self.assertEqual(gateway.job_env()["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "qwen3:4b")
