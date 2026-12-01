"""A review run end to end against a fake `codex` on PATH: report, triage, round two, failure and cancel."""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SKILL = Path(__file__).resolve().parents[1] / "skills" / "codex-review"
sys.path.insert(0, str(SKILL / "lib"))

from codex_review import bench, cli, common, local, review, transcript  # noqa: E402
from codex_review import scope as scopes  # noqa: E402

FAKE_CODEX = r"""#!/usr/bin/env python3
import json, os, sys, time
args = sys.argv[1:]
assert os.environ["AGENT_ORCHESTRATION_WORKER"] == "1"
assert ("-s" in args and args[args.index("-s") + 1] == "read-only") or 'sandbox_mode="read-only"' in args
assert "--dangerously-bypass-approvals-and-sandbox" not in args
prompt = sys.stdin.read()
open(os.environ["FAKE_CODEX_PROMPT"], "w").write(prompt)
print(json.dumps({"type": "thread.started", "thread_id": "thread-1"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "/bin/zsh -lc \"rg -n 'charge' .\"", "exit_code": 0}}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Смотрю вызовы charge"}}), flush=True)
time.sleep(float(os.environ.get("FAKE_CODEX_SLEEP", "0")))
if os.environ.get("FAKE_CODEX_FAIL"):
    print(json.dumps({"type": "turn.failed", "error": {"message": "usage limit reached"}}), flush=True)
    sys.exit(1)
result = {
    "verdict": "issues",
    "summary": "Добавлены обработчики списаний.",
    "checked": ["все обработчики возвращают None для малых сумм"],
    "findings": [
        {"severity": "P3", "category": "simplification", "title": "Можно свернуть цикл", "file": "handlers.py", "line": 3,
         "end_line": 3, "body": "Повтор кода.", "suggestion": "Свернуть.", "evidence": "", "confidence": 0.6, "pre_existing": False},
        {"severity": "P1", "category": "bug", "title": "Граница суммы включается неверно", "file": "./handlers.py", "line": 2,
         "end_line": 1, "body": "amount == n проходит.", "suggestion": "Использовать >=.", "evidence": "python -c ...", "confidence": 1.4, "pre_existing": False},
    ],
}
open(args[args.index("-o") + 1], "w").write(json.dumps(result))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1000, "output_tokens": 50}}), flush=True)
"""

LOGIC = "".join(
    f"def handler_{n}(user, amount):\n    if amount > {n}:\n        return charge(user, amount)\n    return None\n\n" for n in range(6)
)


def sh(cwd: str, *args: str) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout


