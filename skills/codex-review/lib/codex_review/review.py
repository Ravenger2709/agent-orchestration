"""One review: a disposable clone of the change, parallel bug/design passes, live state, validated findings & receipt."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PurePosixPath
from typing import Any

from . import scope as scopes
from .classify import Assessment, kind_of, numstat
from .common import (
    BENCH,
    CODEX_DISABLED_FEATURES,
    HOME,
    PACKAGE,
    RUNS,
    SESSIONS,
    ReviewError,
    claude_ask_path,
    codex_context_window,
    fmt_duration,
    git,
    git_env,
    git_ok,
    log,
    model_price,
    read_json,
    resolve_codex_family,
    short,
    write_json,
)
from .scope import Repo, Scope

SEVERITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
BLOCKING_SEVERITIES = frozenset({"P0", "P1", "P2"})
DESIGN_CATEGORIES = frozenset({"duplication", "simplification", "dead-code", "boundary-violation", "over-defensive"})
# Ignored tooling a check may need, linked from the reviewed checkout into the clone.
LINKED_TOOLING = ("node_modules", "apps/node_modules", "web/node_modules", "frontend/node_modules", ".venv", "venv")
SHELL_WRAPPER = re.compile(r"""^/bin/(?:ba|z)?sh -l?c (?:'(.*)'|"(.*)")$""", re.DOTALL)
STATE_EVERY = 1.0  # seconds between state.json writes while events stream
HEARTBEAT = 5.0  # seconds between state.json writes while Codex is quiet
STALE_AFTER = 60.0  # a running state this old belongs to a dead process
CLAUDE_COST_RE = re.compile(r"cost=\$([0-9]+(?:\.[0-9]+)?)")
FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL)


class Cancelled(Exception):
    """A signal stopped the run: the session closed, TaskStop, Ctrl-C or `codex-review cancel`."""


# Records & Receipts ----------------------------------------------------------------------------------------------


def run_dir(run_id: str) -> Path:
    return RUNS / run_id


def meta(run_id: str) -> dict[str, Any]:
    data = read_json(run_dir(run_id) / "meta.json")
    if data is None:
        raise ReviewError(f"нет ревью {run_id}", 2)
    return data


def save_meta(data: dict[str, Any]) -> None:
    write_json(run_dir(data["id"]) / "meta.json", data)


def index_path(repo: Repo) -> Path:
    return Path(repo.git_dir) / "codex-review.json"


def receipt_path(repo: Repo) -> Path:
    return Path(repo.git_dir) / "codex-review-receipt.json"


def write_receipt(repo: Repo, record: dict[str, Any], findings: list[dict[str, Any]]) -> None:
    """Atomic per-worktree receipt for tools that check review coverage and resolution."""
    if record.get("status") != "done" or record.get("mode") == "picked":
        return
    resolution = record.get("resolution") or {}
    unresolved_blocking = sum(
        1 for f in findings if f.get("severity") in BLOCKING_SEVERITIES and f.get("id") not in resolution
    )
    resolved = bool(record.get("resolved_at")) or not findings
    receipt = {
        "version": 1,
        "run_id": record["id"],
        "mode": record.get("mode", "worktree"),
        "repo": record.get("repo"),
        "main_root": record.get("main_root"),
        "base": record.get("base"),
        "target": record.get("target"),
        "paths": record.get("paths") or [],
        "status": record["status"],
        "verdict": record.get("verdict"),
        "round": record.get("round", 1),
        "resolved": resolved,
        "unresolved_blocking": 0 if resolved else unresolved_blocking,
        "counts": record.get("counts") or {},
        "passes": record.get("passes") or ["bugs"],
        "chunks": record.get("chunks", 1),
        "deep": bool(record.get("deep")),
        "auto_deep": bool(record.get("auto_deep")),
        "model": record.get("model"),
        "effort": record.get("effort"),
        "design_model": record.get("design_model"),
        "finished_at": record.get("finished_at"),
        "resolved_at": record.get("resolved_at"),
    }
    write_json(receipt_path(repo), receipt)


def worktree_index(repo: Repo) -> dict[str, Any]:
    return read_json(index_path(repo), {"runs": []})


def add_to_index(repo: Repo, run_id: str) -> None:
    index = worktree_index(repo)
    index["runs"].append(run_id)
    write_json(index_path(repo), index)


def _load_runs(path: Path) -> list[dict[str, Any]]:
    runs = []
    for run_id in read_json(path, {"runs": []})["runs"]:
        data = read_json(run_dir(run_id) / "meta.json")
        if data is not None:
            runs.append(refresh(data))
    return runs


def worktree_runs(repo: Repo) -> list[dict[str, Any]]:
    return _load_runs(index_path(repo))


def session_runs(session_id: str | None) -> list[dict[str, Any]]:
    """The session's runs in any checkout, oldest first, a dead one marked failed."""
    if not session_id:
        return []
    return _load_runs(SESSIONS / f"{session_id}.json")


def detached_runs() -> list[dict[str, Any]]:
    """Recent runs started outside Claude Code / Antigravity (no session_id), oldest first."""
    return _load_runs(HOME / "detached.json")


def link_detached(run_id: str) -> None:
    path = HOME / "detached.json"
    data = read_json(path, {"runs": []})
    runs = [r for r in data.get("runs") or [] if r != run_id]
    runs.append(run_id)
    data["runs"] = runs[-50:]
    data["updated"] = time.time()
    write_json(path, data)


def link_session(session_id: str | None, run_id: str) -> None:
    """The session's runs, newest last: what the session's band and pane draw."""
    if not session_id:
        return
    path = SESSIONS / f"{session_id}.json"
    data = read_json(path, {"runs": []})
    if run_id not in data["runs"]:
        data["runs"].append(run_id)
    data["updated"] = time.time()
    write_json(path, data)


def touch_session(session_id: str | None) -> None:
    if session_id:
        path = SESSIONS / f"{session_id}.json"
        data = read_json(path, {"runs": []})
        data["updated"] = time.time()
        write_json(path, data)


def history(event: dict[str, Any]) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    with (HOME / "history.jsonl").open("a") as handle:
        handle.write(json.dumps({"at": time.time(), **event}, ensure_ascii=False) + "\n")


