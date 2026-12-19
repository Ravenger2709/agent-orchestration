"""Тесты обёртки без настоящего Codex: на PATH подставляется фейковый `codex`, который пишет события и отчёт.

Run with unittest discovery from the repository root.
"""

from __future__ import annotations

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

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "codex" / "codex_agent.py"

FAKE = r"""#!/usr/bin/env python3
import json, os, subprocess, sys, time
args = sys.argv[1:]
assert os.environ["AGENT_ORCHESTRATION_WORKER"] == "1"
prompt = sys.stdin.read()
log = os.environ["FAKE_LOG"]
with open(log, "a") as fh:
    fh.write(json.dumps({"argv": args, "cwd": os.getcwd(), "prompt": prompt}) + "\n")
answer = args[args.index("-o") + 1]
mode = os.environ.get("FAKE_MODE", "ok")
thread = args[args.index("resume") + 1] if "resume" in args else "thread-1"

def emit(event):
    print(json.dumps(event), flush=True)

emit({"type": "thread.started", "thread_id": thread})
emit({"type": "turn.started"})
if mode == "hang":
    child = subprocess.Popen(["sleep", "600"], start_new_session=True)  # как exec_command: своя группа
    open(os.environ["FAKE_CHILD"], "w").write(str(child.pid))
    time.sleep(600)
if mode in ("busy", "busy_midway", "busy_forever"):
    counter = os.environ["FAKE_LOG"] + ".busy"
    seen = int(open(counter).read()) if os.path.exists(counter) else 0
    open(counter, "w").write(str(seen + 1))
    time.sleep(float(os.environ.get("FAKE_BUSY_DELAY", "0")))  # CLI сам повторяет 429, прежде чем сдаться
    if mode == "busy_forever" or seen < 2:
        if mode == "busy_midway":
            emit({"type": "item.started", "item": {"type": "command_execution", "command": "rg -n x ."}})
        emit({"type": "error", "message": "exceeded retry limit, last status: 429 Too Many Requests"})
        emit({"type": "turn.failed", "error": {"message": "exceeded retry limit, last status: 429 Too Many Requests"}})
        sys.exit(1)
if mode == "busy_then_auth":
    emit({"type": "error", "message": "stream error: 429 Too Many Requests; retrying 1/5"})
    emit({"type": "turn.failed", "error": {"message": "unexpected status 401 Unauthorized"}})
    sys.exit(1)
if mode == "fail":
    emit({"type": "error", "message": "You've hit your usage limit"})
    emit({"type": "turn.failed", "error": {"message": "You've hit your usage limit"}})
    sys.exit(1)
emit({"type": "item.completed", "item": {"type": "agent_message", "text": "Сначала найду код."}})
emit({"type": "item.started", "item": {"type": "command_execution", "command": "/bin/zsh -lc 'rg -n x .'"}})
emit({"type": "item.completed", "item": {"type": "command_execution", "command": "/bin/zsh -lc 'rg -n x .'", "exit_code": 1}})
emit({"type": "item.completed", "item": {"type": "reasoning", "text": "**Checking** the flow"}})
if mode == "edit":
    emit({"type": "item.completed", "item": {"type": "file_change", "status": "failed",
          "changes": [{"path": os.path.abspath("static"), "kind": "add"}]}})
if mode in ("edit", "edit_front"):
    open("api.py", "a").write("# patched\n")
    changes = [{"path": os.path.abspath("api.py"), "kind": "update"}]
    if mode == "edit_front":
        os.makedirs("static", exist_ok=True)
        open("static/app.css", "w").write(".btn{}\n")
        changes.append({"path": os.path.abspath("static/app.css"), "kind": "add"})
    else:
        open("notes.txt", "w").write("shell edit or another writer\n")  # без file_change: не патч Codex
    emit({"type": "item.completed", "item": {"type": "file_change", "changes": changes}})
if mode == "weird":
    print("[1, 2]", flush=True)
    print("not json at all", flush=True)
    emit({"type": "item.completed", "item": {"type": "file_change", "changes": "oops"}})
if mode == "empty":
    emit({"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 1}})
    sys.exit(0)
emit({"type": "item.completed", "item": {"type": "agent_message", "text": "Ответ: всё в api.py:1."}})
emit({"type": "turn.completed", "usage": {"input_tokens": 12000, "cached_input_tokens": 8000, "output_tokens": 900}})
open(answer, "w").write("Ответ: всё в api.py:1.")
"""


