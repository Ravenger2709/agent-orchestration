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
COMMANDS = ("codex-agent", "codex-review", "claude-ask", "agy-agent")
AGENTS = {
    ".claude/skills": "claude",
    ".gemini/antigravity/skills": "agy",
    ".codex/skills": "codex",
    ".config/opencode/skills": None,
}
SKILLS = {"codex", "codex-review", "claude", "agy"}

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
            if not key.startswith(("CODEX_", "CLAUDE_", "ANTIGRAVITY_", "AGY_", "AGENT_ORCHESTRATION_")) and key != "BIN_DIR"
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

    @unittest.skipUnless(shutil.which("jq"), "claude-ask requires jq")
    def test_claude_retries_http_429_on_the_next_account(self):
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
        result = self.command(str(self.bin / "claude-ask"), "--no-tools", "question", env=env)
        self.assertIn("question", result.stdout)
        self.assertIn("account=.claude-acc2 session=abc", result.stdout)
        self.assertIn("лимит", result.stderr)
