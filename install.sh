#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'HELP'
Usage: ./install.sh [--cursor] [--claude] [--antigravity] [--codex] [--opencode] [--all]
                    [--target-dir DIR] [--bin-dir DIR] [--link] [--dry-run]
       ./install.sh --uninstall [--dry-run]

By default, install for every existing agent directory. --target-dir sets the
Antigravity skills directory and selects Antigravity if no agent was specified.
--bin-dir overrides BIN_DIR (default: ~/.local/bin).
--link uses this checkout in place without copying. Keep it at this path.
--dry-run prints the destination paths without changing anything.
--uninstall removes this installation's managed links and package files.
For upstream installs with custom destinations, supply those paths on upgrade
or uninstall so the old links can be located.
HELP
}

die() { printf '%s\n' "$*" >&2; exit 2; }

source_dir="$(cd -P -- "$(dirname -- "$0")" && pwd)"
store="${AGENT_ORCHESTRATION_HOME:-$HOME/.local/share/agent-orchestration}"
bin_dir="${BIN_DIR:-$HOME/.local/bin}"
target_dir=""
cursor=0 claude=0 antigravity=0 codex=0 opencode=0 link=0 dry_run=0 uninstall=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --cursor) cursor=1 ;;
    --claude) claude=1 ;;
    --antigravity) antigravity=1 ;;
    --codex) codex=1 ;;
    --opencode) opencode=1 ;;
    --all) cursor=1 claude=1 antigravity=1 codex=1 opencode=1 ;;
    --bin-dir|--target-dir)
      [[ $# -ge 2 && -n "$2" && "$2" != --* ]] || die "$1 requires a directory"
      if [[ "$1" == --bin-dir ]]; then bin_dir="$2"; else target_dir="$2"; fi
      shift ;;
    --link) link=1 ;;
    --dry-run) dry_run=1 ;;
    --uninstall) uninstall=1 ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown option: $1 (see --help)" ;;
  esac
  shift
done

if (( uninstall && (cursor + claude + antigravity + codex + opencode + link) )); then
  die "--uninstall applies to the whole installation"
fi
if (( ! uninstall && cursor + claude + antigravity + codex + opencode == 0 )); then
  if [[ -n "$target_dir" ]]; then
    antigravity=1
  else
    if [[ -d "$HOME/.cursor" ]]; then cursor=1; fi
    if [[ -d "$HOME/.claude" ]]; then claude=1; fi
    if [[ -d "$HOME/.gemini/antigravity" || -d "$HOME/.gemini/config" ]]; then antigravity=1; fi
    if [[ -d "$HOME/.codex" || -d "$HOME/.agents/skills" ]]; then codex=1; fi
    if [[ -d "${XDG_CONFIG_HOME:-$HOME/.config}/opencode" ]]; then opencode=1; fi
  fi
fi
if (( ! uninstall && cursor + claude + antigravity + codex + opencode == 0 )); then
  printf '%s\n' 'No agent directories found. Run ./install.sh --all or select --cursor, --claude, --antigravity, --codex or --opencode.'
  exit 0
fi
if [[ -n "$target_dir" ]] && (( ! uninstall && antigravity == 0 )); then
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
resolved_store="$(python3 -c 'import pathlib, sys; print(pathlib.Path(sys.argv[1]).resolve())' "$store")"
case "$resolved_store/" in
  //|"$source_dir/"|"$source_dir/skills/"*|"$source_dir/rules/"*)
    die "Choose a store outside the source skills and rules directories" ;;
esac

marker="$store/.agent-orchestration-install"
links="$store/.installed-links"
package_files="$store/.installed-files"
package_helper="$source_dir/skills/team/lib/install_files.py"
claude_dir="$HOME/.claude/skills"
codex_legacy_dir="$HOME/.codex/skills"
codex_dir="$HOME/.agents/skills"
cursor_dir="$HOME/.cursor/skills"
opencode_dir="${XDG_CONFIG_HOME:-$HOME/.config}/opencode/skills"
if [[ -d "$codex_legacy_dir" && ! -d "$codex_dir" ]]; then
  codex_dir="$codex_legacy_dir"
fi

skills=(codex codex-review claude agy opencode cursor-grok cursor-openai cursor-anthropic cursor-composer cursor-google team)
commands=(codex-agent codex-review claude-ask agy-agent opencode-worker cursor-worker)
command_targets=(codex/codex_agent.py codex-review/bin/codex-review claude/scripts/ask.sh agy/agy_run.py opencode/opencode_run.py team/bin/cursor-worker)