class RunTest(unittest.TestCase):
    def setUp(self) -> None:
        workspace = tempfile.TemporaryDirectory(prefix="codex-review-run-")
        self.addCleanup(workspace.cleanup)
        self.tmp = workspace.name
        self.repo = os.path.join(self.tmp, "work")
        self.home = Path(self.tmp, "review")
        self.home.mkdir()
        self.config_file = self.home / "config.json"
        paths = {
            "HOME": self.home, "RUNS": self.home / "runs", "SESSIONS": self.home / "sessions",
            "BENCH": self.home / "bench", "CONFIG_FILE": self.config_file,
            "LOG_FILE": self.home / "codex-review.log", "CLAUDE_HOME": Path(self.tmp, ".claude"),
        }
        for module in (common, review, local, bench, transcript):
            for key, path in paths.items():
                if hasattr(module, key):
                    override = mock.patch.object(module, key, path)
                    override.start()
                    self.addCleanup(override.stop)
        sh(self.tmp, "git", "init", "-q", "-b", "main", self.repo)
        for key, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
            sh(self.repo, "git", "config", key, value)
        Path(self.repo, "app.py").write_text("def charge(user, amount):\n    return amount\n")
        sh(self.repo, "git", "add", "-A")
        sh(self.repo, "git", "commit", "-qm", "init")
        sh(self.repo, "git", "update-ref", "refs/remotes/origin/main", "HEAD")
        bin_dir = Path(self.tmp, "bin")
        bin_dir.mkdir()
        fake = bin_dir / "codex"
        fake.write_text(FAKE_CODEX)
        fake.chmod(0o755)
        self.prompt_file = os.path.join(self.tmp, "prompt.md")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CODEX_", "CLAUDE_", "ANTIGRAVITY_"))}
        env.update({
            "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_CODEX_PROMPT": self.prompt_file,
            "HOME": self.tmp, "CODEX_REVIEW_HOME": str(self.home),
            "CODEX_MODELS_CACHE": str(Path(self.tmp, "missing-models.json")),
            "CLAUDE_CODE_SESSION_ID": "test-session",
        })
        override = mock.patch.dict(os.environ, env, clear=True)
        override.start()
        self.addCleanup(override.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        self.defaults = cli.load_config()

    def cli(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(list(args))
        return code, out.getvalue()

    def test_review_resolve_and_round_two(self) -> None:
        Path(self.repo, "handlers.py").write_text(LOGIC)
        code, out = self.cli("run", "--files", "handlers.py")
        self.assertEqual(code, 0, out)
        self.assertIn("F1 [P1 bug 1.00] handlers.py:2 — Граница суммы включается неверно", out)
        self.assertIn("F2 [P3 simplification 0.60]", out)
        self.assertIn("все обработчики возвращают None", out)
        prompt = Path(self.prompt_file).read_text()
        self.assertIn("Отревьювь изменения", prompt)
        self.assertIn("handlers.py", prompt)
        self.assertNotIn("{", prompt.replace("{}", ""), "every placeholder is filled")

        repo = scopes.open_repo(self.repo)
        record = review.worktree_runs(repo)[-1]
        self.assertEqual(record["status"], "done")
        self.assertEqual(record["thread_id"], "thread-1")
        self.assertTrue(Path(record["workspace"], "handlers.py").exists(), "the clone holds the snapshot and stays for ask")
        state = json.loads(Path(self.home, "runs", record["id"], "state.json").read_text())
        self.assertEqual(state["status"], "done")
        self.assertEqual(state["commands"], 1)
        self.assertIn("$ rg -n 'charge' .", [a["text"] for a in state["activity"]])
        session = json.loads(Path(self.home, "sessions", "test-session.json").read_text())
        self.assertEqual(session["runs"][-1], record["id"])

        code, out = self.cli("run", "--files", "handlers.py")
        self.assertEqual(code, 2)
        self.assertIn("не разобраны", out)
        code, out = self.cli("resolve", "F1=fixed")
        self.assertEqual(code, 2)
        self.assertIn("не разобраны: F2", out)
        code, out = self.cli("resolve", "F1=fixed", "F2=dismissed")
        self.assertEqual(code, 2)
        code, out = self.cli("resolve", "F1=fixed", "F2=dismissed:цикл читается проще")
        self.assertEqual(code, 0, out)
        record = review.meta(record["id"])
        self.assertEqual(record["resolution"]["F2"], {"status": "dismissed", "note": "цикл читается проще"})
        self.assertFalse(Path(record["workspace"]).exists())

        Path(self.repo, "handlers.py").write_text(LOGIC + LOGIC.replace("handler_", "more_"))
        code, out = self.cli("run", "--files", "handlers.py")
        self.assertEqual(code, 0, out)
        self.assertIn("раунд 2", out)
        prompt = Path(self.prompt_file).read_text()
        self.assertIn("Это повторный раунд", prompt)
        self.assertIn("F2 [P3] Можно свернуть цикл (handlers.py:3) — dismissed: цикл читается проще", prompt)

    def test_deep_review_takes_the_deep_model(self) -> None:
        Path(self.repo, "handlers.py").write_text(LOGIC)
        repo = scopes.open_repo(self.repo)
        code, out = self.cli("run", "--files", "handlers.py")
        self.assertEqual(code, 0, out)
        record = review.worktree_runs(repo)[-1]
        self.assertEqual((record["model"], record["effort"]), (self.defaults["model"], self.defaults["effort"]))
        code, out = self.cli("run", "--deep", "--fresh", "--files", "handlers.py")
        self.assertEqual(code, 0, out)
        self.assertIn("глубокое", out)
        record = review.worktree_runs(repo)[-1]
        self.assertEqual((record["model"], record["effort"]), (self.defaults["deep_model"], self.defaults["deep_effort"]))

    def test_stored_prices_keep_the_built_in_ones(self) -> None:
        config_file = self.config_file
        self.assertFalse(config_file.exists(), "the test HOME has no config.json of its own to overwrite")
        config_file.write_text(json.dumps({"prices": {"gpt-6.1-sol": {"input": 3.0, "cached_input": 0.3, "output": 12.0}}}))
        try:
            prices = cli.load_config()["prices"]
        finally:
            config_file.unlink()
        self.assertEqual(prices["gpt-6.1-sol"]["input"], 3.0)
        self.assertEqual(common.model_price({"prices": prices}, "gpt-6.1-sol")["input"], 3.0)
        self.assertEqual(common.model_price({"prices": prices}, "gpt-6.3-sol"), self.defaults["prices"]["sol"])

    def test_files_keep_the_rest_of_the_copy(self) -> None:
        Path(self.repo, "app.py").write_text("def charge(user, amount):\n    return audit(amount)\n")
        Path(self.repo, "audit.py").write_text("def audit(amount):\n    return amount\n")
        sh(self.repo, "git", "update-index", "--assume-unchanged", "app.py")
        Path(self.repo, "dump.bin").write_bytes(b"0" * (scopes.UNTRACKED_MAX_BYTES + 1))
        Path(self.repo, ".gitignore").write_text("aignored.py\n")
        for name in (":notes.txt", "a*.py", "aignored.py"):
            Path(self.repo, name).write_text("x = 1\n")
        Path(self.repo, "handlers.py").write_text(LOGIC)
        code, out = self.cli("run", "--files", "handlers.py")
        self.assertEqual(code, 0, out)
        record = review.worktree_runs(scopes.open_repo(self.repo))[-1]
        workspace = Path(record["workspace"])
        self.assertIn("audit(amount)", (workspace / "app.py").read_text(), "a tracked edit outside the focus is in the copy, assume-unchanged or not")
        self.assertTrue((workspace / "audit.py").exists(), "so is an untracked file outside the focus")
        self.assertFalse((workspace / "dump.bin").exists(), "a big untracked file is not")
        self.assertTrue((workspace / ":notes.txt").exists() and (workspace / "a*.py").exists(), "odd names are names")
        self.assertFalse((workspace / "aignored.py").exists(), "a glob-like name does not drag ignored files in")
        self.assertEqual(record["paths"], ["handlers.py"])
        self.assertNotIn("app.py", Path(self.home, "runs", record["id"], "diff.patch").read_text())
        self.assertIn("со всеми незакоммиченными правками, в том числе вне списка", Path(self.prompt_file).read_text())
        self.assertEqual(sh(self.repo, "git", "diff", "--cached", "--name-only"), "", "the user's index stays untouched")

    def test_failure_is_recorded_and_cleaned(self) -> None:
        Path(self.repo, "handlers.py").write_text(LOGIC)
        os.environ["FAKE_CODEX_FAIL"] = "1"
        code, out = self.cli("run", "--files", "handlers.py")
        self.assertEqual(code, 1)
        self.assertIn("usage limit reached", out)
        record = review.worktree_runs(scopes.open_repo(self.repo))[-1]
        self.assertEqual(record["status"], "failed")
        self.assertFalse(Path(record["workspace"]).exists())
        code, out = self.cli("status")
        self.assertIn("failed", out)

    def test_cancel_stops_codex_and_records_it(self) -> None:
        Path(self.repo, "handlers.py").write_text(LOGIC)
        env = {**os.environ, "FAKE_CODEX_SLEEP": "60"}
        runner = subprocess.Popen([str(SKILL / "bin" / "codex-review"), "run", "--files", "handlers.py"], cwd=self.repo, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)  # fmt: skip
        repo = scopes.open_repo(self.repo)
        deadline = time.time() + 30
        state: dict = {}
        while time.time() < deadline:
            runs = review.worktree_runs(repo)
            if runs:
                state = json.loads(Path(self.home, "runs", runs[-1]["id"], "state.json").read_text())
                if state.get("pid") and state.get("commands"):
                    break
            time.sleep(0.2)
        codex_pid = state["pid"]
        code, out = self.cli("cancel")
        self.assertEqual(code, 0, out)
        self.assertEqual(runner.wait(timeout=20), 1)
        assert runner.stdout is not None
        runner.stdout.close()
        record = review.worktree_runs(repo)[-1]
        self.assertEqual(record["status"], "cancelled")
        with self.assertRaises(ProcessLookupError):
            os.kill(codex_pid, 0)

    def test_dead_runner_is_not_running_forever(self) -> None:
        Path(self.repo, "handlers.py").write_text(LOGIC)
        env = {**os.environ, "FAKE_CODEX_SLEEP": "60"}
        runner = subprocess.Popen([str(SKILL / "bin" / "codex-review"), "run", "--files", "handlers.py"], cwd=self.repo, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)  # fmt: skip
        repo = scopes.open_repo(self.repo)
        deadline = time.time() + 30
        worker_pid = None
        try:
            while time.time() < deadline:
                runs = review.worktree_runs(repo)
                if runs:
                    state = common.read_json(review.run_dir(runs[-1]["id"]) / "state.json", {})
                    if worker_pid := state.get("pid"):
                        break
                time.sleep(0.2)
            self.assertIsNotNone(worker_pid)
        finally:
            os.killpg(runner.pid, signal.SIGKILL)
            runner.wait(timeout=10)
            if worker_pid:
                review.kill_group(worker_pid)
        record = review.worktree_runs(repo)[-1]
        self.assertEqual(record["status"], "failed")
        self.assertIn("оборвался", record["error"])

    def test_existing_commits_on_request(self) -> None:
        shas = []
        for n, subject in enumerate(("Обработчики", "Мелочь в README", "Ещё обработчики")):
            name = "README.md" if n == 1 else f"handlers_{n}.py"
            Path(self.repo, name).write_text(LOGIC.replace("handler_", f"h{n}_"))
            sh(self.repo, "git", "add", "-A")
            sh(self.repo, "git", "commit", "-qm", subject)
            shas.append(sh(self.repo, "git", "rev-parse", "HEAD").strip())

        code, out = self.cli("run", "--commit", shas[2][:8], shas[0][:8])
        self.assertEqual(code, 0, out)
        prompt = Path(self.prompt_file).read_text()
        self.assertIn(f"`git show {shas[2][:10]}`, `git show {shas[0][:10]}`", prompt, "each picked commit is its own diff, newest first")
        self.assertIn("это ревью готовых коммитов", prompt)
        self.assertIn("Ещё обработчики", prompt)
        self.assertNotIn("Мелочь в README", prompt, "a commit between the picked ones is not theirs")
        self.assertIn("handlers_0.py", prompt)
        self.assertNotIn("README.md", prompt)

        code, out = self.cli("run", "--last", "2")
        self.assertEqual(code, 0, out)
        prompt = Path(self.prompt_file).read_text()
        self.assertIn(f"`git diff {shas[0][:10]} {shas[2][:10]} -- <файлы>`", prompt)
        self.assertIn("Мелочь в README", prompt)
        self.assertEqual(review.worktree_runs(scopes.open_repo(self.repo)), [], "reviews of history never become rounds of this work")
        code, out = self.cli("resolve", "F1=fixed", "F2=dismissed:читается проще")
        self.assertEqual(code, 0, out)
        code, out = self.cli("status")
        self.assertIn("разобрано", out, "commands find the session's review of history")

        saved_sid = os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        try:
            code, out = self.cli("run", "--last", "1")
            self.assertEqual(code, 0, out)
            code, out = self.cli("status")
            self.assertEqual(code, 0, out)
            self.assertIn("НЕ разобрано", out, "detached history run is still found without --run")
            code, out = self.cli("resolve", "F1=fixed", "F2=dismissed:читается проще")
            self.assertEqual(code, 0, out)
        finally:
            if saved_sid is not None:
                os.environ["CLAUDE_CODE_SESSION_ID"] = saved_sid

    def test_receipt_updated_on_run_and_resolve(self) -> None:
        Path(self.repo, "handlers.py").write_text(LOGIC)
        code, out = self.cli("run", "--files", "handlers.py")
        self.assertEqual(code, 0, out)
        repo = scopes.open_repo(self.repo)
        receipt = json.loads(review.receipt_path(repo).read_text())
        self.assertEqual(receipt["status"], "done")
        self.assertFalse(receipt["resolved"])
        self.assertEqual(receipt["unresolved_blocking"], 1)

        code, out = self.cli("resolve", "F1=fixed", "F2=dismissed:читается проще")
        self.assertEqual(code, 0, out)
        receipt = json.loads(review.receipt_path(repo).read_text())
        self.assertTrue(receipt["resolved"])
        self.assertEqual(receipt["unresolved_blocking"], 0)

    def test_two_pass_design_with_explicit_opus_and_no_fallback(self) -> None:
        # Create a fake Opus ask.sh script that returns a valid design finding + one hallucinated file path.
        ask_script = Path(self.tmp, "fake_ask.sh")
        ask_script.write_text(
            "#!/usr/bin/env bash\n"
            "if [ \"${FAKE_OPUS_FAIL:-0}\" = \"1\" ]; then echo 'quota limit' >&2; exit 3; fi\n"
            "cat <<'EOF'\n"
            "{\"verdict\":\"issues\",\"summary\":\"Есть дубль владельца.\",\"checked\":[\"owners.md\"],\"findings\":["
            "{\"severity\":\"P1\",\"category\":\"duplication\",\"title\":\"Дубль лимитера\",\"file\":\"shared/big_mod.py\","
            "\"line\":999,\"end_line\":1200,\"problem\":\"Повтор лимитера\",\"owner_path\":\"shared/rate_limit.py\","
            "\"action\":\"merge_into_owner\",\"suggestion\":\"Расширить rate_limit\",\"evidence\":\"rg\",\"confidence\":0.9,\"pre_existing\":false},"
            "{\"severity\":\"P2\",\"category\":\"dead-code\",\"title\":\"Выдуманный файл\",\"file\":\"does/not/exist.py\","
            "\"line\":5,\"end_line\":5,\"problem\":\"Нет файла\",\"owner_path\":\"\",\"action\":\"delete\","
            "\"suggestion\":\"Удалить\",\"evidence\":\"\",\"confidence\":0.8,\"pre_existing\":false}"
            "]}\n"
            "--- claude: model=opus cost=$0.42\n"
            "EOF\n"
        )
        ask_script.chmod(0o755)
        Path(self.repo, "shared").mkdir()
        big_code = "".join(f"def fn_{i}(x):\n    if x > {i}:\n        return x + {i}\n    return 0\n\n" for i in range(25))
        Path(self.repo, "shared/big_mod.py").write_text(big_code)

        # Explicit Opus uses one provider and reports failure.
        self.config_file.write_text(
            json.dumps({
                "claude_ask_script": str(ask_script),
                "design_min_lines": 20,
                "design_opus_enabled": True,  # Upgraded configs no longer authorize invoking another provider.
                "auto_deep_lines": 5000,
                "auto_deep_risky_lines": 5000,
            })
        )
        try:
            code, out = self.cli("run", "--files", "shared/big_mod.py")
            self.assertEqual(code, 0, out)
            repo = scopes.open_repo(self.repo)
            default_record = review.worktree_runs(repo)[-1]
            self.assertEqual(default_record["passes"], ["bugs", "design"])
            self.assertEqual(default_record["design_model"], "gpt-6.2-sol")

            code, out = self.cli("run", "--fresh", "--design-model", "opus", "--files", "shared/big_mod.py")
            self.assertEqual(code, 0, out)
            record = review.worktree_runs(repo)[-1]
            self.assertEqual(record["passes"], ["bugs", "design"])
            self.assertEqual(record["design_model"], "opus")
            findings = json.loads((review.run_dir(record["id"]) / "findings.json").read_text())["findings"]
            # Hallucinated file must be dropped; real design finding must have clamped line & owner text.
            self.assertFalse(any(f["file"] == "does/not/exist.py" for f in findings))
            dup = next(f for f in findings if f["category"] == "duplication")
            self.assertIn("shared/rate_limit.py", dup["body"])
            self.assertLessEqual(dup["line"], len(big_code.splitlines()))

            os.environ["FAKE_OPUS_FAIL"] = "1"
            try:
                code, out = self.cli("run", "--fresh", "--design-model", "opus", "--files", "shared/big_mod.py")
                self.assertEqual(code, 1, out)
                record2 = review.worktree_runs(repo)[-1]
                self.assertEqual(record2["design_model"], "opus")
                self.assertIn("quota limit", out)
            finally:
                os.environ.pop("FAKE_OPUS_FAIL", None)
        finally:
            self.config_file.unlink(missing_ok=True)

    def test_worker_cannot_start_paid_review_commands(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT_ORCHESTRATION_WORKER": "1"}):
            for args in (("run",), ("ask", "follow-up"), ("bench", "run", "--configs", "terra:xhigh")):
                with self.subTest(args=args):
                    code, out = self.cli(*args)
                    self.assertEqual(code, 2, out)
                    self.assertIn("delegation from an external worker is disabled", out)
        self.assertFalse(Path(self.prompt_file).exists())

    def test_auto_deep_and_parallel_chunking(self) -> None:
        # Build 2 subsystems totaling > 80 lines: multi-chunk stays on xhigh automatically (`auto_deep_max_chunks=1`)
        # so auto-deep never multiplies max effort across chunks, while single-chunk and explicit --deep use max.
        for folder in ("core/alpha", "services/beta"):
            Path(self.repo, folder).mkdir(parents=True)
            Path(self.repo, folder, "mod.py").write_text(
                "".join(f"def step_{i}(v):\n    if v > {i}:\n        return v * 2\n    return 0\n\n" for i in range(15))
            )
        self.config_file.write_text(
            json.dumps({
                "auto_deep_lines": 80,
                "chunk_lines": 50,
                "design_enabled": False,
            })
        )
        try:
            code, out = self.cli("run", "--files", "core/alpha/mod.py", "services/beta/mod.py")
            self.assertEqual(code, 0, out)
            repo = scopes.open_repo(self.repo)
            record = review.worktree_runs(repo)[-1]
            self.assertEqual(record["chunks"], 2)
            self.assertFalse(record["deep"])
            self.assertFalse(record["auto_deep"])
            self.assertEqual((record["model"], record["effort"]), (self.defaults["model"], self.defaults["effort"]))

            # Single-chunk (--no-chunk) triggers auto-deep on the same large diff.
            code, out = self.cli("run", "--fresh", "--no-chunk", "--files", "core/alpha/mod.py", "services/beta/mod.py")
            self.assertEqual(code, 0, out)
            record_single = review.worktree_runs(repo)[-1]
            self.assertEqual(record_single["chunks"], 1)
            self.assertTrue(record_single["deep"])
            self.assertTrue(record_single["auto_deep"])
            self.assertEqual((record_single["model"], record_single["effort"]), (self.defaults["deep_model"], self.defaults["deep_effort"]))

            # Explicit --deep still escalates even when chunked.
            code, out = self.cli("run", "--fresh", "--deep", "--files", "core/alpha/mod.py", "services/beta/mod.py")
            self.assertEqual(code, 0, out)
            record_explicit = review.worktree_runs(repo)[-1]
            self.assertEqual(record_explicit["chunks"], 2)
            self.assertTrue(record_explicit["deep"])
            self.assertFalse(record_explicit["auto_deep"])

            # --no-deep disables auto-deep; --no-chunk disables chunking.
            code, out = self.cli("run", "--fresh", "--no-deep", "--no-chunk", "--files", "core/alpha/mod.py", "services/beta/mod.py")
            self.assertEqual(code, 0, out)
            record2 = review.worktree_runs(repo)[-1]
            self.assertFalse(record2["deep"])
            self.assertEqual(record2["chunks"], 1)
        finally:
            self.config_file.unlink(missing_ok=True)

    def test_round_two_skips_design_on_small_fixes_and_runs_on_large_delta(self) -> None:
        Path(self.repo, "feature.py").write_text(
            "".join(f"def fn_{i}(x):\n    if x > {i}:\n        return x + {i}\n    return 0\n\n" for i in range(10))
        )
        self.config_file.write_text(
            json.dumps({
                "design_min_lines": 30,
                "auto_deep_lines": 5000,
                "auto_deep_risky_lines": 5000,
            })
        )
        try:
            code, out = self.cli("run", "--files", "feature.py")
            self.assertEqual(code, 0, out)
            repo = scopes.open_repo(self.repo)
            r1 = review.worktree_runs(repo)[-1]
            self.assertEqual(r1["passes"], ["bugs", "design"])
            code, out = self.cli("resolve", "F1=fixed", "F2=dismissed:читается проще")
            self.assertEqual(code, 0, out)

            # Small follow-up fix (< 30 lines) skips Pass 2 on Round 2.
            Path(self.repo, "feature.py").write_text(Path(self.repo, "feature.py").read_text() + "EXTRA = 1\n")
            code, out = self.cli("run", "--files", "feature.py")
            self.assertEqual(code, 0, out)
            r2 = review.worktree_runs(repo)[-1]
            self.assertEqual(r2["round"], 2)
            self.assertEqual(r2["passes"], ["bugs"])

            # Large new delta (>= 30 lines) after Round 1 re-enables Pass 2 on Round 2.
            code, out = self.cli("run", "--fresh", "--files", "feature.py")
            self.assertEqual(code, 0, out)
            code, out = self.cli("resolve", "F1=fixed", "F2=dismissed:читается проще")
            self.assertEqual(code, 0, out)
            Path(self.repo, "feature.py").write_text(
                Path(self.repo, "feature.py").read_text()
                + "".join(f"def added_{i}(x):\n    if x > {i}:\n        return x * {i}\n    return 0\n\n" for i in range(10))
            )
            code, out = self.cli("run", "--files", "feature.py")
            self.assertEqual(code, 0, out)
            r2_big = review.worktree_runs(repo)[-1]
            self.assertEqual(r2_big["round"], 2)
            self.assertEqual(r2_big["passes"], ["bugs", "design"])
        finally:
            self.config_file.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
