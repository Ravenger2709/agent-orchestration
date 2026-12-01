"""Model bench: past reviews re-run with other models and efforts, blind packets for the judge, the score.

A task is a stored first-round review whose findings the author resolved. Every config reviews the task's snapshot
with the task's prompt in a clone where no later commit is reachable, so nobody sees the fixes. The judge (Claude,
one subagent per task) clusters the findings of all configs blind and decides which are real problems; the score
rewards the distinct real problems a config found by severity and charges it for findings that are not one.
"""

from __future__ import annotations

import random
import shutil
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import review as reviews
from . import scope as scopes
from .common import (
    BENCH,
    EFFORTS,
    PACKAGE,
    RUNS,
    ReviewError,
    git,
    load_config,
    model_price,
    read_json,
    write_json,
)

JUDGE = BENCH / "judge"
BRIEF = PACKAGE / "bench_judge.md"
# A distinct real problem is worth its severity's weight; a false claim costs a check and risks a wrong fix,
# an empty one costs only the check. A task's quality is (worth − cost) / the worth of all its real problems.
WEIGHT = {"high": 4, "medium": 2, "low": 1}
PENALTY = {"false": 1.0, "noise": 0.5}
TRANSIENT = ("capacity", "overloaded", "503", "stream disconnected")
QUOTA = ("rate limit", "429", "usage limit", "quota", "billing", "out of credits")
TRIES = 4
PAUSE = 45.0
LINES = (60, 1500)  # meaningful changed lines of a task: smaller ones say little, larger ones run too long


def label(model: str, effort: str) -> str:
    return f"{model}-{effort}"


def parse_configs(text: str) -> list[tuple[str, str]]:
    configs = []
    for item in text.split(","):
        model, _, effort = item.strip().rpartition(":")
        if not model or effort not in EFFORTS:
            raise ReviewError(f"конфиг «{item.strip()}»: нужно model:effort, effort — {', '.join(EFFORTS)}", 2)
        configs.append((model, effort))
    return configs


# Tasks -----------------------------------------------------------------------------------------------------------


def reproducible(meta: dict[str, Any]) -> bool:
    try:
        for sha in (meta["base"], meta["target"]):
            git(meta["main_root"], "cat-file", "-e", f"{sha}^{{commit}}")
    except (ReviewError, OSError):
        return False
    return True


def pick(count: int) -> list[str]:
    """Resolved first rounds with confirmed and rejected findings whose commits still exist, spread by size."""
    found = []
    for path in sorted(RUNS.glob("*/meta.json")):
        meta = read_json(path, {})
        statuses = [v.get("status") for v in (meta.get("resolution") or {}).values()]
        if meta.get("status") != "done" or meta.get("round") != 1 or meta.get("mode") == "local":
            continue
        if statuses.count("fixed") < 2 or not {"dismissed", "declined"} & set(statuses):
            continue
        if LINES[0] <= (meta.get("assessment") or {}).get("lines", 0) <= LINES[1] and reproducible(meta):
            found.append(meta)
    if not found:
        raise ReviewError("нет прошлых ревью для бенча: нужны разобранные первые раунды с fixed и dismissed", 2)
    found.sort(key=lambda m: m["assessment"]["lines"])
    step = (len(found) - 1) / max(count - 1, 1)
    return sorted({found[round(i * step)]["id"] for i in range(min(count, len(found)))})


def tasks(requested: list[str] | None, count: int) -> list[str]:
    """The bench's task set: every model is compared on the same one, so it is picked once and kept.

    `prune` keeps the set's stored runs, and a hidden ref keeps each snapshot from git gc: a worktree snapshot
    is a commit no branch leads to."""
    chosen = requested or read_json(BENCH / "tasks.json", {}).get("tasks") or pick(count)
    for task in chosen:
        meta = reviews.meta(task)
        for name in ("base", "target"):
            git(meta["main_root"], "update-ref", f"refs/codex-review/bench/{task}/{name}", meta[name])
    write_json(BENCH / "tasks.json", {"tasks": chosen})
    return chosen


# Runs ------------------------------------------------------------------------------------------------------------


def run_path(task: str, name: str) -> Path:
    return BENCH / "runs" / task / f"{name}.json"


def make_copy(meta: dict[str, Any], dest: Path) -> None:
    reviews.make_workspace(scopes.open_repo(meta["main_root"]), meta["target"], dest)
    # The fixes of what is being reviewed came later: no ref may lead to them.
    for ref in git(str(dest), "for-each-ref", "--format=%(refname)", "refs/heads", "refs/tags").split():
        git(str(dest), "update-ref", "-d", ref)
    git(str(dest), "reflog", "expire", "--expire=now", "--all")