if [[ -L "$store" || ( -e "$store" && ! -d "$store" ) ]]; then
  die "Store already exists at $store. Set AGENT_ORCHESTRATION_HOME to a different directory."
fi
for entry in "$marker" "$links" "$package_files"; do
  if [[ -L "$entry" || ( -e "$entry" && ! -f "$entry" ) ]]; then
    die "Unexpected installation metadata at $entry"
  fi
done
if [[ ! -f "$marker" ]]; then
  if (( uninstall )); then
    printf 'No managed installation at %s\n' "$store"
    exit 0
  fi
  for entry in skills rules LICENSE; do
    if [[ -e "$store/$entry" || -L "$store/$entry" ]]; then
      die "Store already contains $entry at $store. Set AGENT_ORCHESTRATION_HOME to a different directory."
    fi
  done
  [[ ! -e "$links" && ! -e "$package_files" ]] || die "Unrecognized installation metadata at $store"
fi

if (( ! dry_run )); then
  mkdir -p -- "$store"
  lock="$store/.install-lock"
  mkdir -- "$lock" 2>/dev/null || die "Cannot lock $store. If no other install is running, remove the empty $lock directory."
  staging="" updated=0
  backed_up=() installed=()
  cleanup() {
    if [[ -n "$staging" ]]; then
      if (( ! updated )); then
        local entry
        for entry in ${installed[@]+"${installed[@]}"}; do rm -rf -- "$store/$entry"; done
        for entry in ${backed_up[@]+"${backed_up[@]}"}; do
          if [[ -e "$staging/previous-$entry" || -L "$staging/previous-$entry" ]]; then
            mv -- "$staging/previous-$entry" "$store/$entry"
          fi
        done
      fi
      rm -rf -- "$staging"
    fi
    rmdir -- "$lock"
  }
  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
fi

matches_link() { [[ -L "$1" && "$(readlink "$1")" == "$2" ]]; }

record_link() {
  if ! owned_link "$1" "$2"; then printf '%s\0%s\0' "$1" "$2" >> "$links"; fi
}

owned_link() {
  local dest source
  if [[ -f "$links" ]]; then
    while IFS= read -r -d '' dest && IFS= read -r -d '' source; do
      if [[ "$dest" == "$1" && "$source" == "$2" ]]; then return 0; fi
    done < "$links"
  fi
  return 1
}

legacy_links() {
  # The upstream installer did not keep a link manifest. Recognize its exact
  # targets at standard destinations or at explicitly provided custom paths.
  local skill dir index
  for dir in "$claude_dir" "$codex_legacy_dir" "$target_dir" "$HOME/.gemini/antigravity/skills" "$HOME/.config/opencode/skills"; do
    for skill in codex codex-review claude agy; do
      if matches_link "$dir/$skill" "$store/skills/$skill"; then
        printf '%s\0%s\0' "$dir/$skill" "$store/skills/$skill"
      fi
    done
  done
  for index in 0 1 2 3; do
    if matches_link "$bin_dir/${commands[$index]}" "$store/skills/${command_targets[$index]}"; then
      printf '%s\0%s\0' "$bin_dir/${commands[$index]}" "$store/skills/${command_targets[$index]}"
    fi
  done
}

remove_link() {
  local dest="$1" source="$2"
  if matches_link "$dest" "$source"; then
    printf '  Remove: %s\n' "$dest"
    if (( ! dry_run )); then rm -- "$dest"; fi
  fi
}

if (( uninstall )); then
  if [[ ! -f "$links" ]] && (( ! dry_run )); then
    legacy_links > "$links"
  fi
  if [[ -f "$links" ]]; then
    while IFS= read -r -d '' dest && IFS= read -r -d '' source; do
      remove_link "$dest" "$source"
    done < "$links"
  else
    while IFS= read -r -d '' dest && IFS= read -r -d '' source; do
      remove_link "$dest" "$source"
    done < <(legacy_links)
  fi
  if (( dry_run )); then
    python3 "$package_helper" uninstall-dry-run "$store" "$source_dir"
  else
    python3 "$package_helper" uninstall "$store" "$source_dir"
    rm -f -- "$marker" "$links" "$package_files"
    # The lock is removed by the EXIT trap. Keep the store if it contains other files.
    trap 'cleanup; rmdir -- "$store" 2>/dev/null || true' EXIT
  fi
  exit 0
fi

if (( dry_run )); then
  printf 'Store (dry run): %s\n' "$store"
