"""codex-review: Review changes with Codex Terra and check for duplication with Codex Sol."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import bench, local, transcript
from . import review as reviews
from . import scope as scopes
from .classify import assess, assess_scope
from .common import (
    CODEX_DISABLED_FEATURES,
    EFFORTS,
    ReviewError,
    fmt_duration,
    load_config,
    model_price,
    read_json,
)

STATUSES = {"fixed", "dismissed", "deferred", "declined"}


def session_context(args: argparse.Namespace) -> tuple[str | None, str | None, transcript.Session]:
    session_id, found = transcript.active_session()
    path = Path(args.transcript) if args.transcript else found
    session = transcript.read(path)
    return session_id, str(path) if path else None, session


def session_paths(repo: scopes.Repo, session: transcript.Session) -> set[str]:
    found = set()
    for path in session.written:
        rel = scopes.relative(repo, path)
        if rel:
            found.add(rel)
    return found


def history_range(args: argparse.Namespace) -> tuple[str, str] | None:
    """(base, target) of a review of a run of existing commits: --last N or --range A..B."""
    if args.last:
        return f"HEAD~{args.last}", "HEAD"
    if args.range:
        if ".." not in args.range or "..." in args.range:
            raise ReviewError("--range ждёт A..B", 2)
        base, target = args.range.split("..", 1)
        return base, target or "HEAD"
    return None


def reviews_history(args: argparse.Namespace) -> bool:
    """Existing commits the user pointed at, not this session's own work."""
    return bool(args.last or args.range or args.commit or args.commits)


def pick_model(args: argparse.Namespace, config: dict[str, Any], *, deep: bool | None = None) -> tuple[str, str]:
    """The normal review's model and effort, or with --deep/auto_deep the thorough one's; --model and --effort win."""
    use_deep = args.deep if deep is None else deep
    prefix = "deep_" if use_deep else ""
    return args.model or config[prefix + "model"], args.effort or config[prefix + "effort"]


def usual_minutes(deep: bool) -> str:
    return "8–15" if deep else "2–5"


def build_scope(args: argparse.Namespace, repo: scopes.Repo, session: transcript.Session) -> scopes.Scope:
    if args.commit:
        return scopes.picked_scope(repo, args.commit)
    span = history_range(args)
    if span:
        try:
            target = scopes.git(repo.root, "rev-parse", "--verify", f"{span[1]}^{{commit}}").strip()
        except scopes.GitError:
            raise ReviewError(f"нет такой ревизии: {span[0]} или {span[1]}", 2) from None
        try:
            base = scopes.git(repo.root, "rev-parse", "--verify", f"{span[0]}^{{commit}}").strip()
        except scopes.GitError:
            count = int(scopes.git(repo.root, "rev-list", "--count", target).strip() or "0")
            if args.last and 0 < count <= args.last:
                base = scopes.EMPTY_TREE
            else:
                raise ReviewError(f"нет такой ревизии: {span[0]} или {span[1]}", 2) from None
        paths = scopes.split_z(scopes.git(repo.root, "diff", "--name-only", "-z", "--no-renames", base, target))
        return scopes.Scope(base, span[0], target, sorted(paths), "commits")
    if args.commits:
        found = scopes.commits_scope(repo, args.commits)
        if found is None:
            raise ReviewError(f"в {args.commits} нет коммитов, которых ещё нет на remote", 2)
        return found
    paths = None
    if args.files:
        base_dir = str(Path(args.dir).expanduser().resolve()) if getattr(args, "dir", None) else os.getcwd()
        paths = []
        for raw_file in args.files:
            rel = scopes.relative(repo, raw_file, base_dir)
            if not rel:
                raise ReviewError(f"файл вне репозитория: {raw_file}", 2)
            paths.append(rel)
    return scopes.worktree_scope(repo, paths, branch=args.branch, session_files=session_paths(repo, session), base=args.base)


