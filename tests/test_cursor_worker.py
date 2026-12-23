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
        defaults = json.loads((ROOT / "skills/team/cursor-worker.json").read_text())
        self.assertEqual(defaults["max_parallel"], 5)
        self.config.write_text(json.dumps({"max_parallel": 2}))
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

    def test_catalog_infers_standard_for_paired_and_single_tier_models(self):
        self.options(catalog={
            "claude-opus-5-5-high": "Claude Opus 5.5 1M High",
            "claude-opus-5-5-high-fast": "Claude Opus 5.5 1M High Fast",
            "claude-sonnet-5-5-high": "Claude Sonnet 5.5 High",
            "gemini-4-neon-high": "Gemini 4 Neon High",
            "gpt-5.4-low": "GPT-5.4 1M Low",
            "gpt-5.4-high": "GPT-5.4 1M High",
            "gpt-5.4-high-fast": "GPT-5.4 High Fast",
        })
        catalog = self.worker("--models")
        self.assertEqual(catalog.returncode, 0, catalog.stderr)
        self.assertIn("claude-opus-5-5-high  Claude Opus 5.5 1M High  [effort=high, speed=standard, context=1m]", catalog.stdout)
        self.assertIn("claude-sonnet-5-5-high  Claude Sonnet 5.5 High  [effort=high, speed=standard, context=?]", catalog.stdout)
        self.assertIn("gemini-4-neon-high  Gemini 4 Neon High  [effort=high, speed=standard, context=?]", catalog.stdout)
        self.assertIn("gpt-5.4-low  GPT-5.4 1M Low  [effort=low, speed=standard, context=1m, extended]", catalog.stdout)

        for family, model_id in (
            ("anthropic", "claude-opus-5-5-high"),
            ("anthropic", "claude-sonnet-5-5-high"),
            ("google", "gemini-4-neon-high"),
            ("openai", "gpt-5.4-low"),
        ):
            with self.subTest(family=family, model_id=model_id):
                result = self.worker("--family", family, "--model", model_id, "Inspect code")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(model_id, result.stderr)

        fast_without_flag = self.worker("--family", "anthropic", "--model", "claude-opus-5-5-high-fast", "Inspect code")
        self.assertNotEqual(fast_without_flag.returncode, 0)
        self.assertIn("Pass --speed fast explicitly", fast_without_flag.stderr)

        # Base profile must still refuse opt-in extended context on gpt-5.4 when non-1m exists.
        self.config.write_text(json.dumps({"profiles": {
            "openai": {"base": "gpt-5.4", "effort": "low", "speed": "standard"}
        }}))
        extended_profile = self.worker("--family", "openai", "Inspect code")
        self.assertNotEqual(extended_profile.returncode, 0)
        extended_opt_in = self.worker("--family", "openai", "--context", "1m", "Inspect code")
        self.assertEqual(extended_opt_in.returncode, 0, extended_opt_in.stderr)

    def test_invisible_zero_width_characters_do_not_drop_models_or_break_confirmation(self):
        self.options(catalog={
            "grok-4.7-high": "Grok 4.7 High",
            "grok-4.7-high-fast": "Grok 4.7 High Fast\u200b\u200b",
        })
        catalog = self.worker("--models", "--family", "grok")
        self.assertEqual(catalog.returncode, 0, catalog.stderr)
        self.assertIn("grok-4.7-high-fast  Grok 4.7 High Fast  [effort=high, speed=fast, context=?]", catalog.stdout)
        self.assertNotIn("\u200b", catalog.stdout)
        result = self.worker("--family", "grok", "--model", "grok-4.7-high-fast", "--speed", "fast", "Inspect code")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_anthropic_profile_prefers_non_thinking_over_thinking_duplicate(self):
        self.options(catalog={
            "claude-haiku-5-5-low": "Claude Haiku 5.5 Low No Thinking",
            "claude-haiku-5-5-thinking-low": "Claude Haiku 5.5 Low",
        })
        default = self.worker("--family", "anthropic", "Inspect code")
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertIn("claude-haiku-5-5-low", default.stderr)
        thinking = self.worker("--family", "anthropic", "--model", "claude-haiku-5-5-thinking-low", "Inspect code")
        self.assertEqual(thinking.returncode, 0, thinking.stderr)
        self.assertIn("claude-haiku-5-5-thinking-low", thinking.stderr)

    def test_native_1m_default_profile_works_without_extra_context_flag(self):
        self.options(catalog={
            "gpt-5.6-luna-low": "GPT-5.6 Luna 1M Low",
            "gpt-5.6-luna-low-fast": "GPT-5.6 Luna 1M Low Fast",
        })
        result = self.worker("--family", "openai", "Inspect code")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gpt-5.6-luna-low", result.stderr)
        wrong_ctx = self.worker("--family", "openai", "--model", "gpt-5.6-luna-low", "--context", "200k", "Inspect code")
        self.assertNotEqual(wrong_ctx.returncode, 0)
        self.assertIn("does not match --context 200k", wrong_ctx.stderr)

    def test_effort_none_is_supported(self):
        self.options(catalog={
            "gpt-6.1-terra-none": "GPT-6.1 Terra None",
            "gpt-6.1-terra-none-fast": "GPT-6.1 Terra None Fast",
        })
        catalog = self.worker("--models", "--family", "openai")
        self.assertEqual(catalog.returncode, 0, catalog.stderr)
        self.assertIn("gpt-6.1-terra-none  GPT-6.1 Terra None  [effort=none, speed=standard, context=?]", catalog.stdout)
        result = self.worker("--family", "openai", "--model", "gpt-6.1-terra-none", "--effort", "none", "Inspect code")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_latest_catalog_groups_lines_across_all_families(self):
        self.options(catalog={
            "grok-4.7-high": "Grok 4.7 High",
            "cursor-grok-4.6-high": "Grok 4.6",
            "gpt-6.2-sol-high": "GPT-6.2 Sol High",
            "gpt-6.1-sol-high": "GPT-6.1 Sol High",
            "gpt-6.1-terra-high": "GPT-6.1 Terra High",
            "gpt-5.6-terra-high": "GPT-5.6 Terra 1M High",
            "gpt-5.4-mini-low": "GPT-5.4 Mini Low",
            "gpt-5-mini": "GPT-5 Mini",
            "claude-opus-5-5-high": "Claude Opus 5.5 1M High",
            "claude-4.6-opus-high": "Claude Opus 4.6 1M",
            "gemini-4-neon-high": "Gemini 4 Neon High",
            "gemini-3.8-flash-low": "Gemini 3.8 Flash Low",
            "gemini-3.5-flash": "Gemini 3.5 Flash",
        })
        result = self.worker("--models", "--latest")
        self.assertEqual(result.returncode, 0, result.stderr)
        for kept in ("grok-4.7-high", "gpt-6.2-sol-high", "gpt-6.1-terra-high", "gpt-5.4-mini-low",
                     "claude-opus-5-5-high", "gemini-4-neon-high", "gemini-3.8-flash-low"):
            self.assertIn(f"  {kept}  ", result.stdout)
        for dropped in ("cursor-grok-4.6-high", "gpt-6.1-sol-high", "gpt-5.6-terra-high", "gpt-5-mini",
                        "claude-4.6-opus-high", "gemini-3.5-flash"):
            self.assertNotIn(f"  {dropped}  ", result.stdout)

    def test_exact_model_rejection_reports_specific_reason(self):
        self.options(catalog={
            "claude-opus-5-5-high": "Claude Opus 5.5 1M High",
            "claude-opus-5-5-high-fast": "Claude Opus 5.5 1M High Fast",
            "auto": "Auto",
        })
        checks = (
            (("--family", "grok", "--model", "claude-opus-5-5-high"), "belongs to family 'anthropic'"),
            (("--family", "anthropic", "--model", "claude-opus-5-5-high-fast"), "Pass --speed fast explicitly"),
            (("--family", "anthropic", "--model", "claude-opus-5-5-high", "--effort", "low"), "does not match --effort low"),
            (("--family", "anthropic", "--model", "claude-opus-5-5-high", "--context", "200k"), "does not match --context 200k"),
            (("--family", "anthropic", "--model", "auto"), "automatic routing"),
        )
        for flags, expected in checks:
            with self.subTest(flags=flags):
                result = self.worker(*flags, "Inspect code")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
        self.assertFalse(self.calls())

    def test_resume_works_with_exact_native_1m_model(self):
        self.options(catalog={
            "claude-opus-5-5-high": "Claude Opus 5.5 1M High",
            "claude-opus-5-5-high-fast": "Claude Opus 5.5 1M High Fast",
        })
        first = self.worker("--family", "anthropic", "--model", "claude-opus-5-5-high", "--role", "reviewer", "Review")
        self.assertEqual(first.returncode, 0, first.stderr)
        run = self.runs()[0]
        self.assertEqual(run["model"], "claude-opus-5-5-high")
        self.assertEqual(run["speed"], "standard")
        self.assertEqual(run["context"], "1m")
        second = self.worker("--resume", run["run_id"], "Check edge case")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(self.calls()), 2)

    def test_workspace_trust_requires_explicit_flag_or_trusted_workspaces_config(self):
        self.options(require_trust=True)
        denied = self.worker("Inspect code")
        self.assertEqual(denied.returncode, 77, denied.stderr)
        self.assertIn("trusted_workspaces", denied.stderr)
        self.assertIn("--trust", denied.stderr)

        self.options(require_trust=True, expect_trust=True)
        allowed = self.worker("--trust", "Inspect code")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual(sum("--trust" in call["args"] for call in calls), 1)

    def test_trusted_workspaces_covers_nested_worktrees_and_excludes_siblings(self):
        projects = self.root / "projects"
        worktree = projects / ".git-worktree-storage" / "demo-wt"
        sibling = self.root / "projects_other"
        worktree.mkdir(parents=True)
        sibling.mkdir(parents=True)
        self.config.write_text(json.dumps({"trusted_workspaces": [str(projects)]}))

        self.options(require_trust=True, expect_trust=True)
        inside = self.worker("Inspect code", cwd=worktree)
        self.assertEqual(inside.returncode, 0, inside.stderr)

        self.options(require_trust=True, expect_trust=False)
        outside = self.worker("Inspect code", cwd=sibling)
        self.assertEqual(outside.returncode, 77, outside.stderr)

    def test_trust_rejects_sensitive_and_top_level_directories(self):
        for unsafe in (Path("/"), Path.home(), Path("/tmp"), Path.home() / ".config"):
            with self.subTest(unsafe=str(unsafe)):
                self.config.write_text(json.dumps({"trusted_workspaces": [str(unsafe)]}))
                bad_cfg = self.worker("Inspect code")
                self.assertNotEqual(bad_cfg.returncode, 0)
                self.assertIn("Invalid Cursor worker configuration", bad_cfg.stderr)
        self.config.write_text("{}")
        for unsafe in (Path("/"), Path.home(), Path("/tmp")):
            with self.subTest(cli_unsafe=str(unsafe)):
                bad_flag = self.worker("--trust", "Inspect code", cwd=unsafe)
                self.assertNotEqual(bad_flag.returncode, 0)
                self.assertIn("Refusing to trust", bad_flag.stderr)
        self.assertFalse(self.calls())

    def test_unreadable_workspace_is_rejected_before_dispatch(self):
        if os.geteuid() == 0:
            self.skipTest("root bypasses chmod 000")
        locked = self.root / "unreadable"
        locked.mkdir()
        locked.chmod(0o000)
        self.addCleanup(lambda: locked.chmod(0o700))
        result = self.worker("Inspect code", cwd=locked)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not readable", result.stderr)
        self.assertFalse(self.calls())

    def test_sandbox_unavailable_is_diagnosed_and_allowlist_override_keeps_denials(self):
        self.options(sandbox_unavailable=True)
        failed = self.worker("Inspect code")
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("sandbox mode is enabled but unavailable", failed.stderr.lower())
        self.assertEqual(self.runs()[0]["status"], "sandbox")

        self.config.write_text(json.dumps({"sandbox": "disabled"}))
        ok = self.worker("Inspect code")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        disabled_call = next(c for c in self.calls() if c["args"][c["args"].index("--sandbox") + 1] == "disabled")
        self.assertEqual(disabled_call["config"]["sandbox"]["mode"], "disabled")
        self.assertEqual(disabled_call["config"]["approvalMode"], "allowlist")
        self.assertIn("Shell(*)", disabled_call["config"]["permissions"]["deny"])
        self.assertIn("Mcp(*:*)", disabled_call["config"]["permissions"]["deny"])

        self.config.write_text(json.dumps({"sandbox": "invalid"}))
        bad = self.worker("Inspect code")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("Invalid Cursor worker configuration", bad.stderr)

    def test_runtime_parameterized_display_name_confirmation(self):
        catalog = {
            "claude-opus-5-5-high": "Claude Opus 5.5 1M High",
            "claude-opus-5-5-high-fast": "Claude Opus 5.5 1M High Fast",
            "claude-opus-5-5-medium": "Claude Opus 5.5 1M",
        }
        # Cursor omits single-value native 1M from runtime displayName ("Claude Opus 5.5 High").
        self.options(catalog=catalog, init_model="Claude Opus 5.5 High")
        ok = self.worker("--family", "anthropic", "--model", "claude-opus-5-5-high", "Inspect code")
        self.assertEqual(ok.returncode, 0, ok.stderr)

        # With maxMode=false, Cursor clamps 1M catalog models to non-MaxMode context (e.g. 300K).
        self.options(catalog=catalog, init_model="Claude Opus 5.5 300K High")
        ok_clamped = self.worker("--family", "anthropic", "--model", "claude-opus-5-5-high", "Inspect code")
        self.assertEqual(ok_clamped.returncode, 0, ok_clamped.stderr)
        clamped_run = max(self.runs(), key=lambda r: r["run_id"] if r["model"] == "claude-opus-5-5-high" else "")
        resumed_clamped = self.worker("--resume", clamped_run["run_id"], "Continue")
        self.assertEqual(resumed_clamped.returncode, 0, resumed_clamped.stderr)

        # Explicit --context 1m must reject a downgraded 300K runtime session.
        explicit_1m = self.worker("--family", "anthropic", "--model", "claude-opus-5-5-high", "--context", "1m", "Inspect code")
        self.assertNotEqual(explicit_1m.returncode, 0)
        self.assertIn("300K", explicit_1m.stderr)

        # Must reject an unexpected larger context (e.g. 2M > 1M).
        self.options(catalog=catalog, init_model="Claude Opus 5.5 2M High")
        larger_ctx = self.worker("--family", "anthropic", "--model", "claude-opus-5-5-high", "Inspect code")
        self.assertNotEqual(larger_ctx.returncode, 0)

        # Default effort omitted in catalog ("Claude Opus 5.5 1M") may appear at runtime ("Claude Opus 5.5 Medium").
        self.options(catalog=catalog, init_model="Claude Opus 5.5 Medium")
        ok_med = self.worker("--family", "anthropic", "--model", "claude-opus-5-5-medium", "Inspect code")
        self.assertEqual(ok_med.returncode, 0, ok_med.stderr)

        # Must still reject a Fast runtime name when Standard was requested.
        self.options(catalog=catalog, init_model="Claude Opus 5.5 300K High Fast")
        wrong_speed = self.worker("--family", "anthropic", "--model", "claude-opus-5-5-high", "Inspect code")
        self.assertNotEqual(wrong_speed.returncode, 0)
        self.assertIn("did not confirm", wrong_speed.stderr)

    def test_allow_shell_requires_edit_sandbox_enabled_and_valid_prefixes(self):
        self.config.write_text(json.dumps({"allowed_shell": ["python3 -m unittest", "git diff"]}))

        # Reject in default read mode.
        in_read = self.worker("--allow-shell", "Run tests")
        self.assertNotEqual(in_read.returncode, 0)
        self.assertIn("only in --mode edit", in_read.stderr)

        # Reject when OS sandbox is disabled via flag or config.
        in_disabled_flag = self.worker("--mode", "edit", "--sandbox", "disabled", "--allow-shell", "Run tests")
        self.assertNotEqual(in_disabled_flag.returncode, 0)
        self.assertIn("sandbox enabled", in_disabled_flag.stderr)

        self.config.write_text(json.dumps({"sandbox": "disabled", "allowed_shell": ["python3 -m unittest"]}))
        in_disabled_cfg = self.worker("--mode", "edit", "--allow-shell", "Run tests")
        self.assertNotEqual(in_disabled_cfg.returncode, 0)
        self.assertIn("sandbox enabled", in_disabled_cfg.stderr)

        # Reject when allowed_shell is empty.
        self.config.write_text(json.dumps({"sandbox": "enabled", "allowed_shell": []}))
        empty_list = self.worker("--mode", "edit", "--allow-shell", "Run tests")
        self.assertNotEqual(empty_list.returncode, 0)
        self.assertIn("nonempty allowed_shell", empty_list.stderr)

        # Reject unsafe entries in allowed_shell config.
        for bad_entry in ("*", "sudo", "bash", "curl", "git", "git push", "python3; id", "pytest*"):
            with self.subTest(bad_entry=bad_entry):
                self.config.write_text(json.dumps({"allowed_shell": [bad_entry]}))
                bad = self.worker("--mode", "edit", "--allow-shell", "Run tests")
                self.assertNotEqual(bad.returncode, 0)
                self.assertIn("Invalid Cursor worker configuration", bad.stderr)
        self.assertFalse(self.calls())

        # Valid opt-in run enables only configured prefixes and keeps shell denials + hook checks.
        self.config.write_text(json.dumps({"sandbox": "enabled", "allowed_shell": ["python3 -m unittest", "git diff"]}))
        self.options(expect_allow_shell=True, case="shell-tool")
        ok = self.worker("--mode", "edit", "--allow-shell", "Run tests")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        call = self.calls()[0]
        allow = call["config"]["permissions"]["allow"]
        deny = call["config"]["permissions"]["deny"]
        self.assertIn("Shell(python3 -m unittest)", allow)
        self.assertIn("Shell(git diff)", allow)
        self.assertNotIn("Shell(*)", deny)
        self.assertIn("Shell(git push*)", deny)
        self.assertIn("Shell(sudo*)", deny)
        self.assertIn("Mcp(*:*)", deny)
        self.assertIn("shell_tool_call", call["args"][call["args"].index("--allowed-tools") + 1])
        run_info = self.runs()[0]
        self.assertTrue(run_info["allow_shell"])
        self.assertEqual(run_info["sandbox"], "enabled")

        # Cannot resume an allow_shell run with sandbox disabled.
        bad_resume = self.worker("--resume", run_info["run_id"], "--sandbox", "disabled", "Continue")
        self.assertNotEqual(bad_resume.returncode, 0)
        self.assertIn("sandbox enabled", bad_resume.stderr)

    def test_shell_guard_hook_enforces_sandbox_cwd_and_prefixes(self):
        import shlex
        import sys
        lib = str(ROOT / "skills/team/lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        from cursor_worker.runtime import write_guard_plugin

        guard = self.root / "guard-test"
        other = self.root / "outside"
        other.mkdir()
        write_guard_plugin(
            guard,
            allow_shell=True,
            allowed_shell=("python3 -m unittest", "git diff"),
            workspace=self.project,
        )
        hooks = json.loads((guard / "hooks/hooks.json").read_text())["hooks"]
        command = shlex.split(hooks["beforeShellExecution"][0]["command"])

        def invoke(payload):
            res = subprocess.run(command, input=json.dumps(payload), text=True, capture_output=True, check=True)
            return json.loads(res.stdout)

        ws = str(self.project.resolve())
        self.assertEqual(invoke({"command": "python3 -m unittest discover -s tests", "cwd": ws, "sandbox": True})["permission"], "allow")
        self.assertEqual(invoke({"command": "git diff --stat", "cwd": ws, "sandbox": True})["permission"], "allow")
        self.assertEqual(invoke({"command": "python3 -m unittest", "cwd": ws, "sandbox": False})["permission"], "deny")
        self.assertEqual(invoke({"command": "python3 -m unittest", "cwd": str(other), "sandbox": True})["permission"], "deny")
        self.assertEqual(invoke({"command": "python3 -c 'import os'", "cwd": ws, "sandbox": True})["permission"], "deny")
        self.assertEqual(invoke({"command": "python3 -m unittest; id", "cwd": ws, "sandbox": True})["permission"], "deny")
        self.assertEqual(invoke({"command": "git push origin main", "cwd": ws, "sandbox": True})["permission"], "deny")
        self.assertEqual(invoke({"command": "python3 -m unittest $(id)", "cwd": ws, "sandbox": True})["permission"], "deny")
        self.assertEqual(invoke({"command": "python3 -m unittest > out", "cwd": ws, "sandbox": True})["permission"], "deny")
        self.assertEqual(invoke({"command": "python3 -m unittest\nid", "cwd": ws, "sandbox": True})["permission"], "deny")

    def test_sandboxed_shell_mode_matches_codex_inside_os_sandbox(self):
        import shlex
        import sys
        lib = str(ROOT / "skills/team/lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        from cursor_worker.runtime import write_guard_plugin

        self.config.write_text(json.dumps({"sandbox": "enabled", "shell_mode": "sandboxed"}))
        # Still off by default and blocked in read mode / sandbox disabled.
        self.assertNotEqual(self.worker("--allow-shell", "Run tests").returncode, 0)
        self.assertNotEqual(self.worker("--mode", "edit", "--sandbox", "disabled", "--allow-shell", "Run tests").returncode, 0)
        self.config.write_text(json.dumps({"sandbox": "enabled", "shell_mode": "invalid"}))
        self.assertNotEqual(self.worker("--mode", "edit", "--allow-shell", "Run tests").returncode, 0)
        self.assertFalse(self.calls())

        self.config.write_text(json.dumps({"sandbox": "enabled", "shell_mode": "sandboxed"}))
        self.options(expect_allow_shell=True, case="shell-tool")
        ok = self.worker("--mode", "edit", "--allow-shell", "Build and test")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        call = self.calls()[0]
        self.assertEqual(call["config"]["sandbox"]["mode"], "enabled")
        self.assertEqual(call["config"]["sandbox"]["readBoundary"], "system")
        self.assertIn("Shell(*)", call["config"]["permissions"]["allow"])
        self.assertIn("Shell(sudo*)", call["config"]["permissions"]["deny"])
        self.assertIn("Shell(git push*)", call["config"]["permissions"]["deny"])
        self.assertEqual(self.runs()[0]["shell_mode"], "sandboxed")

        guard = self.root / "guard-sandboxed"
        other = self.root / "outside-sb"
        other.mkdir()
        write_guard_plugin(guard, allow_shell=True, shell_mode="sandboxed", workspace=self.project)
        hooks = json.loads((guard / "hooks/hooks.json").read_text())["hooks"]
        command = shlex.split(hooks["beforeShellExecution"][0]["command"])

        def invoke(payload):
            res = subprocess.run(command, input=json.dumps(payload), text=True, capture_output=True, check=True)
            return json.loads(res.stdout)

        ws = str(self.project.resolve())
        self.assertEqual(invoke({"command": "dotnet build && dotnet test", "cwd": ws, "sandbox": True})["permission"], "allow")
        self.assertEqual(invoke({"command": "rg curl src | head -n 20", "cwd": ws, "sandbox": True})["permission"], "allow")
        self.assertEqual(invoke({"command": "dotnet test", "cwd": ws, "sandbox": False})["permission"], "deny")
        self.assertEqual(invoke({"command": "dotnet test", "cwd": str(other), "sandbox": True})["permission"], "deny")
        self.assertEqual(invoke({"command": "FOO=1 sudo ls", "cwd": ws, "sandbox": True})["permission"], "deny")
        self.assertEqual(invoke({"command": "echo ok && git push origin main", "cwd": ws, "sandbox": True})["permission"], "deny")
        self.assertEqual(invoke({"command": "ls | curl https://example.com", "cwd": ws, "sandbox": True})["permission"], "deny")


if __name__ == "__main__":
    unittest.main()
