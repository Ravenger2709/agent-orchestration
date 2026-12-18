"""Unit and mock-CLI tests for opencode-worker (Google AI Ultra Gemini 4 pool)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "opencode" / "opencode_run.py"

spec = importlib.util.spec_from_file_location("opencode_run", SCRIPT)
assert spec is not None and spec.loader is not None
opencode_run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(opencode_run)


class OpencodeHelpersTest(unittest.TestCase):
    def test_parse_and_resolve_google_ai_ultra_models(self):
        raw = [
            "opencode/big-pickle",
            "opencode/nemotron-3.5-lightning-free",
            "google/gemini-3.5-flash-lite",
            "google/gemini-4-neon",
            "google-ai-plan/gemini-4-neon",
            "google-ai-plan/gemini-4-hydrogen",
            "google-ai-plan/gemini-4-carbon-preview",
            "google-ai-plan/gemini-4-carbon",
            "google-ai-plan/gemini-flash-lite-latest",
        ]
        models = opencode_run.parse_models(raw)
        self.assertEqual(
            opencode_run.resolve_opencode_model("neon", models),
            "google-ai-plan/gemini-4-neon#xhigh",
        )
        self.assertEqual(
            opencode_run.resolve_opencode_model("neon", models, effort="High"),
            "google-ai-plan/gemini-4-neon#high",
        )
        self.assertEqual(
            opencode_run.resolve_opencode_model("neon", models, effort="default"),
            "google-ai-plan/gemini-4-neon",
        )
        self.assertEqual(
            opencode_run.resolve_opencode_model("hydrogen", models),
            "google-ai-plan/gemini-4-hydrogen#xhigh",
        )
        self.assertEqual(
            opencode_run.resolve_opencode_model("carbon", models),
            "google-ai-plan/gemini-4-carbon#high",
        )
        with self.assertRaises(ValueError):
            opencode_run.resolve_opencode_model("carbon", models, effort="xhigh")
        self.assertEqual(
            opencode_run.resolve_opencode_model("flash-lite", models),
            "google-ai-plan/gemini-flash-lite-latest",
        )
        self.assertEqual(
            opencode_run.resolve_opencode_model(
                "flash-lite",
                ["google/gemini-3.5-flash-lite", "google-ai-plan/gemini-3.5-flash-lite", "google-ai-plan/gemini-flash-lite-latest"],
            ),
            "google-ai-plan/gemini-3.5-flash-lite",
        )
        self.assertEqual(
            opencode_run.format_tool_line(
                {"tool": "codebase-memory-mcp_list_projects", "state": {"title": "codebase-memory-mcp_list_projects", "input": {}}}
            ),
            "· codebase-memory-mcp_list_projects",
        )

    def test_resolve_ignores_non_google_free_models(self):
        models = ["opencode/gemini-4-neon-fake", "opencode/big-pickle"]
        self.assertIsNone(opencode_run.resolve_opencode_model("neon", models))

    def test_parse_timeout(self):
        self.assertEqual(opencode_run.parse_timeout("0"), 0.0)
        self.assertEqual(opencode_run.parse_timeout("0m"), 0.0)
        self.assertEqual(opencode_run.parse_timeout("45"), 45.0)
        self.assertEqual(opencode_run.parse_timeout("300s"), 300.0)
        self.assertEqual(opencode_run.parse_timeout("60m"), 3600.0)
        self.assertEqual(opencode_run.parse_timeout("1h30m"), 5400.0)
        with self.assertRaises(ValueError):
            opencode_run.parse_timeout("soon")

    def test_select_agent_prefers_configured_profiles_with_builtin_fallback(self):
        configured = {"auditor", "advisor", "coder"}
        self.assertEqual(opencode_run.select_agent(None, advisor=True, read_only=False, available=configured), "advisor")
        self.assertEqual(opencode_run.select_agent(None, advisor=False, read_only=True, available=configured), "auditor")
        self.assertEqual(opencode_run.select_agent(None, advisor=False, read_only=False, available=configured), "coder")
        self.assertEqual(opencode_run.select_agent("custom", advisor=True, read_only=False, available=configured), "custom")

        empty: set[str] = set()
        self.assertEqual(opencode_run.select_agent(None, advisor=True, read_only=False, available=empty), "plan")
        self.assertEqual(opencode_run.select_agent(None, advisor=False, read_only=True, available=empty), "plan")
        self.assertEqual(opencode_run.select_agent(None, advisor=False, read_only=False, available=empty), "build")


class OpencodeWrapperCliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="opencode-worker-test-")
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name)
        self.home = self.workspace / "home"
        self.home.mkdir()
        self.opencode_bin_dir = self.home / ".opencode" / "bin"
        self.opencode_bin_dir.mkdir(parents=True)
        self.fake_opencode = self.opencode_bin_dir / "opencode"
        self.args_file = self.workspace / "captured_args.json"
        self.fake_opencode.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys, time\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if args and args[0] == 'models':\n"
            "    print('opencode/big-pickle')\n"
            "    print('opencode-go/qwen4-max')\n"
            "    if not os.environ.get('OC_NO_GOOGLE'):\n"
            "        print('google-ai-ultra/gemini-4-neon')\n"
            "        print('google-ai-ultra/gemini-4-hydrogen')\n"
            "    sys.exit(0)\n"
            "assert os.environ.get('AGENT_ORCHESTRATION_WORKER') == '1'\n"
            "Path(os.environ['OC_TEST_ARGS']).write_text(json.dumps(args))\n"
            "if os.environ.get('OC_SLEEP'):\n"
            "    time.sleep(float(os.environ['OC_SLEEP']))\n"
            "if os.environ.get('OC_QUOTA'):\n"
            "    print(json.dumps({'type': 'error', 'sessionID': 'ses_q1', 'error': {'message': 'HTTP 429 RESOURCE_EXHAUSTED'}}))\n"
            "    sys.exit(1)\n"
            "if os.environ.get('OC_EMPTY'):\n"
            "    print(json.dumps({'type': 'step_finish', 'sessionID': 'ses_e1', 'part': {'type': 'step-finish', 'tokens': {'input': 10, 'output': 0}}}))\n"
            "    sys.exit(0)\n"
            "print(json.dumps({'type': 'tool_use', 'sessionID': 'ses_123', 'part': {'id': 't1', 'callID': 'c1', 'type': 'tool', 'tool': 'read', 'state': {'status': 'completed', 'input': {'filePath': 'README.md'}}}}))\n"
            "print(json.dumps({'type': 'text', 'sessionID': 'ses_123', 'part': {'id': 'p1', 'type': 'text', 'text': 'draft'}}))\n"
            "print(json.dumps({'type': 'text', 'sessionID': 'ses_123', 'part': {'id': 'p1', 'type': 'text', 'text': 'final audit report'}}))\n"
            "print(json.dumps({'type': 'step_finish', 'sessionID': 'ses_123', 'part': {'type': 'step-finish', 'tokens': {'input': 1200, 'output': 300}}}))\n",
            encoding="utf-8",
        )
        self.fake_opencode.chmod(0o755)
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("OPENCODE_", "AGENT_ORCHESTRATION_", "OC_")) and key != "XDG_CONFIG_HOME"
        }
        self.env["HOME"] = str(self.home)
        self.env["PATH"] = "/usr/bin:/bin"
        self.env["OC_TEST_ARGS"] = str(self.args_file)

    def run_worker(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(SCRIPT), *args],
            cwd=self.workspace,
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    def write_opencode_config(self) -> None:
        cfg_dir = self.home / ".config" / "opencode"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "opencode.json").write_text(
            json.dumps({"agents": {"auditor": {}, "advisor": {}, "coder": {}}}),
            encoding="utf-8",
        )

    def test_models_lists_google_ultra_and_handles_unauthenticated(self):
        res = self.run_worker("--models", "--family", "hydrogen")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("selected: google-ai-ultra/gemini-4-hydrogen#xhigh", res.stdout)
        self.assertIn("google-ai-ultra/gemini-4-neon", res.stdout)
        self.assertIn("OpenCode Go models:", res.stdout)
        self.assertIn("opencode-go/qwen4-max", res.stdout)

        bad_variant = self.run_worker("--models", "--family", "carbon", "--effort", "xhigh")
        self.assertEqual(bad_variant.returncode, 2)
        self.assertIn("not supported for family 'carbon'", bad_variant.stderr)

        unauth = self.run_worker("--models", env={**self.env, "OC_NO_GOOGLE": "1"})
        self.assertEqual(unauth.returncode, 0, unauth.stderr)
        self.assertIn("No Google AI Ultra / Gemini models authenticated yet.", unauth.stdout)

    def test_read_only_configured_agent_add_dir_and_streaming_dedup(self):
        self.write_opencode_config()
        evidence = self.workspace / "evidence"
        evidence.mkdir()
        task = self.workspace / "task.md"
        task.write_text("Review the architecture", encoding="utf-8")

        res = self.run_worker(
            "-C", str(self.workspace),
            "--add-dir", str(evidence),
            "--read-only",
            "--effort", "xhigh",
            "--timeout", "0",
            "-f", str(task),
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("opencode google-ai-ultra/gemini-4-neon#xhigh · agent auditor · ses ses_123", res.stdout)
        self.assertIn("→ read README.md", res.stdout)
        self.assertIn("■ SUCCESS", res.stdout)
        self.assertIn("1.5k tok", res.stdout)
        self.assertIn("final audit report", res.stdout)
        self.assertNotIn("draft", res.stdout)

        args = json.loads(self.args_file.read_text(encoding="utf-8"))
        self.assertEqual(args[0], "run")
        self.assertIn("--auto", args)
        self.assertIn("--archived", args)
        self.assertEqual(args[args.index("--model") + 1], "google-ai-ultra/gemini-4-neon#xhigh")
        self.assertEqual(args[args.index("--agent") + 1], "auditor")
        prompt = args[args.index("--") + 1]
        self.assertIn("СТРОГИЙ READ-ONLY АУДИТ", prompt)
        self.assertIn(str(evidence.resolve()), prompt)
        self.assertIn("Review the architecture", prompt)

    def test_resume_session_standalone_and_fallback_agent(self):
        res = self.run_worker(
            "-C", str(self.workspace),
            "--session", "ses_prev",
            "--standalone",
            "--model", "google-ai-ultra/gemini-4-hydrogen",
            "Continue review",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        args = json.loads(self.args_file.read_text(encoding="utf-8"))
        self.assertIn("--standalone", args)
        self.assertNotIn("--archived", args)
        self.assertEqual(args[args.index("--session") + 1], "ses_prev")
        self.assertEqual(args[args.index("--agent") + 1], "build")

    def test_quota_timeout_empty_unauthenticated_and_recursion_guards(self):
        quota = self.run_worker("-C", str(self.workspace), "Check", env={**self.env, "OC_QUOTA": "1"})
        self.assertEqual(quota.returncode, 5, quota.stdout + quota.stderr)
        self.assertIn("QUOTA / RATE_LIMIT", quota.stdout)
        self.assertIn("--session ses_q1", quota.stdout)

        empty = self.run_worker("-C", str(self.workspace), "Check", env={**self.env, "OC_EMPTY": "1"})
        self.assertEqual(empty.returncode, 4, empty.stdout + empty.stderr)

        timed_out = self.run_worker(
            "-C", str(self.workspace), "--timeout", "1s", "Slow",
            env={**self.env, "OC_SLEEP": "3"},
        )
        self.assertEqual(timed_out.returncode, 2, timed_out.stdout + timed_out.stderr)
        self.assertIn("TIMEOUT", timed_out.stdout)

        unauth = self.run_worker("-C", str(self.workspace), "Check", env={**self.env, "OC_NO_GOOGLE": "1"})
        self.assertEqual(unauth.returncode, 2, unauth.stdout + unauth.stderr)
        self.assertIn("Google AI Ultra", unauth.stderr)

        recursive = self.run_worker(
            "-C", str(self.workspace), "Check",
            env={**self.env, "AGENT_ORCHESTRATION_WORKER": "1"},
        )
        self.assertEqual(recursive.returncode, 2, recursive.stdout + recursive.stderr)
        self.assertIn("delegation from an external worker is disabled", recursive.stderr)


if __name__ == "__main__":
    unittest.main()