else
  if [[ -f "$marker" ]]; then
    python3 "$package_helper" verify "$store" "$source_dir"
    if [[ ! -f "$links" ]]; then legacy_links > "$links"; fi
  fi
  staging="$(mktemp -d "$store/.install.XXXXXXXX")"
  if (( link )); then
    for entry in skills rules LICENSE; do ln -s -- "$source_dir/$entry" "$staging/$entry"; done
  else
    tar -C "$source_dir" -cf - \
      --exclude='__pycache__' --exclude='*.py[cod]' --exclude='.pytest_cache' \
      --exclude='.ruff_cache' --exclude='.DS_Store' --exclude='*.egg-info' \
      skills rules LICENSE | tar -C "$staging" -xf -
  fi
  python3 "$package_helper" record "$staging" "$source_dir"
  for entry in skills rules LICENSE .installed-files; do
    if [[ -e "$store/$entry" || -L "$store/$entry" ]]; then
      backed_up+=("$entry")
      mv -- "$store/$entry" "$staging/previous-$entry"
    fi
    installed+=("$entry")
    mv -- "$staging/$entry" "$store/$entry"
  done
  touch -- "$marker" "$links"
  updated=1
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
    if ! record_link "$dest" "$source"; then
      rm -- "$dest"
      die "Could not record ownership of $dest"
    fi
  fi
}

install_skills() {
  local agent="$1" dir="$2" skip="$3" skill
  printf '%s skills: %s\n' "$agent" "$dir"
  for skill in "${skills[@]}"; do
    if [[ "$skill" != "$skip" ]]; then
      if [[ "$agent" == Codex && "$dir" != "$codex_legacy_dir" && -f "$codex_legacy_dir/$skill/SKILL.md" ]]; then
        printf '  Uses legacy Codex skill: %s\n' "$codex_legacy_dir/$skill"
        continue
      fi
      install_link "$store/skills/$skill" "$dir/$skill"
    fi
  done
}

if (( claude )); then
  install_skills 'Claude Code' "$claude_dir" claude
fi
if (( antigravity )); then
  install_skills 'Antigravity' "$target_dir" agy
fi
if (( codex )); then
  install_skills 'Codex' "$codex_dir" codex
fi
if (( opencode )); then
  install_skills 'OpenCode' "$opencode_dir" opencode
fi

find_skill() {
  local dir="$1" skill="$2" path
  if [[ -f "$dir/$skill/SKILL.md" ]]; then
    printf '%s\n' "$dir/$skill"
    return
  fi
  while IFS= read -r -d '' path; do
    path="${path%/SKILL.md}"
    if [[ "${path##*/}" == "$skill" ]]; then
      printf '%s\n' "$path"
      return
    fi
  done < <(find -L "$dir" -type f -name SKILL.md -print0 2>/dev/null)
  return 1
}

imported_skill() {
  local skill="$1" dir
  for dir in "$claude_dir" "$codex_legacy_dir" "$HOME/.agents/skills"; do
    if [[ -d "$dir" && ! "$dir" -ef "$cursor_dir" ]] && find_skill "$dir" "$skill"; then return; fi
  done
  if (( dry_run )); then
    if (( claude )) && [[ "$skill" != claude && ! -e "$claude_dir/$skill" && ! -L "$claude_dir/$skill" ]]; then
      printf '%s\n' "$claude_dir/$skill"
      return
    fi
    if (( codex )) && [[ "$skill" != codex && ! -e "$codex_dir/$skill" && ! -L "$codex_dir/$skill" ]]; then
      printf '%s\n' "$codex_dir/$skill"
      return
    fi
  fi
  return 1
}

reconcile_cursor() {
  local skill dest source imported
  if (( cursor )); then printf 'Cursor skills: %s\n' "$cursor_dir"; fi
  for skill in "${skills[@]}"; do
    dest="$cursor_dir/$skill"
    source="$store/skills/$skill"
    if imported="$(imported_skill "$skill")"; then
      if (( cursor )); then printf '  Uses Cursor import: %s\n' "$imported"; fi
      if owned_link "$dest" "$source"; then
        remove_link "$dest" "$source"
      fi
    elif (( cursor )) && ! find_skill "$cursor_dir" "$skill" >/dev/null; then
      install_link "$source" "$dest"
    fi
  done
}
if (( cursor )) || [[ -d "$cursor_dir" && -f "$links" ]]; then reconcile_cursor; fi

printf 'Commands: %s\n' "$bin_dir"
for index in "${!commands[@]}"; do
  install_link "$store/skills/${command_targets[$index]}" "$bin_dir/${commands[$index]}"
done
case ":${PATH-}:" in
  *":$bin_dir:"*) printf 'PATH includes %s\n' "$bin_dir" ;;
  *) printf 'Add this to your shell profile: export PATH=%q:"$PATH"\n' "$bin_dir" ;;
esac
