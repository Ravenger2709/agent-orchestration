#!/usr/bin/env python3
"""Run OpenCode CLI (Google AI Ultra Gemini 4 pool) with structured output and safety guards."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

FAMILIES = ("neon", "hydrogen", "carbon", "flash-lite")
FAMILY_VARIANTS: dict[str, tuple[str, ...]] = {
    "neon": ("low", "medium", "high", "xhigh"),
    "hydrogen": ("low", "medium", "high", "xhigh"),
    "carbon": ("low", "medium", "high"),
    "flash-lite": ("minimal", "low", "medium", "high"),
}
FAMILY_DEFAULT_EFFORT: dict[str, str | None] = {
    "neon": "xhigh",
    "hydrogen": "xhigh",
    "carbon": "high",
    "flash-lite": None,
}
EDIT_TOOLS = {"edit", "write", "patch", "apply_patch", "multiedit", "notebook_edit"}
READ_TOOLS = {"read", "list", "view"}
SEARCH_TOOLS = {"grep", "glob", "find", "lsp"}
SHELL_TOOLS = {"shell", "bash"}

ADVISOR = "Весь контекст в сообщении. Не открывай файлы, не запускай команды и не ищи в интернете: сразу дай ответ."
WORKER_SCOPE = (
    "Работай только над этой задачей в указанном каталоге. Внешних агентов, команды делегирования и другие модели не запускай. "
    "Пуш, слияние, деплой, доступ к production, смена аккаунта и изменение глобальных настроек или лимитов запрещены."
)

TIMEOUT_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?$")
VERSION_RE = re.compile(r"gemini-(\d+(?:\.\d+)*)")
QUOTA_RE = re.compile(
    r"\b429\b|RESOURCE_EXHAUSTED|rate[ _-]?limit|quota|too many requests|No capacity available",
    re.IGNORECASE,
)


def opencode_executable() -> str:
    if found := shutil.which("opencode"):
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "opencode",
        Path.home() / ".opencode" / "bin" / "opencode",
    ):
        if found := shutil.which(str(candidate)):
            return found
    return "opencode"


def config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "opencode"


def configured_agents() -> set[str]:
    names: set[str] = set()
    for filename in ("opencode.json", "opencode.jsonc"):
        path = config_dir() / filename
        if not path.is_file():
            continue
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for key in ("agents", "agent"):
            block = data.get(key)
            if isinstance(block, dict):
                names.update(k for k in block if isinstance(k, str))
    return names


def select_agent(explicit: str | None, *, advisor: bool, read_only: bool, available: set[str] | None = None) -> str:
    if explicit:
        return explicit
    known = configured_agents() if available is None else available
    if advisor:
        return "advisor" if "advisor" in known else "plan"
    if read_only:
        return "auditor" if "auditor" in known else "plan"
    return "coder" if "coder" in known else "build"


def parse_timeout(raw: str) -> float:
    text = raw.strip().lower()
    if not text or text in {"0", "0s", "0m", "0h"}:
        return 0.0
    if text.isdigit():
        return float(int(text))
    match = TIMEOUT_RE.fullmatch(text)
    if not match or not any(match.groups()):
        raise ValueError(f"invalid timeout '{raw}' (use seconds, 0, or e.g. 60m, 300s, 1h)")
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    return float(hours * 3600 + minutes * 60 + seconds)


def read_only_scope(allowed_dirs: list[Path]) -> str:
    dirs = ", ".join(str(d) for d in allowed_dirs)
    return (
        "СТРОГИЙ READ-ONLY АУДИТ: не изменяй файлы и НЕ вызывай shell/bash/терминал. "
        f"Читай файлы только внутри разрешённых директорий ({dirs}) через read/grep/glob и read-only MCP."
    )


def parse_models(lines: list[str]) -> list[str]:
    models: list[str] = []
    seen: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        token = stripped.split()[0]
        if "/" in token and not token.startswith(("/", "-", "http://", "https://")):
            if token not in seen:
                seen.add(token)
                models.append(token)
    return models


def available_models(*, standalone: bool = False) -> list[str]:
    command = [opencode_executable(), "models"]
    if standalone:
        command.append("--standalone")
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_models(result.stdout.splitlines())


def is_google_gemini_model(slug: str) -> bool:
    provider, _, model = slug.partition("/")
    provider_l = provider.lower()
    model_l = model.lower()
    if not provider_l or not model_l or provider_l == "opencode":
        return False
    return "gemini" in model_l and any(k in provider_l for k in ("google", "gemini", "ultra"))


def matches_family(model_name: str, family: str) -> bool:
    name = model_name.lower().split("#", 1)[0]
    if family == "flash-lite":
        return "flash-lite" in name or ("flash" in name and "lite" in name)
    return re.search(rf"(?:^|[-_.]){re.escape(family)}(?:$|[-_.])", name) is not None


def _version_tuple(model_name: str) -> tuple[int, ...]:
    match = VERSION_RE.search(model_name.lower())
    if not match:
        return (0,)
    return tuple(int(part) for part in match.group(1).split("."))


def normalize_effort(effort: str | None, family: str | None = None) -> str | None:
    if effort is None:
        return FAMILY_DEFAULT_EFFORT.get(family) if family else None
    cleaned = effort.strip().lower()
    if not cleaned or cleaned in {"default", "none"}:
        return None
    if family and family in FAMILY_VARIANTS and cleaned not in FAMILY_VARIANTS[family]:
        allowed = ", ".join(FAMILY_VARIANTS[family])
        raise ValueError(f"variant '{effort}' is not supported for family '{family}' (supported: {allowed})")
    return cleaned


def resolve_opencode_model(
    family: str,
    models: list[str],
    *,
    effort: str | None = None,
) -> str | None:
    resolved_effort = normalize_effort(effort, family)
    candidates: list[tuple[int, tuple[int, ...], int, str]] = []
    for slug in models:
        if not is_google_gemini_model(slug):
            continue
        provider, _, model_name = slug.partition("/")
        if not matches_family(model_name, family):
            continue
        provider_l = provider.lower()
        provider_rank = 2 if ("ai-plan" in provider_l or "ultra" in provider_l) else (1 if provider_l == "google" else 0)
        stability_rank = 0 if any(tag in model_name.lower() for tag in ("preview", "exp", "alpha", "beta")) else 1
        candidates.append((provider_rank, _version_tuple(model_name), stability_rank, slug))
    if not candidates:
        return None
    chosen = max(candidates)[3]
    if resolved_effort and "#" not in chosen:
        chosen = f"{chosen}#{resolved_effort}"
    return chosen


def short(value: object, limit: int = 160) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_tool_line(part: dict) -> str:
    tool = str(part.get("tool") or part.get("name") or "tool")
    state = part.get("state") if isinstance(part.get("state"), dict) else {}
    tool_input = state.get("input") if isinstance(state.get("input"), dict) else {}
    status = str(state.get("status") or "")
    title = state.get("title") or ""
    scalars = " ".join(str(v) for v in tool_input.values() if isinstance(v, (str, int, float)))
    tool_l = tool.lower()
    if status == "error":
        err = state.get("error") or state.get("output") or title or scalars
        return f"⚠ {tool} error: {short(err)}"
    if tool_l in SHELL_TOOLS:
        return f"$ {short(tool_input.get('command') or title or scalars)}"
    if tool_l in EDIT_TOOLS:
        target = tool_input.get("filePath") or tool_input.get("path") or tool_input.get("file") or title or scalars
        return f"← {tool} {short(target)}"
    if tool_l in READ_TOOLS:
        target = tool_input.get("filePath") or tool_input.get("path") or tool_input.get("file") or title or scalars
        return f"→ {tool} {short(target)}"
    if tool_l in SEARCH_TOOLS:
        summary = tool_input.get("pattern") or tool_input.get("query") or tool_input.get("path") or title or scalars
        return f"✱ {tool} {short(summary)}"
    detail = title if (title and str(title).strip() != tool) else scalars
    return f"· {tool} {short(detail)}" if detail else f"· {tool}"


def extract_tokens(tokens: object) -> int:
    if isinstance(tokens, int):
        return tokens
    if not isinstance(tokens, dict):
        return 0
    if isinstance(tokens.get("total"), (int, float)):
        return int(tokens["total"])
    total = 0
    for key in ("input", "output", "reasoning"):
        val = tokens.get(key)
        if isinstance(val, (int, float)):
            total += int(val)
    cache = tokens.get("cache")
    if isinstance(cache, dict):
        for key in ("read", "write"):
            val = cache.get(key)
            if isinstance(val, (int, float)):
                total += int(val)
    return total


def stream_run(
    command: list[str],
    *,
    cwd: Path,
    model: str,
    agent: str,
    timeout_seconds: float,
) -> int:
    started = time.time()
    timed_out = False
    session_id = ""
    header_printed = False
    seen_tools: set[str] = set()
    text_parts: dict[str, str] = {}
    anon_text_index = 0
    total_tokens = 0
    errors: list[str] = []
    rate_limited = False
    saw_json_event = False

    env = {**os.environ, "AGENT_ORCHESTRATION_WORKER": "1"}
    try:
        with subprocess.Popen(
            command,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
        ) as process:
            timer: threading.Timer | None = None

            def on_timeout() -> None:
                nonlocal timed_out
                timed_out = True
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()

            if timeout_seconds > 0:
                timer = threading.Timer(timeout_seconds, on_timeout)
                timer.daemon = True
                timer.start()

            try:
                assert process.stdout is not None
                for raw in process.stdout:
                    line = raw.rstrip("\n")
                    event = None
                    if line.startswith("{"):
                        try:
                            event = json.loads(line)
                        except ValueError:
                            event = None
                    if not isinstance(event, dict):
                        if line.strip():
                            if QUOTA_RE.search(line):
                                rate_limited = True
                            print(line, flush=True)
                        continue

                    saw_json_event = True
                    part = event.get("part") if isinstance(event.get("part"), dict) else {}
                    sid = event.get("sessionID") or event.get("session_id") or part.get("sessionID") or ""
                    if sid and not session_id:
                        session_id = str(sid)
                    if not header_printed:
                        header_printed = True
                        ses_label = f"ses {session_id}" if session_id else "ses -"
                        print(f"opencode {model} · agent {agent} · {ses_label} · {cwd}", flush=True)

                    ev_type = str(event.get("type") or "")
                    part_type = str(part.get("type") or "")

                    if ev_type == "tool_use" or part_type == "tool":
                        tool_key = str(part.get("callID") or part.get("id") or f"{len(seen_tools)}")
                        if tool_key not in seen_tools:
                            seen_tools.add(tool_key)
                            print(format_tool_line(part), flush=True)
                    elif ev_type == "text" or part_type == "text":
                        chunk = part.get("text") if "text" in part else event.get("text")
                        if isinstance(chunk, str):
                            part_id = str(part.get("id") or f"anon-{anon_text_index}")
                            if not part.get("id"):
                                anon_text_index += 1
                            text_parts[part_id] = chunk
                    elif ev_type == "step_finish" or part_type == "step-finish":
                        total_tokens += extract_tokens(part.get("tokens") or event.get("tokens"))
                    elif ev_type == "error" or event.get("error"):
                        err_obj = event.get("error") or part.get("error") or event.get("message") or event
                        err_text = (
                            err_obj.get("message") or json.dumps(err_obj, ensure_ascii=False)
                            if isinstance(err_obj, dict)
                            else str(err_obj)
                        )
                        errors.append(err_text)
                        if QUOTA_RE.search(err_text):
                            rate_limited = True
                        print(f"⚠ error: {short(err_text, 240)}", flush=True)

                child_status = process.wait()
            finally:
                if timer is not None:
                    timer.cancel()
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
    except OSError as exc:
        print(f"opencode-worker: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("opencode-worker: interrupted", file=sys.stderr)
        return 1

    duration = time.time() - started
    response = "\n".join(text for text in text_parts.values() if text).strip()
    ses_suffix = f" · ses {session_id}" if session_id else ""
    tok_label = f" · {total_tokens / 1000:.1f}k tok" if total_tokens else ""

    if timed_out:
        print(f"\n■ TIMEOUT (превышен --timeout){tok_label} · {duration:.0f}s{ses_suffix}", flush=True)
        if response:
            print(response, flush=True)
        return 2
    if rate_limited:
        print(f"\n■ QUOTA / RATE_LIMIT · {duration:.0f}s{tok_label}{ses_suffix}", flush=True)
        if session_id:
            print(f"↻ сессия сохранена: продолжи через opencode-worker --session {session_id}", flush=True)
        if errors:
            print(f"error: {errors[-1]}", flush=True)
        if response:
            print(response, flush=True)
        return 5
    if errors or child_status != 0:
        if not saw_json_event and not response and not errors:
            print(f"\n■ поток opencode оборвался (exit {child_status}) · {duration:.0f}s{ses_suffix}", flush=True)
            return 3
        print(f"\n■ ERROR (exit {child_status}) · {duration:.0f}s{tok_label}{ses_suffix}", flush=True)
        for err in errors:
            print(f"error: {err}", flush=True)
        if response:
            print(response, flush=True)
        return 1
    if not response:
        print(f"\n■ EMPTY (пустой ответ) · {duration:.0f}s{tok_label}{ses_suffix}", flush=True)
        return 4

    print(f"\n■ SUCCESS · {duration:.0f}s{tok_label}{ses_suffix}", flush=True)
    print(response, flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-C", "--cwd", type=Path, default=Path.cwd(), help="project directory")
    parser.add_argument(
        "--add-dir", action="append", type=Path, default=[], help="extra workspace/evidence directory (repeatable)"
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("OPENCODE_WORKER_MODEL") or None,
        help="explicit OpenCode model ID (provider/model[#variant] or OPENCODE_WORKER_MODEL)",
    )
    parser.add_argument("--family", choices=FAMILIES, default="neon", help="Gemini family for Google AI Ultra pool")
    parser.add_argument("--effort", "--variant", dest="effort", help="optional model variant suffix (#variant)")
    parser.add_argument("--agent", help="explicit OpenCode agent profile (overrides auditor/advisor/coder)")
    parser.add_argument("--timeout", default="60m", help="wall-clock timeout, e.g. 0, 60m, 1800 (default: 60m)")
    parser.add_argument("--session", "--conversation", dest="session", help="resume an OpenCode session by ID")
    parser.add_argument("--title", help="optional session title")
    parser.add_argument("-f", "--file", type=Path, help="read the task prompt from a UTF-8 file")
    parser.add_argument("--attach", action="append", type=Path, default=[], help="attach a file via opencode --file")
    parser.add_argument("--advisor", action="store_true", help="context-only advice without tools")
    parser.add_argument("--read-only", action="store_true", help="strict read-only audit (no edits, no shell)")
    parser.add_argument("--standalone", action="store_true", help="use a private OpenCode server instead of background service")
    parser.add_argument("--keep-session", action="store_true", help="keep session visible in OpenCode TUI (omit --archived)")
    parser.add_argument("--models", action="store_true", help="show selected Google Gemini model and available models")
    parser.add_argument("prompt", nargs="?")
    args = parser.parse_args(argv)

    if args.models:
        try:
            explicit_effort = normalize_effort(args.effort, None if args.model else args.family)
        except ValueError as exc:
            parser.error(str(exc))
        models = available_models(standalone=args.standalone)
        google_models = [m for m in models if is_google_gemini_model(m)]
        selected = args.model or resolve_opencode_model(args.family, models, effort=args.effort)
        if selected:
            if args.model and explicit_effort and "#" not in selected:
                selected = f"{selected}#{explicit_effort}"
            print(f"selected: {selected}")
        else:
            print(
                f"selected: <none for family '{args.family}' — connect 'Google AI Ultra plan' in OpenCode first>"
            )
        if google_models:
            print("\nGoogle / Gemini models:")
            for slug in google_models:
                print(f"  {slug}")
        elif models:
            print("\nNo Google AI Ultra / Gemini models authenticated yet.")
            print("Connect via: opencode  -> /connect -> Google AI Ultra plan (or 'opencode auth login')")
        else:
            print("\nModel list unavailable. Check that 'opencode' is installed and reachable.")
        go_models = [m for m in models if m.startswith("opencode-go/")]
        other_models = [m for m in models if m not in google_models and m not in go_models]
        if go_models:
            print("\nOpenCode Go models:")
            for slug in go_models:
                print(f"  {slug}")
        if other_models:
            print("\nOther models:")
            for slug in other_models:
                print(f"  {slug}")
        return 0

    if os.environ.get("AGENT_ORCHESTRATION_WORKER") == "1":
        parser.error("delegation from an external worker is disabled")
    if args.advisor and args.read_only:
        parser.error("use either --advisor or --read-only, not both")
    try:
        timeout_seconds = parse_timeout(args.timeout)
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
    attach_files: list[Path] = []
    for raw_attach in args.attach:
        resolved = raw_attach.expanduser().resolve()
        if not resolved.is_file():
            parser.error(f"attached file not found: {resolved}")
        attach_files.append(resolved)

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

    if args.model:
        explicit_effort = normalize_effort(args.effort, None)
        model = args.model
        if explicit_effort and "#" not in model:
            model = f"{model}#{explicit_effort}"
    else:
        try:
            normalize_effort(args.effort, args.family)
        except ValueError as exc:
            parser.error(str(exc))
        models = available_models(standalone=args.standalone)
        model = resolve_opencode_model(args.family, models, effort=args.effort)
        if not model:
            parser.error(
                f"no Google Gemini model for family '{args.family}' found in 'opencode models'. "
                "Connect your personal Google AI Ultra plan in OpenCode (/connect -> Google AI Ultra plan) "
                "or pass --model explicitly."
            )

    agent = select_agent(args.agent, advisor=args.advisor, read_only=args.read_only)
    command = [
        opencode_executable(),
        "run",
        "--format",
        "json",
        "--auto",
        "--model",
        model,
        "--agent",
        agent,
    ]
    if args.standalone:
        command.append("--standalone")
    if args.session:
        command += ["--session", args.session]
    elif not args.keep_session:
        command.append("--archived")
    if args.title:
        command += ["--title", args.title]
    for attach in attach_files:
        command += ["--file", str(attach)]
    command += ["--", prompt]

    return stream_run(
        command,
        cwd=cwd,
        model=model,
        agent=agent,
        timeout_seconds=timeout_seconds,
    )


if __name__ == "__main__":
    sys.exit(main())
