#!/usr/bin/env bash
# Спросить совета у Claude Code на одном аккаунте с проверками разрешений.
#
#   claude-ask [--model M] [--effort E] [--resume SESSION_ID] [--cwd DIR] [--read-only | --no-tools] (-f /abs/question.md | "вопрос")
#
# stdout: ответ, затем строка "--- claude: ..." с session_id для --resume.
# exit 0 — ответ получен; 1 — ошибка; 3 — исчерпан лимит; 2 — неверный вызов.
set -uo pipefail

# Claude Code (Bun) не поддерживает socks*-прокси.
case "${HTTP_PROXY-}"  in [Ss][Oo][Cc][Kk][Ss]*://*) unset HTTP_PROXY  ;; esac
case "${HTTPS_PROXY-}" in [Ss][Oo][Cc][Kk][Ss]*://*) unset HTTPS_PROXY ;; esac
case "${ALL_PROXY-}"   in [Ss][Oo][Cc][Kk][Ss]*://*) unset ALL_PROXY   ;; esac
case "${http_proxy-}"  in [Ss][Oo][Cc][Kk][Ss]*://*) unset http_proxy  ;; esac
case "${https_proxy-}" in [Ss][Oo][Cc][Kk][Ss]*://*) unset https_proxy ;; esac
case "${all_proxy-}"   in [Ss][Oo][Cc][Kk][Ss]*://*) unset all_proxy   ;; esac

MODEL="${CLAUDE_ASK_MODEL:-opus}"
EFFORT="${CLAUDE_ASK_EFFORT:-max}"
CWD="$PWD"
RESUME=""
FILE=""
TOOLS="default"
PERMISSION_MODE=acceptEdits
ACCOUNT_DIRS="${CLAUDE_ASK_DIRS:-}"
DIR="${CLAUDE_CONFIG_DIR:-${ACCOUNT_DIRS%%:*}}"
DIR="${DIR:-$HOME/.claude}"
CLAUDE_BIN="${CLAUDE_ASK_BIN:-claude}"
QUESTION=""

usage() {
  cat <<'HELP'
Usage: claude-ask [--model M] [--effort E] [--resume SESSION_ID] [--cwd DIR]
                  [--read-only | --no-tools] (-f FILE | QUESTION)

Reads stdin if no file or question is supplied. Defaults to Opus at max effort.
HELP
}

while [ $# -gt 0 ]; do
  case "$1" in
    --model|--effort|--resume|--cwd|-f|--file)
      [ $# -ge 2 ] || { echo "claude-ask: отсутствует значение для $1" >&2; exit 2; } ;;
  esac
  case "$1" in
    --model)  MODEL="$2"; shift 2 ;;
    --effort) EFFORT="$2"; shift 2 ;;
    --resume) RESUME="$2"; shift 2 ;;
    --cwd)    CWD="$2"; shift 2 ;;
    -f|--file) FILE="$2"; shift 2 ;;
    --read-only) TOOLS=Read,Glob,Grep; PERMISSION_MODE=dontAsk; shift ;;
    --no-tools) TOOLS=""; PERMISSION_MODE=dontAsk; shift ;;
    -h|--help) usage; exit 0 ;;
    --) shift; QUESTION="$*"; break ;;
    -*) echo "ask.sh: неизвестный флаг $1" >&2; usage; exit 2 ;;
    *)  QUESTION="$1"; shift ;;
  esac
done

if [ "${AGENT_ORCHESTRATION_WORKER:-}" = 1 ]; then
  echo "claude-ask: delegation from an external worker is disabled" >&2
  exit 2
fi

if [ -n "$FILE" ]; then
  [ -r "$FILE" ] || { echo "ask.sh: не могу прочитать $FILE" >&2; exit 2; }
  QUESTION="$(cat "$FILE")"