def here(args: argparse.Namespace) -> tuple[Path, scopes.Repo | None]:
    """The folder a command works on and its git repository, None for a plain folder."""
    cwd = Path.cwd()
    files = [Path(f).expanduser().resolve() for f in getattr(args, "files", None) or []]
    if getattr(args, "dir", None):
        folder = Path(args.dir).expanduser().resolve()
    elif files:
        if local.inside_git(cwd):
            repo = scopes.open_repo(str(cwd))
            if all(f.is_relative_to(Path(repo.root).resolve()) for f in files):
                return Path(repo.root), repo
        folder = Path(os.path.commonpath([str(f) for f in files]))
        folder = folder if folder.is_dir() else folder.parent
    else:
        folder = cwd
    if not folder.is_dir():
        raise ReviewError(f"нет такой папки: {folder}", 2)
    if local.inside_git(folder):
        repo = scopes.open_repo(str(folder))
        return Path(repo.root), repo
    return folder, None


def latest_run(root: Path, repo: scopes.Repo | None, run_id: str | None = None) -> dict[str, Any]:
    """The run a command means: this session's latest here, else its latest anywhere, else this checkout's."""
    if run_id:
        return reviews.refresh(reviews.meta(run_id))
    session_id, _ = transcript.active_session()
    if session_id:
        mine = reviews.session_runs(session_id)
        runs = [r for r in mine if r.get("repo") == str(root)] or mine or (reviews.worktree_runs(repo) if repo else [])
    else:
        detached = reviews.detached_runs()
        runs = [r for r in detached if r.get("repo") == str(root)] or (reviews.worktree_runs(repo) if repo else []) or detached
    if not runs:
        raise ReviewError("здесь ещё не было Codex-ревью", 2)
    return runs[-1]


def local_files(args: argparse.Namespace, root: Path) -> list[str] | None:
    """--files relative to a plain folder, None for the files this session edited there."""
    if reviews_history(args) or args.commits or args.base or args.branch:
        raise ReviewError(f"{root} не в git: тут ревьюятся только файлы, без коммитов и веток", 2)
    if not args.files:
        return None
    try:
        return [str(Path(f).expanduser().resolve().relative_to(root)) for f in args.files]
    except ValueError:
        raise ReviewError(f"--files должны лежать в {root}", 2) from None