def task_prompt(task: str, meta: dict[str, Any], workspace: Path, diff: Path) -> str:
    """The task's own prompt pointed at the bench's copy; no stored run may show through, findings included.

    The original checkout it names holds today's code, the fixes too, so the prompt names a path that is not there."""
    stored = reviews.run_dir(task)
    prompt = (stored / "prompt.md").read_text()
    prompt = prompt.replace(str(stored / "workspace"), str(workspace)).replace(str(stored / "diff.patch"), str(diff))
    prompt = prompt.replace(f"`{meta['repo']}`", f"`{workspace.parent / 'original'}`")
    if str(RUNS) in prompt:
        raise ReviewError(f"{task}: промпт ссылается на папку прошлого ревью", 1)
    return prompt


def attempt(task: str, meta: dict[str, Any], model: str, effort: str, config: dict[str, Any]) -> dict[str, Any]:
    run_id = f"{task}__{label(model, effort)}-{reviews.new_id()}"
    # The copy and the diff live apart from Codex's output, so a reviewer looking around sees no other result.
    work, out = BENCH / "work" / run_id, BENCH / "out" / run_id
    record = {"id": run_id, "workspace": str(work / "workspace"), "model": model, "effort": effort, "started_at": time.time()}
    summary: dict[str, Any] = {"task": task, "model": model, "effort": effort, "status": "failed"}
    live = None
    try:
        work.mkdir(parents=True)
        make_copy(meta, Path(record["workspace"]))
        shutil.copy(reviews.run_dir(task) / "diff.patch", work / "diff.patch")
        prompt = task_prompt(task, meta, Path(record["workspace"]), work / "diff.patch")
        live = reviews.Live(record, out)
        code, result, usage, err = reviews.run_codex(record, prompt, config, live, out)
        usage = usage or live.state.get("usage")
        summary.update(
            seconds=round(time.time() - record["started_at"], 1),
            usage=usage,
            cost_usd=reviews.api_cost(usage, model_price(config, model)),
            error=live.state.get("error"),
        )
        if live.state.get("timed_out"):
            summary["error"] = f"не уложился в {config['timeout_min']} мин"
        elif code == 0 and isinstance(result, dict):
            summary.update(status="done", review=reviews.normalize(result))
        else:
            summary["error"] = summary["error"] or err
    except (ReviewError, OSError) as exc:
        summary["error"] = str(exc)
    finally:
        if live:
            live.stopped.set()
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(out, ignore_errors=True)
    return summary


def run_one(task: str, model: str, effort: str, config: dict[str, Any]) -> None:
    path = run_path(task, label(model, effort))
    if read_json(path, {}).get("status") == "done":
        return
    meta = reviews.meta(task)
    started, spent = time.time(), 0.0
    for tries in range(1, TRIES + 1):
        summary = attempt(task, meta, model, effort, config)
        # Codex reports no usage for a turn that failed, so a failed try costs what it reported: usually nothing.
        spent += summary.get("cost_usd") or 0.0
        error = str(summary.get("error") or "").lower()
        transient = any(word in error for word in TRANSIENT) and not any(word in error for word in QUOTA)
        if summary["status"] == "done" or not transient or tries == TRIES:
            break
        time.sleep(PAUSE)
    # The wait for a review counts every try and pause, and so does its price.
    summary.update(tries=tries, seconds=round(time.time() - started, 1), cost_usd=spent if summary.get("cost_usd") is not None else None)
    write_json(path, summary)
    found = len(summary["review"]["findings"]) if summary["status"] == "done" else summary["error"]
    print(f"{time.strftime('%H:%M:%S')} {task} {label(model, effort)}: {summary['status']}, {found}", flush=True)


def run(configs: list[tuple[str, str]], task_ids: list[str], workers: int) -> list[Path]:
    """Every config on every task at once (or `workers` at a time); returns the packets the judge has to see."""
    config = load_config()
    jobs = [(task, model, effort) for task in task_ids for model, effort in configs]
    with ThreadPoolExecutor(workers or len(jobs)) as pool:
        for future in [pool.submit(run_one, *job, config) for job in jobs]:
            future.result()
    return [path for path in (packet(task) for task in task_ids) if path]


# Judging ---------------------------------------------------------------------------------------------------------


