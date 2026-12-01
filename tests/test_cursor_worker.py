import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "skills/team/bin/cursor-worker"
MOCK = ROOT / "tests/fixtures/cursor_agent.py"


class CursorWorkerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cli = self.root / "cursor-agent"
        shutil.copy2(MOCK, self.cli)
        self.config = self.root / "worker.json"
        self.config.write_text("{}")
        self.cursor_config = self.root / "configured-cursor"
        self.cursor_config.mkdir()
        self.state = self.root / "agent-orchestration/cursor-worker"
        self.project = self.root / "project"
        self.project.mkdir()
        self.env = {
            **os.environ,
            "CURSOR_WORKER_CLI": str(self.cli),
            "CURSOR_WORKER_CONFIG": str(self.config),
            "CURSOR_CONFIG_DIR": str(self.cursor_config),
            "XDG_STATE_HOME": str(self.root),
            "XDG_CONFIG_HOME": str(self.root / "xdg-config"),
            "CURSOR_API_KEY": "FAKE_CURSOR_KEY",
            "CURSOR_API_ENDPOINT": "https://example.invalid",
            "GROK_BUILD_API_KEY": "FAKE_GROK_KEY",
            "ANTHROPIC_API_KEY": "FAKE_ANTHROPIC_KEY",
        }
        self.env.pop("AGENT_ORCHESTRATION_WORKER", None)

    def options(self, **overrides):
        (self.root / "control.json").write_text(json.dumps(overrides))

    def command(self, *args, cwd=None):
        return [str(WORKER), "-C", str(cwd or self.project), *args]

    def worker(self, *args, cwd=None):
        return subprocess.run(self.command(*args, cwd=cwd), env=self.env, text=True,
                              capture_output=True, timeout=10)

    def background(self, *args, cwd=None):
        process = subprocess.Popen(self.command(*args, cwd=cwd), env=self.env, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.cleanup_process, process)
        return process

    @staticmethod
    def cleanup_process(process):
        if process.poll() is None:
            process.terminate()
        with process:
            process.communicate(timeout=10)

    def calls(self):
        return [json.loads(path.read_text()) for path in (self.root / "calls").glob("*")]

    def runs(self):
        return [json.loads(path.read_text()) for path in (self.state / "runs").glob("*/run.json")]

    def wait_for_calls(self, count):
        deadline = time.monotonic() + 5
        while len(list((self.root / "calls").glob("*"))) < count and time.monotonic() < deadline:
            time.sleep(0.02)

    def test_catalog_discovers_generations_without_dispatch(self):
        result = self.worker("--models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(result.stdout.index("grok-4.8-high"), result.stdout.index("grok-4.7-high"))
        self.assertIn("grok-4.7-high  Grok 4.7 High", result.stdout)
        self.assertIn("grok-4.7  Grok 4.7  [effort=?, speed=?", result.stdout)
        self.assertEqual(self.calls(), [])

    def test_latest_filtered_catalog_keeps_each_claude_line(self):
        self.options(catalog={
            "claude-opus-5-thinking-high": "Claude Opus 5 High",
            "claude-opus-5-5-high": "Claude Opus 5.5 High",
            "claude-opus-5-5-high-fast": "Claude Opus 5.5 High Fast",
            "claude-sonnet-5-5-low": "Claude Sonnet 5.5 Low",
            "claude-haiku-5-5-low": "Claude Haiku 5.5 Low",
            "claude-fable-5-1-low": "Claude Fable 5.1 Low",
            "claude-fable-5-2-low": "Claude Fable 5.2 Low",
            "grok-4.7-high": "Grok 4.7 High",
        })
        result = self.worker("--models", "--family", "anthropic", "--latest")
        self.assertEqual(result.returncode, 0, result.stderr)
        for model in ("claude-opus-5-5-high", "claude-opus-5-5-high-fast",
                      "claude-sonnet-5-5-low", "claude-haiku-5-5-low", "claude-fable-5-2-low"):
            self.assertIn(f"  {model}  ", result.stdout)
        for model in ("claude-opus-5-thinking-high", "claude-fable-5-1-low", "grok-4.7-high"):
            self.assertNotIn(f"  {model}  ", result.stdout)
        unfiltered = self.worker("--models", "--family", "anthropic")
        self.assertEqual(unfiltered.returncode, 0, unfiltered.stderr)
        self.assertIn("claude-opus-5-thinking-high", unfiltered.stdout)
        self.assertFalse(self.calls())

    def test_default_is_pinned_and_parameters_are_exact(self):
        result = self.worker("--family", "grok", "--effort", "high", "--speed", "standard", "Find bug")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self.calls()[0]["args"]
        self.assertEqual(args[args.index("--model") + 1], "grok-4.7-high")
        self.assertFalse(any(flag in args for flag in ("--effort", "--speed", "--context")))

    def test_low_cost_family_profiles(self):
        for family, expected in {
            "openai": "gpt-5.6-luna-low",
            "anthropic": "claude-haiku-5-5-low",
            "composer": "composer-2.5",
            "google": "gemini-3.8-flash-low",
        }.items():
            with self.subTest(family=family):
                result = self.worker("--family", family, "Inspect code")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(expected, result.stderr)

    def test_unconfirmed_standard_and_new_generation_fail_closed(self):
        self.options(catalog={
            "grok-4.7": "Grok 4.7 High",
            "grok-4.7-high-fast": "Grok 4.7 High Fast",
            "grok-4.7-pro-high-standard": "Grok 4.7 Pro High Standard",
            "grok-4.8-high": "Grok 4.8 High Standard",
        })
        result = self.worker("Find bug")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No model was started", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_unavailable_parameters_and_cross_family_do_not_fall_back(self):
        for flags in (("--model", "grok-4.7-high-standard"), ("--effort", "medium"),
                      ("--context", "2m"), ("--model", "gpt-5.6-luna-low"),
                      ("--model", "grok-4.7-high-fast")):
            with self.subTest(flags=flags):
                self.assertNotEqual(self.worker(*flags, "Find bug").returncode, 0)
        self.assertFalse(self.calls())

    def test_explicit_context_and_fast_are_independent(self):
        result = self.worker("--context", "500k", "Inspect code")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("context=500k", result.stderr)
        result = self.worker("--speed", "fast", "Inspect code")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("grok-4.7-high-fast", result.stderr)

    def test_contradictory_speed_is_never_runnable(self):
        self.options(catalog={"grok-4.7-high": "Grok 4.7 High Fast"})
        for speed in ("standard", "fast"):
            result = self.worker("--speed", speed, "Inspect code")
            self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [])

    def test_user_profile_explicit_context(self):
        self.config.write_text(json.dumps({"profiles": {
            "grok": {"base": "grok-4.7", "effort": "high", "context": "500k"}
        }}))
        result = self.worker("Inspect code")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("context=500k", result.stderr)

    def test_conflicting_model_labels_do_not_confirm_runtime_model(self):
        self.options(catalog={
            "grok-4.7-high": "Grok 4.7 High",
            "grok-4.7-high-fast": "Grok 4.7 High",
        })
        result = self.worker("Inspect code")
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.runs()[0]["status"], "model-unconfirmed")

    def test_command_policies_and_private_log(self):
        global_config = self.cursor_config / "cli-config.json"
        original = {"authInfo": {"teamId": 123, "activeTeamId": 456},
                    "permissions": {"deny": ["Read(private/**)"]}}
        global_config.write_text(json.dumps(original))
        (self.project / ".cursor").mkdir()
        (self.project / ".cursor/cli.json").write_text(json.dumps(
            {"permissions": {"allow": ["Shell(*)"], "deny": ["Read(internal/**)"]}}))
        task = self.root / "task.md"
        text = "Review fake credential FAKE_TASK_SECRET"
        task.write_text(text)
        result = self.worker("--role", "reviewer", "--mode", "read", "-f", str(task))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "live answer")
        self.assertIn("[cursor tool] read started", result.stderr)
        call = self.calls()[0]
        self.assertIn(text, call["prompt"])
        self.assertIn("reviewer", call["prompt"])
        self.assertNotIn(text, " ".join(call["args"]))
        self.assertIn("ask", call["args"])
        self.assertIn("Write(**)", call["config"]["permissions"]["deny"])
        self.assertIn("Read(private/**)", call["config"]["permissions"]["deny"])
        self.assertIn("Read(internal/**)", call["config"]["permissions"]["deny"])
        self.assertNotIn("Shell(*)", call["config"]["permissions"]["allow"])
        self.assertEqual(call["config"]["authInfo"], {"teamId": 123, "activeTeamId": 456})
        self.assertEqual(json.loads(global_config.read_text()), original)
        for file in (self.state / "runs").glob("*/*"):
            self.assertNotIn("FAKE_", file.read_text())
            self.assertNotIn("live answer", file.read_text())
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)

    def test_result_must_confirm_model_auth_and_task(self):
        for case in ("missing-result", "wrong-model", "wrong-auth", "wrong-tool",
                     "unconfirmed", "blocked"):
            with self.subTest(case=case):
                self.options(case=case)
                result = self.worker("Inspect code")
                self.assertNotEqual(result.returncode, 0, result.stderr)

    def test_resume_reuses_session_and_revalidates_exact_profile(self):
        self.assertEqual(self.worker("--mode", "edit", "--role", "developer", "Fix").returncode, 0)
        first = self.runs()[0]
        run_id = first["run_id"]
        # Older browser-authenticated reports predate the auth_source field.
        first.pop("auth_source")
        (self.state / "runs" / run_id / "run.json").write_text(json.dumps(first))
        result = self.worker("--resume", run_id, "Continue")
        self.assertEqual(result.returncode, 0, result.stderr)
        resumed = next(call for call in self.calls() if "--resume" in call["args"])
        self.assertIn(first["session"], resumed["args"])
        self.assertIn("developer", resumed["prompt"])
        self.assertNotIn("--mode", resumed["args"])
        self.assertEqual(next(run for run in self.runs() if run["parent"] == run_id)["session"],
                         first["session"])
        self.assertNotEqual(self.worker("--resume", run_id, "--mode", "read", "Continue").returncode, 0)
        self.options(catalog={"grok-4.8-high": "Grok 4.8 High Standard"})
        self.assertNotEqual(self.worker("--resume", run_id, "Continue").returncode, 0)
        self.assertEqual(len(self.calls()), 2)

    def test_quota_never_retries_or_leaks_stderr(self):
        for case in ("limit", "limit-event"):
            with self.subTest(case=case):
                self.options(case=case)
                result = self.worker("--attempts", "2", "Inspect code")
                self.assertEqual(result.returncode, 75, result.stderr)
                self.assertNotIn("FAKE_PROVIDER_KEY", result.stderr)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual({run["status"] for run in self.runs()}, {"limit"})

    def test_timeout_stops_process_group_and_saves_session(self):
        self.options(case="timeout")
        result = self.worker("--timeout", "2", "Inspect code")
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertTrue((self.root / "child-ready").is_file())
        self.assertTrue((self.root / "child-stopped").is_file())
        run = self.runs()[0]
        self.assertEqual(run["status"], "timeout")
        self.assertIsNotNone(run["session"])

    def test_sigterm_stops_process_group(self):
        self.options(case="timeout")
        process = self.background("Inspect code")
        deadline = time.monotonic() + 5
        while not (self.root / "child-ready").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue((self.root / "child-ready").exists())
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 143, stderr)
        self.assertTrue((self.root / "child-stopped").exists())

    def test_parallel_slots_and_worktree_edit_lock(self):
        self.options(case="slow")
        (self.project / ".git").mkdir()
        nested = self.project / "nested"
        nested.mkdir()
        separate = self.root / "worktree"
        separate.mkdir()
        first = self.background("--mode", "edit", "Edit")
        self.wait_for_calls(1)
        result = self.worker("--mode", "edit", "Edit nested", cwd=nested)
        self.assertIn("Another worker is editing", result.stderr)
        second = self.background("--mode", "edit", "Independent edit", cwd=separate)
        self.wait_for_calls(2)
        third = self.worker("Third agent")
        self.assertIn("No worker slots", third.stderr)
        for process in (first, second):
            _, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, stderr)

    def test_recursion_guard_applies_before_cli(self):
        self.env["AGENT_ORCHESTRATION_WORKER"] = "1"
        result = self.worker("Delegate again")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Recursive", result.stderr)
        self.assertFalse(self.calls())
        self.assertFalse(self.state.exists())

    def test_optional_plugin_packages_only_skills_and_license(self):
        for provider in ("cursor", "antigravity"):
            with self.subTest(provider=provider):
                output = self.root / provider
                command = ["python3", str(ROOT / "pack-plugin.py"), provider, str(output)]
                result = subprocess.run(command, capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                manifest = json.loads((output / f".{provider}-plugin/plugin.json").read_text())
                self.assertEqual(manifest["license"], "MIT")
                self.assertTrue((output / "skills/team/bin/cursor-worker").is_file())
                self.assertTrue((output / "skills/cursor-grok/SKILL.md").is_file())
                self.assertFalse((output / "rules").exists())
                result = subprocess.run(command, capture_output=True, text=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)

    def test_installed_cursor_cli_is_found_with_a_minimal_gui_path(self):
        home = self.root / "desktop-home"
        user_bin = home / ".local/bin"
        user_bin.mkdir(parents=True)
        shutil.copy2(MOCK, user_bin / "cursor-agent")
        self.env.pop("CURSOR_WORKER_CLI")
        self.env.update(HOME=str(home), PATH="/usr/bin:/bin")

        result = self.worker("--models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("grok-4.7-high", result.stdout)

    def test_api_key_mode_uses_cursor_environment_for_catalog_and_task(self):
        self.options(expect_key=True)
        self.config.write_text(json.dumps({"auth": "api-key"}))
        catalog = self.worker("--models")
        self.assertEqual(catalog.returncode, 0, catalog.stderr)
        result = self.worker("Inspect code")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.runs()[0]["auth_source"], "env")
        for path in (self.state / "runs").glob("*/*"):
            self.assertNotIn("FAKE_CURSOR_KEY", path.read_text())
        self.assertNotIn("FAKE_CURSOR_KEY", " ".join(self.calls()[0]["args"]))

    def test_private_api_key_file_works_without_environment_variable(self):
        self.options(expect_key=True)
        self.env.pop("CURSOR_API_KEY")
        credential = Path(self.env["XDG_CONFIG_HOME"]) / "agent-orchestration/cursor-api-key"
        credential.parent.mkdir(parents=True)
        credential.write_text("FAKE_CURSOR_KEY\n")
        credential.chmod(0o600)
        result = self.worker("--auth", "api-key", "--models")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.worker("--auth", "api-key", "Inspect code")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Read({credential})", self.calls()[0]["config"]["permissions"]["deny"])
        for path in (self.state / "runs").glob("*/*"):
            self.assertNotIn("FAKE_CURSOR_KEY", path.read_text())

    def test_private_api_key_file_rejects_shared_or_symbolic_paths(self):
        self.env.pop("CURSOR_API_KEY")
        credential = Path(self.env["XDG_CONFIG_HOME"]) / "agent-orchestration/cursor-api-key"
        credential.parent.mkdir(parents=True)
        credential.write_text("FAKE_CURSOR_KEY\n")
        credential.chmod(0o644)
        result = self.worker("--auth", "api-key", "--models")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("readable only by you", result.stderr)
        target = credential.with_suffix(".original")
        credential.rename(target)
        target.chmod(0o600)
        credential.symlink_to(target)
        result = self.worker("--auth", "api-key", "--models")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Could not read the private Cursor key file", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_api_key_mode_requires_a_key_before_model_discovery(self):
        self.env.pop("CURSOR_API_KEY")
        result = self.worker("--auth", "api-key", "--models")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires CURSOR_API_KEY", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_api_key_errors_are_safe_and_do_not_fall_back_to_login(self):
        self.options(expect_key=True, case="auth")
        result = self.worker("--auth", "api-key", "--models")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("rejected API-key authentication", result.stderr)
        self.assertNotIn("FAKE_CURSOR_KEY", result.stderr)
        self.assertFalse(self.calls())

        self.options(expect_key=True, case="wrong-auth")
        result = self.worker("--auth", "api-key", "Inspect code")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.runs()[0]["status"], "model-unconfirmed")
        self.assertIsNone(self.runs()[0]["session"])

    def test_resume_keeps_auth_method(self):
        self.options(expect_key=True)
        result = self.worker("--auth", "api-key", "Inspect code")
        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = self.runs()[0]["run_id"]
        failure = self.worker("--resume", run_id, "Continue")
        self.assertIn("original authentication method", failure.stderr)
        result = self.worker("--auth", "api-key", "--resume", run_id, "Continue")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls()), 2)

    def test_auth_failure_during_discovery_does_not_dispatch(self):
        self.options(case="auth")
        result = self.worker("Inspect code")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("signed-in account", result.stderr)
        self.assertFalse(self.calls())


if __name__ == "__main__":
    unittest.main()
