[Русская версия](README.md)

# Agent Orchestration

Global Skills for manual delegation across Antigravity, Cursor, Codex, Claude Code and OpenCode. For example, Gemini Neon in Antigravity can own a task while Grok via Cursor edits separate worktrees. Cursor and the other hosts can orchestrate the same team and call standalone CLIs.

The main agent keeps the task context, assigns work, checks changes and accepts the result. External agents start only on the user's explicit instruction. The main agent ordinarily uses its own tools and available built-in subagents.

## Skills and commands

| Skill | CLI | Account and models |
| --- | --- | --- |
| [team](skills/team/SKILL.md) | Plans roles, isolates edits and verifies results | Products the user authorized |
| [cursor-grok](skills/cursor-grok/SKILL.md) | `cursor-worker --family grok` | Cursor, Grok models |
| [cursor-openai](skills/cursor-openai/SKILL.md) | `cursor-worker --family openai` | Cursor, OpenAI models |
| [cursor-anthropic](skills/cursor-anthropic/SKILL.md) | `cursor-worker --family anthropic` | Cursor, Anthropic models |
| [cursor-composer](skills/cursor-composer/SKILL.md) | `cursor-worker --family composer` | Cursor, Composer models |
| [cursor-google](skills/cursor-google/SKILL.md) | `cursor-worker --family google` | Cursor, Google models |
| [agy](skills/agy/SKILL.md) | `agy-agent` | Google Antigravity |
| [opencode](skills/opencode/SKILL.md) | `opencode-worker` | OpenCode (official Google AI Ultra Gemini 4 pool) |
| [codex](skills/codex/SKILL.md) | `codex-agent` | OpenAI Codex |
| [codex-review](skills/codex-review/SKILL.md) | `codex-review` | OpenAI Codex, optionally standalone Claude Code by explicit selection |
| [claude](skills/claude/SKILL.md) | `claude-ask` | Claude Code |

All five Cursor Skills share `cursor-worker` and use the signed-in **Cursor CLI** account. OpenAI and Anthropic models via Cursor draw from the usage pool or prepaid credits available on that Cursor plan. Standalone Codex and Claude Code use their own CLI accounts and subscriptions. OpenCode can host the main agent.

## Install and update

Use Git, Bash and Python 3.10+ on a POSIX system, plus `jq` for `claude-ask`. Install and sign in to the CLIs you intend to use. `cursor-worker` requires Cursor CLI support for stream-json, sandboxing and tool controls. Its command line was checked against `2026.12.01-2cce722`.

```bash
git clone https://github.com/Ravenger2709/agent-orchestration.git
cd agent-orchestration
./install.sh --cursor --antigravity
```

- `./install.sh --all` installs Skills for every host. Select any combination of `--cursor`, `--antigravity`, `--codex`, `--claude` and `--opencode`. With no flags, the installer detects existing host directories.
- `./install.sh --all --dry-run` previews destinations. `--link` uses a permanent checkout in place. A regular install copies the package to `~/.local/share/agent-orchestration` and links commands into `~/.local/bin`. Add `export PATH="$HOME/.local/bin:$PATH"` to your shell profile if needed.
- If an IDE terminal omits the command directory from `PATH`, run `"$HOME/.local/bin/cursor-worker" --models`.
- To update, run `git pull --ff-only` and rerun the installer with the selected flags. Preview removal with `./install.sh --uninstall --dry-run` and remove managed files with `./install.sh --uninstall`. The installer preserves personal Skills, existing user links, configuration, journals and subscription settings. It stops before overwriting local changes to an installed package.
- Set `--bin-dir DIR` or `BIN_DIR` for a custom command directory, `AGENT_ORCHESTRATION_HOME` for a custom package store, and `--target-dir DIR` for an Antigravity Skills directory. Supply the same custom paths when upgrading a legacy installation so the installer can locate its links.

