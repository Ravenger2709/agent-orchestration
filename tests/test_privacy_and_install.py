"""Check publishable files and run installed entry points with a temporary home."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMANDS = ("codex-agent", "codex-review", "claude-ask", "agy-agent", "opencode-worker", "cursor-worker")
AGENTS = {
    ".claude/skills": "claude",
    ".gemini/config/skills": "agy",
    ".agents/skills": "codex",
    ".config/opencode/skills": "opencode",
}
SKILLS = {
    "codex", "codex-review", "claude", "agy", "opencode", "team", "cursor-grok", "cursor-openai",
    "cursor-anthropic", "cursor-composer", "cursor-google",
}

# Generic patterns ensuring no local user paths or tokens leak into publishable files.
PRIVATE = (
    r"/Users/[A-Za-z0-9._-]+",
    r"/home/[A-Za-z0-9._-]+",
    r"\bgho_[A-Za-z0-9]{10,}",
    r"\bsk-[A-Za-z0-9]{16,}",
)


class PrivacyTest(unittest.TestCase):
    def test_publishable_files_have_no_private_markers(self):
        paths = subprocess.check_output([
            "git", "ls-files", "-z", "--cached", "--others", "--exclude-standard",
        ], cwd=ROOT).decode().split("\0")
        pattern = re.compile("|".join(PRIVATE))
        for raw_path in sorted(set(paths) - {""}):
            path = ROOT / raw_path
            if not path.is_file():  # A tracked deletion cannot be published.
                continue
            with self.subTest(path=raw_path):
                data = path.read_text(encoding="utf-8")
                self.assertIsNone(pattern.search(raw_path))
                self.assertIsNone(pattern.search(data))


class InstallTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory(prefix="orchestration-install-")
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name)
        self.home = self.workspace / "home with spaces"
        self.home.mkdir()
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("CODEX_", "CLAUDE_", "ANTIGRAVITY_", "AGY_", "OPENCODE_", "AGENT_ORCHESTRATION_"))
            and key not in {"BIN_DIR", "XDG_CONFIG_HOME"}
        }
        self.env["HOME"] = str(self.home)
        self.bin = self.home / ".local" / "bin"

    def command(self, *args, cwd=ROOT, env=None, check=True):
        return subprocess.run(
            args, cwd=cwd, env=env or self.env, capture_output=True, text=True, check=check, timeout=15,
        )

    def install(self, *args, cwd=ROOT):
        return self.command(str(cwd / "install.sh"), *args, cwd=cwd)

    def test_install_all_and_run_commands_after_removing_checkout(self):
        checkout = self.workspace / "disposable checkout"
        checkout.mkdir()
        shutil.copy2(ROOT / "install.sh", checkout)
        shutil.copy2(ROOT / "LICENSE", checkout)
        for directory in ("skills", "rules"):
            shutil.copytree(ROOT / directory, checkout / directory, ignore=shutil.ignore_patterns("__pycache__"))
        self.install("--all", cwd=checkout)
        self.install("--all", cwd=checkout)
        shutil.rmtree(checkout)
        for relative, own_skill in AGENTS.items():
            expected = SKILLS - {own_skill}
            installed = self.home / relative
            self.assertEqual({skill.name for skill in installed.iterdir()}, expected)
            for skill in expected:
                self.assertTrue((installed / skill / "SKILL.md").is_file())
        self.assertFalse((self.home / ".cursor/skills").exists())
        for name in COMMANDS:
            with self.subTest(command=name):
                result = self.command(str(self.bin / name), "--help")
                self.assertEqual(result.returncode, 0)
                self.assertIn("usage", (result.stdout + result.stderr).lower())
        self.assertIn("terra:", self.command(str(self.bin / "codex-agent"), "--models").stdout)
        self.assertTrue((self.home / ".local/share/agent-orchestration/LICENSE").is_file())

    def test_autodetect_and_dry_run_respect_existing_entries(self):
        existing = self.home / ".codex/skills/claude"
        existing.mkdir(parents=True)
        (existing / "SKILL.md").write_text("user's existing skill")
        dry = self.install("--dry-run")
        self.assertIn(str(self.home / ".codex/skills"), dry.stdout)
        self.assertFalse(self.bin.exists())
        self.assertFalse((self.home / ".local/share").exists())
        result = self.install()
        self.assertIn("Skipped existing entry", result.stderr)
        self.assertEqual((existing / "SKILL.md").read_text(), "user's existing skill")
        self.assertTrue((self.home / ".codex/skills/agy/SKILL.md").is_file())
        self.assertFalse((self.home / ".claude").exists())

    def test_link_target_and_custom_bin(self):
        target = self.home / ".gemini/config/skills"
        self.install("--target-dir", str(target), "--bin-dir", str(self.home / "commands"), "--link")
        self.assertEqual((target / "claude").resolve(), ROOT / "skills/claude")
        self.assertFalse((target / "agy").exists())
        self.command(str(self.home / "commands/claude-ask"), "--help")

    def test_cursor_installs_native_skills_and_reuses_later_imports(self):
        self.install("--cursor")
        native = self.home / ".cursor/skills"
        self.assertEqual({skill.name for skill in native.iterdir()}, SKILLS)
        before = (native / "team").lstat().st_ino
        self.install("--cursor")
        self.assertEqual((native / "team").lstat().st_ino, before)
        dry = self.install("--cursor", "--claude", "--dry-run")
        self.assertIn("Uses Cursor import", dry.stdout)
        self.assertEqual({skill.name for skill in native.iterdir()}, SKILLS)
        self.install("--claude")
        self.assertEqual({skill.name for skill in native.iterdir()}, {"claude"})
        self.install("--codex")
        self.assertEqual(list(native.iterdir()), [])

    def test_compatible_cursor_user_skill_is_preserved(self):
        custom = self.home / ".claude/skills/group/cursor-grok/SKILL.md"
        custom.parent.mkdir(parents=True)
        custom.write_text("user skill")
        self.install("--cursor")
        self.assertFalse((self.home / ".cursor/skills/cursor-grok").exists())
        self.assertEqual(custom.read_text(), "user skill")

    def test_uninstall_preserves_user_files_and_replaced_links(self):
        native = self.home / ".cursor/skills"
        custom_bin = self.home / "custom bin"
        custom_target = self.home / "custom skill dir"
        config = self.home / ".cursor/settings.json"
        config.parent.mkdir()
        config.write_text('{"unrelatedSetting": true}')
        self.install("--all", "--bin-dir", str(custom_bin), "--target-dir", str(custom_target))
        protected = custom_target / "team"
        protected.unlink()
        protected.mkdir()
        (protected / "SKILL.md").write_text("replacement skill")
        outside = self.workspace / "custom command"
        outside.write_text("outside file")
        (custom_bin / "agy-agent").unlink()
        (custom_bin / "agy-agent").symlink_to(outside)
        native.mkdir(parents=True, exist_ok=True)
        (native / "unrelated.md").write_text("unrelated skill")
        self.install("--uninstall", "--dry-run")
        self.assertTrue((custom_bin / "cursor-worker").is_symlink())
        self.install("--uninstall")
        self.assertFalse((custom_bin / "cursor-worker").exists())
        self.assertEqual((custom_bin / "agy-agent").resolve(), outside)
        self.assertEqual((protected / "SKILL.md").read_text(), "replacement skill")
        self.assertEqual((native / "unrelated.md").read_text(), "unrelated skill")
        self.assertEqual(config.read_text(), '{"unrelatedSetting": true}')
        self.assertEqual(outside.read_text(), "outside file")
        self.install("--uninstall")

    def test_uninstall_link_mode_leaves_source_checkout(self):
        self.install("--cursor", "--link")
        self.assertEqual((self.home / ".cursor/skills/team").resolve(), ROOT / "skills/team")
        self.install("--uninstall")
        self.assertFalse((self.home / ".cursor/skills/team").is_symlink())
        self.assertTrue((ROOT / "skills/team/SKILL.md").is_file())
        self.install("--cursor")
        self.assertTrue((self.home / ".cursor/skills/team/SKILL.md").is_file())

    def test_upgrades_upstream_copy_installation_in_place(self):
        legacy = self.workspace / "upstream checkout"
        legacy.mkdir()
        archive = subprocess.check_output([
            "git", "archive", "c6643febc2737edf813a4278508dbb245d98f699",
        ], cwd=ROOT)
        subprocess.run(["tar", "-x", "-C", str(legacy)], input=archive, check=True)
        self.install("--all", cwd=legacy)
        claude_link = self.home / ".codex/skills/claude"
        old_inode = claude_link.lstat().st_ino
        self.install("--all")
        self.assertEqual(claude_link.lstat().st_ino, old_inode)
        self.assertTrue((self.home / ".codex/skills/team/SKILL.md").is_file())
        self.assertFalse((self.home / ".agents/skills/claude").exists())
        self.assertTrue((self.bin / "cursor-worker").is_symlink())
        self.install("--uninstall")
        self.assertFalse(claude_link.is_symlink())

    def test_local_store_edits_are_preserved(self):
        self.install("--cursor")
        store = self.home / ".local/share/agent-orchestration"
        package_file = store / "skills/team/SKILL.md"
        package_file.write_text("local edit")
        addition = store / "rules/custom.md"
        addition.write_text("user rule")
        update = self.command(str(ROOT / "install.sh"), "--cursor", check=False)
        self.assertNotEqual(update.returncode, 0)
        self.assertIn(str(package_file), update.stderr)
        self.install("--uninstall")
        self.assertEqual(package_file.read_text(), "local edit")
        self.assertEqual(addition.read_text(), "user rule")
        self.assertFalse((store / "LICENSE").exists())

    def test_uninstall_removes_generated_package_bytecode(self):
        self.install("--cursor")
        self.command(str(self.bin / "cursor-worker"), "--help")
        self.command(str(self.bin / "codex-review"), "--help")
        self.install("--uninstall")
        self.assertFalse((self.home / ".local/share/agent-orchestration").exists())
        self.install("--cursor")

    def test_agy_wrapper_forwards_the_task_and_viewer_status(self):
        self.install("--antigravity")
        fake_dir = self.workspace / "agent-bin"
        fake_dir.mkdir()
        fake = fake_dir / "agy"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if args == ['models']:\n"
            "    print('gemini-5-neon-xhigh\\tGemini 5 Neon (XHigh)')\n"
            "    sys.exit(0)\n"
            "assert os.environ['AGENT_ORCHESTRATION_WORKER'] == '1'\n"
            "Path(os.environ['AGY_TEST_ARGS']).write_text(json.dumps(args))\n"
            "if os.environ.get('AGY_TEST_TIMEOUT'):\n"
            "    print('print timeout reached')\n"
            "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'reply'}}))\n"
        )
        fake.chmod(0o755)
        args_file = self.workspace / "args.json"
        task = self.workspace / "task.md"
        task.write_text("Context from the file")
        env = {**self.env, "PATH": f"{fake_dir}:{self.env['PATH']}", "AGY_TEST_ARGS": str(args_file)}
        command = [
            str(self.bin / "agy-agent"), "-C", str(self.workspace), "--advisor",
            "--conversation", "abc", "-f", str(task),
        ]
        first = self.command(*command, env=env)
        self.assertIn("reply", first.stdout)
        args = json.loads(args_file.read_text())
        self.assertEqual(args[args.index("--model") + 1], "gemini-5-neon-xhigh")
        self.assertEqual(args[args.index("--conversation") + 1], "abc")
        self.assertEqual(args[args.index("--add-dir") + 1], str(self.workspace.resolve()))
        self.assertEqual(args[args.index("--print-timeout") + 1], "60m")
        self.assertEqual(args[args.index("--mode") + 1], "plan")
        self.assertIn("--sandbox", args)
        self.assertNotIn("--dangerously-skip-permissions", args)
        prompt = args[args.index("-p") + 1]
        self.assertIn("Context from the file", prompt)
        self.assertEqual(prompt.count("Весь контекст в сообщении."), 2)
        log = Path(args[args.index("--log-file") + 1])
        self.assertTrue(log.is_file())
        timeout = self.command(*command, env={**env, "AGY_TEST_TIMEOUT": "1"}, check=False)
        self.assertEqual(timeout.returncode, 2, timeout.stdout + timeout.stderr)
        self.assertIn("TIMEOUT", timeout.stdout)
        again = json.loads(args_file.read_text())
        self.assertNotEqual(again[again.index("--log-file") + 1], str(log))

        for settings in ({"toolPermission": "always-proceed"}, {"useG1Credits": True}):
            with self.subTest(settings=settings):
                settings_file = self.home / ".gemini" / "antigravity-cli" / "settings.json"
                settings_file.write_text(json.dumps(settings))
                blocked = self.command(*command, env=env, check=False)
                self.assertEqual(blocked.returncode, 2, blocked.stdout + blocked.stderr)
                self.assertIn("disable always-proceed permissions and AI credits", blocked.stderr)

        recursive = self.command(*command, env={**env, "AGENT_ORCHESTRATION_WORKER": "1"}, check=False)
        self.assertEqual(recursive.returncode, 2, recursive.stdout + recursive.stderr)
        self.assertIn("delegation from an external worker is disabled", recursive.stderr)
        self.assertEqual(json.loads(args_file.read_text()), again)

    def test_agy_wrapper_read_only_extra_add_dirs_and_minimal_path(self):
        self.install("--antigravity")
        evidence = self.workspace / "evidence"
        evidence.mkdir()
        user_bin = self.home / ".local" / "bin"
        fake_agy = user_bin / "agy"
        fake_agy.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if args == ['models']:\n"
            "    print('claude-opus-5-5-high\\tClaude Opus 5.5 (High)')\n"
            "    sys.exit(0)\n"
            "Path(os.environ['AGY_TEST_ARGS']).write_text(json.dumps(args))\n"
            "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'audit ok'}}))\n"
        )
        fake_agy.chmod(0o755)
        args_file = self.workspace / "args_ro.json"
        env = {**self.env, "PATH": "/usr/bin:/bin", "AGY_TEST_ARGS": str(args_file)}
        res = self.command(
            str(self.bin / "agy-agent"),
            "-C", str(self.workspace),
            "--add-dir", str(evidence),
            "--add-dir", str(self.workspace),
            "--read-only",
            "--model", "claude-opus-5-5-high",
            "--timeout", "0",
            "Audit architecture",
            env=env,
        )
        self.assertIn("audit ok", res.stdout)
        args = json.loads(args_file.read_text())
        self.assertEqual(args[args.index("--model") + 1], "claude-opus-5-5-high")
        self.assertEqual(args[args.index("--mode") + 1], "accept-edits")
        self.assertEqual(args[args.index("--print-timeout") + 1], "0")
        add_dirs = [args[i + 1] for i, token in enumerate(args) if token == "--add-dir"]
        self.assertEqual(add_dirs, [str(self.workspace.resolve()), str(evidence.resolve())])
        prompt = args[args.index("-p") + 1]
        self.assertIn("СТРОГИЙ READ-ONLY АУДИТ", prompt)
        self.assertIn(str(evidence.resolve()), prompt)

        missing = self.command(
            str(self.bin / "agy-agent"), "-C", str(self.workspace),
            "--add-dir", str(self.workspace / "missing-dir"), "Audit",
            env=env, check=False,
        )
        self.assertEqual(missing.returncode, 2)
        self.assertIn("additional directory not found", missing.stderr)

    @unittest.skipUnless(shutil.which("jq"), "claude-ask requires jq")
    def test_claude_uses_one_explicit_account_and_stops_on_http_429(self):
        self.install("--claude")
        (self.home / ".claude-acc2").mkdir()
        fake = self.workspace / "fake-claude"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv\n"
            "assert args[args.index('--model') + 1] == 'opus'\n"
            "assert args[args.index('--effort') + 1] == 'max'\n"
            "assert args[args.index('--tools') + 1] == ''\n"
            "assert args[args.index('--permission-mode') + 1] == 'dontAsk'\n"
            "assert '--dangerously-skip-permissions' not in args\n"
            "assert os.environ['AGENT_ORCHESTRATION_WORKER'] == '1'\n"
            "assert 'HTTP_PROXY' not in os.environ\n"
            "assert os.environ['HTTPS_PROXY'] == 'http://example.test:8080'\n"
            "if Path(os.environ['CLAUDE_CONFIG_DIR']).name == '.claude':\n"
            "    print(json.dumps({'is_error': True, 'api_error_status': 429, 'result': 'retry later'}))\n"
            "    sys.exit(1)\n"
            "print(json.dumps({'session_id': 'abc', 'result': sys.stdin.read()}))\n"
        )
        fake.chmod(0o755)
        env = {
            **self.env, "CLAUDE_ASK_BIN": str(fake), "HTTP_PROXY": "socks5://example.test:8080",
            "HTTPS_PROXY": "http://example.test:8080",
        }
        env["CLAUDE_ASK_DIRS"] = f"{self.home / '.claude'}:{self.home / '.claude-acc2'}"
        command = str(self.bin / "claude-ask"), "--no-tools", "question"
        result = self.command(*command, env=env, check=False)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("лимит", result.stderr)
        chosen = self.command(*command, env={**env, "CLAUDE_CONFIG_DIR": str(self.home / ".claude-acc2")})
        self.assertIn("question", chosen.stdout)
        self.assertIn("account=.claude-acc2 session=abc", chosen.stdout)
        recursive = self.command(*command, env={**env, "AGENT_ORCHESTRATION_WORKER": "1"}, check=False)
        self.assertEqual(recursive.returncode, 2, recursive.stdout + recursive.stderr)
        self.assertIn("delegation from an external worker is disabled", recursive.stderr)
