#!/usr/bin/env python3
"""Codex как внешний субагент: Terra для разведки, Sol для бэкенда, Astra для сложных задач.

    codex-agent -C /abs/project "задача"
    codex-agent -C /abs/project --sol "тяжёлый баг"
    codex-agent -C /abs/project --backend -f /abs/task.md
    codex-agent -C /abs/project --backend --astra -f /abs/hard.md
    codex-agent --resume <run> "уточнение"

Codex использует песочницу read-only для разведки и workspace-write для бэкенда, без повышения прав и без
пользовательской конфигурации Codex. Печатает по строке на шаг, в конце итог, правки в дереве и отчёт целиком; всё лежит
в ~/.claude/codex-agent/runs/<run>/.

Код выхода: 0 — отчёт есть, 1 — Codex упал, 2 — неверные аргументы, 3 — закончил без отчёта,
124 — таймаут, 130 — прерван.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "codex-review" / "lib"))
try:
    from codex_review.common import (  # noqa: E402
        CODEX_FALLBACKS,
        EFFORTS,
        codex_context_window,
        resolve_codex_family,
    )
except ModuleNotFoundError:
    EFFORTS = ("low", "medium", "high", "xhigh", "max")
    CODEX_FALLBACKS = {"terra": ("gpt-6.1-terra", 500_000), "sol": ("gpt-6.2-sol", 500_000), "astra": ("gpt-6.2-astra", 272_000)}

    def _read_models(cache_path: Path | None = None) -> list[dict[str, Any]]:
        path = cache_path or Path(os.environ.get("CODEX_MODELS_CACHE") or Path.home() / ".codex" / "models_cache.json")
        try:
            data = json.loads(path.expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        models = data.get("models") if isinstance(data, dict) else None
        return [m for m in (models or []) if isinstance(m, dict) and isinstance(m.get("slug"), str) and m.get("visibility") != "hide"]

    def codex_context_window(slug: str, cache_path: Path | None = None) -> int | None:
        for m in _read_models(cache_path):
            w = m.get("context_window")
            if m["slug"] == slug and type(w) is int and w > 0:
                return w
        return dict(CODEX_FALLBACKS.values()).get(slug)

    def resolve_codex_family(family: str, cache_path: Path | None = None) -> tuple[str, int | None]:
        if override := os.environ.get(f"CODEX_{family.upper()}_MODEL"):
            return override, codex_context_window(override, cache_path)
        pat = re.compile(rf"gpt-(\d+)(?:\.(\d+))?(?:\.(\d+))?-{re.escape(family)}")
        best = None
        for m in _read_models(cache_path):
            if match := pat.fullmatch(m["slug"]):
                ver = tuple(int(p or 0) for p in match.groups())
                prio = m.get("priority")
                key = (*ver, -prio if type(prio) is int else float("-inf"))
                if best is None or key > best[0]:
                    best = key, m
        if best is None:
            return CODEX_FALLBACKS[family]
        w = best[1].get("context_window")
        return best[1]["slug"], (w if type(w) is int and w > 0 else None)

FAMILY_EFFORTS = {"terra": "xhigh", "sol": "high", "astra": "high"}
SERVICE_TIERS = {"standard": "default", "ultrafast": "ultrafast"}
RUNS = Path(os.environ.get("CODEX_AGENT_HOME") or Path.home() / ".claude" / "codex-agent") / "runs"
KEEP_DAYS = 7
IDLE_NOTE = 60.0  # секунд тишины до строки «… думает», чтобы живой вывод не казался зависшим
TASK_FILE_LIMIT = 400_000
# Повтор на том же аккаунте разрешён только при явном --busy-wait и только для временной занятости.
BUSY = re.compile(r"\b429\b|too many requests", re.IGNORECASE)
QUOTA = re.compile(
    r"quota|(?:usage|spend(?:ing)?)[_ -]limit|insufficient[_ -](?:funds|credits)|"
    r"billing|out of credits|resource[_ -]exhausted", re.IGNORECASE,
)
MAX_BUSY_RETRIES = 2
BUSY_PAUSE = (15.0, 90.0)  # первая и самая длинная пауза между попытками, секунд
CONTINUE_AFTER_BUSY = "Продолжи ту же задачу с места, где остановился."

# Как в codex-review: голый агент без аккаунтных коннекторов, браузера, плагинов и хуков.
DISABLED_FEATURES = (
    "apps", "plugins", "remote_plugin", "browser_use", "browser_use_external", "computer_use", "image_generation",
    "multi_agent", "goals", "hooks", "tool_suggest", "in_app_browser", "skill_search", "sleep_tool",
)  # fmt: skip
CONTEXT = ("model_context_window=750000", "model_auto_compact_token_limit=700000")
MCP_SERVER_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
ALLOWED_MCP_KEYS = frozenset({
    "command", "args", "disabled_tools", "enabled_tools", "env",
    "startup_timeout_sec", "tool_timeout_sec", "default_tools_approval_mode",
})
MCP_APPROVAL_MODES = frozenset({"auto", "prompt", "writes", "approve"})

FRONT_EXT = {".tsx", ".jsx", ".vue", ".svelte", ".astro", ".css", ".scss", ".sass", ".less", ".html", ".htm"}
FRONT_DIRS = {
    "frontend", "front", "client", "web", "webapp", "ui", "components", "pages", "static", "public", "styles",
    "assets", "templates", "miniapp", "mini-app", "mini_app",
}  # fmt: skip

SHELL_WRAPPER = re.compile(r"""^/bin/(?:ba|z)?sh -l?c (?:'(.*)'|"(.*)")$""", re.DOTALL)

COMMON_HEAD = """Тебя запустил другой агент-оркестратор без интерактива: отчёт читает он. \
Правила длины и оформления для пользовательского чата неприменимы: пиши отчёт настолько полным, \
насколько нужно для точности, но без воды. Внешних агентов, команды делегирования и другие модели не запускай. \
Пуш, слияние, деплой, доступ к production, смена аккаунта и изменение глобальных настроек или лимитов запрещены."""

EXPLORE_RULES = """Ты — субагент-разведчик. {head}

