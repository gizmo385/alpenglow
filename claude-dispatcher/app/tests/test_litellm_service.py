"""Check the deployed gateway against the dispatcher defaults without a provider."""

import unittest
from pathlib import Path

import yaml

from dispatcher.config import load
from dispatcher.gateway import Gateway, parse_models

ROOT = Path(__file__).resolve().parents[3]
SERVICE = ROOT / "litellm"
DISPATCHER = ROOT / "claude-dispatcher"


class LiteLLMServiceTests(unittest.TestCase):
    def test_shipped_agents_and_background_model_are_served(self):
        config = yaml.safe_load((SERVICE / "config.yaml").read_text())
        exposed = {entry["model_name"] for entry in config["model_list"]}
        defaults = dict(line[1:].split("=", 1) for line in (DISPATCHER / ".env.example").read_text().splitlines()
                        if line.startswith("#MODEL_GATEWAY_"))
        gateway = Gateway(defaults["MODEL_GATEWAY_URL"], "unused",
                          models=parse_models(defaults["MODEL_GATEWAY_MODELS"]))
        profiles = load(DISPATCHER / "agents").profiles
        gateway.validate_models(profiles)
        self.assertLessEqual(set(gateway.models.values()), exposed)
        self.assertIn(gateway.job_env()["ANTHROPIC_DEFAULT_HAIKU_MODEL"], exposed)
        for profile in profiles.values():
            for model in (profile.model or "sonnet", *profile.models):
                alias = model.removesuffix("[1m]")
                self.assertIn(gateway.models.get(alias, model), exposed)

    def test_private_route_and_read_only_config(self):
        service = yaml.safe_load((SERVICE / "compose.yaml").read_text())["services"]["litellm"]
        self.assertNotIn("ports", service)
        self.assertIn("./config.yaml:/app/config.yaml:ro", service["volumes"])
        self.assertIn("/app/config.yaml", service["command"])
        labels = service["labels"]
        self.assertEqual(labels["caddy"], "*.acbc.house")
        self.assertEqual(labels["caddy.@litellm.host"], "litellm.acbc.house")
        paths = labels["caddy.@litellm.path"].split()
        self.assertIn("/v1/messages", paths)
        self.assertIn("/spend/logs/v2", paths)
        self.assertNotIn("/key/generate", paths)
