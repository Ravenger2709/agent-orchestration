#!/usr/bin/env python3
"""Authenticated Cursor CLI test double. No network or provider account."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).parent
SESSION = "12345678-0bad-4abc-8aaa-123456789abc"
CATALOG = {
    "grok-4.7": "Grok 4.7",
    "grok-4.7-high": "Grok 4.7 High",
    "grok-4.7-low": "Grok 4.7 Low",
    "grok-4.7-high-fast": "Grok 4.7 High Fast",
    "grok-4.7[reasoning_effort=high,context=500k,fast=false]": "Grok 4.7 High 500k Standard",
    "grok-4.8-high": "Grok 4.8 High Standard",
    "gpt-5.6-luna-low": "GPT-5.6 Luna Low",
    "claude-haiku-5-5-low": "Claude Haiku 5.5 Low",
    "composer-2.5": "Composer 2.5 Standard",
    "gemini-3.8-flash-low": "Gemini 3.8 Flash Low",
    "auto": "Auto",
}
SECRET = "FAKE_PROVIDER_KEY_FOR_TESTS"


def send(kind, subtype=None, **extra):
    event = {"type": kind, "session_id": SESSION, **extra}
    if subtype:
        event["subtype"] = subtype
    print(json.dumps(event), flush=True)


def main(args):
    control = BASE / "control.json"
    options = json.loads(control.read_text()) if control.is_file() else {}
    catalog = options.get("catalog", CATALOG)
    config_path = Path(os.environ["CURSOR_CONFIG_DIR"]) / "cli-config.json"
    config = json.loads(config_path.read_text())
    assert os.environ["AGENT_ORCHESTRATION_WORKER"] == "1"
    assert not any(key in os.environ for key in ("GROK_BUILD_API_KEY", "CURSOR_API_ENDPOINT",
                                                 "ANTHROPIC_API_KEY"))
    using_key = options.get("expect_key", False)
    assert os.environ.get("CURSOR_API_KEY") == ("FAKE_CURSOR_KEY" if using_key else None)
    assert "--api-key" not in args
    assert not set(args).intersection({"--force", "--yolo", "--approve-mcps", "--exclude-workspace-context"})
    assert {"--disable-project-configs", "--disable-auto-update"}.issubset(args)
    expect_allow_shell = options.get("expect_allow_shell", False) and args[-1:] != ["models"]
    if expect_allow_shell:
        assert "Shell(*)" not in config["permissions"]["deny"]
    else:
        assert "Shell(*)" in config["permissions"]["deny"]
    if args[-1:] == ["models"]:
        assert "--trust" not in args
        if options.get("case") == "auth":
            print("Authentication required " + os.environ.get("CURSOR_API_KEY", ""), file=sys.stderr)
            return 1
        print("\x1b[32mAvailable models\x1b[0m\n")
        for model, label in catalog.items():
            suffix = " (current, default)" if model == "grok-4.7-high" else ""
            print(f"  {model} - {label}{suffix}")
        print("\nTip: use --model")
        return 0

    assert ("--trust" in args) == bool(options.get("expect_trust", False))

    guard = Path(args[args.index("--plugin-dir") + 1])
    hooks = json.loads((guard / "hooks/hooks.json").read_text())["hooks"]
    assert hooks["subagentStart"][0]["failClosed"]
    assert '"permission":"deny"' in hooks["subagentStart"][0]["command"]
    assert hooks["beforeMCPExecution"][0]["failClosed"]
    assert '"permission":"deny"' in hooks["beforeMCPExecution"][0]["command"]
    assert hooks["beforeShellExecution"][0]["failClosed"]
    if expect_allow_shell:
        assert "check_shell.py" in hooks["beforeShellExecution"][0]["command"]
        script = guard / "hooks/check_shell.py"
        assert script.is_file()
    else:
        assert '"permission":"deny"' in hooks["beforeShellExecution"][0]["command"]
    prompt = sys.stdin.read()
    task_case = options.get("case", "success")
    proof = re.search(r"WORKER_STATUS ([a-f0-9]+) COMPLETE", prompt)[1]
    model = args[args.index("--model") + 1]
    if model == "composer-2.5[fast=false]" and model not in catalog:
        model = "composer-2.5"
    files = BASE / "calls"
    files.mkdir(exist_ok=True)
    (files / str(os.getpid())).write_text(json.dumps({"args": args, "config": config, "prompt": prompt}))
    if task_case == "limit":
        print(f"429: rate limit {SECRET}", file=sys.stderr, flush=True)
        return 1
    if options.get("require_trust") and "--trust" not in args:
        print("Workspace Trust Required\n  Pass --trust, --yolo, or -f if you trust this directory",
              file=sys.stderr, flush=True)
        return 1
    if options.get("sandbox_unavailable") and args[args.index("--sandbox") + 1] == "enabled":
        print("Error: Sandbox mode is enabled but not available on this system. Sandbox failed to start.",
              file=sys.stderr, flush=True)
        return 1
    if task_case == "limit-event":
        send("error", message=f"usage limit: {SECRET}")
        return 0
    if task_case == "missing-result":
        return 0

    reported_key = not using_key if task_case == "wrong-auth" else using_key
    reported_model = "Auto" if task_case == "wrong-model" else options.get("init_model", catalog[model])
    send("system", "init", model=reported_model,
         apiKeySource="env" if reported_key else "login")
    if task_case == "timeout":
        child = subprocess.Popen([sys.executable, "-c", """
import signal, sys, time
from pathlib import Path

root = Path(sys.argv[1])
def stopped(*_args):
    (root / "child-stopped").touch()
    sys.exit(0)

signal.signal(signal.SIGTERM, stopped)
(root / "child-ready").touch()
time.sleep(30)
""", str(BASE)])
        try:
            print("partial record without newline", end="", flush=True)
            time.sleep(30)
        finally:
            child.wait()
    if task_case == "slow":
        time.sleep(1.3)

    tool = "shellToolCall" if task_case in ("wrong-tool", "shell-tool") else "readToolCall"
    for state in ("started", "completed"):
        send("tool_call", state, tool_call={tool: {"args": {"path": SECRET},
                                                   "result": {"content": SECRET}}})

    parts = {"role": "assistant", "content": [{"type": "text", "text": "live answer"}]}
    send("assistant", message=parts, timestamp_ms=1)
    send("assistant", message=parts, timestamp_ms=2, model_call_id="duplicate")
    send("assistant", message=parts)
    if task_case == "unconfirmed":
        result = "live answer"
    else:
        status = "BLOCKED" if task_case == "blocked" else "COMPLETE"
        result = f"live answer\nWORKER_STATUS {proof} {status}"
    send("result", "success", is_error=False, result=result)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