Правила этого запуска:
- Это разведка в песочнице read-only. Изучи файлы и запусти проверки, которые выполняются при этих ограничениях.
- Работай автономно, вопросов не задавай. При неоднозначности выбери разумную трактовку и отметь её в отчёте.
- Рамки: проект {dir} и пути, прямо названные в задаче. Окружение, процессы, ~/.codex, ~/.claude, ~/.gemini и посторонние \
папки не исследуй, если задача их не называет.
- Ищи через rg, читай нужные диапазоны, а не файлы целиком. Каждый вывод подкрепляй кодом или запуском, а не \
догадкой.
- Никогда не умалчивай о проблемах: если нужный файл, инструмент, тест, поиск или сервис недоступен, упал или был \
пропущен — укажи это прямо в отчёте.

Отчёт — твоё последнее сообщение, объём по вопросу: на узкий вопрос — несколько строк, разбор механизма — подробно.
1. Прямой ответ на вопрос задачи — первым абзацем.
2. Факты со ссылками путь:строка (пути от корня проекта) и короткими цитатами кода там, где они доказывают вывод.
3. Отдели проверенное (прочитал код, запустил команду) от предположений.
4. Что не удалось проверить и почему."""

BACKEND_RULES = """Ты — субагент, который делает бэкенд. {head}

Правила этого запуска:
- По умолчанию делай бэкенд по задаче (серверный код, API, базы и миграции, фоновые задачи, CLI и скрипты, тесты к ним) \
и не трогай фронтенд без прямой просьбы в задаче. Если в задаче прямо поручена часть фронтенда — инженерная логика \
(стейт, стриминг, API-клиент, хуки, типы, баги логики) или сборка экрана строго из указанных готовых компонентов/токенов \
UI-кита — делай ровно её по спеке, не придумывая новый дизайн, стили и UX-тексты от себя. Всё, что в задаче не поручено \
(дизайн, вёрстку с нуля, копирайт), не трогай — опиши в отчёте, что нужно доделать оркестратору.
- Правь код только внутри {dir}. Не коммить, не пушь, не создавай ветки и worktree, не деплой. Доставку выполняет \
оркестратор после проверки. Можно ставить зависимости, поднимать базу и сервисы для тестов. \
Что запустил в фоне, останови до отчёта.
- Работай автономно, вопросов не задавай. При неоднозначности выбери разумный вариант и отметь его в отчёте.
- Минимальный дифф в стиле соседнего кода, комментарии — только там, где без них непонятно. Не ослабляй и не \
удаляй тесты ради зелёного прогона.
- Проверь правку только относящимися к ней точечными тестами и линтом (или командами из спеки). Не раздувай проверки \
сверх задачи: не пиши лишние тесты, не гоняй весь проект и не запускай браузер или скриншоты без прямой просьбы.
- Никогда не умалчивай о проблемах: если нужный файл, инструмент, тест, поиск или сервис недоступен, упал или был \
пропущен — укажи это прямо в отчёте.