def prune(keep_days: float) -> None:
    """Old runs go, and so do clones that outlived their review (a crash, a killed process)."""
    if not RUNS.exists():
        return
    now = time.time()
    # The past reviews the model bench compares on stay while they are its tasks.
    benched = set(read_json(BENCH / "tasks.json", {}).get("tasks") or [])
    for path in RUNS.iterdir():
        if path.name in benched:
            continue
        try:
            age = now - path.stat().st_mtime
        except FileNotFoundError:
            continue
        if age > keep_days * 86400:
            shutil.rmtree(path, ignore_errors=True)
        elif (path / "workspace").exists() and age > 6 * 3600:
            data = read_json(path / "meta.json", {})
            if data.get("status") != "running":
                shutil.rmtree(path / "workspace", ignore_errors=True)


# Planning: auto-deep, chunking, design pass ----------------------------------------------------------------------


def should_auto_deep(
    assessment: Assessment,
    config: dict[str, Any],
    *,
    is_round_two: bool,
    chunk_count: int = 1,
) -> tuple[bool, str]:
    """Automatically escalate Pass 1 to deep (terra max) on focused large or substantial risky diffs."""
    if is_round_two:
        return False, ""
    max_chunks = int(config.get("auto_deep_max_chunks", 1))
    if max_chunks > 0 and chunk_count > max_chunks:
        return False, ""
    deep_lines = float(config.get("auto_deep_lines", 1500))
    risky_lines = float(config.get("auto_deep_risky_lines", 400))
    if deep_lines > 0 and assessment.lines >= deep_lines:
        return True, f"крупный дифф (~{round(assessment.lines)} строк ≥ {round(deep_lines)})"
    if risky_lines > 0 and assessment.risky and assessment.lines >= risky_lines:
        return True, f"рисковый код ({', '.join(assessment.risky[:3])}, ~{round(assessment.lines)} строк)"
    return False, ""


def _subsystem_key(path: str) -> str:
    parts = PurePosixPath(path).parts
    directory = parts[:-1]
    return "/".join(directory[:2]) or "root"


def plan_chunks(
    repo: Repo,
    scope: Scope,
    config: dict[str, Any],
    *,
    allow_chunking: bool = True,
    is_round_two: bool = False,
) -> list[list[str]]:
    """Split large diffs into parallel subsystem chunks to avoid reviewer attention collapse."""
    paths = reviewable(scope.paths)
    if not allow_chunking or scope.picked or len(paths) <= 1:
        return [paths] if paths else []
    base_limit = int(config.get("chunk_lines", 900))
    base_max = max(1, int(config.get("max_chunks", 3)))
    if is_round_two:
        chunk_limit = int(config.get("round_two_chunk_lines", max(base_limit, 1500)))
        max_chunks = max(1, int(config.get("round_two_max_chunks", min(base_max, 2))))
    else:
        chunk_limit = base_limit
        max_chunks = base_max
    if chunk_limit <= 0 or max_chunks <= 1:
        return [paths]
    rows = numstat(repo, scope.base, scope.target, paths)
    weights: dict[str, int] = {}
    for path, added, deleted, binary in rows:
        if binary or kind_of(path) in {"doc", "locale", "asset", "generated", "lock"}:
            weights[path] = 0
        else:
            weights[path] = added + deleted
    total = sum(weights.values())
    if total <= chunk_limit:
        return [paths]

    # Group by subsystem first so tightly coupled files stay in the same chunk.
    groups: dict[str, list[str]] = {}
    for path in paths:
        groups.setdefault(_subsystem_key(path), []).append(path)
    ordered = sorted(groups.items(), key=lambda item: -sum(weights.get(p, 0) for p in item[1]))
    if len(ordered) <= 1:
        return [paths]

    chunks: list[tuple[int, list[str]]] = []
    for _key, group_paths in ordered:
        size = sum(weights.get(p, 0) for p in group_paths)
        placed = False
        for idx, (cur_size, cur_paths) in enumerate(chunks):
            if cur_size + size <= chunk_limit:
                chunks[idx] = (cur_size + size, [*cur_paths, *group_paths])
                placed = True
                break
        if not placed:
            if len(chunks) < max_chunks:
                chunks.append((size, list(group_paths)))
            else:
                smallest = min(range(len(chunks)), key=lambda i: chunks[i][0])
                chunks[smallest] = (chunks[smallest][0] + size, [*chunks[smallest][1], *group_paths])
    result = [sorted(c_paths) for _, c_paths in chunks if c_paths]
    return result if len(result) > 1 else [paths]


def should_run_design(
    repo: Repo,
    scope: Scope,
    assessment: Assessment,
    config: dict[str, Any],
    *,
    pass_mode: str = "both",
    previous: dict[str, Any] | None = None,
) -> tuple[bool, bool, str]:
    """Returns `(run_design, use_opus, reason)` for Pass 2 (architecture, duplication & cleanliness)."""
    if pass_mode == "bugs":
        return False, False, ""
    if pass_mode != "design" and not config.get("design_enabled", True):
        return False, False, ""
    code_paths = [p for p in reviewable(scope.paths) if kind_of(p) == "code"]
    if not code_paths:
        return False, False, ""

    min_lines = int(config.get("design_min_lines", 150))
    if previous is not None and pass_mode != "design":
        # Avoid re-running the expensive design pass on follow-up rounds unless substantial new code was added.
        prev_target = str(previous.get("target") or "")
        prev_round = int(previous.get("round") or 1)
        if prev_round >= 2 or not prev_target or scope.picked or not git_ok(repo.root, "rev-parse", "--verify", "--quiet", f"{prev_target}^{{tree}}"):
            return False, False, ""
        rows = numstat(repo, prev_target, scope.target, code_paths)
        non_test_lines = sum(a + d for _, a, d, binary in rows if not binary)
        if non_test_lines < min_lines:
            return False, False, ""
        reason_tail = f"+{non_test_lines} новых строк кода после раунда 1"
    else:
        rows = numstat(repo, scope.base, scope.target, code_paths) if not scope.picked else []
        non_test_lines = sum(a + d for _, a, d, binary in rows if not binary) if rows else round(assessment.lines)
        if pass_mode != "design" and non_test_lines < min_lines:
            return False, False, ""
        reason_tail = f"{non_test_lines} строк кода"

    # Decide whether to escalate Pass 2 to cross-model Claude Opus.
    opus_enabled = bool(config.get("design_opus_enabled", False)) and os.environ.get("CODEX_REVIEW_DISABLE_OPUS") != "1"
    ask_script = claude_ask_path(config)
    if not opus_enabled or ask_script is None:
        return True, False, f"чистота/дубли ({reason_tail})"

    opus_min_lines = int(config.get("design_opus_min_lines", 300))
    opus_new_file_lines = int(config.get("design_opus_new_file_lines", 150))
    shared_prefixes = tuple(config.get("design_opus_shared_prefixes") or ())

    shared_hit = next((p for p in code_paths if any(p == pref or p.startswith(pref) for pref in shared_prefixes)), None)
    if shared_hit:
        return True, True, f"общий слой ({shared_hit})"
    if non_test_lines >= opus_min_lines:
        return True, True, f"крупный дифф ({non_test_lines} строк кода)"

    # Check if any newly added non-test code file exceeds opus_new_file_lines.
    if not scope.picked and rows:
        for path, added, deleted, binary in rows:
            if not binary and deleted == 0 and added >= opus_new_file_lines and not git_ok(repo.root, "cat-file", "-e", f"{scope.base}:{path}"):
                return True, True, f"новый файл {path} (+{added} строк)"
    return True, False, f"чистота/дубли ({reason_tail})"


