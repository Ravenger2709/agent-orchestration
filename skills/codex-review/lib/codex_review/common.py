"""Paths, settings and small helpers shared by every codex-review command."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

HOME = Path(os.environ.get("CODEX_REVIEW_HOME") or Path.home() / ".claude" / "codex-review")
RUNS = HOME / "runs"
SESSIONS = HOME / "sessions"
BENCH = HOME / "bench"
CONFIG_FILE = HOME / "config.json"
LOG_FILE = HOME / "codex-review.log"
PACKAGE = Path(__file__).resolve().parent
CLAUDE_HOME = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")

EFFORTS = ("low", "medium", "high", "xhigh", "max")
CODEX_FALLBACKS = {
    "terra": ("gpt-6.1-terra", 500_000),
    "sol": ("gpt-6.2-sol", 500_000),
    "astra": ("gpt-6.2-astra", 272_000),
}


def read_codex_models(cache_path: Path | None = None) -> list[dict[str, Any]]:
    path = cache_path or Path(os.environ.get("CODEX_MODELS_CACHE") or Path.home() / ".codex" / "models_cache.json")
    try:
        data = json.loads(path.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    return [
        model for model in models
        if isinstance(model, dict) and isinstance(model.get("slug"), str) and model.get("visibility") != "hide"
    ]


def _context_window(model: dict[str, Any]) -> int | None:
    window = model.get("context_window")
    return window if type(window) is int and window > 0 else None


def codex_context_window(slug: str, cache_path: Path | None = None) -> int | None:
    for model in read_codex_models(cache_path):
        if model["slug"] == slug and (window := _context_window(model)) is not None:
            return window
    return dict(CODEX_FALLBACKS.values()).get(slug)


def resolve_codex_family(family: str, cache_path: Path | None = None) -> tuple[str, int | None]:
    fallback = CODEX_FALLBACKS[family]
    if override := os.environ.get(f"CODEX_{family.upper()}_MODEL"):
        return override, codex_context_window(override, cache_path)

    pattern = re.compile(rf"gpt-(\d+)(?:\.(\d+))?(?:\.(\d+))?-{re.escape(family)}")
    best = None
    for model in read_codex_models(cache_path):
        match = pattern.fullmatch(model["slug"])
        if match is None:
            continue
        version = tuple(int(part or 0) for part in match.groups())
        priority = model.get("priority")
        key = (*version, -priority if type(priority) is int else float("-inf"))
        if best is None or key > best[0]:
            best = key, model
    if best is None:
        return fallback
    return best[1]["slug"], _context_window(best[1])

DEFAULTS: dict[str, Any] = {
    "effort": "xhigh",
    # `run --deep`, or automatically on single-chunk large / substantial risky diffs.
    "deep_effort": "max",
    "auto_deep_lines": 1500,
    "auto_deep_risky_lines": 400,
    "auto_deep_max_chunks": 1,
    # Large diffs above `chunk_lines` split into parallel subsystem chunks for Pass 1.
    "chunk_lines": 900,
    "max_chunks": 3,
    "round_two_chunk_lines": 1500,
    "round_two_max_chunks": 2,
    # Pass 2: dedicated cleanliness, duplication and architecture review (subtractive only) on Codex Sol.
    "design_enabled": True,
    "design_min_lines": 150,
    "design_effort": "high",
    # Opus is opt-in via --design-model opus or design_opus_enabled=true.
    "design_opus_enabled": False,
    "design_opus_min_lines": 300,
    "design_opus_new_file_lines": 150,
    "design_opus_model": "opus",
    "design_opus_effort": "high",
    "design_opus_shared_prefixes": [],
    # Models whose context is smaller than `context_window` (750k): a larger setting lets the history outgrow them.
    "context_windows": {"gpt-6-astra": 272000, "gpt-6.2-astra": 272000},
    "timeout_min": 45,
    # Review rounds of one change: the first review plus one of its fixes.
    "max_rounds": 2,
    # The size limits `codex-review check` judges a change by are classify.DEFAULT_LIMITS; any of them can be set here.
    # Extra regexes for risky code (money, access, data), matched against changed lines and paths.
    "risk_patterns": [],
    "keep_days": 21,
    # Reference rates in USD per million tokens, for estimates only.
    # A model-specific rate in config.json takes precedence over its family rate.
    "prices": {
        "sol": {"input": 2.00, "cached_input": 0.10, "output": 10.00, "cache_write": 2.50},
        "astra": {"input": 8.00, "cached_input": 0.40, "output": 40.00, "cache_write": 10.00},
        "terra": {"input": 1.00, "cached_input": 0.05, "output": 5.00, "cache_write": 1.25},
        "gpt-6-astra": {"input": 10.00, "cached_input": 1.00, "output": 50.00, "cache_write": 12.50},
        "claude-opus-5-5": {"input": 5.00, "cached_input": 0.50, "output": 25.00, "cache_write": 6.25},
    },
}


def model_price(config: dict[str, Any], slug: str) -> dict[str, float] | None:
    prices = config.get("prices") or {}
    return prices.get(slug) or prices.get(slug.rsplit("-", 1)[-1])


def claude_ask_path(config: dict[str, Any]) -> Path | None:
    if script := config.get("claude_ask_script"):
        path = Path(script).expanduser()
        return path if path.is_file() else None
    path = PACKAGE.parents[2] / "claude" / "scripts" / "ask.sh"
    if path.is_file():
        return path
    if command := shutil.which("claude-ask"):
        return Path(command)
    return None

# Codex runs as a bare read-only reviewer: no user config, MCP servers, account connectors or plugins,
# so nothing in the reviewed code can talk it into mailing, merging or touching production.
CODEX_DISABLED_FEATURES = (
    "apps",
    "plugins",
    "remote_plugin",
    "browser_use",
    "browser_use_external",
    "computer_use",
    "image_generation",
    "multi_agent",
    "goals",
    "hooks",
    "tool_suggest",
    "in_app_browser",
    "skill_search",
    "sleep_tool",
)


class ReviewError(Exception):
    """A failure the CLI reports as one line and an exit code."""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


def load_config(main_root: str | None = None) -> dict[str, Any]:
    """DEFAULTS, then config.json, then its `repos.<main checkout>` overrides."""
    config = dict(DEFAULTS)
    try:
        stored = json.loads(CONFIG_FILE.read_text())
    except FileNotFoundError:
        stored = {}
    except (OSError, ValueError) as exc:
        log(f"config.json unreadable, defaults used: {exc}")
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    repos = stored.pop("repos", {}) or {}
    config.update(stored)
    if main_root and main_root in repos:
        config.update(repos[main_root])
    if "model" not in config or "deep_model" not in config:
        terra, _ = resolve_codex_family("terra")
        config.setdefault("model", terra)
        config.setdefault("deep_model", terra)
    if "design_model" not in config:
        config["design_model"] = resolve_codex_family("sol")[0]
    # A stored price list adds or overrides models; the built-in ones stay priced.
    config["prices"] = {**DEFAULTS["prices"], **config["prices"]}
    return config


def log(message: str) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a") as handle:
        handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return default


def write_json(path: Path, value: Any) -> None:
    """Atomic: the UI polls these files and must never read half of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


class GitError(ReviewError):
    pass


def git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    # A hook or a git hook may run with GIT_DIR/GIT_INDEX_FILE of another operation set.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env.update(extra or {})
    return env


def git(cwd: str, *args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=git_env(env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args[:3])} failed: {proc.stderr.strip()[:400]}")
    return proc.stdout


def git_ok(cwd: str, *args: str) -> bool:
    return subprocess.run(["git", *args], cwd=cwd, env=git_env(), capture_output=True).returncode == 0


def short(sha: str) -> str:
    return sha[:10]


def fmt_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds >= 3600:
        return f"{seconds // 3600}ч{seconds % 3600 // 60:02d}м"
    if seconds >= 60:
        return f"{seconds // 60}м{seconds % 60:02d}с"
    return f"{seconds}с"
