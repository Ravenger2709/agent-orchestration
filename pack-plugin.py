#!/usr/bin/env python3
"""Stage a local skills-only plugin for Cursor or Antigravity."""

import argparse
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPOSITORY = "https://github.com/Ravenger2709/agent-orchestration"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=("cursor", "antigravity"))
    parser.add_argument("directory", type=Path, help="new directory for the plugin copy")
    args = parser.parse_args()
    output = args.directory.expanduser().resolve()
    if output.is_relative_to(ROOT / "skills"):
        parser.error("Choose an output directory outside the source skills.")
    try:
        output.mkdir()
    except OSError as exc:
        parser.error(str(exc))
    manifest = {
        "name": "agent-orchestration",
        "version": "0.1.0",
        "description": "Manual delegation across Cursor, Codex, Claude Code and Antigravity.",
        "repository": REPOSITORY,
        "license": "MIT",
    }
    if args.provider == "antigravity":
        manifest["$schema"] = "https://antigravity.google/schemas/v1/plugin.json"
        manifest["displayName"] = "Agent Orchestration"
    directory = output / f".{args.provider}-plugin"
    directory.mkdir()
    (directory / "plugin.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    shutil.copytree(ROOT / "skills", output / "skills",
                    ignore=shutil.ignore_patterns("__pycache__", "*.py[cod]"))
    shutil.copy2(ROOT / "LICENSE", output / "LICENSE")
    print(output)


if __name__ == "__main__":
    main()