def findings_of(task: str, name: str) -> list[dict[str, Any]]:
    if name == "orig":
        return read_json(reviews.run_dir(task) / "findings.json", {}).get("findings", [])
    summary = read_json(run_path(task, name), {})
    return summary["review"]["findings"] if summary.get("status") == "done" else []


def packet(task: str) -> Path | None:
    """The blind packet with the findings of this task the judge has not placed yet; None when none is left.

    Configs new to the task get the next free letters in a shuffled order; `orig` is the stored review itself.
    The ids file lists every finding the verdict file must cover."""
    mapping: dict[str, str] = read_json(JUDGE / f"{task}.map.json", {})
    mapping.setdefault("orig", "orig")
    folder = BENCH / "runs" / task
    done = sorted(p.stem for p in folder.glob("*.json") if read_json(p, {}).get("status") == "done") if folder.exists() else []
    fresh = [name for name in done if name not in mapping.values()]
    random.shuffle(fresh)
    mapping.update(zip([letter for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if letter not in mapping], fresh))
    write_json(JUDGE / f"{task}.map.json", mapping)
    found = {letter: findings_of(task, name) for letter, name in mapping.items()}
    ids = [f"{letter}.{finding['id']}" for letter, items in found.items() for finding in items]
    write_json(JUDGE / f"{task}.ids.json", ids)
    verdicts = read_json(JUDGE / f"{task}.json", {"task": task, "clusters": []})
    placed = {fid for cluster in verdicts["clusters"] for fid in cluster["findings"]}
    if all(fid in placed for fid in ids):
        return None
    meta = reviews.meta(task)
    resolution = meta.get("resolution") or {}
    lines = [
        f"Задача {task}: base {meta['base']}, target {meta['target']}, ревью было {time.strftime('%Y-%m-%d %H:%M', time.localtime(meta['started_at']))}",
        f"Репозиторий: {meta['main_root']}",
        f"Просьбы пользователя: {reviews.run_dir(task) / 'requirements.md'}",
        f"Дифф: {reviews.run_dir(task) / 'diff.patch'}",
        f"Вердикт писать в: {JUDGE / f'{task}.json'} (покрыть все id из {JUDGE / f'{task}.ids.json'})",
        f"Правила: {BRIEF}",
        "",
    ]
    if verdicts["clusters"]:
        lines.append("## Уже оценённые кластеры: вердикты не меняй, новые находки добавляй в них или в новые кластеры\n")
        for cluster in verdicts["clusters"]:
            lines.append(f"{cluster['id']} [{cluster['verdict']}, {cluster['severity']}] {cluster['title']} — {cluster['reason']}")
        lines.append("")
    lines.append("## Новые находки\n")
    for letter, items in found.items():
        pending = [finding for finding in items if f"{letter}.{finding['id']}" not in placed]
        if not pending:
            continue
        lines.append(f"### Ревьюер {letter}: {len(items)} находок\n")
        for finding in pending:
            lines.append(
                f"[{letter}.{finding['id']}] {finding['severity']} {finding['category']} "
                f"{finding['file']}:{finding['line']}-{finding['end_line']} pre_existing={finding.get('pre_existing')}"
            )
            if letter == "orig":
                verdict = resolution.get(finding["id"], {})
                lines.append(f"  разбор автора: {verdict.get('status')}" + (f" — {verdict['note']}" if verdict.get("note") else ""))
            for field in ("title", "body", "suggestion", "evidence"):
                lines.append(f"  {field}: {' '.join(str(finding.get(field) or '').split())}")
            lines.append("")
    path = JUDGE / f"{task}.packet.md"
    path.write_text("\n".join(lines))
    return path


# Score -----------------------------------------------------------------------------------------------------------


def run_cost(task: str, name: str) -> tuple[float | None, float, bool]:
    """(USD or None when unknown, minutes, whether it finished) of one config's run on one task."""
    if name == "orig":
        meta = reviews.meta(task)
        return meta.get("cost_usd"), (meta["finished_at"] - meta["started_at"]) / 60, True
    summary = read_json(run_path(task, name), {})
    return summary.get("cost_usd"), (summary.get("seconds") or 0) / 60, summary.get("status") == "done"