Отчёт — твоё последнее сообщение:
1. Что сделано — одним абзацем.
2. Изменённые файлы: путь — что поменялось.
3. Чем проверил и результат (команда → итог); что не проверил и почему.
4. Что осталось: фронт, миграции, конфиги, риски."""

RESUME_HEAD = "Продолжение той же задачи. Ниже правила этого хода — они заменяют прежние, — затем уточнение."


def rules(mode: str, workdir: Path) -> str:
    template = BACKEND_RULES if mode == "backend" else EXPLORE_RULES
    return template.format(head=COMMON_HEAD, dir=workdir)


def build_prompt(mode: str, workdir: Path, task: str, resumed: bool) -> str:
    if resumed:
        return f"{RESUME_HEAD}\n\n{rules(mode, workdir)}\n\n## Уточнение\n\n{task}\n"
    return f"{rules(mode, workdir)}\n\n## Задача\n\n{task}\n"


def pick_model(args: argparse.Namespace, parent: dict[str, Any] | None) -> tuple[str, str, int | None]:
    family = "terra"
    if args.astra:
        family = "astra"
    elif not args.terra and (args.sol or args.backend):
        family = "sol"

    if parent and not (args.sol or args.astra or args.backend or args.terra):
        name, effort = parent["model"], parent["effort"]
        window = codex_context_window(name)
    else:
        name, window = resolve_codex_family(family)
        effort = FAMILY_EFFORTS[family]
    if args.model:
        name, window = args.model, codex_context_window(args.model)
    elif args.speed == "ultrafast":
        name, window = resolve_codex_family("sol")
    return name, args.effort or effort, window


def config_path() -> Path:
    if override := os.environ.get("CODEX_AGENT_CONFIG"):
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "agent-orchestration" / "codex-agent.json"


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def load_allowed_mcp_servers(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Загружает allowlist локальных stdio MCP из codex-agent.json (без remote URL)."""
    target = path or config_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise UsageError(f"не прочитать конфиг {target}: {exc}") from None
    if not isinstance(raw, dict):
        raise UsageError(f"конфиг {target} должен быть JSON-объектом")
    servers = raw.get("mcp_servers")
    if servers is None:
        return {}
    if not isinstance(servers, dict):
        raise UsageError(f"mcp_servers в {target} должен быть объектом")

    validated: dict[str, dict[str, Any]] = {}
    for name, spec in servers.items():
        if not isinstance(name, str) or not MCP_SERVER_NAME.fullmatch(name):
            raise UsageError(f"недопустимое имя MCP-сервера в {target}: {name!r}")
        if not isinstance(spec, dict):
            raise UsageError(f"MCP-сервер {name!r} в {target} должен быть объектом")
        extra = set(spec) - ALLOWED_MCP_KEYS
        if extra:
            raise UsageError(f"неразрешённые поля у MCP-сервера {name!r}: {', '.join(sorted(extra))}")
        command = spec.get("command")
        if not isinstance(command, str) or not command.strip():
            raise UsageError(f"MCP-сервер {name!r} в {target} требует непустой command")
        clean: dict[str, Any] = {"command": command}
        for list_key in ("args", "disabled_tools", "enabled_tools"):
            if list_key in spec:
                if not _is_str_list(spec[list_key]):
                    raise UsageError(f"{list_key} у MCP-сервера {name!r} должен быть списком строк")
                clean[list_key] = list(spec[list_key])
        if "env" in spec:
            env_map = spec["env"]
            if not isinstance(env_map, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env_map.items()):
                raise UsageError(f"env у MCP-сервера {name!r} должен быть словарём строк")
            clean["env"] = dict(env_map)
        for num_key in ("startup_timeout_sec", "tool_timeout_sec"):
            if num_key in spec:
                val = spec[num_key]
                if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
                    raise UsageError(f"{num_key} у MCP-сервера {name!r} должен быть положительным числом")
                clean[num_key] = val
        if "default_tools_approval_mode" in spec:
            mode_val = spec["default_tools_approval_mode"]
            if mode_val not in MCP_APPROVAL_MODES:
                allowed = ", ".join(sorted(MCP_APPROVAL_MODES))
                raise UsageError(f"default_tools_approval_mode у MCP-сервера {name!r} должен быть одним из: {allowed}")
            clean["default_tools_approval_mode"] = mode_val
        validated[name] = clean
    return validated


