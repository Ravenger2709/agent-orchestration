"""Model selection and CLI overrides without authenticated agents."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SKILLS = Path(__file__).resolve().parents[1] / "skills"
sys.path.insert(0, str(SKILLS / "agy"))
sys.path.insert(0, str(SKILLS / "codex-review" / "lib"))

import agy_run  # noqa: E402
from codex_review import common  # noqa: E402


class ModelsTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory(prefix="orchestration-models-")
        self.addCleanup(workspace.cleanup)
        self.home = Path(workspace.name)
        self.cache = self.home / "models.json"
        env = {k: v for k, v in os.environ.items() if not k.startswith("CODEX_")}
        env.update(HOME=str(self.home))
        override = mock.patch.dict(os.environ, env, clear=True)
        override.start()
        self.addCleanup(override.stop)

    def write_models(self, *models):
        self.cache.write_text(json.dumps({"models": models}))

    def test_codex_selects_numeric_versions_and_ignores_hidden_models(self):
        self.write_models(
            {"slug": "gpt-6.2-sol", "context_window": 500_000},
            {"slug": "gpt-6.3-sol", "context_window": 320_000},
            {"slug": "gpt-8-sol", "visibility": "hide"},
            {"slug": "gpt-6.1-terra"},
            {"slug": "gpt-7-terra"},
            {"slug": "gpt-6.11-terra"},
            {"slug": "gpt-7.1.2-astra", "context_window": 300_000},
            {"slug": "gpt-7.1.10-astra", "context_window": 350_000},
            {"slug": "gpt-8-astra-preview"},
            {"slug": "gpt-7.1.10-astra", "context_window": 325_000, "priority": 1},
            {"slug": "gpt-7.1.10-astra", "context_window": 375_000, "priority": 2},
            None,
        )
        self.assertEqual(common.resolve_codex_family("sol", self.cache), ("gpt-6.3-sol", 320_000))
        self.assertEqual(common.resolve_codex_family("terra", self.cache), ("gpt-7-terra", None))
        self.assertEqual(common.resolve_codex_family("astra", self.cache), ("gpt-7.1.10-astra", 325_000))

    def test_codex_fallbacks_on_missing_or_invalid_cache(self):
        expected = {
            "terra": ("gpt-6.1-terra", 500_000), "sol": ("gpt-6.2-sol", 500_000),
            "astra": ("gpt-6.2-astra", 272_000),
        }
        for value in (None, "{", "[]", '{"models":[null]}'):
            with self.subTest(cache=value):
                if value is not None:
                    self.cache.write_text(value)
                self.assertEqual(
                    {family: common.resolve_codex_family(family, self.cache) for family in expected},
                    expected,
                )

    def test_codex_overrides_and_smaller_window_reach_the_cli(self):
        self.write_models(
            {"slug": "gpt-6.3-sol", "context_window": 320_000},
            {"slug": "gpt-6.2-sol", "context_window": 400_000},
            {"slug": "gpt-7-terra"},
        )
        with mock.patch.dict(os.environ, {
            "CODEX_MODELS_CACHE": str(self.cache), "CODEX_SOL_MODEL": "gpt-6.2-sol",
            "CODEX_ASTRA_MODEL": "custom-astra", "CODEX_TERRA_MODEL": "gpt-7-terra",
        }):
            self.assertEqual(common.resolve_codex_family("sol"), ("gpt-6.2-sol", 400_000))
            self.assertEqual(common.resolve_codex_family("astra"), ("custom-astra", None))
            cmd = [sys.executable, str(SKILLS / "codex" / "codex_agent.py")]
            models = subprocess.check_output([*cmd, "--models"], text=True)
            self.assertIn("terra: gpt-7-terra", models)
            self.assertIn("sol: gpt-6.2-sol", models)
            self.assertIn("astra: custom-astra", models)
            dry = subprocess.check_output([
                *cmd, "--dry-run", "-C", str(self.home), "--backend",
                "--model", "gpt-6.3-sol", "--effort", "medium", "test",
            ], text=True).splitlines()[0]
            self.assertIn("-m gpt-6.3-sol", dry)
            self.assertIn('model_reasoning_effort="medium"', dry)
            self.assertIn("model_context_window=320000", dry)
            self.assertNotIn("model_auto_compact_token_limit", dry)

    def test_review_defaults_follow_families_and_config_overrides(self):
        self.write_models({"slug": "gpt-7-terra"}, {"slug": "gpt-6.3-sol"})
        config_file = self.home / "review.json"
        with mock.patch.object(common, "CONFIG_FILE", config_file), mock.patch.dict(
            os.environ, {"CODEX_MODELS_CACHE": str(self.cache)},
        ):
            config = common.load_config()
            self.assertEqual((config["model"], config["effort"]), ("gpt-7-terra", "xhigh"))
            self.assertEqual((config["deep_model"], config["deep_effort"]), ("gpt-7-terra", "max"))
            self.assertEqual((config["design_model"], config["design_effort"]), ("gpt-6.3-sol", "high"))
            self.assertEqual(common.model_price(config, "gpt-6.3-sol")["input"], 2.00)
            config_file.write_text(json.dumps({
                "model": "fixed-terra", "design_model": "fixed-sol",
                "repos": {"/project": {"deep_model": "fixed-deep"}},
            }))
            config = common.load_config("/project")
            self.assertEqual(
                (config["model"], config["deep_model"], config["design_model"]),
                ("fixed-terra", "fixed-deep", "fixed-sol"),
            )

    def test_agy_reads_and_refreshes_the_model_cache(self):
        models = (
            "slug\tname\n"
            "gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\n"
            "gemini-5-neon-xhigh\tGemini 5 Neon (XHigh)\n"
            "gemini-5.11-carbon-high\tGemini 5.11 Carbon (High)\n"
            "gemini-5.2-carbon-high\tGemini 5.2 Carbon (High)\n"
        )
        success = subprocess.CompletedProcess(["agy", "models"], 0, stdout=models)
        with mock.patch.object(agy_run.subprocess, "run", return_value=success) as run:
            self.assertEqual(agy_run.resolve_agy_model("neon", "xhigh"), "gemini-5-neon-xhigh")
            self.assertEqual(agy_run.resolve_agy_model("carbon", "xhigh"), "gemini-5.11-carbon-high")
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0], ["agy", "models"])
            self.assertEqual(run.call_args.kwargs["timeout"], 5)
            cache = agy_run.cli_home() / "orchestration_models_cache.json"
            expired = time.time() - agy_run.CACHE_TTL - 10
            os.utime(cache, (expired, expired))
            run.side_effect = FileNotFoundError
            self.assertEqual(agy_run.resolve_agy_model("neon", "xhigh"), "gemini-4-neon-xhigh")
            self.assertEqual(run.call_count, 2)