# Preparation -----------------------------------------------------------------------------------------------------


def new_id() -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"


def make_workspace(repo: Repo, target: str, dest: Path) -> None:
    common = git(repo.root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    git(str(dest.parent), "clone", "--quiet", "--shared", "--no-checkout", common, str(dest))
    # Without a remote, nothing pushed from the clone can reach the user's repository.
    git(str(dest), "remote", "remove", "origin")
    git(str(dest), "-c", "advice.detachedHead=false", "checkout", "--quiet", "--detach", target)
    for rel in LINKED_TOOLING:
        source, link = Path(repo.root) / rel, dest / rel
        if source.exists() and not link.exists() and not link.is_symlink():
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(source)


def round_info(previous: dict[str, Any] | None, scope: Scope, *, design: bool = False) -> str:
    if previous is None:
        return ""
    lines = [
        "",
        f"Это повторный раунд. Прошлое ревью нашло пункты ниже, после него автор правил код: правки — "
        f"`git diff {short(previous['target'])} {short(scope.target)} -- <файлы>` (и в `{run_dir(previous['id']) / 'fixes.patch'}`). "
        "Проверь правки и что помеченное fixed действительно исправлено; отклонённое не повторяй без новых доводов.",
    ]
    if design:
        lines.append(
            "ОСОБОЕ ВНИМАНИЕ В РАУНДЕ 2: если в раунде 1 была находка `duplication` или `boundary-violation`, "
            "проверь, что дубль реально УДАЛЁН или переведён на владельца, а не пропатчен на месте внутри дубля!"
        )
    findings = read_json(run_dir(previous["id"]) / "findings.json", {}).get("findings", [])
    resolution = previous.get("resolution") or {}
    for finding in findings:
        verdict = resolution.get(finding["id"], {})
        note = f": {verdict['note']}" if verdict.get("note") else ""
        lines.append(
            f"- {finding['id']} [{finding['severity']}] {finding['title']} ({finding['file']}:{finding['line']}) — {verdict.get('status', 'не разобрано')}{note}"
        )
    return "\n".join(lines) + "\n"


def reviewable(paths: list[str]) -> list[str]:
    """The paths worth a reviewer's reading: built bundles, lockfiles and binaries only bury the diff."""
    return [p for p in paths if kind_of(p) not in {"generated", "lock", "asset"}]


def workspace_state(scope: Scope) -> str:
    if scope.mode == "worktree":
        return "весь репозиторий как он сейчас на диске, со всеми незакоммиченными правками, в том числе вне списка"
    if scope.mode == "local":
        return "вся папка как она сейчас на диске"
    return f"весь репозиторий на коммите `{short(scope.target)}`"


def _format_file_list(paths: list[str], total_paths: list[str]) -> str:
    files = "\n".join(f"  - {p}" for p in paths[:400])
    if len(paths) > 400:
        files += f"\n  - … и ещё {len(paths) - 400}"
    if len(total_paths) > len(reviewable(total_paths)):
        files += f"\n  (ещё {len(total_paths) - len(reviewable(total_paths))} сгенерированных, lock- и бинарных файлов не показаны)"
    return files


def build_prompt(
    record: dict[str, Any],
    scope: Scope,
    requirements: str,
    previous: dict[str, Any] | None,
    *,
    chunk_paths: list[str] | None = None,
    chunk_index: int | None = None,
    chunk_total: int | None = None,
    diff_path: Path | None = None,
) -> str:
    all_reviewable = reviewable(scope.paths)
    focus = chunk_paths if chunk_paths is not None else all_reviewable
    chunk_note = ""
    if chunk_paths is not None and chunk_index is not None and chunk_total is not None and chunk_total > 1:
        others = [p for p in all_reviewable if p not in set(chunk_paths)]
        others_preview = ", ".join(others[:20]) + (f" и ещё {len(others) - 20}" if len(others) > 20 else "")
        chunk_note = (
            f"\nЭто чанк {chunk_index} из {chunk_total} крупного диффа: проверяй глубоко именно файлы этого чанка "
            f"(и их стыки со смежными изменёнными файлами: {others_preview}).\n"
        )
    values = {
        "workspace": record["workspace"],
        "workspace_note": f" {record['workspace_note']}" if record.get("workspace_note") else "",
        "workspace_state": workspace_state(scope),
        "repo_root": record["repo"],
        "diff_hint": (
            "отдельные коммиты, каждый смотри через " + ", ".join(f"`git show {short(sha)}`" for sha in scope.picked)
            if scope.picked
            else f"`git diff {short(scope.base)} {short(scope.target)} -- <файлы>`"
        ),
        "stats": f"{record['assessment']['files']} файл(ов), +{record['assessment']['added']} −{record['assessment']['deleted']}",
        "file_count": str(len(scope.paths)),
        "file_list": _format_file_list(focus, scope.paths),
        "chunk_note": chunk_note,
        "diff_path": str(diff_path or (run_dir(record["id"]) / "diff.patch")),
        "requirements": requirements or "(контекста сессии нет)",
        "round_info": round_info(previous, scope, design=False),
    }
    template = (PACKAGE / "prompt.md").read_text()
    for key, value in values.items():
        template = template.replace("{" + key + "}", value)
    return template


def build_design_prompt(
    record: dict[str, Any],
    scope: Scope,
    requirements: str,
    previous: dict[str, Any] | None,
) -> str:
    code_paths = [p for p in reviewable(scope.paths) if kind_of(p) == "code"]
    values = {
        "workspace": record["workspace"],
        "workspace_note": f" {record['workspace_note']}" if record.get("workspace_note") else "",
        "workspace_state": workspace_state(scope),
        "repo_root": record["repo"],
        "diff_hint": (
            "отдельные коммиты, каждый смотри через " + ", ".join(f"`git show {short(sha)}`" for sha in scope.picked)
            if scope.picked
            else f"`git diff {short(scope.base)} {short(scope.target)} -- <файлы>`"
        ),
        "stats": f"{record['assessment']['files']} файл(ов), +{record['assessment']['added']} −{record['assessment']['deleted']}",
        "file_list": _format_file_list(code_paths, scope.paths),
        "diff_path": str(run_dir(record["id"]) / "diff.patch"),
        "requirements": requirements or "(контекста сессии нет)",
        "round_info": round_info(previous, scope, design=True),
    }
    template = (PACKAGE / "design_prompt.md").read_text()
    for key, value in values.items():
        template = template.replace("{" + key + "}", value)
    return template


# Running ---------------------------------------------------------------------------------------------------------


def codex_command(
    record: dict[str, Any],
    config: dict[str, Any],
    result_path: Path,
    *,
    model: str | None = None,
    effort: str | None = None,
    schema_path: Path | None = None,
) -> list[str]:
    chosen_model = model or record["model"]
    chosen_effort = effort or record["effort"]
    command = [
        "codex", "exec",
        "--skip-git-repo-check",
        "-C", record["workspace"],
        "-s", "danger-full-access",
        "-c", 'approval_policy="never"',
        "-m", chosen_model,
        "-c", f'model_reasoning_effort="{chosen_effort}"',
        "--json",
        "--output-schema", str(schema_path or (PACKAGE / "findings.schema.json")),
        "-o", str(result_path),
    ]  # fmt: skip
    if config.get("codex_profile", "isolated") == "isolated":
        command[2:2] = ["--ignore-user-config", "--ignore-rules"]
        window = config["context_windows"].get(chosen_model)
        if window is None:
            window = codex_context_window(chosen_model)
            if chosen_model.endswith("-astra"):
                window = window or 272_000
            elif window is None or window >= 500_000:
                window = config.get("context_window", 750_000)
        command += ["-c", f"model_context_window={int(window)}"]
        for feature in CODEX_DISABLED_FEATURES:
            command += ["--disable", feature]
    else:
        command += ["-c", "notify=[]"]
    return [*command, "-"]


def clean_command(command: str) -> str:
    """`/bin/zsh -lc "rg -n x"` as Codex reports a command, shown as `rg -n x`."""
    match = SHELL_WRAPPER.match(command.strip())
    if not match:
        return command
    if match.group(1) is not None:
        return match.group(1).replace("'\\''", "'")
    return re.sub(r'\\([\\"$`])', r"\1", match.group(2))


class Live:
    """state.json as the run goes: what the band and the pane show while Codex works."""

    def __init__(self, record: dict[str, Any], folder: Path):
        self.path = folder / "state.json"
        self.started = record["started_at"]
        self.state: dict[str, Any] = {
            "status": "running",
            "started_at": self.started,
            "commands": 0,
            "activity": [],
            "current": "Codex читает изменения",
            "usage": None,
            "pid": None,
        }
        self.pids: set[int] = set()
        self.last_write = 0.0
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.write(force=True)
        # Codex may think for minutes without an event; the heartbeat tells a live run from an orphaned one.
        threading.Thread(target=self.beat, daemon=True).start()

    def beat(self) -> None:
        while not self.stopped.wait(HEARTBEAT):
            self.write(force=True)

    def register_pid(self, pid: int) -> None:
        with self.lock:
            self.pids.add(pid)
            if self.state["pid"] is None:
                self.state["pid"] = pid
        self.write(force=True)

    def unregister_pid(self, pid: int) -> None:
        with self.lock:
            self.pids.discard(pid)

    def kill_all(self) -> None:
        with self.lock:
            pids = list(self.pids)
        for pid in pids:
            kill_group(pid)

    def note(self, text: str) -> None:
        text = " ".join(text.split())[:240]
        if text:
            with self.lock:
                self.state["activity"] = (self.state["activity"] + [{"at": time.time(), "text": text}])[-40:]

    def write(self, force: bool = False) -> None:
        with self.lock:
            now = time.time()
            if force or now - self.last_write >= STATE_EVERY:
                self.state["elapsed"] = now - self.started
                self.state["updated"] = now
                write_json(self.path, self.state)
                self.last_write = now

    def event(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        item = event.get("item") or {}
        item_type = item.get("type")
        with self.lock:
            if kind == "thread.started":
                if not self.state.get("thread_id"):
                    self.state["thread_id"] = event.get("thread_id")
            elif kind == "item.started" and item_type == "command_execution":
                command = clean_command(str(item.get("command") or ""))
                self.state["current"] = f"$ {command}"
            elif kind == "item.completed" and item_type == "command_execution":
                self.state["commands"] += 1
                command = clean_command(str(item.get("command") or ""))
                code = item.get("exit_code")
                text = f"$ {command}" + (f"  → exit {code}" if code not in (0, None) else "")
                self.state["activity"] = (self.state["activity"] + [{"at": time.time(), "text": " ".join(text.split())[:240]}])[-40:]
                self.state["current"] = "Codex думает"
            elif kind == "item.completed" and item_type == "agent_message":
                text = str(item.get("text") or "")
                if not text.lstrip().startswith("{"):
                    clipped = " ".join(text.split())[:240]
                    if clipped:
                        self.state["activity"] = (self.state["activity"] + [{"at": time.time(), "text": clipped}])[-40:]
                        self.state["current"] = clipped[:160]
            elif kind == "item.completed" and item_type == "reasoning":
                clipped = " ".join(("💭 " + str(item.get("text") or "")).split())[:240]
                if clipped:
                    self.state["activity"] = (self.state["activity"] + [{"at": time.time(), "text": clipped}])[-40:]
            elif kind == "item.completed" and item_type == "file_change":
                changed = ", ".join(str(c.get("path")) for c in item.get("changes") or [])
                self.state["activity"] = (self.state["activity"] + [{"at": time.time(), "text": f"✎ {changed}"[:240]}])[-40:]
            elif kind == "item.completed" and item_type == "web_search":
                self.state["activity"] = (self.state["activity"] + [{"at": time.time(), "text": f"🔎 {item.get('query') or ''}"[:240]}])[-40:]
            elif kind == "item.completed" and item_type == "error":
                message = str(item.get("message") or "")
                if "unrecognized configuration" not in message:
                    self.state["activity"] = (self.state["activity"] + [{"at": time.time(), "text": f"⚠ {message}"[:240]}])[-40:]
            elif kind == "turn.completed":
                self.state["usage"] = _sum_usage(self.state.get("usage"), event.get("usage"))
            elif kind in {"turn.failed", "error"}:
                error = event.get("error") or {}
                self.state["error"] = str(error.get("message") if isinstance(error, dict) else error or event.get("message") or "")[:600]
        self.write()


def _sum_usage(left: dict[str, Any] | None, right: dict[str, Any] | None) -> dict[str, Any] | None:
    if not right:
        return left
    if not left:
        return dict(right)
    merged = dict(left)
    for key in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens"):
        if key in left or key in right:
            merged[key] = int(left.get(key) or 0) + int(right.get(key) or 0)
    return merged


def run_codex(
    record: dict[str, Any],
    prompt: str,
    config: dict[str, Any],
    live: Live,
    folder: Path,
    *,
    model: str | None = None,
    effort: str | None = None,
    schema_path: Path | None = None,
    tag: str = "",
) -> tuple[int, dict[str, Any] | None, dict[str, Any] | None, str]:
    """`codex exec` over the record's workspace; returns `(exit_code, result_dict, usage, stderr_tail)`."""
    suffix = f"-{tag}" if tag else ""
    result_path = folder / f"result{suffix}.json"
    events_path = folder / f"events{suffix}.jsonl"
    stderr_path = folder / f"stderr{suffix}.log"
    command = codex_command(record, config, result_path, model=model, effort=effort, schema_path=schema_path)
    env = git_env({"CODEX_REVIEW_RUN": record["id"]})
    local_usage: dict[str, Any] | None = None
    with events_path.open("w") as events, stderr_path.open("w") as stderr:
        process = subprocess.Popen(
            command,
            cwd=record["workspace"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        live.register_pid(process.pid)
        timeout = float(config["timeout_min"]) * 60
        timer = threading.Timer(timeout, lambda: (live.state.__setitem__("timed_out", True), kill_group(process.pid)))
        timer.daemon = True
        timer.start()
        try:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(prompt)
            process.stdin.close()
            for line in process.stdout:
                events.write(line)
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("type") == "turn.completed":
                    local_usage = _sum_usage(local_usage, ev.get("usage"))
                live.event(ev)
            code = process.wait()
        finally:
            timer.cancel()
            if process.poll() is None:
                kill_group(process.pid)
                process.wait()
            live.unregister_pid(process.pid)
            process.stdout.close()
            if not process.stdin.closed:
                try:
                    process.stdin.close()
                except BrokenPipeError:
                    pass
    result = read_json(result_path)
    return code, result if isinstance(result, dict) else None, local_usage, tail(stderr_path)


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    # Strip trailing `--- claude: ...` footer line written by ask.sh.
    lines = text.splitlines()
    if lines and lines[-1].startswith("--- claude:"):
        text = "\n".join(lines[:-1]).strip()
    if not text:
        return None
    for candidate in (text, *(m.group(1) for m in FENCED_JSON_RE.finditer(text))):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            return None
    return None


def run_claude_design(
    record: dict[str, Any],
    prompt: str,
    config: dict[str, Any],
    live: Live,
    folder: Path,
    *,
    model_override: str | None = None,
) -> tuple[dict[str, Any] | None, float | None, str]:
    """Run Pass 2 (architecture & cleanliness) on Claude in the isolated clone; returns `(result, cost, error)`."""
    ask_script = claude_ask_path(config)
    if ask_script is None:
        return None, None, "claude-ask not found"
    schema_text = (PACKAGE / "design_findings.schema.json").read_text()
    full_prompt = (
        prompt
        + "\n\nСтрогая JSON-схема ответа (верни ТОЛЬКО валидный JSON-объект без пояснений до или после):\n```json\n"
        + schema_text
        + "\n```\n"
    )
    prompt_file = folder / "design-opus-prompt.md"
    prompt_file.write_text(full_prompt)
    model = model_override or str(config.get("design_opus_model") or "opus")
    effort = str(config.get("design_opus_effort") or "high")
    command = ["bash", str(ask_script), "--cwd", record["workspace"], "--model", model, "--effort", effort, "-f", str(prompt_file)]
    live.note(f"Opus ({model} {effort}) проверяет архитектуру и дубли")
    env = git_env({"CODEX_REVIEW_RUN": record["id"]})
    stderr_path = folder / "design-opus.stderr.log"
    stdout_path = folder / "design-opus.stdout.txt"
    with stderr_path.open("w") as stderr:
        process = subprocess.Popen(
            command,
            cwd=record["workspace"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        live.register_pid(process.pid)
        timeout = min(float(config["timeout_min"]) * 60, 900.0)
        timer = threading.Timer(timeout, lambda: kill_group(process.pid))
        timer.daemon = True
        timer.start()
        try:
            stdout, _ = process.communicate()
            code = process.returncode
        finally:
            timer.cancel()
            live.unregister_pid(process.pid)
    stdout_path.write_text(stdout or "")
    cost = None
    if match := CLAUDE_COST_RE.search(stdout or ""):
        cost = float(match.group(1))
    if code != 0:
        return None, cost, f"opus exit {code}: {tail(stderr_path)}"
    parsed = _extract_json_object(stdout or "")
    if parsed is None or "findings" not in parsed:
        return None, cost, "opus returned non-JSON or missing findings"
    write_json(folder / "result-design-opus.json", parsed)
    return parsed, cost, ""


def kill_group(pid: int) -> None:
    """SIGTERM to Codex and its children, SIGKILL to whatever is left three seconds later."""
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    for _ in range(30):
        time.sleep(0.1)
        try:
            os.killpg(pid, 0)
        except (ProcessLookupError, PermissionError):
            return
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def refresh(record: dict[str, Any]) -> dict[str, Any]:
    """A run whose process died without a word (killed with its session) is failed, not running forever."""
    if record.get("status") != "running":
        return record
    state = read_json(run_dir(record["id"]) / "state.json", {})
    pid = record.get("runner_pid")
    quiet = time.time() - float(state.get("updated") or record["started_at"])
    if (pid and alive(int(pid))) or (not pid and quiet < STALE_AFTER):
        return record
    record.update(status="failed", error="процесс ревью оборвался: его сессию закрыли или его убили", finished_at=time.time())
    save_meta(record)
    state.update(status="failed", current="")
    write_json(run_dir(record["id"]) / "state.json", state)
    drop_workspace(record)
    touch_session(record.get("session_id"))
    return record


# Results: normalization, path validation, merging ----------------------------------------------------------------


def _line_count(path: Path) -> int | None:
    try:
        with path.open("rb") as handle:
            return sum(1 for _ in handle)
    except OSError:
        return None


def normalize(
    result: dict[str, Any],
    *,
    workspace: Path | None = None,
    valid_paths: set[str] | None = None,
    source_pass: str = "bugs",
) -> dict[str, Any]:
    findings = []
    for raw in result.get("findings") or []:
        if not isinstance(raw, dict):
            continue
        file_path = str(raw.get("file") or "").removeprefix("./").removeprefix("/")
        # Validate file path against workspace/diff: drop hallucinated paths in design pass,
        # and flag unverified paths in bug pass without silently swallowing a typo'd P0/P1.
        max_lines: int | None = None
        missing_path = False
        if workspace is not None and file_path:
            disk = workspace / file_path
            if disk.is_file():
                max_lines = _line_count(disk)
            elif valid_paths is not None and file_path not in valid_paths:
                if source_pass == "design":
                    continue
                missing_path = True
        line = int(raw.get("line") or 0)
        end_line = max(int(raw.get("end_line") or 0), line)
        if max_lines is not None and max_lines > 0:
            if line > max_lines:
                line = max_lines
            if end_line > max_lines:
                end_line = max_lines
            end_line = max(end_line, line)

        body = str(raw.get("body") or raw.get("problem") or "").strip()
        if missing_path:
            body = f"[путь не найден в копии] {body}" if body else "[путь не найден в копии]"
        owner_path = str(raw.get("owner_path") or "").strip()
        action = str(raw.get("action") or "").strip()
        if owner_path and owner_path not in body:
            body = f"{body} (владелец: {owner_path})" if body else f"Владелец: {owner_path}"
        if action and source_pass == "design":
            body = f"[{action}] {body}" if body else f"[{action}]"

        finding: dict[str, Any] = {
            "severity": raw.get("severity") if raw.get("severity") in SEVERITY_ORDER else "P2",
            "category": str(raw.get("category") or "other"),
            "title": str(raw.get("title") or ""),
            "file": file_path,
            "line": line,
            "end_line": end_line,
            "body": body,
            "suggestion": str(raw.get("suggestion") or ""),
            "evidence": str(raw.get("evidence") or ""),
            "confidence": max(0.0, min(1.0, float(raw.get("confidence") or 0))),
            "pre_existing": bool(raw.get("pre_existing")),
        }
        if owner_path:
            finding["owner_path"] = owner_path
        if action:
            finding["action"] = action
        if source_pass != "bugs":
            finding["pass"] = source_pass
        findings.append(finding)
    findings.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], -f["confidence"]))
    for number, finding in enumerate(findings, 1):
        finding["id"] = f"F{number}"
    return {
        "verdict": "issues" if any(f["severity"] != "P3" for f in findings) else "clean",
        "summary": str(result.get("summary") or ""),
        "findings": findings,
        "checked": [str(c) for c in result.get("checked") or []][:12],
    }


def _findings_overlap(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a["file"] != b["file"]:
        return False
    if a["title"].strip().lower() == b["title"].strip().lower():
        return True
    same_family = a["category"] == b["category"] or (
        a["category"] in DESIGN_CATEGORIES and b["category"] in DESIGN_CATEGORIES
    )
    if not same_family:
        return False
    return abs(int(a["line"]) - int(b["line"])) <= 5


def merge_reviews(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge and deduplicate findings from parallel Pass 1 chunks and Pass 2 design review."""
    merged: list[tuple[int, dict[str, Any]]] = []
    for part_idx, part in enumerate(parts):
        for finding in part.get("findings") or []:
            duplicate_idx = next(
                (
                    idx
                    for idx, (existing_part, existing) in enumerate(merged)
                    if existing_part != part_idx and _findings_overlap(existing, finding)
                ),
                None,
            )
            if duplicate_idx is None:
                merged.append((part_idx, dict(finding)))
            else:
                _, duplicate = merged[duplicate_idx]
                if (SEVERITY_ORDER[finding["severity"]], -finding["confidence"]) < (
                    SEVERITY_ORDER[duplicate["severity"]],
                    -duplicate["confidence"],
                ):
                    merged[duplicate_idx] = (part_idx, dict(finding))
    findings_list = [f for _, f in merged]
    findings_list.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], -f["confidence"], f["file"], f["line"]))
    for number, finding in enumerate(findings_list, 1):
        finding["id"] = f"F{number}"
    summaries = [str(p.get("summary") or "").strip() for p in parts if str(p.get("summary") or "").strip()]
    checked: list[str] = []
    for part in parts:
        for item in part.get("checked") or []:
            if item not in checked:
                checked.append(item)
    return {
        "verdict": "issues" if any(f["severity"] != "P3" for f in findings_list) else "clean",
        "summary": " ".join(summaries[:4]),
        "findings": findings_list,
        "checked": checked[:16],
    }


def api_cost(usage: dict[str, Any] | None, price: dict[str, float] | None) -> float | None:
    """What the tokens would cost on the API. Codex's input_tokens include the cached and cache-written ones,
    and its output_tokens include reasoning."""
    if not usage or not price:
        return None
    cached = int(usage.get("cached_input_tokens") or 0)
    written = int(usage.get("cache_write_input_tokens") or 0)
    fresh = max(0, int(usage.get("input_tokens") or 0) - cached - written)
    output = int(usage.get("output_tokens") or 0)
    total = (
        fresh * price["input"]
        + cached * price["cached_input"]
        + written * price.get("cache_write", price["input"])
        + output * price["output"]
    )
    return total / 1_000_000


def money(usd: float | None) -> str:
    if usd is None:
        return "цена модели неизвестна"
    return "<$0.01" if usd < 0.01 else f"${usd:.2f}"


def counts(findings: list[dict[str, Any]]) -> dict[str, int]:
    tally = {key: 0 for key in SEVERITY_ORDER}
    for finding in findings:
        tally[finding["severity"]] += 1
    return tally


def location(finding: dict[str, Any]) -> str:
    lines = f"{finding['line']}" if finding["end_line"] == finding["line"] else f"{finding['line']}-{finding['end_line']}"
    return f"{finding['file']}:{lines}" if finding["line"] else finding["file"]


def report(record: dict[str, Any], review: dict[str, Any]) -> str:
    """What Claude/Antigravity reads when the background run ends."""
    extras = []
    if record.get("chunks", 1) > 1:
        extras.append(f"{record['chunks']} чанков")
    if record.get("design_model"):
        extras.append(f"чистота: {record['design_model']}")
    extra_str = f" · {' · '.join(extras)}" if extras else ""
    head = (
        f"Codex-ревью {record['id']} (раунд {record['round']}) · {record['model']} {record['effort']}{extra_str} · "
        f"{fmt_duration(record['finished_at'] - record['started_at'])} · ≈ {money(record.get('cost_usd'))} по API · "
        f"{record['assessment']['summary']}"
    )
    lines = [head, f"Итог: {review['summary']}", ""]
    if not review["findings"]:
        lines.append("Замечаний нет.")
    for finding in review["findings"]:
        flag = " (было до правки)" if finding["pre_existing"] else ""
        pass_tag = f"/{finding['pass']}" if finding.get("pass") else ""
        lines.append(
            f"{finding['id']} [{finding['severity']} {finding['category']}{pass_tag} {finding['confidence']:.2f}] {location(finding)} — {finding['title']}{flag}"
        )
        lines.append(f"   Проблема: {finding['body']}")
        lines.append(f"   Исправление: {finding['suggestion']}")
        if finding["evidence"]:
            lines.append(f"   Подтверждение: {finding['evidence']}")
    if review["checked"]:
        lines += ["", "Проверено и в порядке:"] + [f"  · {item}" for item in review["checked"]]
    lines.append("")
    if review["findings"]:
        ids = " ".join(f"{f['id']}=fixed" for f in review["findings"])
        lines.append("Дальше по скиллу codex-review: проверь каждую находку по коду (это гипотезы, не факты) и запиши разбор:")
        lines.append(f'  codex-review resolve {ids}   # dismissed:"почему" / deferred:"почему" / declined:"что сказал пользователь"')
    else:
        lines.append("Разбирать нечего: ревью закрыто.")
    return "\n".join(lines)


def execute(
    repo: Repo,
    scope: Scope,
    assessment: Assessment,
    requirements: str,
    config: dict[str, Any],
    *,
    session_id: str | None,
    transcript: str | None,
    model: str,
    effort: str,
    previous: dict[str, Any] | None = None,
    keep_workspace: bool = False,
    track: bool = True,
    run_id: str | None = None,
    workspace_note: str = "",
    pass_mode: str = "both",
    allow_chunking: bool = True,
    planned_chunks: list[list[str]] | None = None,
    design_model_override: str | None = None,
    deep: bool = False,
    auto_deep: bool = False,
) -> tuple[dict[str, Any], str]:
    """Runs one review (bugs pass with optional parallel chunking + optional design pass) and writes a receipt."""
    prune(float(config["keep_days"]))
    run_id = run_id or new_id()
    folder = run_dir(run_id)
    folder.mkdir(parents=True, exist_ok=True)
    run_bugs = pass_mode in ("both", "bugs")
    run_design, use_opus, design_reason = should_run_design(
        repo, scope, assessment, config, pass_mode=pass_mode, previous=previous
    )
    design_model = str(config.get("design_model") or resolve_codex_family("sol")[0])
    requested_model = design_model_override or design_model
    opus_model = str(config.get("design_opus_model") or "opus")
    if requested_model == "opus" or requested_model.startswith("claude"):
        opus_model = requested_model
        if design_model == "opus" or design_model.startswith("claude"):
            design_model = resolve_codex_family("sol")[0]
        use_opus = True
    elif design_model_override:
        design_model = design_model_override
        use_opus = False
    chunks = (
        planned_chunks
        if planned_chunks is not None
        else (plan_chunks(repo, scope, config, allow_chunking=allow_chunking, is_round_two=previous is not None) if run_bugs else [])
    )
    passes = [*(["bugs"] if run_bugs else []), *(["design"] if run_design else [])]
    planned_design_model = None
    if run_design:
        planned_design_model = opus_model if use_opus else design_model

    record: dict[str, Any] = {
        "id": run_id,
        # Outside git the reviewed folder is the user's, the repository only Codex's copy of it.
        "repo": repo.main_root if scope.mode == "local" else repo.root,
        "main_root": repo.main_root,
        "git_dir": repo.git_dir,
        "session_id": session_id,
        "transcript": transcript,
        "base": scope.base,
        "target": scope.target,
        "paths": scope.paths,
        "mode": scope.mode,
        "round": (previous["round"] + 1) if previous else 1,
        "previous": previous["id"] if previous else None,
        "model": model,
        "effort": effort,
        "deep": deep,
        "auto_deep": auto_deep,
        "passes": passes,
        "chunks": max(1, len(chunks)),
        "design_model": planned_design_model,
        "design_reason": design_reason,
        "assessment": {**assessment.to_dict(), "summary": assessment.summary()},
        "workspace": str(folder / "workspace"),
        "started_at": time.time(),
        "status": "running",
        "runner_pid": os.getpid(),
        "workspace_note": workspace_note,
    }
    save_meta(record)
    if track:
        add_to_index(repo, run_id)
    if session_id:
        link_session(session_id, run_id)
    else:
        link_detached(run_id)
    live = Live(record, folder)

    def interrupt(signum: int, _frame: Any) -> None:
        live.state["cancelled"] = True
        live.kill_all()
        raise Cancelled(signal.Signals(signum).name)

    handlers = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        rev_paths = reviewable(scope.paths)
        if scope.picked:
            shown = [scopes.git(repo.root, "show", "--no-color", "--stat", "-p", sha, "--", *rev_paths) for sha in scope.picked]
            (folder / "diff.patch").write_text("\n".join(shown))
        else:
            (folder / "diff.patch").write_text(scopes.diff(repo, scope.base, scope.target, rev_paths, "--stat", "-p"))
        if previous:
            fixes = scopes.diff(repo, previous["target"], scope.target, scope.paths)
            (run_dir(previous["id"]) / "fixes.patch").write_text(fixes)
        (folder / "requirements.md").write_text(requirements)
        live.state["current"] = "готовлю изолированную копию"
        live.write(force=True)
        workspace_path = Path(record["workspace"])
        if not workspace_path.exists():
            make_workspace(repo, scope.target, workspace_path)

        # Build prompts for Pass 1 (single or chunked) and Pass 2 (design).
        valid_paths = set(scope.paths)
        bug_jobs: list[tuple[str, str]] = []
        if run_bugs:
            if len(chunks) <= 1:
                prompt = build_prompt(record, scope, requirements, previous)
                (folder / "prompt.md").write_text(prompt)
                bug_jobs.append(("", prompt))
            else:
                for idx, chunk_paths in enumerate(chunks, 1):
                    chunk_diff = folder / f"diff-chunk{idx}.patch"
                    chunk_diff.write_text(scopes.diff(repo, scope.base, scope.target, chunk_paths, "--stat", "-p"))
                    chunk_prompt = build_prompt(
                        record, scope, requirements, previous,
                        chunk_paths=chunk_paths, chunk_index=idx, chunk_total=len(chunks), diff_path=chunk_diff,
                    )
                    (folder / f"prompt-chunk{idx}.md").write_text(chunk_prompt)
                    if idx == 1:
                        (folder / "prompt.md").write_text(chunk_prompt)
                    bug_jobs.append((f"chunk{idx}", chunk_prompt))

        design_prompt = ""
        if run_design:
            design_prompt = build_design_prompt(record, scope, requirements, previous)
            (folder / "design-prompt.md").write_text(design_prompt)
            if not run_bugs:
                (folder / "prompt.md").write_text(design_prompt)

        live.state["current"] = (
            f"Codex проверяет ({len(bug_jobs)} чанк(ов)" + (" + проход чистоты)" if run_design else ")")
        )
        live.write(force=True)

        total_cost = 0.0
        has_cost = False
        normalized_parts: list[dict[str, Any]] = []
        bug_errors: list[str] = []

        def run_bug_job(tag: str, prompt_text: str) -> tuple[str, int, dict[str, Any] | None, float | None, str]:
            code, res, usage, err = run_codex(record, prompt_text, config, live, folder, tag=tag)
            cost = api_cost(usage, model_price(config, model))
            return tag, code, res, cost, err

        def run_design_job() -> tuple[dict[str, Any] | None, float | None, str, str]:
            if use_opus:
                res, cost, err = run_claude_design(record, design_prompt, config, live, folder, model_override=opus_model)
                if res is not None:
                    return res, cost, opus_model, ""
                live.note(f"Claude недоступен ({err[:80]}), проход чистоты идёт на Codex")
            d_effort = str(config.get("design_effort") or "high")
            code, res, usage, err = run_codex(
                record,
                design_prompt,
                config,
                live,
                folder,
                model=design_model,
                effort=d_effort,
                schema_path=PACKAGE / "design_findings.schema.json",
                tag="design",
            )
            cost = api_cost(usage, model_price(config, design_model))
            if code != 0 or res is None:
                return None, cost, design_model, f"codex design exit {code}: {err}"
            return res, cost, design_model, ""

        max_workers = max(1, len(bug_jobs) + (1 if run_design else 0))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            bug_futures = [pool.submit(run_bug_job, tag, p_text) for tag, p_text in bug_jobs]
            design_future = pool.submit(run_design_job) if run_design else None

            for future in as_completed(bug_futures):
                tag, code, res, cost, err = future.result()
                if cost is not None:
                    total_cost += cost
                    has_cost = True
                if code != 0 or res is None:
                    detail = live.state.get("error") or err
                    bug_errors.append(f"{tag or 'bugs'}: codex exec завершился с кодом {code}: {detail}")
                else:
                    normalized_parts.append(normalize(res, workspace=workspace_path, valid_paths=valid_paths, source_pass="bugs"))

            if design_future is not None:
                d_res, d_cost, actual_d_model, d_err = design_future.result()
                record["design_model"] = actual_d_model
                if d_cost is not None:
                    total_cost += d_cost
                    has_cost = True
                if d_res is not None:
                    normalized_parts.append(normalize(d_res, workspace=workspace_path, valid_paths=valid_paths, source_pass="design"))
                elif not run_bugs:
                    bug_errors.append(d_err or "design pass failed")
                else:
                    live.note(f"⚠ проход чистоты пропущен: {d_err[:120]}")

        record["usage"] = live.state.get("usage")
        record["cost_usd"] = round(total_cost, 6) if has_cost else api_cost(record["usage"], model_price(config, record["model"]))
        record["thread_id"] = live.state.get("thread_id")
        if live.state.get("cancelled"):
            raise ReviewError("ревью остановлено", 1)
        if live.state.get("timed_out"):
            raise ReviewError(f"Codex не уложился в {config['timeout_min']} мин", 1)
        if bug_errors:
            raise ReviewError("; ".join(bug_errors), 1)

        review_data = merge_reviews(normalized_parts) if len(normalized_parts) > 1 else normalized_parts[0]
        write_json(folder / "findings.json", review_data)
        record.update(
            status="done",
            verdict=review_data["verdict"],
            counts=counts(review_data["findings"]),
            finished_at=time.time(),
        )
        if not review_data["findings"]:
            record.update(resolution={}, resolved_at=record["finished_at"])
        if track and scope.mode != "local":
            write_receipt(repo, record, review_data["findings"])
        text = report(record, review_data)
        (folder / "report.md").write_text(text)
        return record, text
    except Cancelled as exc:
        record.update(status="cancelled", error=f"ревью остановлено ({exc})", finished_at=time.time())
        raise ReviewError(record["error"], 1) from None
    except ReviewError as exc:
        record.update(status="cancelled" if live.state.get("cancelled") else "failed", error=str(exc), finished_at=time.time())
        raise
    except Exception as exc:
        record.update(status="failed", error=f"{type(exc).__name__}: {exc}", finished_at=time.time())
        log(f"run {run_id} crashed:\n{traceback.format_exc()}")
        raise ReviewError(f"ревью упало: {exc}", 1) from exc
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
        record.pop("runner_pid", None)
        save_meta(record)
        live.stopped.set()
        live.state["status"] = record["status"]
        live.state["current"] = ""
        live.write(force=True)
        touch_session(session_id)
        history({"event": "run", "id": run_id, "repo": repo.main_root, "status": record["status"], "round": record["round"],
                 "counts": record.get("counts"), "seconds": round(record["finished_at"] - record["started_at"]),
                 "usage": record.get("usage"), "cost_usd": record.get("cost_usd"), "lines": assessment.lines,
                 "passes": record.get("passes"), "chunks": record.get("chunks"), "deep": record.get("deep"),
                 "design_model": record.get("design_model"), "error": record.get("error")})  # fmt: skip
        # A finished review keeps its clone for `codex-review ask` until the findings are resolved.
        if not keep_workspace and (record["status"] != "done" or record.get("resolved_at")):
            shutil.rmtree(record["workspace"], ignore_errors=True)


def tail(path: Path, limit: int = 600) -> str:
    try:
        text = path.read_text(errors="replace").strip()
    except FileNotFoundError:
        return ""
    return text[-limit:]


def drop_workspace(record: dict[str, Any]) -> None:
    shutil.rmtree(record["workspace"], ignore_errors=True)
