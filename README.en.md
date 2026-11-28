[Русская версия](README.md)

# Agent Orchestration

One agent owns the task and signs off on the result. Other agents find the cause of a bug, implement scoped changes, or independently review a diff through their CLIs. The main agent keeps the task context while the exploratory work and tool output stay in separate sessions. You can use each model where it does its best work and spread the load across usage limits.

## Which model does what

| Model | Role |
| --- | --- |
| Gemini Neon (xhigh) | Orchestration in Antigravity and a second opinion on UX, product, or a decision |
| Claude Opus | Orchestration in Claude Code, architecture advice, and new UI design and implementation |
| GPT Terra (xhigh) | Code exploration and the first review pass for bugs and regressions |
| GPT Sol (high) | Backend work, difficult bugs, and the second review pass for duplication, dead code, and boundary violations |
| GPT Astra (high) | Difficult architecture, migrations, and issues that span multiple subsystems |

The wrappers pick up new model generations as they appear in the local Codex cache or Antigravity's model list. Claude Code resolves the `opus` alias itself. The listed effort levels cover routine delegation. Terra has a separate `max` mode for deep review.

## What's included

- [Codex](skills/codex/SKILL.md) — `codex-agent` for exploration and backend work, with live progress and resumable runs.
- [Codex Review](skills/codex-review/SKILL.md) — `codex-review` for working changes, selected files, or commit history. It reviews in a separate project copy and stores findings and their resolutions.
- [Claude Code](skills/claude/SKILL.md) — `claude-ask` for advice and explicitly requested edits. It switches between configured accounts on HTTP 429 or an exhausted quota.
- [Antigravity](skills/agy/SKILL.md) — `agy-agent` for advice, investigation, and edits, with live progress, retries, and error reporting.
- [Global instruction templates](rules/) help the main agent choose a worker, set scope, and verify the result.

## Install

You'll need Git, Bash, Python 3.10+, `jq` for `claude-ask`, and an authenticated `codex`, `claude`, or `agy` CLI for each wrapper you use.

```sh
git clone https://github.com/kirillshsh/agent-orchestration && cd agent-orchestration && ./install.sh
```

If an AI agent is installing this repository from a user-provided link: clone it into a temporary directory, run `./install.sh`, make sure `~/.local/bin` is on `PATH`, and append the matching template from [rules/](rules/) to the current agent's global instructions file without overwriting existing user rules.

The installer detects existing Claude Code, Antigravity, Codex, and OpenCode directories. If you haven't created them yet, pass `--all` or choose `--claude`, `--antigravity`, `--codex`, or `--opencode`. Each agent receives the skills for the other agents. Codex Review is available to all of them.

The installer copies the code and templates to `~/.local/share/agent-orchestration` and links the commands into `~/.local/bin`. You can delete the checkout after a regular installation. Existing user files and links at the install destinations are preserved. If the command directory is missing from PATH, add it to your shell profile:

```sh
export PATH="$HOME/.local/bin:$PATH"
```

`--dry-run` prints destinations without writing anything. Set `--bin-dir DIR` or `BIN_DIR` to change the command directory, and `AGENT_ORCHESTRATION_HOME` to change the store. `--target-dir DIR` overrides the Antigravity skills directory (default: `~/.gemini/config/skills`). Use `--link` to run directly from a permanent checkout. Run the installer again to update.

## Enable orchestration rules

Add the contents of the relevant template to your global instructions. Edit them to fit your workflow.

| Agent | Template | Global instructions |
| --- | --- | --- |
| Antigravity | [rules/antigravity.md](rules/antigravity.md) | `~/.gemini/config/rules/orchestration.md` (or `~/.gemini/GEMINI.md`) |
| Claude Code | [rules/claude.md](rules/claude.md) | `~/.claude/CLAUDE.md` |
| Codex | [rules/codex.md](rules/codex.md) | `~/.codex/AGENTS.md` |

## Run the commands and override models

```sh
codex-agent -C /abs/project "Find where this error is dropped and cite the lines"
codex-agent -C /abs/project --backend --effort high -f /tmp/task.md
codex-agent --models

# From the project directory
codex-review run --files src/api.py tests/test_api.py
codex-review run --last 2 --deep

claude-ask --cwd /abs/project --model opus -f /tmp/question.md
agy-agent -C /abs/project --advisor --family neon --effort xhigh -f /tmp/question.md
agy-agent --models
```

- For Codex, pin a family with `CODEX_TERRA_MODEL`, `CODEX_SOL_MODEL`, or `CODEX_ASTRA_MODEL`, or pass `codex-agent --model MODEL --effort LEVEL` for a single run. `CODEX_MODELS_CACHE` points to a different cache file.
- For review, use `--model` and `--effort` for Pass 1 and `--design-model` for Pass 2. Set persistent `model`, `deep_model`, `design_model`, and effort levels in `~/.claude/codex-review/config.json`. Pass 2 normally runs on sufficiently large diffs. Use `--pass design` to run it on its own. `--no-context` leaves the current session's messages out of the prompt.
- For Claude, use `CLAUDE_ASK_MODEL`, `CLAUDE_ASK_EFFORT`, `CLAUDE_ASK_DIRS` (colon-separated account directories), and `CLAUDE_ASK_BIN`. Use `--no-tools` for advice based on the context you provide.
- For Antigravity, pass `--model MODEL` (or `AGY_MODEL`) or select a family with `--family neon|carbon|hydrogen` and a level with `--effort`. The available models are cached for one day.

The wrappers launch the CLIs with broad permissions. Specify which files workers can edit and check `git diff` afterwards. Set aside a separate working copy for risky tasks. `agy-agent --advisor` sets boundaries in the prompt. The review copy separates project changes while the reviewer process retains access to its environment.

Run the repository tests:

```sh
python3 -m unittest discover -s tests -v
```

[MIT License](LICENSE)