def _toml_value(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        items = [f"{json.dumps(str(k), ensure_ascii=False)}={_toml_value(v)}" for k, v in value.items()]
        return "{" + ", ".join(items) + "}"
    raise ValueError(f"unsupported TOML value type: {type(value).__name__}")


def mcp_config_arg(mcp_servers: dict[str, dict[str, Any]]) -> str:
    if not mcp_servers:
        return "mcp_servers={}"
    return f"mcp_servers={_toml_value(mcp_servers)}"


def codex_command(
    workdir: Path,
    answer: Path,
    thread: str | None,
    model: tuple[str, str, int | None],
    speed: str,
    mode: str,
    mcp_servers: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    # `exec resume` принимает конфигурацию песочницы через -c, а рабочую папку получает через cwd.
    name, effort, window = model
    command = ["codex", "exec", *(["resume", thread] if thread else []), "--ignore-user-config"]
    command += ["--skip-git-repo-check", *([] if thread else ["-C", str(workdir)])]
    sandbox = "workspace-write" if mode == "backend" else "read-only"
    command += [
        "-c", f'sandbox_mode="{sandbox}"',
        "-c", "sandbox_workspace_write.network_access=false",
        "-c", 'approval_policy="never"',
        "-c", 'web_search="disabled"',
        "-c", mcp_config_arg(mcp_servers or {}),
        "-m", name, "-c", f'model_reasoning_effort="{effort}"',
    ]
    command += ["-c", f'service_tier="{SERVICE_TIERS[speed]}"']
    context = CONTEXT
    if name.endswith("-astra") or (window is not None and window < 500_000):
        context = (f"model_context_window={window or CODEX_FALLBACKS['astra'][1]}",)
    for item in context:
        command += ["-c", item]
    for feature in DISABLED_FEATURES:
        command += ["--disable", feature]
    return [*command, "--json", "-o", str(answer), "-"]


# Run folders ------------------------------------------------------------------------------------------------------


class UsageError(Exception):
    """Неверный вызов: одна строка в stderr и код 2."""


def new_run_id(label: str | None) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", (label or "").lower()).strip("-")[:24]
    return "-".join(part for part in (time.strftime("%y%m%d-%H%M%S"), slug, secrets.token_hex(2)) if part)


def prune() -> None:
    if not RUNS.is_dir():
        return
    cutoff = time.time() - KEEP_DAYS * 86400
    for folder in RUNS.iterdir():
        try:
            if folder.is_dir() and folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue


def read_meta(folder: Path) -> dict[str, Any] | None:
    try:
        return json.loads((folder / "meta.json").read_text())
    except (OSError, ValueError):
        return None


def find_run(key: str) -> dict[str, Any]:
    """Прошлый запуск по id, его уникальному началу или по thread id Codex."""
    if not RUNS.is_dir():
        raise UsageError(f"--resume: запусков нет ({RUNS})")
    exact = RUNS / key
    if exact.is_dir() and (meta := read_meta(exact)):
        return meta
    hits = [
        m for f in sorted(RUNS.iterdir()) if (m := read_meta(f)) and (m["id"].startswith(key) or m.get("thread") == key)
    ]
    if not hits:
        raise UsageError(f"--resume: запуск {key!r} не найден")
    if len({m["id"] for m in hits}) > 1:
        raise UsageError(f"--resume: {key!r} подходит к нескольким запускам: {', '.join(m['id'] for m in hits)}")
    return hits[0]


# Changes in the tree ----------------------------------------------------------------------------------------------


def git_state(workdir: Path) -> tuple[Path, dict[str, tuple[str, int, int]]] | None:
    """Корень репо и пути из git status (от корня) со статусом, mtime и размером: правка уже грязного файла видна."""
    try:
        out = subprocess.run(
            ["git", "-C", str(workdir), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout  # fmt: skip
        top = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    state: dict[str, tuple[str, int, int]] = {}
    entries = out.split("\0")
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        if "R" in status or "C" in status:
            index += 1  # следом идёт старое имя
        try:
            stat = (Path(top) / path).stat()
            state[path] = (status, stat.st_mtime_ns, stat.st_size)
        except OSError:
            state[path] = (status, 0, -1)
    return Path(top), state


def looks_frontend(path: str) -> bool:
    parts = Path(path).parts
    return Path(path).suffix.lower() in FRONT_EXT or any(part.lower() in FRONT_DIRS for part in parts[:-1])


# Live output ------------------------------------------------------------------------------------------------------


def short(text: str, limit: int = 180) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def clean_command(command: str) -> str:
    """`/bin/zsh -lc 'rg -n x'` так, как его пишет Codex, показывается как `rg -n x`."""
    match = SHELL_WRAPPER.match(command.strip())
    if not match:
        return command
    if match.group(1) is not None:
        return match.group(1).replace("'\\''", "'").replace("'\"'\"'", "'")
    return re.sub(r'\\([\\"$`])', r"\1", match.group(2))


def duration(seconds: float) -> str:
    minutes, sec = divmod(int(seconds), 60)
    return f"{minutes}m{sec:02d}s" if minutes else f"{sec}s"


def tokens(count: int) -> str:
    return f"{count / 1000:.0f}k" if count >= 1000 else str(count)


class Run:
    def __init__(self, base: Path, started: float):
        self.base = base  # от чего считать пути правок: корень репо или папка запуска
        self.started = started
        self.thread: str | None = None
        self.usage: dict[str, Any] | None = None
        self.errors: list[str] = []
        self.failed = False
        self.fatal = ""  # сообщение turn.failed: ранние 429 CLI повторяет сам, причину конца хода задаёт оно
        self.edited: list[str] = []
        self.last_message = ""
        self.pending = ""  # промежуточная реплика: печатается, только если за ней были шаги, финальную покажет отчёт
        self.worked = False  # Codex успел что-то сделать: после 429 продолжаем его диалог, а не начинаем заново
        self.lock = threading.Lock()
        self.last_print = time.time()

    def busy(self, code: int) -> bool:
        """Попытка упала на 429 — у аккаунта заняты параллельные слоты, — а не на лимите расхода или своей ошибке."""
        text = self.fatal or (self.errors[-1] if self.errors else "")
        return (code != 0 or self.failed) and bool(BUSY.search(text)) and not any(
            QUOTA.search(message) for message in (text, *self.errors)
        )

    def retry(self) -> None:
        self.failed = False
        self.fatal = ""
        self.errors = []
        self.pending = ""

    def say(self, line: str) -> None:
        with self.lock:
            print(line, flush=True)
            self.last_print = time.time()

    def flush_pending(self) -> None:
        if self.pending:
            self.say(f"» {short(self.pending, 240)}")
            self.pending = ""

    def relative(self, path: str) -> str:
        try:
            return str(Path(path).resolve().relative_to(self.base.resolve()))
        except (ValueError, OSError):
            return path

    def event(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        item = event.get("item") or {}
        item_type = item.get("type")
        if kind == "item.started" or (kind == "item.completed" and item_type != "error"):
            self.worked = True
        if kind == "thread.started":
            self.thread = event.get("thread_id")
        elif kind == "item.started" and item_type == "command_execution":
            self.flush_pending()
            command = clean_command(str(item.get("command") or "")).strip().replace("\n", " ⏎ ")
            self.say(f"$ {short(command)}")
        elif kind == "item.completed" and item_type == "command_execution":
            code = item.get("exit_code")
            if code not in (0, None):
                self.say(f"  ✗ exit {code}")
        elif kind == "item.completed" and item_type == "agent_message":
            self.flush_pending()
            self.pending = self.last_message = str(item.get("text") or "")
        elif kind == "item.completed" and item_type == "reasoning":
            self.flush_pending()
            text = re.sub(r"\*\*", "", str(item.get("text") or ""))
            if text.strip():
                self.say(f"… {short(text, 200)}")
        elif kind == "item.completed" and item_type == "file_change":
            self.flush_pending()
            paths = [self.relative(str(c.get("path"))) for c in item.get("changes") or [] if c.get("path")]
            if item.get("status") == "failed":  # попытка закончилась, но патч не лёг; частичное увидит git_state
                self.say(f"  ✗ патч не применился: {', '.join(paths)}")
            else:
                self.edited += paths
                self.say(f"← {', '.join(paths)}")
        elif kind == "item.completed" and item_type == "web_search":
            self.flush_pending()
            self.say(f"✱ web: {short(str(item.get('query') or ''))}")
        elif kind == "item.completed" and item_type == "mcp_tool_call":
            self.flush_pending()
            self.say(f"· {item.get('server')}.{item.get('tool')}")
        elif kind == "item.completed" and item_type == "error":
            message = str(item.get("message") or "")
            if "unrecognized configuration" not in message:
                self.say(f"! {short(message, 300)}")
        elif kind == "turn.completed":
            self.usage = event.get("usage")
        elif kind in {"turn.failed", "error"}:
            error = event.get("error")
            message = str((error.get("message") if isinstance(error, dict) else error) or event.get("message") or "")
            if kind == "turn.failed":
                self.failed, self.fatal = True, message
            self.errors.append(message)
            self.say(f"! {short(message, 300)}")


# Main -------------------------------------------------------------------------------------------------------------


def busy_pauses() -> tuple[float, float]:
    """Первая и самая длинная пауза ожидания слота; тесты сокращают их через CODEX_AGENT_BUSY_PAUSE="0.1,0.2"."""
    raw = os.environ.get("CODEX_AGENT_BUSY_PAUSE")
    if not raw:
        return BUSY_PAUSE
    first, longest = (float(part) for part in raw.split(","))
    return first, longest


def execute(
    command: list[str], prompt: str, workdir: Path, run: Run, state: dict[str, Any], events: Any, stderr: Any,
    timeout_sec: float | None,
) -> int:  # fmt: skip
    """Одна попытка `codex exec`: события — в events.jsonl и живой вывод, результат — код выхода процесса."""
    process = subprocess.Popen(
        command, cwd=workdir, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
        env={**os.environ, "AGENT_ORCHESTRATION_WORKER": "1"},
        text=True, encoding="utf-8", errors="replace", start_new_session=True,
    )  # fmt: skip
    state["process"] = process
    timer = None
    if timeout_sec is not None:  # без --timeout работает сколько нужно
        timer = threading.Timer(max(0.0, timeout_sec), lambda: (state.__setitem__("timed_out", True), kill_tree(process.pid)))
        timer.daemon = True
        timer.start()
    try:
        if state["stopped"]:  # сигнал пришёл, пока процесс стартовал
            kill_tree(process.pid)
        assert process.stdin is not None and process.stdout is not None
        try:
            process.stdin.write(prompt)
            process.stdin.close()
        except BrokenPipeError:
            pass
        for line in process.stdout:
            events.write(line)
            events.flush()
            try:
                event = json.loads(line)
            except ValueError:
                if line.strip():
                    run.say(short(line, 300))
                continue
            try:
                run.event(event)
            except Exception as error:  # noqa: BLE001 — кривое событие не должно ронять запуск
                run.say(f"! событие не разобрано: {error!r}")
        return process.wait()
    finally:
        if timer is not None:
            timer.cancel()
        state["process"] = None
        if process.poll() is None:  # обёртка падает — Codex в своей сессии не должен остаться сиротой
            kill_tree(process.pid)
            process.wait()
        if process.stdout is not None:
            process.stdout.close()
        if process.stdin is not None and not process.stdin.closed:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass


def process_groups(root: int) -> set[int]:
    """Группа Codex и группы всех его потомков: команды Codex идут в своих группах и переживают killpg по Codex."""
    groups = {root}
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return groups
    children: dict[int, list[tuple[int, int]]] = {}
    for line in out.splitlines():
        fields = line.split()
        if len(fields) == 3 and all(field.isdigit() for field in fields):
            pid, ppid, pgid = map(int, fields)
            children.setdefault(ppid, []).append((pid, pgid))
    stack, seen = [root], {root}
    while stack:
        for pid, pgid in children.get(stack.pop(), []):
            if pid not in seen:
                seen.add(pid)
                groups.add(pgid)
                stack.append(pid)
    return groups


def signal_groups(groups: set[int], sig: int) -> set[int]:
    """Шлёт сигнал группам; возвращает те, что ещё есть."""
    alive = set()
    for group in groups:
        try:
            os.killpg(group, sig)
            alive.add(group)
        except (ProcessLookupError, PermissionError):
            continue
    return alive


def kill_tree(pid: int) -> None:
    """SIGTERM группе Codex и группам его команд, через 3 секунды SIGKILL тому, что осталось."""
    groups = signal_groups(process_groups(pid), signal.SIGTERM)
    for _ in range(30):
        if not groups:
            return
        time.sleep(0.1)
        groups = signal_groups(groups, 0)
    signal_groups(groups, signal.SIGKILL)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Codex как внешний субагент: разведка на Terra, бэкенд на Sol, сложные задачи на Astra.")
    parser.add_argument("prompt", nargs="?", help="задача; длинную — файлом через -f")
    parser.add_argument("-C", "--cd", dest="workdir", help="корень проекта, абсолютный путь")
    parser.add_argument("-f", "--file", help="файл с задачей (дописывается после prompt)")
    parser.add_argument("--backend", action="store_true", help="роль «делает бэкенд» вместо разведки (по умолчанию Sol high)")
    parser.add_argument("--sol", action="store_true", help="тяжёлый баг в разведке: Sol high вместо Terra (для --backend Sol уже по умолчанию)")
    parser.add_argument("--astra", action="store_true", help="сложная задача точечно: Astra high")
    parser.add_argument("--terra", action="store_true", help="с --backend: исполнитель на Terra xhigh, только механика по точной спеке")
    parser.add_argument(
        "--speed", choices=SERVICE_TIERS, default="standard",
        help="скорость этого запуска: standard (по умолчанию) или ultrafast (выбирает Sol, если не задан --model)",
    )
    parser.add_argument("--model", help="явный идентификатор модели Codex")
    parser.add_argument("--effort", choices=EFFORTS, help="уровень рассуждения")
    parser.add_argument("--models", action="store_true", help="показать выбранную модель каждого семейства")
    parser.add_argument("--resume", metavar="RUN", help="продолжить запуск: id, его начало или thread id")
    parser.add_argument("--name", help="метка в id запуска")
    parser.add_argument(
        "--timeout", type=float, help="минут до остановки (по умолчанию без ограничения)"
    )
    parser.add_argument(
        "--busy-wait", type=float, default=0,
        help=f"минут ждать при временной занятости (по умолчанию 0, максимум {MAX_BUSY_RETRIES} повторов)",
    )  # fmt: skip
    parser.add_argument("--dry-run", action="store_true", help="показать команду и промпт, Codex не запускать")
    args = parser.parse_args(argv)
    if sum(bool(flag) for flag in (args.sol, args.astra, args.terra)) > 1:
        parser.error("укажи максимум один флаг модели: --sol, --astra или --terra")
    if args.timeout is not None and args.timeout <= 0:
        parser.error("--timeout должен быть больше нуля")
    if args.busy_wait < 0:
        parser.error("--busy-wait не может быть отрицательным")
    if not args.models and not args.prompt and not args.file:
        parser.error("нужна задача: текст или -f файл")
    return args


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    if args.models:
        for family in FAMILY_EFFORTS:
            print(f"{family}: {resolve_codex_family(family)[0]}")
        return 0
    if not args.dry_run and os.environ.get("AGENT_ORCHESTRATION_WORKER") == "1":
        raise UsageError("delegation from an external worker is disabled")
    parent = find_run(args.resume) if args.resume else None
    if parent and not parent.get("thread"):
        raise UsageError(f"--resume: у запуска {parent['id']} нет thread id — Codex не стартовал, продолжать нечего")
    workdir_arg = args.workdir or (parent["dir"] if parent else None)
    if not workdir_arg:
        raise UsageError("нужен -C /abs/project")
    if not os.path.isabs(workdir_arg):
        raise UsageError(f"-C: нужен абсолютный путь, а не {workdir_arg!r}")
    workdir = Path(workdir_arg)
    if not workdir.is_dir():
        raise UsageError(f"-C: папки {workdir} нет")
    if parent and Path(parent["dir"]).resolve() != workdir.resolve():
        raise UsageError(f"--resume: запуск {parent['id']} шёл в {parent['dir']}, а не в {workdir}")

    task = args.prompt or ""
    if args.file:
        path = Path(args.file).expanduser()
        try:
            body = path.read_text()
        except OSError as error:
            raise UsageError(f"-f: не прочитать {path}: {error.strerror}") from None
        if len(body) > TASK_FILE_LIMIT:
            raise UsageError(f"-f: файл больше {TASK_FILE_LIMIT // 1000}k символов — сократи задачу")
        task = f"{task}\n\n{body}".strip()
    if not task.strip():
        raise UsageError("задача пустая")

    mode = "backend" if args.backend else "explore"
    model = pick_model(args, parent)
    mcp_servers = load_allowed_mcp_servers()
    thread = parent["thread"] if parent else None
    prompt = build_prompt(mode, workdir, task, resumed=bool(parent))
    run_id = new_run_id(args.name)
    if not args.dry_run:
        prune()
        # Параллельные запуски в одну секунду: папка занята — берём новый id, а не пишем в чужую.
        for _ in range(20):
            try:
                (RUNS / run_id).mkdir(mode=0o700, parents=True)
                break
            except FileExistsError:
                run_id = new_run_id(args.name)
        else:
            raise UsageError(f"не удалось занять свободную папку запуска в {RUNS}")
    folder = RUNS / run_id
    answer = folder / "answer.md"
    command = codex_command(workdir, answer, thread, model, args.speed, mode, mcp_servers=mcp_servers)
    if args.dry_run:
        print(shlex.join(command))
        print(f"\n--- prompt ({len(prompt)} символов) ---\n{prompt}")
        return 0

    (folder / "prompt.md").write_text(prompt)
    meta: dict[str, Any] = {
        "id": run_id, "dir": str(workdir), "mode": mode, "model": model[0], "effort": model[1], "speed": args.speed,
        "parent": parent["id"] if parent else None, "thread": thread, "status": "running", "started_at": time.time(),
    }  # fmt: skip
    write_meta(folder, meta)

    before = git_state(workdir)
    resumed = f" · продолжение {parent['id']}" if parent else ""
    sandbox = "workspace-write" if mode == "backend" else "read-only"
    print(f"codex {model[0]} · {model[1]} · {mode} · {sandbox} · {args.speed} · {workdir} · run {run_id}{resumed}", flush=True)

    run = Run(before[0] if before else workdir, meta["started_at"])
    state: dict[str, Any] = {"timed_out": False, "stopped": False, "process": None}
    halt = threading.Event()

    def stop(_signum: int, _frame: Any) -> None:
        state["stopped"] = True
        halt.set()
        if state["process"] is not None:
            kill_tree(state["process"].pid)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, stop)
    quiet = threading.Event()

    def idle() -> None:
        while not quiet.wait(5):
            if state["process"] is not None and time.time() - run.last_print >= IDLE_NOTE:
                run.say(f"… думает · {duration(time.time() - run.started)}")

    threading.Thread(target=idle, daemon=True).start()
    pause, max_pause = busy_pauses()
    waited, budget = 0.0, args.busy_wait * 60
    deadline = (time.monotonic() + args.timeout * 60) if args.timeout is not None else None
    attempt_command, attempt_prompt = command, prompt
    code = 0
    retries = 0
    try:
        with (folder / "events.jsonl").open("w") as events, (folder / "stderr.log").open("w") as stderr:
            while True:
                remaining = (deadline - time.monotonic()) if deadline is not None else None
                if remaining is not None and remaining <= 0:
                    state["timed_out"] = True
                    break
                attempt_started = time.monotonic()
                try:
                    code = execute(attempt_command, attempt_prompt, workdir, run, state, events, stderr, remaining)
                except OSError as error:
                    meta.update(status="error", error=str(error), finished_at=time.time())
                    write_meta(folder, meta)
                    print(f"■ ERROR · codex не запустился: {error}", flush=True)
                    return 1
                if state["timed_out"] or state["stopped"] or budget == 0 or not run.busy(code):
                    break
                waited += time.monotonic() - attempt_started  # сам запуск тоже ждёт: CLI повторяет 429 внутри
                if waited >= budget:
                    run.say(f"! слот у OpenAI не освободился за {duration(waited)} — сдаюсь")
                    break
                if retries >= MAX_BUSY_RETRIES:
                    run.say(f"! слот у OpenAI не освободился после {retries} повторов — сдаюсь")
                    break
                sleep_for = min(pause * random.uniform(0.7, 1.3), budget - waited)
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        state["timed_out"] = True
                        break
                    sleep_for = min(sleep_for, remaining)
                run.say(f"⏳ 429: слоты Codex заняты — жду {sleep_for:.0f} с · в очереди уже {duration(waited)}")
                if halt.wait(sleep_for):
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    state["timed_out"] = True
                    break
                waited += sleep_for
                retries += 1
                pause = min(pause * 1.6, max_pause)
                if run.worked and run.thread:  # оборвался посреди работы — продолжаем тот же диалог, а не заново
                    attempt_command = codex_command(workdir, answer, run.thread, model, args.speed, mode)
                    attempt_prompt = build_prompt(mode, workdir, CONTINUE_AFTER_BUSY, resumed=True)
                run.retry()
    finally:
        quiet.set()

    elapsed = time.time() - run.started
    text = answer.read_text().strip() if answer.exists() else ""
    if state["timed_out"]:
        status, exit_code = f"TIMEOUT · не уложился в {args.timeout:g} мин", 124
    elif state["stopped"]:
        status, exit_code = "STOPPED · прерван", 130
    elif code != 0 or run.failed:
        status, exit_code = f"ERROR · codex exit {code}", 1
    elif not text:
        status, exit_code = "EMPTY · закончил без отчёта, перезапусти", 3
    else:
        status, exit_code = "OK", 0

    usage = run.usage or {}
    spent = ""
    if usage:
        cached = int(usage.get("cached_input_tokens") or 0)
        spent = f" · {tokens(int(usage.get('input_tokens') or 0))} in ({tokens(cached)} кэш) · {tokens(int(usage.get('output_tokens') or 0))} out"

    # Правки Codex — только его патчи. Остальное, что поменялось в дереве за время запуска, ему не приписываем:
    # это могут быть его shell-команды, а могут быть оркестратор, который параллельно делает фронт, или другая сессия.
    patched = sorted(set(run.edited))
    other: list[str] = []
    after = git_state(workdir)
    if before is not None and after is not None:
        old, new = before[1], after[1]
        moved = {p for p, v in new.items() if old.get(p) != v} | {p for p in old if p not in new}
        other = sorted(moved - set(patched))

    meta.update(
        status=status.split(" ·")[0].lower(), exit_code=exit_code, codex_exit=code, thread=run.thread or thread,
        finished_at=time.time(), elapsed=round(elapsed, 1), usage=usage or None, patched=patched, other_changes=other,
        errors=run.errors[-5:], answer=str(answer) if text else None,
    )  # fmt: skip
    write_meta(folder, meta)

    print(
        f"\n■ {status} · {duration(elapsed)}{spent} · run {run_id} · thread {run.thread or thread or '—'}", flush=True
    )
    if exit_code in (1, 3) and not run.errors:
        tail = (folder / "stderr.log").read_text(errors="replace").strip().splitlines()[-5:]
        for line in tail:
            print(f"stderr: {short(line, 300)}")
    # Песочницы нет, поэтому дерево сверяется и после разведки: правка там — нарушение роли, а не норма.
    if mode == "backend" or patched or other:
        print(f"правки Codex: {', '.join(patched) if patched else 'нет'}")
    if other:
        print(
            f"ещё изменилось за время запуска (не патчем Codex — его shell, ты или другая сессия): {', '.join(other)}"
        )
    elif mode == "backend" and before is None:
        print("не git: правки shell-командами не видны, сверь с отчётом")
    if mode == "explore" and patched:
        print(f"⚠ разведка правила файлы — проверь и откати: {', '.join(patched)}")
    front = [path for path in patched if looks_frontend(path)]
    if front:
        print(f"⚠ Codex правил фронтенд — откати, если это вёрстка: {', '.join(front)}")
    if text:
        print(f"отчёт: {answer}\n\n{text}", flush=True)
    elif run.last_message:
        print(f"\nпоследняя реплика (не отчёт):\n{run.last_message}", flush=True)
    return exit_code


def write_meta(folder: Path, meta: dict[str, Any]) -> None:
    temp = folder / "meta.json.tmp"
    temp.write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    temp.replace(folder / "meta.json")


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except UsageError as error:
        print(f"codex_agent: {error}", file=sys.stderr)
        sys.exit(2)