def cmd_run_local(args: argparse.Namespace, root: Path) -> int:
    """A plain folder: the session's edits there, or --files, against their checkpoints from before the session."""
    config = load_config(str(root))
    session_id, transcript_path, session = session_context(args)
    run_id = reviews.new_id()
    try:
        repo, scope, note = local.prepare(root, local_files(args, root), session, reviews.run_dir(run_id) / "workspace")
    except BaseException:
        shutil.rmtree(reviews.run_dir(run_id), ignore_errors=True)
        raise
    if not scope.paths:
        shutil.rmtree(reviews.run_dir(run_id), ignore_errors=True)
        print("Нечего ревьюить: файлы не отличаются от версий до правок сессии.")
        return 0
    assessment = assess_scope(repo, scope, config)
    requirements = "" if args.no_context else transcript.requirements_markdown(session)
    if args.context_file:
        requirements = (requirements + "\n\n" + Path(args.context_file).read_text()).strip()
    model, effort = pick_model(args, config, deep=args.deep)
    kind = "папка вне git, глубокое" if args.deep else "папка вне git"
    print(
        f"Codex-ревью {run_id} запущено ({kind}): {model} {effort}, {assessment.summary()}. Обычно {usual_minutes(args.deep)} мин; прогресс: codex-review status",
        flush=True,
    )
    _, text = reviews.execute(
        repo, scope, assessment, requirements, config,
        session_id=session_id, transcript=transcript_path, model=model, effort=effort,
        keep_workspace=args.keep, track=False, run_id=run_id, workspace_note=note,
        pass_mode=args.review_pass, allow_chunking=not args.no_chunk,
        design_model_override=args.design_model, deep=args.deep,
    )  # fmt: skip
    print(text)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    root, repo = here(args)
    if repo is None:
        return cmd_run_local(args, root)
    config = load_config(repo.main_root)
    session_id, transcript_path, session = session_context(args)
    scope = build_scope(args, repo, session)
    if not scope.paths:
        print("Нечего ревьюить: изменений относительно базы нет.")
        return 0
    runs = reviews.worktree_runs(repo)
    if any(r.get("status") == "running" and r.get("base") == scope.base for r in runs):
        raise ReviewError("ревью этих изменений уже идёт: дождись его (codex-review status)", 2)
    previous = None
    history = reviews_history(args)
    if not args.fresh and not history:
        same = [
            r for r in runs if r.get("status") == "done" and r.get("base") == scope.base and set(r.get("paths") or []) & set(scope.paths)
        ]
        if same:
            previous = same[-1]
            if not previous.get("resolved_at"):
                raise ReviewError(f"находки ревью {previous['id']} не разобраны: сначала codex-review resolve … (или --fresh)", 2)
    assessment = assess_scope(repo, scope, config)
    if history:
        # Commits made elsewhere: this session's messages are not their requirements, their subjects orient.
        listed = ["--no-walk", *scope.picked] if scope.picked else [f"{scope.base}..{scope.target}"]
        log = scopes.git(repo.root, "log", "--format=- %h %s", *listed)
        requirements = f"(это ревью готовых коммитов, а не работы текущей сессии)\nКоммиты:\n{log.strip()}"
    else:
        requirements = "" if args.no_context else transcript.requirements_markdown(session)
    if args.context_file:
        requirements = (requirements + "\n\n" + Path(args.context_file).read_text()).strip()
    run_id = reviews.new_id()
    run_bugs = args.review_pass in ("both", "bugs")
    planned_chunks = (
        reviews.plan_chunks(
            repo, scope, config, allow_chunking=not args.no_chunk, is_round_two=previous is not None
        )
        if run_bugs
        else []
    )
    auto_deep = False
    auto_deep_reason = ""
    use_deep = bool(args.deep)
    if not use_deep and not args.no_deep and not args.model and not args.effort:
        auto_deep, auto_deep_reason = reviews.should_auto_deep(
            assessment, config, is_round_two=previous is not None, chunk_count=max(1, len(planned_chunks))
        )
        use_deep = auto_deep
    model, effort = pick_model(args, config, deep=use_deep)
    kind = f"раунд {previous['round'] + 1}, перепроверка правок" if previous else "раунд 1"
    if use_deep:
        kind += f", авто-глубокое ({auto_deep_reason})" if auto_deep else ", глубокое"
    print(
        f"Codex-ревью {run_id} запущено ({kind}): {model} {effort}, {assessment.summary()}. Обычно {usual_minutes(use_deep)} мин; прогресс: codex-review status",
        flush=True,
    )
    _, text = reviews.execute(
        repo, scope, assessment, requirements, config,
        session_id=session_id, transcript=transcript_path, model=model, effort=effort,
        previous=previous, keep_workspace=args.keep, track=not history, run_id=run_id,
        pass_mode=args.review_pass, allow_chunking=not args.no_chunk, planned_chunks=planned_chunks,
        design_model_override=args.design_model, deep=use_deep, auto_deep=auto_deep,
    )  # fmt: skip
    print(text)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    record = latest_run(*here(args), args.run)
    state = read_json(reviews.run_dir(record["id"]) / "state.json", {})
    if args.json:
        print(json.dumps({"meta": record, "state": state}, ensure_ascii=False, indent=1))
        return 0
    status = record.get("status")
    if status == "running":
        elapsed = time.time() - record["started_at"]
        print(f"{record['id']}: идёт {fmt_duration(elapsed)}, команд {state.get('commands', 0)}; сейчас: {state.get('current') or '—'}")
        for item in state.get("activity", [])[-5:]:
            print(f"  {item['text']}")
    elif status == "done":
        tally = ", ".join(f"{k}:{v}" for k, v in (record.get("counts") or {}).items() if v) or "замечаний нет"
        resolved = "разобрано" if record.get("resolved_at") else "НЕ разобрано (codex-review show, затем resolve)"
        print(f"{record['id']}: готово за {fmt_duration(record['finished_at'] - record['started_at'])}, {tally}; {resolved}")
    else:
        print(f"{record['id']}: {status}: {record.get('error', '')}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    record = latest_run(*here(args), args.run)
    path = reviews.run_dir(record["id"]) / "report.md"
    if not path.exists():
        raise ReviewError(f"у ревью {record['id']} нет отчёта: статус {record.get('status')}", 2)
    print(path.read_text())
    if record.get("resolution"):
        print("\nРазбор:")
        for fid, verdict in record["resolution"].items():
            print(f"  {fid}: {verdict['status']}" + (f" — {verdict['note']}" if verdict.get("note") else ""))
    return 0


def parse_verdicts(items: list[str]) -> dict[str, dict[str, str]]:
    verdicts = {}
    for item in items:
        if "=" not in item:
            raise ReviewError(f'«{item}»: нужно F1=fixed или F2=dismissed:"почему"', 2)
        fid, rest = item.split("=", 1)
        status, _, note = rest.partition(":")
        status = status.strip().lower()
        if status not in STATUSES:
            raise ReviewError(f"«{item}»: статус один из {', '.join(sorted(STATUSES))}", 2)
        if status != "fixed" and len(note.strip()) < 3:
            raise ReviewError(f"«{item}»: для {status} нужна причина после двоеточия", 2)
        verdicts[fid.strip().upper()] = {"status": status, "note": note.strip()}
    return verdicts


def cmd_resolve(args: argparse.Namespace) -> int:
    root, repo = here(args)
    record = latest_run(root, repo, args.run)
    config = load_config(record.get("main_root"))
    if record.get("status") != "done":
        raise ReviewError(f"ревью {record['id']} в статусе {record.get('status')}: разбирать нечего", 2)
    findings = read_json(reviews.run_dir(record["id"]) / "findings.json", {}).get("findings", [])
    verdicts = parse_verdicts(args.verdicts)
    known = {f["id"] for f in findings}
    unknown = sorted(set(verdicts) - known)
    if unknown:
        raise ReviewError(f"нет таких находок: {', '.join(unknown)}", 2)
    missing = [fid for fid in sorted(known, key=lambda x: int(x[1:])) if fid not in verdicts]
    if missing:
        raise ReviewError(f"не разобраны: {', '.join(missing)}", 2)
    record.update(resolution=verdicts, resolved_at=time.time())
    reviews.save_meta(record)
    same_repo = repo is not None and record.get("main_root") == repo.main_root
    if same_repo and record.get("mode") != "local":
        reviews.write_receipt(repo, record, findings)
    reviews.drop_workspace(record)
    reviews.touch_session(record.get("session_id"))
    tally: dict[str, int] = {}
    for verdict in verdicts.values():
        tally[verdict["status"]] = tally.get(verdict["status"], 0) + 1
    reviews.history({"event": "resolve", "id": record["id"], "repo": record.get("main_root"), "tally": tally})
    print("Разбор записан: " + ", ".join(f"{k} {v}" for k, v in tally.items()) + ".")
    if record.get("mode") == "worktree" and same_repo:
        current = scopes.snapshot(repo, record["paths"])
        delta = assess(repo, record["target"], current, record["paths"], config, delta=True)
        if delta.needs_review and int(record.get("round") or 1) < int(config["max_rounds"]):
            print(f"Правки после ревью заметные ({delta.summary()}): стоит второй раунд — `codex-review run` в фоне.")
    return 0


def cmd_ask(args: argparse.Namespace) -> int:
    record = latest_run(*here(args), args.run)
    config = load_config(record.get("main_root"))
    if not record.get("thread_id") or not Path(record["workspace"]).exists():
        raise ReviewError("переспросить нельзя: сессия Codex этого ревью уже закрыта", 2)
    question = " ".join(args.question)
    answer = reviews.run_dir(record["id"]) / f"answer-{int(time.time())}.txt"
    command = [
        "codex", "exec", "resume", "--skip-git-repo-check",
        "-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
        "-c", "mcp_servers={}", "-m", record["model"],
        "-c", f'model_reasoning_effort="{record["effort"]}"', "--json", "-o", str(answer),
    ]
    if config.get("codex_profile", "isolated") == "isolated":
        command.append("--ignore-user-config")
    for feature in CODEX_DISABLED_FEATURES:
        command.extend(("--disable", feature))
    prompt = (
        "The author of the change answers your review below. Re-check against the code (run things if needed) and reply in "
        "Russian, briefly: do you keep, revise or withdraw the finding, and why. Stay in the review workspace; do not "
        "edit, commit, push, merge, deploy, invoke agents or switch models or accounts. Plain text, no JSON.\n\n" + question
    )
    proc = subprocess.run(
        [*command, record["thread_id"], prompt], cwd=record["workspace"],
        env={**os.environ, "AGENT_ORCHESTRATION_WORKER": "1"}, stdin=subprocess.DEVNULL, capture_output=True, text=True,
    )
    if proc.returncode != 0 or not answer.exists():
        raise ReviewError(f"codex exec resume: {proc.stderr.strip()[-500:]}", 1)
    # The follow-up is part of the review's Codex session, so its cost joins the review's.
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "turn.completed":
            cost = reviews.api_cost(event.get("usage"), model_price(config, record["model"]))
            if cost is not None:
                record["cost_usd"] = (record.get("cost_usd") or 0.0) + cost
                reviews.save_meta(record)
                reviews.touch_session(record.get("session_id"))
    print(answer.read_text().strip())
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    record = latest_run(*here(args), args.run)
    if record.get("status") != "running" or not record.get("runner_pid"):
        raise ReviewError(f"ревью {record['id']} не идёт", 2)
    # The runner stops Codex itself on SIGTERM and records the run as cancelled.
    os.kill(int(record["runner_pid"]), signal.SIGTERM)
    deadline = time.time() + 15
    while time.time() < deadline and reviews.refresh(reviews.meta(record["id"])).get("status") == "running":
        time.sleep(0.3)
    print(f"Ревью {record['id']} остановлено.")
    return 0


def cmd_wait(args: argparse.Namespace) -> int:
    """Blocks until the latest review ends, at most --timeout seconds: for runs nothing wakes after the turn ends."""
    root, repo = here(args)
    deadline = time.time() + args.timeout
    while True:
        record = latest_run(root, repo, args.run)
        if record.get("status") == "done":
            print((reviews.run_dir(record["id"]) / "report.md").read_text())
            return 0
        if record.get("status") != "running":
            print(f"Ревью {record['id']}: {record.get('status')}: {record.get('error', '')}")
            return 1
        if time.time() >= deadline:
            state = read_json(reviews.run_dir(record["id"]) / "state.json", {})
            print(
                f"Ревью {record['id']} ещё идёт ({fmt_duration(time.time() - record['started_at'])}, команд {state.get('commands', 0)}). Повтори codex-review wait."
            )
            return 3
        time.sleep(2)


def cmd_check(args: argparse.Namespace) -> int:
    root, repo = here(args)
    _, _, session = session_context(args)
    with tempfile.TemporaryDirectory(prefix="codex-review-check-") as tmp:
        if repo is None:
            config = load_config(str(root))
            repo, scope, _ = local.prepare(root, local_files(args, root), session, Path(tmp) / "copy")
        else:
            config = load_config(repo.main_root)
            scope = build_scope(args, repo, session)
        assessment = assess_scope(repo, scope, config)
    print(json.dumps({"base": scope.base_label, "paths": scope.paths, **assessment.to_dict()}, ensure_ascii=False, indent=1))
    return 0


def cmd_bench_run(args: argparse.Namespace) -> int:
    configs = bench.parse_configs(args.configs)
    task_ids = bench.tasks(args.tasks, args.pick)
    print(f"Бенч: {len(configs)} конфиг(ов) × {len(task_ids)} задач, уже готовые прогоны пропускаются", flush=True)
    packets = bench.run(configs, task_ids, args.workers)
    print(f"Оценить вслепую по {bench.BRIEF}, по субагенту на пакет:" if packets else "Новых находок для оценки нет.")
    for path in packets:
        print(f"  {path}")
    return 0


def cmd_bench_score(args: argparse.Namespace) -> int:
    print(bench.report())
    print(f"Подробно: {bench.BENCH / 'results.json'}")
    return 0


def add_scope_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--files", nargs="+", help="what to review; by default every change against the base plus files this session wrote")
    parser.add_argument("--dir", help="the folder to review, git or not (default: the current one, or the one --files share)")
    parser.add_argument("--branch", help="the branch the change lands on (base = merge base with origin/<branch>)")
    parser.add_argument("--base", help="an explicit base revision")
    parser.add_argument("--commits", metavar="REF", help="review the commits of REF that no remote has yet")
    parser.add_argument("--last", type=int, metavar="N", help="review the last N commits of HEAD")
    parser.add_argument("--range", metavar="A..B", help="review the commits between A and B")
    parser.add_argument("--commit", nargs="+", metavar="REV", help="review these commits, each as its own diff")
    parser.add_argument("--transcript", help="the Claude Code session transcript (default: this session's)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="codex-review", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a review and print its findings when it ends (start it in the background)")
    add_scope_options(run)
    run.add_argument("--deep", action="store_true", help="the thorough review: deep_model and deep_effort")
    run.add_argument("--no-deep", action="store_true", help="keep the standard model/effort even on large or risky diffs")
    run.add_argument("--pass", dest="review_pass", choices=("both", "bugs", "design"), default="both", help="which review passes to run (default: both)")
    run.add_argument("--design-model", help="override the Pass 2 (design/cleanliness) model (accepts the opus alias or a model ID)")
    run.add_argument("--no-chunk", action="store_true", help="do not split large diffs into parallel subsystem chunks")
    run.add_argument("--model")
    run.add_argument("--effort", choices=EFFORTS)
    run.add_argument("--fresh", action="store_true", help="a first round, ignoring earlier reviews of this change")
    run.add_argument("--no-context", action="store_true", help="leave the user's messages out of the prompt")
    run.add_argument("--context-file", help="extra requirements appended to the user's messages")
    run.add_argument("--keep", action="store_true", help="keep the clone Codex worked in")
    run.set_defaults(func=cmd_run)

    for name, func, text in (("status", cmd_status, "progress of the latest review"), ("show", cmd_show, "the latest review's findings")):
        command = sub.add_parser(name, help=text)
        command.add_argument("--run")
        if name == "status":
            command.add_argument("--json", action="store_true")
        command.set_defaults(func=func)

    resolve = sub.add_parser("resolve", help='record the triage: F1=fixed F2=dismissed:"why" F3=deferred:"why" F4=declined:"user said"')
    resolve.add_argument("verdicts", nargs="+")
    resolve.add_argument("--run")
    resolve.set_defaults(func=cmd_resolve)

    ask = sub.add_parser("ask", help="answer the reviewer about a finding; it re-checks and replies")
    ask.add_argument("question", nargs="+")
    ask.add_argument("--run")
    ask.set_defaults(func=cmd_ask)

    wait = sub.add_parser("wait", help="wait for the running review and print its findings (subagents, headless runs)")
    wait.add_argument("--run")
    wait.add_argument("--timeout", type=float, default=540, help="seconds, default 540: one Bash call's limit is 600")
    wait.set_defaults(func=cmd_wait)

    cancel = sub.add_parser("cancel", help="stop the running review")
    cancel.add_argument("--run")
    cancel.set_defaults(func=cmd_cancel)

    check = sub.add_parser("check", help="would this change need a review, and why")
    add_scope_options(check)
    check.set_defaults(func=cmd_check)

    bench_parser = sub.add_parser("bench", help="compare models on past reviews: run, judge the packets blind, score")
    bench_sub = bench_parser.add_subparsers(dest="bench_command", required=True)
    bench_run = bench_sub.add_parser("run", help="review the bench's tasks with these configs (start it in the background)")
    bench_run.add_argument("--configs", required=True, help="model:effort,… e.g. gpt-6.2-astra:high,gpt-6.2-sol:xhigh")
    bench_run.add_argument("--tasks", nargs="+", metavar="RUN", help="past review ids to bench on; replaces the stored task set")
    bench_run.add_argument("--pick", type=int, default=7, help="past reviews to pick when there is no task set yet")
    bench_run.add_argument("--workers", type=int, default=0, help="runs at a time, default all at once")
    bench_run.set_defaults(func=cmd_bench_run)
    bench_score = bench_sub.add_parser("score", help="quality, junk, cost and time per config from the judged packets")
    bench_score.set_defaults(func=cmd_bench_score)

    args = parser.parse_args(argv)
    try:
        if args.func in (cmd_run, cmd_ask, cmd_bench_run) and os.environ.get("AGENT_ORCHESTRATION_WORKER") == "1":
            raise ReviewError("delegation from an external worker is disabled", 2)
        return args.func(args)
    except ReviewError as exc:
        print(f"codex-review: {exc}", file=sys.stderr)
        return exc.code
