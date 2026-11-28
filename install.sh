#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'HELP'
Usage: ./install.sh [--claude] [--antigravity] [--codex] [--opencode] [--all]
                    [--target-dir DIR] [--bin-dir DIR] [--link] [--dry-run]

By default, install for every existing agent directory. --target-dir sets the
Antigravity skills directory and selects Antigravity if no agent was specified.
--bin-dir overrides BIN_DIR (default: ~/.local/bin).
--link uses this checkout in place without copying. Keep it at this path.
--dry-run prints the destination paths without changing anything.
HELP
}

die() { printf '%s\n' "$*" >&2; exit 2; }

source_dir="$(cd -P -- "$(dirname -- "$0")" && pwd)"
store="${AGENT_ORCHESTRATION_HOME:-$HOME/.local/share/agent-orchestration}"
bin_dir="${BIN_DIR:-$HOME/.local/bin}"
target_dir=""
claude=0 antigravity=0 codex=0 opencode=0 link=0 dry_run=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --claude) claude=1 ;;
    --antigravity) antigravity=1 ;;
    --codex) codex=1 ;;
    --opencode) opencode=1 ;;
    --all) claude=1 antigravity=1 codex=1 opencode=1 ;;
    --bin-dir|--target-dir)
      [[ $# -ge 2 && -n "$2" && "$2" != --* ]] || die "$1 requires a directory"
      if [[ "$1" == --bin-dir ]]; then bin_dir="$2"; else target_dir="$2"; fi
      shift ;;
    --link) link=1 ;;
    --dry-run) dry_run=1 ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown option: $1 (see --help)" ;;
  esac
  shift
done

if (( claude + antigravity + codex + opencode == 0 )); then
  if [[ -n "$target_dir" ]]; then
    antigravity=1
  else
    if [[ -d "$HOME/.claude" ]]; then claude=1; fi
    if [[ -d "$HOME/.gemini/antigravity" || -d "$HOME/.gemini/config" ]]; then antigravity=1; fi
    if [[ -d "$HOME/.codex" ]]; then codex=1; fi
    if [[ -d "$HOME/.config/opencode" ]]; then opencode=1; fi
  fi
fi
if (( claude + antigravity + codex + opencode == 0 )); then
  printf '%s\n' 'No agent directories found. Run ./install.sh --all or select an agent with --claude, --antigravity, --codex or --opencode.'
  exit 0
fi
if [[ -n "$target_dir" ]] && (( antigravity == 0 )); then
  die "--target-dir requires --antigravity when other agents are selected"
fi