def make_env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "codex"
    fake.write_text(FAKE)
    fake.chmod(0o755)
    return {
        **{k: v for k, v in os.environ.items() if not k.startswith("CODEX_") and k != "XDG_CONFIG_HOME"},
        "HOME": str(tmp_path),
        "CODEX_MODELS_CACHE": str(tmp_path / "missing-models.json"),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CODEX_AGENT_HOME": str(tmp_path / "home"),
        "FAKE_LOG": str(tmp_path / "calls.jsonl"),
        "FAKE_CHILD": str(tmp_path / "child.pid"),
    }


def make_repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    (path / "api.py").write_text("def handler():\n    return 1\n")
    (path / "dirty.py").write_text("x = 1\n")
    git = ["git", "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    (path / "dirty.py").write_text("x = 2\n")  # грязный до запуска: его нельзя приписать Codex
    return path


def run(env: dict[str, str], *args: str, mode: str = "ok", timeout: float = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        env={**env, "FAKE_MODE": mode},
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def calls(env: dict[str, str]) -> list[dict]:
    return [json.loads(line) for line in Path(env["FAKE_LOG"]).read_text().splitlines()]


def runs(env: dict[str, str]) -> list[dict]:
    root = Path(env["CODEX_AGENT_HOME"]) / "runs"
    return [json.loads((d / "meta.json").read_text()) for d in sorted(root.iterdir())]


def assert_dead(pid: int) -> None:
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    os.kill(pid, signal.SIGKILL)
    raise AssertionError(f"дочерний процесс {pid} пережил остановку")



class CodexAgentTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory(prefix="codex-agent-test-")
        self.addCleanup(workspace.cleanup)
        self.tmp_path = Path(workspace.name)
        self.env = make_env(self.tmp_path)
        self.repo = make_repo(self.tmp_path)

    def patch(self, override):
        override.start()
        self.addCleanup(override.stop)

    def test_explore_uses_read_only_sandbox(self):
        env = self.env
        repo = self.repo
        result = run(env, "-C", str(repo), "где handler?")
        assert result.returncode == 0, result.stdout + result.stderr
        call = calls(env)[0]
        argv = call["argv"]
        assert argv[:2] == ["exec", "--ignore-user-config"]
        assert "--dangerously-bypass-approvals-and-sandbox" not in argv and 'sandbox_mode="read-only"' in argv
        assert argv[argv.index("-m") + 1] == "gpt-6.1-terra"
        assert 'model_reasoning_effort="xhigh"' in argv and 'web_search="disabled"' in argv
        assert 'service_tier="default"' in argv
        assert "multi_agent" in argv and "hooks" in argv and argv[-1] == "-"
        assert Path(call["cwd"]).resolve() == repo.resolve() and argv[argv.index("-C") + 1] == str(repo)
        assert "субагент-разведчик" in call["prompt"] and call["prompt"].rstrip().endswith("где handler?")
        out = result.stdout
        assert "codex gpt-6.1-terra · xhigh · explore · read-only" in out and "правки Codex" not in out
        assert "$ rg -n x ." in out and "✗ exit 1" in out
        assert "» Сначала найду код." in out and "… Checking the flow" in out
        assert "■ OK" in out and "12k in (8k кэш) · 900 out" in out
        assert out.rstrip().endswith("Ответ: всё в api.py:1.")
        assert out.count("Ответ: всё в api.py:1.") == 1  # финальная реплика не дублируется строкой «»»
        meta = runs(env)[0]
        assert meta["status"] == "ok" and meta["thread"] == "thread-1" and meta["mode"] == "explore"
        assert meta["model"] == "gpt-6.1-terra" and meta["effort"] == "xhigh"

    def test_hard_bug_and_backend_model_selection(self):
        env = self.env
        repo = self.repo
        for flags, model, window in (
            (["--sol"], "gpt-6.2-sol", "750000"),
            (["--backend"], "gpt-6.2-sol", "750000"),
            (["--backend", "--sol"], "gpt-6.2-sol", "750000"),
            (["--backend", "--astra"], "gpt-6.2-astra", "272000"),
            (["--backend", "--astra", "--speed", "ultrafast"], "gpt-6.2-sol", "750000"),
            (["--backend", "--speed", "ultrafast"], "gpt-6.2-sol", "750000"),
        ):
            with self.subTest(flags=flags, model=model, window=window):
                before = set(Path(env["CODEX_AGENT_HOME"]).glob("runs/*"))
                result = run(env, "-C", str(repo), *flags, "x")
                assert result.returncode == 0, result.stdout + result.stderr
                argv = calls(env)[-1]["argv"]
                assert argv[argv.index("-m") + 1] == model and 'model_reasoning_effort="high"' in argv
                assert f"model_context_window={window}" in argv
                # у Astra своё окно 272k: общий порог сжатия 700k дал бы истории перерасти модель
                assert any("auto_compact" in a for a in argv) == (window == "750000")
                after = set(Path(env["CODEX_AGENT_HOME"]).glob("runs/*"))
                (folder,) = after - before
                assert f"codex {model} · high" in result.stdout
                assert json.loads((folder / "meta.json").read_text())["model"] == model

    def test_speed_ultrafast_applies_to_resumed_turn(self):
        env = self.env
        repo = self.repo
        first = run(env, "-C", str(repo), "x")
        assert first.returncode == 0, first.stdout + first.stderr
        result = run(env, "--resume", "thread-1", "--sol", "--speed", "ultrafast", "y")
        assert result.returncode == 0, result.stdout + result.stderr
        argv = calls(env)[-1]["argv"]
        assert argv[:3] == ["exec", "resume", "thread-1"]
        assert 'service_tier="ultrafast"' in argv and argv[argv.index("-m") + 1] == "gpt-6.2-sol"
        assert 'model_reasoning_effort="high"' in argv
        assert next(meta for meta in runs(env) if meta["parent"])["speed"] == "ultrafast"

    def test_fast_speed_is_rejected(self):
        env = self.env
        repo = self.repo
        result = run(env, "-C", str(repo), "--speed", "fast", "x")
        assert result.returncode == 2 and "invalid choice" in result.stderr
        assert not Path(env["FAKE_LOG"]).exists()

    def test_backend_separates_codex_patches_from_other_changes(self):
        env = self.env
        repo = self.repo
        result = run(env, "-C", str(repo), "--backend", "--name", "be", "сделай api", mode="edit")
        assert result.returncode == 0, result.stdout + result.stderr
        argv = calls(env)[0]["argv"]
        assert "--dangerously-bypass-approvals-and-sandbox" not in argv and 'sandbox_mode="workspace-write"' in argv
        assert "sandbox_workspace_write.network_access=false" in argv
        assert "субагент, который делает бэкенд" in calls(env)[0]["prompt"]
        out = result.stdout
        assert "backend · workspace-write" in out and "← api.py" in out
        assert "правки Codex: api.py\n" in out
        assert "ещё изменилось за время запуска" in out and out.rstrip().count("notes.txt") == 1
        assert "dirty.py" not in out  # был грязным до запуска и не менялся
        assert "⚠" not in out and "✗ патч не применился: static" in out  # неудачный патч — не правка
        meta = runs(env)[0]
        assert meta["patched"] == ["api.py"] and meta["other_changes"] == ["notes.txt"] and "-be-" in meta["id"]

    def test_backend_outside_git(self):
        env = self.env
        tmp_path = self.tmp_path
        plain = tmp_path / "plain"
        plain.mkdir()
        outside_git = {**env, "GIT_CEILING_DIRECTORIES": str(tmp_path.resolve())}
        result = run(outside_git, "-C", str(plain), "--backend", "x", mode="edit")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "правки Codex: api.py" in result.stdout and "не git: правки shell-командами не видны" in result.stdout

    def test_backend_flags_frontend_patched_by_codex(self):
        env = self.env
        repo = self.repo
        result = run(env, "-C", str(repo), "--backend", "сделай api", mode="edit_front")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "правки Codex: api.py, static/app.css" in result.stdout
        assert "⚠ Codex правил фронтенд — откати, если это вёрстка: static/app.css" in result.stdout

    def test_backend_in_subdir_uses_repo_paths(self):
        env = self.env
        repo = self.repo
        sub = repo / "svc"
        sub.mkdir()
        (sub / "api.py").write_text("x = 1\n")
        result = run(env, "-C", str(sub), "--backend", "x", mode="edit")
        assert result.returncode == 0, result.stdout + result.stderr
        # патч Codex и git status считают пути от корня репо: svc/api.py не попадает в «ещё изменилось»
        meta = runs(env)[0]
        assert meta["patched"] == ["svc/api.py"] and meta["other_changes"] == ["svc/notes.txt"]

    def test_malformed_events_do_not_break_the_run(self):
        env = self.env
        repo = self.repo
        result = run(env, "-C", str(repo), "x", mode="weird")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "not json at all" in result.stdout and "! событие не разобрано" in result.stdout
        assert "■ OK" in result.stdout

    def test_explore_that_edits_is_flagged(self):
        env = self.env
        repo = self.repo
        result = run(env, "-C", str(repo), "где handler?", mode="edit")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "правки Codex: api.py" in result.stdout
        assert "⚠ разведка правила файлы — проверь и откати: api.py" in result.stdout

    def test_resume_keeps_dir_and_thread_and_sets_mode_per_call(self):
        env = self.env
        repo = self.repo
        assert run(env, "-C", str(repo), "--name", "first", "вопрос").returncode == 0
        first = runs(env)[0]["id"]
        result = run(env, "--resume", first[:-5], "--backend", "теперь сделай")
        assert result.returncode == 0, result.stdout + result.stderr
        call = calls(env)[1]
        argv = call["argv"]
        assert argv[:3] == ["exec", "resume", "thread-1"] and "-C" not in argv
        assert 'sandbox_mode="workspace-write"' in argv and Path(call["cwd"]).resolve() == repo.resolve()
        assert "субагент, который делает бэкенд" in call["prompt"]
        assert call["prompt"].startswith("Продолжение той же задачи") and "## Уточнение" in call["prompt"]
        assert f"продолжение {first}" in result.stdout
        assert argv[argv.index("-m") + 1] == "gpt-6.2-sol"  # разведка шла на Terra, бэкенд по ней — на Sol
        # по thread id тоже находится; без --backend снова только чтение, модель — как у родителя
        assert run(env, "--resume", "thread-1", "ещё вопрос").returncode == 2  # thread-1 у двух запусков — неоднозначно
        second = next(m["id"] for m in runs(env) if m["parent"] == first)
        assert run(env, "--resume", second, "ещё вопрос").returncode == 0
        assert "субагент-разведчик" in calls(env)[2]["prompt"]
        assert 'sandbox_mode="read-only"' in calls(env)[2]["argv"]
        assert calls(env)[2]["argv"][calls(env)[2]["argv"].index("-m") + 1] == "gpt-6.2-sol"
        assert run(env, "--resume", first, "--backend", "--astra", "сложная правка").returncode == 0
        assert calls(env)[3]["argv"][calls(env)[3]["argv"].index("-m") + 1] == "gpt-6.2-astra"
        assert run(env, "--resume", first, "и ещё").returncode == 0
        assert calls(env)[4]["argv"][calls(env)[4]["argv"].index("-m") + 1] == "gpt-6.1-terra"

    def test_task_file_is_appended(self):
        env = self.env
        repo = self.repo
        tmp_path = self.tmp_path
        task = tmp_path / "task.md"
        task.write_text("Подробная спека")
        assert run(env, "-C", str(repo), "-f", str(task), "Коротко:").returncode == 0
        assert "## Задача\n\nКоротко:\n\nПодробная спека" in calls(env)[0]["prompt"]

    def test_failure_is_reported(self):
        env = self.env
        repo = self.repo
        result = run(env, "-C", str(repo), "x", mode="fail")
        assert result.returncode == 1
        assert "! You've hit your usage limit" in result.stdout and "■ ERROR" in result.stdout
        assert runs(env)[0]["status"] == "error"
        assert len(calls(env)) == 1  # лимит расхода — не очередь: без повторов

    def test_busy_slots_wait_and_start_fresh(self):
        env = self.env
        repo = self.repo
        result = run({**env, "CODEX_AGENT_BUSY_PAUSE": "0.05,0.1"}, "-C", str(repo), "--busy-wait", "1", "x", mode="busy")
        assert result.returncode == 0 and "■ OK" in result.stdout
        assert result.stdout.count("⏳ 429") == 2
        sent = calls(env)
        assert len(sent) == 3 and all("resume" not in c["argv"] for c in sent)

    def test_busy_midway_resumes_the_same_thread(self):
        env = self.env
        repo = self.repo
        result = run(
            {**env, "CODEX_AGENT_BUSY_PAUSE": "0.05,0.1"}, "-C", str(repo),
            "--busy-wait", "1", "--speed", "ultrafast", "x", mode="busy_midway",
        )
        assert result.returncode == 0
        last = calls(env)[-1]
        assert last["argv"][:4] == ["exec", "resume", "thread-1", "--ignore-user-config"]
        assert all('service_tier="ultrafast"' in call["argv"] for call in calls(env))
        assert "Продолжи ту же задачу" in last["prompt"]

    def test_busy_retries_are_opt_in_and_count_is_bounded(self):
        env = {**self.env, "CODEX_AGENT_BUSY_PAUSE": "0.02,0.03"}
        result = run(env, "-C", str(self.repo), "x", mode="busy_forever")
        assert result.returncode == 1 and len(calls(env)) == 1
        result = run(env, "-C", str(self.repo), "--busy-wait", "240", "x", mode="busy_forever")
        assert result.returncode == 1 and "после 2 повторов" in result.stdout
        assert len(calls(env)) == 4

    def test_worker_cannot_launch_codex(self):
        env = {**self.env, "AGENT_ORCHESTRATION_WORKER": "1"}
        result = run(env, "-C", str(self.repo), "x")
        assert result.returncode == 2 and "delegation from an external worker is disabled" in result.stderr
        assert not Path(env["FAKE_LOG"]).exists()

    def test_busy_gives_up_after_wait_budget(self):
        env = self.env
        repo = self.repo
        busy_env = {**env, "CODEX_AGENT_BUSY_PAUSE": "0.05,0.1"}
        result = run(busy_env, "-C", str(repo), "--busy-wait", "0.004", "x", mode="busy_forever")
        assert result.returncode == 1 and "сдаюсь" in result.stdout and "■ ERROR" in result.stdout

    def test_busy_wait_budget_counts_attempt_time(self):
        env = self.env
        repo = self.repo
        busy_env = {**env, "CODEX_AGENT_BUSY_PAUSE": "0.05,0.1", "FAKE_BUSY_DELAY": "0.35"}
        result = run(busy_env, "-C", str(repo), "--busy-wait", "0.004", "x", mode="busy_forever")
        assert result.returncode == 1 and "сдаюсь" in result.stdout
        assert len(calls(env)) == 1  # одна попытка уже съела бюджет в 0,24 с

    def test_transient_429_does_not_mask_fatal_error(self):
        env = self.env
        repo = self.repo
        result = run(env, "-C", str(repo), "--busy-wait", "1", "x", mode="busy_then_auth")
        assert result.returncode == 1 and "⏳ 429" not in result.stdout
        assert len(calls(env)) == 1

    def test_empty_answer(self):
        env = self.env
        repo = self.repo
        result = run(env, "-C", str(repo), "x", mode="empty")
        assert result.returncode == 3 and "■ EMPTY" in result.stdout
        assert "последняя реплика (не отчёт):\nСначала найду код." in result.stdout

    def test_timeout_kills_codex_and_its_children(self):
        env = self.env
        repo = self.repo
        started = time.time()
        result = run(env, "-C", str(repo), "--timeout", "0.03", "x", mode="hang")
        assert result.returncode == 124 and "■ TIMEOUT" in result.stdout
        assert time.time() - started < 20
        assert_dead(int(Path(env["FAKE_CHILD"]).read_text()))

    def test_timeout_caps_total_time_across_429_retries(self):
        env = self.env
        repo = self.repo
        busy_env = {**env, "CODEX_AGENT_BUSY_PAUSE": "0.15,0.2", "FAKE_BUSY_DELAY": "0.15"}
        started = time.time()
        result = run(busy_env, "-C", str(repo), "--busy-wait", "1", "--timeout", "0.005", "x", mode="busy_forever")
        assert result.returncode == 124 and "■ TIMEOUT" in result.stdout
        assert time.time() - started < 5

    def test_sigterm_stops_codex_and_its_children(self):
        env = self.env
        repo = self.repo
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "-C", str(repo), "x"],
            env={**env, "FAKE_MODE": "hang"},
            stdout=subprocess.PIPE,
            text=True,
        )
        child_file = Path(env["FAKE_CHILD"])
        deadline = time.time() + 15
        while not child_file.exists() and time.time() < deadline:
            time.sleep(0.1)
        process.send_signal(signal.SIGTERM)
        out, _ = process.communicate(timeout=20)
        assert process.returncode == 130 and "■ STOPPED" in out
        assert_dead(int(child_file.read_text()))

    def test_usage_errors(self):
        env = self.env
        for args, message in (
            (["x"], "нужен -C"),
            (["-C", "rel", "x"], "абсолютный путь"),
            (["-C", "/nonexistent-dir-xyz", "x"], "папки"),
            (["-C", "/tmp"], "нужна задача"),
            (["--resume", "nope", "x"], "запусков нет"),
            (["-C", "/tmp", "-f", "/nonexistent-file-xyz"], "не прочитать"),
            (["-C", "/tmp", "--sol", "--astra", "x"], "максимум один флаг модели"),
        ):
            with self.subTest(args=args, message=message):
                result = run(env, *args)
                assert result.returncode == 2 and message in result.stderr
                assert not Path(env["FAKE_LOG"]).exists()

    def test_dry_run_starts_nothing(self):
        env = self.env
        repo = self.repo
        result = run(env, "-C", str(repo), "--dry-run", "x")
        assert result.returncode == 0 and result.stdout.startswith("codex exec --ignore-user-config")
        assert not Path(env["FAKE_LOG"]).exists() and not (Path(env["CODEX_AGENT_HOME"]) / "runs").exists()

    def test_old_runs_are_pruned(self):
        env = self.env
        repo = self.repo
        old = Path(env["CODEX_AGENT_HOME"]) / "runs" / "old"
        old.mkdir(parents=True)
        stamp = time.time() - 8 * 86400
        os.utime(old, (stamp, stamp))
        assert run(env, "-C", str(repo), "x").returncode == 0
        assert not old.exists()

    def test_run_id_collision_takes_a_free_folder(self):
        env = self.env
        repo = self.repo
        self.patch(mock.patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]))
        import codex_agent

        self.patch(mock.patch.dict(os.environ, {**env, "FAKE_MODE": "ok"}, clear=True))
        self.patch(mock.patch.object(codex_agent, "RUNS", Path(env["CODEX_AGENT_HOME"]) / "runs"))
        ids = iter(["taken", "taken", "fresh"])
        self.patch(mock.patch.object(codex_agent, "new_run_id", lambda _label: next(ids)))
        (codex_agent.RUNS / "taken").mkdir(parents=True)
        handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        try:
            assert codex_agent.main(["-C", str(repo), "x"]) == 0
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
        assert (codex_agent.RUNS / "fresh" / "answer.md").exists()
        assert not any((codex_agent.RUNS / "taken").iterdir())

    def test_frontend_heuristic(self):
        self.patch(mock.patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]))
        from codex_agent import clean_command, looks_frontend

        assert looks_frontend("web/src/Chat.tsx") and looks_frontend("app/templates/mail.html")
        assert looks_frontend("frontend/src/api.ts") and not looks_frontend("server/api.py")
        assert not looks_frontend("bot/handlers/web_search.py")
        assert clean_command("/bin/zsh -lc \"python3 -c 'print(1)'\"") == "python3 -c 'print(1)'"
        assert clean_command("/bin/zsh -lc 'ls -la'") == "ls -la"
        assert clean_command("""/bin/zsh -lc 'rg -g '"'"'!.git'"'"' x'""") == "rg -g '!.git' x"

    def test_mcp_allowlist_from_config(self):
        env = self.env
        repo = self.repo
        # Without config, MCP stays disabled.
        plain = run(env, "-C", str(repo), "--dry-run", "x")
        assert plain.returncode == 0 and "mcp_servers={}" in plain.stdout

        cfg = self.tmp_path / "codex-agent.json"
        cfg.write_text(json.dumps({
            "mcp_servers": {
                "codebase-memory-mcp": {
                    "command": "/opt/bin/codebase-memory-mcp",
                    "disabled_tools": ["delete_project"],
                    "default_tools_approval_mode": "approve",
                },
                "headroom": {
                    "command": "/opt/bin/headroom",
                    "args": ["mcp", "serve"],
                    "startup_timeout_sec": 30,
                },
            }
        }))
        configured = run({**env, "CODEX_AGENT_CONFIG": str(cfg)}, "-C", str(repo), "--dry-run", "x")
        assert configured.returncode == 0, configured.stdout + configured.stderr
        assert "mcp_servers={}" not in configured.stdout
        assert (
            '"codebase-memory-mcp"={"command"="/opt/bin/codebase-memory-mcp", "disabled_tools"=["delete_project"], "default_tools_approval_mode"="approve"}'
            in configured.stdout
        )
        assert (
            '"headroom"={"command"="/opt/bin/headroom", "args"=["mcp", "serve"], "startup_timeout_sec"=30}'
            in configured.stdout
        )

        # Remote URLs and non-string args must be rejected cleanly.
        cfg.write_text(json.dumps({"mcp_servers": {"remote": {"url": "https://example.invalid/mcp"}}}))
        bad_url = run({**env, "CODEX_AGENT_CONFIG": str(cfg)}, "-C", str(repo), "--dry-run", "x")
        assert bad_url.returncode == 2 and "неразрешённые поля" in bad_url.stderr

        cfg.write_text(json.dumps({"mcp_servers": {"bad": {"command": "/opt/bin/x", "args": [123]}}}))
        bad_args = run({**env, "CODEX_AGENT_CONFIG": str(cfg)}, "-C", str(repo), "--dry-run", "x")
        assert bad_args.returncode == 2 and "списком строк" in bad_args.stderr

        cfg.write_text(json.dumps({"mcp_servers": {"bad": {"command": "/opt/bin/x", "default_tools_approval_mode": "yolo"}}}))
        bad_mode = run({**env, "CODEX_AGENT_CONFIG": str(cfg)}, "-C", str(repo), "--dry-run", "x")
        assert bad_mode.returncode == 2 and "default_tools_approval_mode" in bad_mode.stderr