fi
if [ -z "$QUESTION" ] && [ ! -t 0 ]; then QUESTION="$(cat)"; fi
[ -n "$QUESTION" ] || { usage; exit 2; }
[ -d "$CWD" ] || { echo "ask.sh: нет каталога $CWD" >&2; exit 2; }
command -v jq >/dev/null || { echo "ask.sh: нужен jq (brew install jq)" >&2; exit 2; }

SYS='Ты — внешний исполнитель по заданию оркестратора. По умолчанию изучи вопрос и дай совет. Правь только в пределах явно порученной задачи.
Не запускай внешних агентов, команды делегирования и другие модели. Пуш, слияние, деплой, доступ к production, смена аккаунта и изменение глобальных настроек или лимитов запрещены.
Отвечай на языке задачи. Дай прямой ответ, укажи существенные риски, результаты проверок и конкретные ссылки на код с путями и строками.'

SETTINGS='{
  "permissions": {
    "denyInsteadOfPrompting": true,
    "disableBypassPermissionsMode": "disable",
    "disableAutoMode": "disable",
    "blockReadsOutsideWorkingDirectories": true,
    "blockWritesOutsideWorkingDirectories": true
  },
  "sandbox": {
    "enabled": true,
    "failIfUnavailable": true,
    "allowUnsandboxedCommands": false,
    "network": {"strictAllowlist": true}
  },
  "switchModelsOnFlag": false
}'

umask 077
errf="$(mktemp)" || exit 1
trap 'rm -f "$errf"' EXIT
args=(-p --model "$MODEL" --effort "$EFFORT" --output-format json
      --permission-mode "$PERMISSION_MODE" --safe-mode --setting-sources "" --settings "$SETTINGS"
      --append-system-prompt "$SYS" --tools "$TOOLS" --strict-mcp-config --disable-slash-commands
      --disallowedTools Agent Task SendMessage WebFetch WebSearch 'mcp__*' 'Bash(git push *)' 'Bash(git merge *)')
[ -n "$RESUME" ] && args+=(--resume "$RESUME")

out="$(cd "$CWD" && printf '%s' "$QUESTION" |
  CLAUDE_CONFIG_DIR="$DIR" CLAUDE_CODE_DISABLE_FAST_MODE=1 AGENT_ORCHESTRATION_WORKER=1 \
  "$CLAUDE_BIN" "${args[@]}" 2>"$errf")"
code=$?

if jq -e 'type == "object"' >/dev/null 2>&1 <<<"$out"; then
  is_err="$(jq -r '.is_error // false' <<<"$out")"
  status="$(jq -r '.api_error_status // empty' <<<"$out")"
  result="$(jq -r '.result // empty' <<<"$out")"
  sid="$(jq -r '.session_id // empty' <<<"$out")"
else
  is_err=true; status=""; result="$out"; sid=""
fi
msg="$result"$'\n'"$(cat "$errf")"
LIMIT_RE='hit your .*limit|usage limit|out of usage|out of extra usage|rate.?limit|limit reached|quota|(^|[^0-9])429([^0-9]|$)'
if [ "$status" = "429" ] || { { [ "$is_err" = "true" ] || [ "$code" -ne 0 ]; } && grep -qiE "$LIMIT_RE" <<<"$msg"; }; then
  echo "claude-ask: лимит исчерпан для $(basename "$DIR")" >&2
  exit 3
fi
if [ "$is_err" = "true" ] || [ "$code" -ne 0 ] || [ -z "$result" ] || [ -z "$sid" ]; then
  echo "claude-ask: Claude Code не вернул полный отчёт (exit $code)" >&2
  exit 1
fi

printf '%s\n' "$result"
printf -- '--- claude: model=%s effort=%s account=%s session=%s turns=%s cost=$%s time=%ss\n' \
  "$MODEL" "$EFFORT" "$(basename "$DIR")" "$sid" \
  "$(jq -r '.num_turns // "?"' <<<"$out")" \
  "$(jq -r '.total_cost_usd // 0 | . * 100 | round / 100' <<<"$out")" \
  "$(jq -r '(.duration_ms // 0) / 1000 | round' <<<"$out")"