def score() -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Per config: quality %, serious problems found, junk, cost and time; plus what is not judged yet.

    A failed run counts as a review that found nothing."""
    per: dict[str, list[dict[str, Any]]] = {}
    gaps = []
    for task in read_json(BENCH / "tasks.json", {}).get("tasks") or []:
        mapping = read_json(JUDGE / f"{task}.map.json", {})
        verdicts = read_json(JUDGE / f"{task}.json")
        ids = read_json(JUDGE / f"{task}.ids.json", [])
        owner = {fid: c for c in (verdicts or {}).get("clusters", []) for fid in c["findings"]}
        missing = [fid for fid in ids if fid not in owner]
        if not verdicts or missing:
            gaps.append(f"{task}: не оценено {len(missing) or len(ids)} находок — {JUDGE / f'{task}.packet.md'}")
            continue
        real = [c for c in verdicts["clusters"] if c["verdict"] == "real"]
        worth = sum(WEIGHT[c["severity"]] for c in real) or 1
        serious = {c["id"] for c in real if c["severity"] in ("high", "medium")}
        # Failed runs have no letter: nothing of theirs reached the judge, and they still count.
        letter_of = {name: letter for letter, name in mapping.items()}
        ran = {path.stem for path in (BENCH / "runs" / task).glob("*.json")}
        for name in sorted(ran | set(mapping.values())):
            mine = [fid for fid in ids if fid.split(".")[0] == letter_of.get(name)]
            hit = {owner[fid]["id"] for fid in mine if owner[fid]["verdict"] == "real"}
            junk = [owner[fid]["verdict"] for fid in mine if owner[fid]["verdict"] != "real"]
            gained = sum(WEIGHT[c["severity"]] for c in real if c["id"] in hit)
            cost, minutes, finished = run_cost(task, name)
            per.setdefault(name, []).append({
                "task": task,
                "quality": (gained - sum(PENALTY[v] for v in junk)) / worth,
                "serious": len(hit & serious),
                "serious_total": len(serious),
                "findings": len(mine),
                "junk": len(junk),
                "cost": cost,
                "minutes": minutes,
                "finished": finished,
            })  # fmt: skip
    rows = {
        name: {
            "tasks": len(items),
            "quality": round(statistics.mean(i["quality"] for i in items) * 100, 1),
            "serious": sum(i["serious"] for i in items),
            "serious_total": sum(i["serious_total"] for i in items),
            "findings": sum(i["findings"] for i in items),
            "junk": sum(i["junk"] for i in items),
            # A price is only as known as its least known run: a model without one is no bargain.
            "cost": None if any(i["cost"] is None for i in items) else round(statistics.mean(i["cost"] for i in items), 3),
            "minutes": round(statistics.mean(i["minutes"] for i in items), 1),
            "failed": sum(not i["finished"] for i in items),
        }
        for name, items in per.items()
    }
    complete = max((r["tasks"] for r in rows.values()), default=0)
    comparable = {name: row for name, row in rows.items() if name != "orig" and row["tasks"] == complete and row["cost"] is not None}
    for name, row in rows.items():
        # Best for what it costs: no other config is at least as good, as cheap and as fast while better in one.
        row["frontier"] = name in comparable and not any(
            other is not row
            and other["quality"] >= row["quality"] and other["cost"] <= row["cost"] and other["minutes"] <= row["minutes"]
            and (other["quality"], -other["cost"], -other["minutes"]) != (row["quality"], -row["cost"], -row["minutes"])
            for other in comparable.values()
        )  # fmt: skip
    write_json(BENCH / "results.json", {"rows": rows, "gaps": gaps, "weight": WEIGHT, "penalty": PENALTY})
    return rows, gaps


def report() -> str:
    rows, gaps = score()
    lines = [f"{'конфиг':24} {'качество':>8} {'серьёзных':>10} {'мусор':>11} {'мин':>5} {'$':>6}"]
    for name, r in sorted(rows.items(), key=lambda item: -item[1]["quality"]):
        mark = " ★" if r["frontier"] else ""
        failed = f", упало {r['failed']}" if r["failed"] else ""
        junk = f"{r['junk']} из {r['findings']}"
        serious = f"{r['serious']}/{r['serious_total']}"
        cost = "?" if r["cost"] is None else f"{r['cost']:.2f}"
        lines.append(f"{name:24} {r['quality']:7.0f}% {serious:>10} {junk:>11} {r['minutes']:5.1f} {cost:>6}{mark}{failed}")
    lines.append(
        "качество: найденные реальные проблемы (high 4, medium 2, low 1) минус мусор (ложная −1, пустая −0.5), "
        "в долях от всех реальных проблем задачи, среднее по задачам; ★ — никто не лучше сразу по качеству, цене и времени"
    )
    lines += [f"не готово: {gap}" for gap in gaps]
    return "\n".join(lines)