absolute_dir() {
  local dir="$1"
  [[ "$dir" == /* ]] || dir="$PWD/$dir"
  printf '%s\n' "${dir%/}"
}

store="$(absolute_dir "$store")"
bin_dir="$(absolute_dir "$bin_dir")"
target_dir="$(absolute_dir "${target_dir:-$HOME/.gemini/config/skills}")"
[[ -n "$store" && -n "$bin_dir" && -n "$target_dir" ]] || die "Use a subdirectory as the installation destination"
[[ ! "$store" -ef "$source_dir" ]] || die "The store cannot be the checkout itself"
case "$store/" in
  "$source_dir/skills/"*|"$source_dir/rules/"*) die "Choose a store outside the source skills and rules directories" ;;
esac

marker="$store/.agent-orchestration-install"
if [[ -L "$store" || ( -e "$store" && ! -d "$store" ) ]]; then
  die "Store already exists at $store. Set AGENT_ORCHESTRATION_HOME to a different directory."
fi
if [[ ! -f "$marker" ]]; then
  for entry in skills rules LICENSE; do
    if [[ -e "$store/$entry" || -L "$store/$entry" ]]; then
      die "Store already contains $entry at $store. Set AGENT_ORCHESTRATION_HOME to a different directory."
    fi
  done
fi

if (( dry_run )); then
  printf 'Store (dry run): %s\n' "$store"
else
  mkdir -p -- "$store"
  lock="$store/.install-lock"
  mkdir -- "$lock" 2>/dev/null || die "Cannot lock $store. If no other install is running, remove the empty $lock directory."
  staging=""
  cleanup() {
    if [[ -n "$staging" ]]; then rm -rf -- "$staging"; fi
    rmdir -- "$lock"
  }
  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  staging="$(mktemp -d "$store/.install.XXXXXXXX")"
  if (( link )); then
    for entry in skills rules LICENSE; do ln -s -- "$source_dir/$entry" "$staging/$entry"; done
  else
    tar -C "$source_dir" -cf - \
      --exclude='__pycache__' --exclude='*.py[cod]' --exclude='.pytest_cache' \
      --exclude='.ruff_cache' --exclude='.DS_Store' --exclude='*.egg-info' \
      skills rules LICENSE | tar -C "$staging" -xf -
  fi
  touch -- "$marker"
  for entry in skills rules LICENSE; do
    if [[ -e "$store/$entry" || -L "$store/$entry" ]]; then
      mv -- "$store/$entry" "$staging/previous-$entry"
    fi
    if ! mv -- "$staging/$entry" "$store/$entry"; then
      if [[ -e "$staging/previous-$entry" || -L "$staging/previous-$entry" ]]; then
        mv -- "$staging/previous-$entry" "$store/$entry"
      fi
      die "Could not install $store/$entry"
    fi
  done
  printf 'Store: %s\n' "$store"
fi

install_link() {
  local source="$1" dest="$2"
  if [[ -L "$dest" && "$(readlink "$dest")" == "$source" ]]; then
    return
  fi
  if [[ -e "$dest" || -L "$dest" ]]; then
    printf '  Skipped existing entry: %s\n' "$dest" >&2
  elif (( dry_run )); then
    printf '  %s -> %s\n' "$dest" "$source"
  else
    mkdir -p -- "$(dirname -- "$dest")"
    ln -s -- "$source" "$dest"
  fi
}

install_skills() {
  local agent="$1" dir="$2" skip="$3" rules_file="$4" config_file="$5" skill
  printf '%s skills: %s\n' "$agent" "$dir"
  for skill in codex codex-review claude agy; do
    if [[ "$skill" != "$skip" ]]; then
      install_link "$store/skills/$skill" "$dir/$skill"
    fi
  done
  printf '  To enable orchestration, add %s to %s\n' "$store/rules/$rules_file" "$config_file"
}

if (( claude )); then
  install_skills 'Claude Code' "$HOME/.claude/skills" claude claude.md '~/.claude/CLAUDE.md'
fi
if (( antigravity )); then
  install_skills 'Antigravity' "$target_dir" agy antigravity.md '~/.gemini/config/rules/orchestration.md (or ~/.gemini/GEMINI.md)'
fi
if (( codex )); then
  install_skills 'Codex' "$HOME/.codex/skills" codex codex.md '~/.codex/AGENTS.md'
fi
if (( opencode )); then
  install_skills 'OpenCode' "$HOME/.config/opencode/skills" '' codex.md '~/.config/opencode/AGENTS.md (adapt the rules to your setup)'
fi

printf 'Commands: %s\n' "$bin_dir"
install_link "$store/skills/codex/codex_agent.py" "$bin_dir/codex-agent"
install_link "$store/skills/codex-review/bin/codex-review" "$bin_dir/codex-review"
install_link "$store/skills/claude/scripts/ask.sh" "$bin_dir/claude-ask"
install_link "$store/skills/agy/agy_run.py" "$bin_dir/agy-agent"
case ":${PATH-}:" in
  *":$bin_dir:"*) printf 'PATH includes %s\n' "$bin_dir" ;;
  *) printf 'Add this to your shell profile: export PATH=%q:"$PATH"\n' "$bin_dir" ;;
esac
