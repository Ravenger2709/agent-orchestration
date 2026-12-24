#!/usr/bin/env python3
"""Run Antigravity CLI with an automatically selected model and readable output."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from agy_view import view

FAMILY_EFFORTS = {"neon": "xhigh", "carbon": "high", "hydrogen": "xhigh"}
EFFORTS = ("low", "medium", "high", "xhigh")
CACHE_TTL = 24 * 60 * 60
MODEL_ID = re.compile(r"gemini-\d+(?:\.\d+)*-(?:neon|carbon|hydrogen)-(?:low|medium|high|xhigh)")
LABELLED_MODEL_ID = re.compile(r"[a-z0-9][a-z0-9.-]*")
ADVISOR = "Весь контекст в сообщении. Не открывай файлы, не запускай команды и не ищи в интернете: сразу дай ответ."
WORKER_SCOPE = (
    "Работай только над этой задачей в указанном каталоге. Внешних агентов, команды делегирования и другие модели не запускай. "
    "Пуш, слияние, деплой, доступ к production, смена аккаунта и изменение глобальных настроек или лимитов запрещены."
)


def cli_home() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli"


def agy_executable() -> str:
    if shutil.which("agy"):
        return "agy"
    return shutil.which(str(Path.home() / ".local" / "bin" / "agy")) or "agy"


def read_only_scope(allowed_dirs: list[Path]) -> str:
    dirs = ", ".join(str(d) for d in allowed_dirs)
    return (
        "СТРОГИЙ READ-ONLY АУДИТ: не изменяй файлы и НЕ вызывай Bash / run_command / терминал "
        "(в print-режиме со sandbox вызов Bash немедленно обрывает сессию). "
        f"Читай файлы только внутри разрешённых директорий ({dirs}) через read_file и read-only MCP."
    )


def check_permissions() -> None:
    settings_path = cli_home() / "settings.json"
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        raise ValueError(f"could not validate Antigravity permissions in {settings_path}") from None
    if not isinstance(settings, dict):
        raise ValueError(f"could not validate Antigravity permissions in {settings_path}")
    if settings.get("toolPermission") == "always-proceed" or settings.get("useG1Credits") is True:
        raise ValueError("disable always-proceed permissions and AI credits for delegated Antigravity runs")


def parse_models(lines: list[str]) -> dict[str, str]:
    models = {}
    for line in lines:
        slug, _, label = line.strip().partition("\t")
        if MODEL_ID.fullmatch(slug) or (label and LABELLED_MODEL_ID.fullmatch(slug)):
            models[slug] = label.strip()
    return models


def available_models() -> dict[str, str]:
    cache = cli_home() / "orchestration_models_cache.json"
    try:
        if time.time() - cache.stat().st_mtime < CACHE_TTL:
            data = json.loads(cache.read_text(encoding="utf-8"))
            lines = data.get("models") if isinstance(data, dict) else None
            if isinstance(lines, list) and all(isinstance(line, str) for line in lines) and (models := parse_models(lines)):
                return models
    except (OSError, ValueError):
        pass

    try:
        result = subprocess.run(
            [agy_executable(), "models"], capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    models = parse_models(result.stdout.splitlines())
    if models:
        temporary = None
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", dir=cache.parent, encoding="utf-8", delete=False,
            ) as handle:
                temporary = Path(handle.name)
                lines = [f"{slug}\t{label}" for slug, label in models.items()]
                json.dump({"models": lines}, handle, ensure_ascii=False)
            temporary.replace(cache)
        except OSError:
            pass
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return models


def resolve_agy_model(
    family: str, effort: str, models: dict[str, str] | None = None,
) -> str:
    if models is None:
        models = available_models()
    for level in dict.fromkeys((effort, "high")):
        pattern = re.compile(rf"gemini-(\d+(?:\.\d+)*)-{re.escape(family)}-{re.escape(level)}")
        candidates = []
        for slug in models:
            if match := pattern.fullmatch(slug):
                candidates.append((tuple(map(int, match[1].split("."))), slug))
        if candidates:
            return max(candidates)[1]
    return f"gemini-4-{family}-{effort}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-C", "--cwd", type=Path, default=Path.cwd(), help="project directory")
    parser.add_argument("--add-dir", action="append", type=Path, default=[], help="extra workspace/evidence directory (repeatable)")
    parser.add_argument("--model", default=os.environ.get("AGY_MODEL") or None, help="explicit Antigravity model ID (or AGY_MODEL)")
    parser.add_argument("--family", choices=FAMILY_EFFORTS, default="neon")
    parser.add_argument("--effort", choices=EFFORTS)
    parser.add_argument("--timeout", default="60m", help="Antigravity print timeout, e.g. 0 or 60m (default: 60m)")
    parser.add_argument("--conversation", help="resume a conversation by ID")
    parser.add_argument("-f", "--file", type=Path, help="read the task from a UTF-8 file")
    parser.add_argument("--advisor", action="store_true", help="ask for advice using the supplied context")
    parser.add_argument("--read-only", action="store_true", help="read-only audit without Bash or edits (avoids sandbox Bash denials)")
    parser.add_argument("--models", action="store_true", help="show the selected model and available model IDs")
    parser.add_argument("prompt", nargs="?")
    args = parser.parse_args(argv)
    effort = args.effort or FAMILY_EFFORTS[args.family]
    if args.models:
        models = available_models()
        print(f"selected: {args.model or resolve_agy_model(args.family, effort, models)}")
        if models:
            for slug, label in sorted(models.items()):
                print(f"{slug}\t{label}" if label else slug)
        else:
            print("Model list unavailable. The family fallback is used unless --model is set.")
        return 0
    if os.environ.get("AGENT_ORCHESTRATION_WORKER") == "1":
        parser.error("delegation from an external worker is disabled")
    try:
        check_permissions()
    except ValueError as exc:
        parser.error(str(exc))

    cwd = args.cwd.expanduser().resolve()
    if not cwd.is_dir():
        parser.error(f"project directory not found: {cwd}")
    allowed_dirs = [cwd]
    for raw_dir in args.add_dir:
        extra = raw_dir.expanduser().resolve()
        if not extra.is_dir():
            parser.error(f"additional directory not found: {extra}")
        if extra not in allowed_dirs:
            allowed_dirs.append(extra)
    prompt = args.prompt or ""
    if args.file:
        try:
            prompt = f"{prompt}\n\n{args.file.expanduser().read_text(encoding='utf-8')}".strip()
        except (OSError, ValueError) as exc:
            parser.error(f"could not read the task: {exc}")
    if not prompt.strip():
        parser.error("provide a prompt or -f FILE")
    if args.advisor:
        prompt = f"{ADVISOR}\n\n{prompt}\n\n{ADVISOR}"
    elif args.read_only:
        prompt = f"{read_only_scope(allowed_dirs)}\n\n{prompt}"
    prompt = f"{WORKER_SCOPE}\n\n{prompt}"
    model = args.model or resolve_agy_model(args.family, effort)

    try:
        log_dir = cli_home() / "log"
        log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, log = tempfile.mkstemp(prefix=time.strftime("cli-%Y%m%d_%H%M%S-"), suffix=".log", dir=log_dir)
        os.close(fd)
        mode = "plan" if args.advisor else ("accept-edits" if args.read_only else "auto")
        command = [
            agy_executable(), "--mode", mode, "--sandbox",
            "--disable-slash-commands", "-p", prompt, "--model", model,
            "--print-timeout", args.timeout, "--log-file", log,
            "--output-format", "stream-json",
        ]
        for directory in allowed_dirs:
            command += ["--add-dir", str(directory)]
        if args.conversation:
            command += ["--conversation", args.conversation]
        with subprocess.Popen(
            command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, env={**os.environ, "AGENT_ORCHESTRATION_WORKER": "1"},
            text=True, encoding="utf-8", errors="replace",
        ) as process:
            try:
                status = view(process.stdout, log)
                child_status = process.wait()
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
    except OSError as exc:
        print(f"agy-agent: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("agy-agent: interrupted", file=sys.stderr)
        return 1
    if status == 0 and child_status:
        print(f"agy-agent: agy exited with status {child_status}", file=sys.stderr)
        return 1
    return status


if __name__ == "__main__":
    sys.exit(main())
