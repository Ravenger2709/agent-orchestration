"""What the user asked for in a Claude Code or Antigravity session, as requirements for the reviewer.

Only the user's own words travel: prompts, messages sent mid-turn, answers to the agent's questions and
plans the user approved. The agent's narration and claims stay out, since a reviewer shown the author's
account of a change finds fewer of its bugs (framing and anchoring effects).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .common import CLAUDE_HOME

SYSTEM_BLOCK = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
COMMAND = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
NOT_PROMPTS = (
    "<task-notification>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<local-command-caveat>",
    "<bash-stdout>",
    "<user-memory-input>",
)
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
AG_EDIT_TOOLS = {"write_file", "write_to_file", "edit_file", "replace_file_content", "multi_replace_file_content"}
AG_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
AG_METADATA = re.compile(r"<ADDITIONAL_METADATA>\s*(.*?)\s*</ADDITIONAL_METADATA>", re.DOTALL)
AG_SETTINGS = re.compile(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", re.DOTALL)
AG_LOCAL_TIME = re.compile(r"^The current local time is:.*$", re.MULTILINE)
AG_MENTION_INTRO = re.compile(r"^The user has mentioned some items in the form @\[ITEM\][^\n]*$", re.MULTILINE)
SECRETS = [
    re.compile(r"\b(sk|rk|pk)-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_-]{30,}"),  # Telegram bot tokens
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key)['\"]?\s*[=:]\s*['\"]?[^\s'\",}{]{8,}"),
]
PROMPT_LIMIT = 6000
TOTAL_LIMIT = 45000


@dataclass
class Session:
    path: Path | None = None
    prompts: list[tuple[str, str]] = field(default_factory=list)  # (time, text)
    answers: list[str] = field(default_factory=list)
    plans: list[str] = field(default_factory=list)
    written: set[str] = field(default_factory=set)  # absolute paths the session's edit tools wrote
    # Absolute path → the checkpoint file holding it before the session's first edit; None for a file it created.
    originals: dict[str, str | None] = field(default_factory=dict)


def find(session_id: str | None) -> Path | None:
    if not session_id:
        return None
    for path in (CLAUDE_HOME / "projects").glob(f"*/{session_id}.jsonl"):
        return path
    return None


def find_antigravity(conversation_id: str | None) -> Path | None:
    if not conversation_id or "/" in conversation_id or "\\" in conversation_id or conversation_id in {".", ".."}:
        return None
    app_data = Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or Path.home() / ".gemini" / "antigravity")
    logs = app_data / "brain" / conversation_id / ".system_generated" / "logs"
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        candidate = logs / name
        if candidate.exists():
            return candidate
    return None


def active_session() -> tuple[str | None, Path | None]:
    """Current agent session id and transcript path across Claude Code and Antigravity.

    When both env vars are set (for instance Antigravity launched from a Claude terminal, or `claude`
    invoked from Antigravity), prefer whichever transcript was updated most recently.
    """
    claude_id = os.environ.get("CLAUDE_CODE_SESSION_ID") or None
    ag_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or None
    if claude_id and not ag_id:
        return claude_id, find(claude_id)
    if ag_id and not claude_id:
        return f"ag-{ag_id}", find_antigravity(ag_id)
    if claude_id and ag_id:
        c_path = find(claude_id)
        a_path = find_antigravity(ag_id)
        if c_path and a_path:
            try:
                if a_path.stat().st_mtime >= c_path.stat().st_mtime:
                    return f"ag-{ag_id}", a_path
                return claude_id, c_path
            except OSError:
                pass
        if a_path:
            return f"ag-{ag_id}", a_path
        if c_path:
            return claude_id, c_path
        if os.environ.get("ANTIGRAVITY_AGENT"):
            return f"ag-{ag_id}", None
        return claude_id, None
    return None, None


def local_time(stamp: str) -> str:
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return stamp[:16].replace("T", " ")


def redact(text: str) -> str:
    for pattern in SECRETS:
        text = pattern.sub(lambda m: (m.group(1) + m.group(2) + "«скрыто»") if m.lastindex == 2 else "«скрыто»", text)
    return text


def clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n…[вырезано {len(text) - limit} символов]…\n{text[-half:]}"


def entries(path: Path) -> Iterator[dict[str, Any]]:
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(block.get("text") or "")
        elif block.get("type") in {"image", "document"}:
            parts.append("[вложение]")
    return "\n".join(parts)


def as_prompt(raw: str) -> str | None:
    text = SYSTEM_BLOCK.sub("", raw).strip()
    if not text or text.startswith(NOT_PROMPTS):
        return None
    if name := COMMAND.search(text):
        args = ARGS.search(text)
        return f"{name.group(1).strip()} {args.group(1).strip() if args else ''}".strip()
    return text


def ag_prompt(entry: dict[str, Any]) -> str | None:
    raw = AG_SETTINGS.sub("", str(entry.get("content") or "")).strip()
    if match := AG_REQUEST.search(raw):
        body = match.group(1).strip()
        if meta := AG_METADATA.search(raw):
            extra = AG_MENTION_INTRO.sub("", AG_LOCAL_TIME.sub("", meta.group(1))).strip()
            if extra:
                body = f"{body}\n\n{extra}" if body else extra
    else:
        body = raw
    if entry.get("media"):
        body = f"[вложение]\n{body}" if body else "[вложение]"
    return body or None


def read(path: Path | None) -> Session:
    session = Session(path=path)
    if path is None or not path.exists():
        return session
    pending: dict[str, tuple[str, Any]] = {}
    pending_ag: dict[int, tuple[str, Any]] = {}
    ag_resp_idx = 0
    seen: set[str] = set()
    earliest: dict[str, tuple[int, str | None]] = {}

    def checkpoint(path: Any, backup: Any) -> None:
        if not path or not isinstance(backup, dict):
            return
        version = int(backup.get("version") or 0)
        if path not in earliest or version < earliest[path][0]:
            earliest[path] = (version, backup.get("backupFileName"))

    def add_prompt(stamp: str, text: str | None) -> None:
        if text and text not in seen:
            seen.add(text)
            session.prompts.append((local_time(stamp), text))

    for entry in entries(path):
        if entry.get("isSidechain"):
            continue
        kind = entry.get("type")
        if kind == "USER_INPUT":
            pending_ag.clear()
            ag_resp_idx = 0
            if entry.get("source") in (None, "USER_EXPLICIT"):
                add_prompt(entry.get("created_at") or "", ag_prompt(entry))
            continue
        if kind == "PLANNER_RESPONSE":
            pending_ag.clear()
            ag_resp_idx = 0
            for idx, call in enumerate(entry.get("tool_calls") or []):
                if not isinstance(call, dict):
                    continue
                name, raw_args = call.get("name"), call.get("args")
                if isinstance(raw_args, str):
                    try:
                        parsed = json.loads(raw_args)
                    except ValueError:
                        parsed = {}
                    data = parsed if isinstance(parsed, dict) else {}
                elif isinstance(raw_args, dict):
                    data = raw_args
                else:
                    data = {}
                if name in AG_EDIT_TOOLS:
                    target = data.get("Path") or data.get("TargetFile") or data.get("AbsolutePath")
                    if isinstance(target, str) and target:
                        session.written.add(os.path.normpath(target))
                elif name in {"ask_question", "exit_plan_mode"}:
                    pending_ag[idx] = (name, data)
            continue
        if kind == "GENERIC":
            item = pending_ag.pop(ag_resp_idx, None)
            ag_resp_idx += 1
            if item is not None and entry.get("status") != "ERROR":
                name, data = item
                if name == "exit_plan_mode":
                    plan = str(data.get("plan") or "").strip()
                    if plan:
                        session.plans.append(plan)
                elif name == "ask_question":
                    result = str(entry.get("content") or "").strip()
                    if result:
                        questions = [str(q.get("question") or "") for q in data.get("questions") or [] if isinstance(q, dict)]
                        session.answers.append(f"Вопрос агента: {' / '.join(questions)}\nОтвет пользователя: {result}")
            continue
        pending_ag.clear()
        ag_resp_idx = 0
        stamp = entry.get("timestamp") or ""
        message = entry.get("message") or {}
        content = message.get("content")
        if kind == "file-history-delta":
            checkpoint(entry.get("trackingPath"), entry.get("backup"))
        elif kind == "file-history-snapshot":
            for path, backup in ((entry.get("snapshot") or {}).get("trackedFileBackups") or {}).items():
                checkpoint(path, backup)
        elif kind == "attachment":
            attachment = entry.get("attachment") or {}
            origin = (attachment.get("origin") or {}).get("kind")
            if attachment.get("type") == "queued_command" and origin in (None, "human"):
                add_prompt(stamp, as_prompt(text_of(attachment.get("prompt"))))
        elif kind == "user":
            if entry.get("isMeta") or entry.get("isCompactSummary"):
                continue
            blocks = content if isinstance(content, list) else []
            results = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"]
            for block in results:
                tool = pending.pop(str(block.get("tool_use_id")), None)
                if tool is not None:
                    answer_of(session, tool, block)
            origin = (entry.get("origin") or {}).get("kind")
            if not results and origin in (None, "human"):
                add_prompt(stamp, as_prompt(text_of(content)))
        elif kind == "assistant" and isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name, data = block.get("name"), block.get("input") or {}
                if name in EDIT_TOOLS:
                    target = data.get("file_path") or data.get("notebook_path")
                    if target:
                        session.written.add(os.path.normpath(target))
                elif name in {"AskUserQuestion", "ExitPlanMode"}:
                    pending[str(block.get("id"))] = (name, data)
    session.originals = {path: name for path, (_, name) in earliest.items()}
    return session


def answer_of(session: Session, tool: tuple[str, Any], block: dict[str, Any]) -> None:
    name, data = tool
    result = text_of(block.get("content")).strip()
    if name == "ExitPlanMode":
        plan = str(data.get("plan") or "").strip()
        if plan and not block.get("is_error"):
            session.plans.append(plan)
        return
    questions = [str(q.get("question") or "") for q in data.get("questions") or [] if isinstance(q, dict)]
    session.answers.append(f"Вопрос агента: {' / '.join(questions)}\nОтвет пользователя: {result}")


def requirements_markdown(session: Session) -> str:
    """The user's side of the session for the reviewer's prompt, secrets masked, within TOTAL_LIMIT."""
    if not session.prompts:
        return ""
    prompts = [(stamp, clip(redact(text), PROMPT_LIMIT)) for stamp, text in session.prompts]
    # Over budget, the oldest prompts after the first shrink first: the first sets the task, the last refine it.
    budget = TOTAL_LIMIT - sum(len(t) for _, t in prompts)
    for index in range(1, len(prompts) - 1):
        if budget >= 0:
            break
        stamp, text = prompts[index]
        shorter = clip(text, 400)
        budget += len(text) - len(shorter)
        prompts[index] = (stamp, shorter)
    lines = [f"[{n}] {stamp}\n{text}\n" for n, (stamp, text) in enumerate(prompts, 1)]
    if session.answers:
        lines.append("Ответы пользователя на вопросы агента:")
        lines += [clip(redact(a), 1500) + "\n" for a in session.answers[-10:]]
    if session.plans:
        lines.append("План, который пользователь одобрил:")
        lines.append(clip(redact(session.plans[-1]), 8000))
    return "\n".join(lines).strip()