| Host | Global Skills directory |
| --- | --- |
| Cursor | [`~/.cursor/skills`](https://cursor.com/docs/skills), plus compatible directories when imports are enabled |
| Antigravity | [`~/.gemini/config/skills`](https://antigravity.google/docs/skills) |
| Codex | [`~/.agents/skills`](https://developers.openai.com/codex/skills), with existing `~/.codex/skills` supported for legacy installs |
| Claude Code | [`~/.claude/skills`](https://code.claude.com/docs/en/skills) |
| OpenCode | [`~/.config/opencode/skills`](https://opencode.ai/docs/skills) or a directory under `XDG_CONFIG_HOME` |

When hosts are installed together, Cursor can discover links to the shared Skills through Claude/Codex imports. The installer removes its own redundant native Cursor links and preserves independent user Skills. Keep third-party Skills imports enabled in Cursor for this setup. A fresh standalone `--cursor` install without compatible Skills uses Cursor's native directory.

You can manually add the optional templates in [`rules/`](rules/) to global host instructions. They also require explicit delegation. Project-specific instruction or configuration files are unnecessary.

### Optional native plugins

Package a local plugin as an alternative to duplicating directly installed Skills. Each package includes Skills and the MIT license.

```bash
mkdir -p "$HOME/.cursor/plugins/local"
python3 pack-plugin.py cursor "$HOME/.cursor/plugins/local/agent-orchestration"
python3 pack-plugin.py antigravity /tmp/agent-orchestration-antigravity
agy plugin validate /tmp/agent-orchestration-antigravity
agy plugin install /tmp/agent-orchestration-antigravity
```

Reload the Cursor window after copying. Run commands using the path in the Skill or the installed commands in `~/.local/bin`. See native packaging and installation details. [Cursor](https://cursor.com/docs/reference/plugins), [Google Antigravity](https://antigravity.google/docs/build-plugins).

## Cursor CLI and model selection

```bash
cursor-agent login
cursor-worker --models

cursor-worker -C /abs/project --family grok --effort high --speed standard -f /tmp/task.md
cursor-worker -C /abs/project --family openai --model MODEL_ID --role researcher "Find the regression"
cursor-worker -C /abs/project --family anthropic --role reviewer --mode read "Review this change"
cursor-worker -C /abs/worktrees/task --family composer --role developer --mode edit "Fix the bug"
cursor-worker --resume RUN_ID "Check the edge case and update the result"
```

In the Antigravity desktop app, use its normal terminal approval to run `cursor-worker` outside the Terminal Sandbox. The worker needs host configuration and network access. You can allow the exact `/absolute/path/cursor-worker --models` command for catalog lookup. Other commands use normal Antigravity approvals. [Antigravity permissions](https://antigravity.google/docs/permissions?app=antigravity)

For a personal key from the Cursor Dashboard, supply `CURSOR_API_KEY` through the process environment. Use `cursor-worker --auth api-key --models` for one run. For IDE delegation, set `"auth": "api-key"` in the wrapper config. For persistent access, save the key as one line in `${XDG_CONFIG_HOME:-$HOME/.config}/agent-orchestration/cursor-api-key` with mode `0600`. The wrapper reads that file when `CURSOR_API_KEY` is absent from the environment. Browser login remains the default `"auth": "login"`. The wrapper passes the key only through the Cursor CLI process environment. Keep it out of profile JSON and task text. [Cursor CLI authentication](https://prod.cursor.com/docs/cli/reference/authentication)

Headless Cursor CLI runs require workspace trust for each project or isolated Git worktree. Instead of approving every worktree interactively, list your project root under `"trusted_workspaces"` in `${XDG_CONFIG_HOME:-$HOME/.config}/agent-orchestration/cursor-worker.json` (for example `["/abs/path/to/projects"]`), or pass `--trust` for a specific validated project directory. Before passing `--trust`, the wrapper verifies the directory exists, is readable, and is not a system root, `$HOME`, or a sensitive dot-directory (`.config`, `.ssh`, etc.). `--force`, `--yolo`, and `--approve-mcps` are never passed, and `--disable-project-configs`, sandboxing, and shell/MCP denials remain active. You can also approve a workspace interactively:

```bash
CURSOR_DATA_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/agent-orchestration/cursor-worker/cursor-data" \
  cursor-agent --mode ask --workspace /abs/project
```

For a shorter list of current models, use `cursor-worker --models --latest` (optionally with a family filter such as `--family anthropic --latest`). This shows the newest available generation of each model line in the selected families and preserves its listed variants. The filter only affects catalog output.

Profiles pin generations and resolve only against the signed-in account's catalog. `--models` discovers new generations and confirms `standard` speed from the live catalog structure (paired `-fast` twins and single-tier model lines without a Fast tier), so current models such as `claude-opus-5-5-high`, `claude-sonnet-5-5-high`, `gpt-6.2-sol-high`, or `gemini-4-neon-high` work directly with an exact `--model`. Use an exact `--model` or edit the profile to adopt a new generation. Missing, ambiguous or unconfirmed variants stop the run with the specific reason. For Composer 2.5 the wrapper passes the documented `[fast=false]` pin when its base ID is listed. Cursor CLI validates that pin. [Cursor CLI options](https://cursor.com/docs/cli/overview), [model parameters](https://cursor.com/docs/subagents).

| Family | Default profile |
| --- | --- |
| Grok | Grok 4.7 High, Standard. Some plans only offer Medium |
| OpenAI | GPT-5.6 Luna Low, Standard |
| Anthropic | Claude Haiku 5.5 Low, Standard. Some accounts need to enable it in Cursor |
| Composer | Composer 2.5 Standard |
| Google | Gemini 3.8 Flash Low, Standard. Flash is the model name |

Availability depends on the plan, team, region and CLI version. [Cursor models and pricing](https://cursor.com/docs/models-and-pricing), [Grok 4.7](https://docs.grok.com/build/agents-window/models/grok-4-7).

The user configuration is `${XDG_CONFIG_HOME:-$HOME/.config}/agent-orchestration/cursor-worker.json`. Set `CURSOR_WORKER_CONFIG` to override the location. Start with the [profile file](skills/team/cursor-worker.json). Each overridden family defines a `base` generation or exact `model` and optional `effort`, `speed` (Standard) and `context`. Other families inherit bundled profiles. The wrapper matches `--effort`, `--speed` and `--context` to advertised variants. Fast requires an explicit `--speed fast`. Choose a context size explicitly in the profile or command to request an extended context. Auto and Max Mode are blocked.

Set `--role` to `architect`, `developer`, `researcher`, `reviewer` or `tester`. The default `read` mode uses native Ask. Use `--mode edit` to enable file edits. `-C` sets the working directory, `-f` accepts a UTF-8 task file, and `--timeout` sets a deadline in seconds. Defaults are `max_parallel=2`, `timeout=900`, `catalog_timeout=30` and `max_attempts=2`. `--attempts` defaults to 1 and limits retries for local process spawn failures. A dispatched model request is never retried by the wrapper.

## Manual teams, resume and verification

In any supported host, say “Use two Groks”, “Use Grok for implementation and Claude for review”, “Use two OpenAI models through Cursor”, “Ask Codex to find the bug” or “Work without external agents”.

The [team Skill](skills/team/SKILL.md) covers decomposition, roles, concurrent work, Git worktrees, follow-ups, independent review, integration and testing. An authorization for one model family does not cover the others. Give parallel editors separate worktrees. The wrapper enforces its slot limit across Cursor workers sharing a state directory. The main agent counts and budgets the processes in a mixed-provider team.

A run prints its RUN_ID, live response and tool names without tool arguments. The local RUN_ID maps the report to a native session ID. `--resume` verifies that the same variant remains available and reuses the workspace, role and mode. Success requires a terminal provider result, confirmed model and session, and an explicit completion line from the worker. The main agent still checks the answer, diff and tests.

The upstream provider commands remain available. [Codex](skills/codex/SKILL.md) defaults to read-only and uses `--backend` for workspace edits. [Codex Review](skills/codex-review/SKILL.md) checks diffs in a separate copy. [Antigravity](skills/agy/SKILL.md) provides native planning via `--advisor`. [Claude Code](skills/claude/SKILL.md) uses one selected account and stops on quota errors.

## Safety and spending

- The wrappers use native permission checks. Cursor worker uses a sandbox (`"sandbox": "enabled"` by default; on hosts where AppArmor/userns blocks the OS sandbox, set `"sandbox": "disabled"` in `cursor-worker.json` to run in allowlist mode), private config, shell and MCP denials, an allowed file-tool list and a scoped hook to block nested subagents. To allow build/test commands strictly inside the OS sandbox, pass the opt-in `--allow-shell` flag: it is permitted **only** with `--mode edit` and `"sandbox": "enabled"` (sets `readBoundary` to `"system"` for Linux runtime compatibility, matching `codex` `workspace-write` while keeping kernel write-boundary and `network=deny` enforced). With `"shell_mode": "allowlist"` (default), only `"allowed_shell"` token prefixes without shell metacharacters are allowed; with explicit `"shell_mode": "sandboxed"`, build/test commands and `&&`/`|` chaining work freely inside the OS sandbox while the fail-closed `beforeShellExecution` hook still requires `sandbox=true`, `cwd` inside the workspace, and blocks `sudo`, network utilities, and destructive `git` subcommands. Workers must avoid pushes, merges, deployment, production and account changes. By default, the main agent runs tests. An inherited environment marker blocks nested wrapper invocations. Use trusted workspaces because native project hooks, access and provider behavior depend on the CLI version and configuration.
- `run.json` and `events.jsonl` live under `${XDG_STATE_HOME:-$HOME/.local/state}/agent-orchestration/cursor-worker/runs/<RUN_ID>/`. They record metadata and event types. Tasks, answers, raw streams, stderr and tool payloads are omitted. Native Cursor keeps separate transcripts under the private `cursor-data` directory, and live answers appear in the terminal. Keep secrets out of prompts and avoid saving live output unnecessarily.
- Client-side tier checks and worker limits do not set a billing limit. For a legacy Cursor plan, open the dashboard and select **Spending → On-Demand Usage → Monthly Limit → Disabled**, then save. For a plan with additional credits, open **Billing → Additional usage credits**, disable **Auto Top-up** and check the available monthly limit. The wrapper stops on quota errors. [Spending dashboard](https://cursor.com/dashboard/spending), [Cursor spend limits](https://prod.cursor.com/help/account-and-billing/spend-limits).

## Tests and upstream

```bash
python3 -m unittest discover -s tests -v
bash -n install.sh
```

The suite uses mock CLIs and temporary workspaces. Use `cursor-worker --models` to check authentication and the live catalog without making a model request.

The fork preserves upstream history and the [MIT license](LICENSE). Add the [upstream remote](https://github.com/kirillshsh/agent-orchestration) in a new clone with `git remote add upstream https://github.com/kirillshsh/agent-orchestration.git`, then use `git fetch upstream` to retrieve changes.
