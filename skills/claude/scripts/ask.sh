#!/usr/bin/env bash
# Спросить совета у Claude Code (по умолчанию актуальный Opus, effort max). Claude запускается
# полноправным: все тулы, MCP, настройки пользователя, bypassPermissions — может читать, править и запускать.
# Пробует все настроенные аккаунты Claude (~/.claude, ~/.claude-acc*) по очереди: если на одном
# исчерпан лимит подписки — идёт на следующий, пропуская дубли той же организации.
#
#   claude-ask [--model M] [--effort E] [--resume SESSION_ID] [--cwd DIR] [--no-tools] (-f /abs/question.md | "вопрос")
#
# stdout: ответ, затем строка "--- claude: ..." с session_id для --resume.
# exit 0 — ответ получен; 1 — ошибка; 3 — лимит на всех аккаунтах; 2 — неверный вызов.
set -uo pipefail

# Claude Code (Bun) не поддерживает socks*-прокси.
case "${HTTP_PROXY-}"  in [Ss][Oo][Cc][Kk][Ss]*://*) unset HTTP_PROXY  ;; esac
case "${HTTPS_PROXY-}" in [Ss][Oo][Cc][Kk][Ss]*://*) unset HTTPS_PROXY ;; esac
case "${ALL_PROXY-}"   in [Ss][Oo][Cc][Kk][Ss]*://*) unset ALL_PROXY   ;; esac
case "${http_proxy-}"  in [Ss][Oo][Cc][Kk][Ss]*://*) unset http_proxy  ;; esac
case "${https_proxy-}" in [Ss][Oo][Cc][Kk][Ss]*://*) unset https_proxy ;; esac
case "${all_proxy-}"   in [Ss][Oo][Cc][Kk][Ss]*://*) unset all_proxy   ;; esac

discover_accounts() {
  local out=()
  [ -d "$HOME/.claude" ] && out+=("$HOME/.claude")
  local d p base num
  while IFS= read -r d; do
    [ -n "$d" ] && [ -d "$d" ] && out+=("$d")
  done < <(
    for p in "$HOME"/.claude-acc*; do
      [ -d "$p" ] || continue
      base="${p##*/}"
      num="${base#.claude-acc}"
      if [[ "$num" =~ ^[0-9]+$ ]] && [ "${#num}" -le 6 ]; then
        printf '%06d %s\n' "$((10#$num))" "$p"
      else
        printf '999999 %s\n' "$p"
      fi
    done | sort | cut -d' ' -f2-
  )
  local IFS=:
  printf '%s' "${out[*]}"
}

MODEL="${CLAUDE_ASK_MODEL:-opus}"
EFFORT="${CLAUDE_ASK_EFFORT:-max}"
CWD="$PWD"
RESUME=""
FILE=""
TOOLS="default"
NO_TOOLS=0
ACCOUNTS="${CLAUDE_ASK_DIRS:-$(discover_accounts)}"
CLAUDE_BIN="${CLAUDE_ASK_BIN:-claude}"
QUESTION=""

usage() {
  cat <<'HELP'
Usage: claude-ask [--model M] [--effort E] [--resume SESSION_ID] [--cwd DIR]
                  [--no-tools] (-f FILE | QUESTION)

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
    --no-tools) TOOLS=""; NO_TOOLS=1; shift ;;   # чистое рассуждение без встроенных тулов, MCP и скиллов
    -h|--help) usage; exit 0 ;;
    --) shift; QUESTION="$*"; break ;;
    -*) echo "ask.sh: неизвестный флаг $1" >&2; usage; exit 2 ;;
    *)  QUESTION="$1"; shift ;;
  esac
done

if [ -n "$FILE" ]; then
  [ -r "$FILE" ] || { echo "ask.sh: не могу прочитать $FILE" >&2; exit 2; }
  QUESTION="$(cat "$FILE")"
fi
if [ -z "$QUESTION" ] && [ ! -t 0 ]; then QUESTION="$(cat)"; fi
[ -n "$QUESTION" ] || { usage; exit 2; }
[ -d "$CWD" ] || { echo "ask.sh: нет каталога $CWD" >&2; exit 2; }
command -v jq >/dev/null || { echo "ask.sh: нужен jq (brew install jq)" >&2; exit 2; }

SYS='Ты — старший советник для другого кодового агента, который работает над задачей в этом репозитории и пришёл посоветоваться. У тебя полные права: читай код, запускай команды и тесты, если это уточняет ответ; правь файлы только когда агент прямо просит это сделать — по умолчанию ты советуешь, а исполняет он.
Отвечай на языке задачи. Структура: 1) вердикт по предложенному решению одной фразой; 2) более сильное решение, если оно есть, с обоснованием; 3) риски и крайние случаи; 4) конкретные шаги с путями файл:строка. Если предложенное решение подходит, скажи это коротко. Без повторов вопроса.'

has_session() {
  local d="$1" sid="$2" p
  for p in "$d"/projects/*; do
    [ -f "$p/$sid.jsonl" ] && return 0
  done
  return 1
}

IFS=: read -r -a DIRS <<< "$ACCOUNTS"
if [ -n "$RESUME" ]; then
  matched_dirs=()
  for dir in "${DIRS[@]}"; do
    [ -n "$dir" ] && [ -d "$dir" ] && has_session "$dir" "$RESUME" && matched_dirs+=("$dir")
  done
  if [ "${#matched_dirs[@]}" -gt 0 ]; then
    DIRS=("${matched_dirs[@]}")
  fi
fi

LIMIT_RE='hit your .*limit|usage limit|out of usage|out of extra usage|rate.?limit|limit reached|quota|(^|[^0-9])429([^0-9]|$)'
errf="$(mktemp)" || exit 1
trap 'rm -f "$errf"' EXIT
last_msg=""
limited_orgs=":"
tried=0

for dir in "${DIRS[@]}"; do
  [ -n "$dir" ] || continue
  [ -d "$dir" ] || { echo "ask.sh: пропускаю $dir — нет каталога" >&2; continue; }

  org_id=""
  if [ -r "$dir/.claude.json" ]; then
    org_id="$(jq -r '.oauthAccount.organizationUuid // empty' "$dir/.claude.json" 2>/dev/null || true)"
  fi
  if [ -n "$org_id" ]; then
    case "$limited_orgs" in
      *":$org_id:"*)
        echo "ask.sh: пропускаю $(basename "$dir") — та же подписка уже на лимите" >&2
        continue
        ;;
    esac
  fi

  tried=$((tried + 1))
  args=(-p --model "$MODEL" --effort "$EFFORT" --output-format json
        --permission-mode bypassPermissions --dangerously-skip-permissions
        --append-system-prompt "$SYS" --tools "$TOOLS")
  if [ "$NO_TOOLS" -eq 1 ]; then
    args+=(--strict-mcp-config --disable-slash-commands)
  fi
  [ -n "$RESUME" ] && args+=(--resume "$RESUME")

  out="$(cd "$CWD" && printf '%s' "$QUESTION" | CLAUDE_CONFIG_DIR="$dir" "$CLAUDE_BIN" "${args[@]}" 2>"$errf")"
  code=$?

  if jq -e . >/dev/null 2>&1 <<<"$out"; then
    is_err="$(jq -r '.is_error // false' <<<"$out")"
    status="$(jq -r '.api_error_status // empty' <<<"$out")"
    result="$(jq -r '.result // empty' <<<"$out")"
    sid="$(jq -r '.session_id // empty' <<<"$out")"
    turns="$(jq -r '.num_turns // 0' <<<"$out")"
  else
    is_err=true; status=""; result="$out"; sid=""; turns=0
  fi
  stderr_txt="$(cat "$errf")"
  msg="${result}"$'\n'"${stderr_txt}"

  if [ "$status" = "429" ] || { { [ "$is_err" = "true" ] || [ "$code" -ne 0 ]; } && grep -qiE "$LIMIT_RE" <<<"$msg"; }; then
    if [[ "$turns" =~ ^[0-9]+$ ]] && [ "$turns" -gt 1 ]; then
      echo "ask.sh: лимит на $(basename "$dir") после начала выполнения (turns=$turns, session=${sid:-нет}) — автопереключение отменено, чтобы не повторить действия:" >&2
      printf '%s\n' "$msg" | head -c 4000 >&2
      exit 1
    fi
    echo "ask.sh: лимит на аккаунте $(basename "$dir"): $(head -c 200 <<<"$result" | tr '\n' ' ')" >&2
    [ -n "$org_id" ] && limited_orgs="${limited_orgs}${org_id}:"
    last_msg="$result"
    continue
  fi
  if [ "$is_err" = "true" ] || [ "$code" -ne 0 ]; then
    echo "ask.sh: ошибка claude (exit $code, аккаунт $(basename "$dir")):" >&2
    printf '%s\n' "$msg" | head -c 4000 >&2
    exit 1
  fi

  printf '%s\n' "$result"
  printf -- '--- claude: model=%s effort=%s account=%s session=%s turns=%s cost=$%s time=%ss\n' \
    "$MODEL" "$EFFORT" "$(basename "$dir")" "$sid" \
    "$(jq -r '.num_turns // "?"' <<<"$out")" \
    "$(jq -r '.total_cost_usd // 0 | . * 100 | round / 100' <<<"$out")" \
    "$(jq -r '(.duration_ms // 0) / 1000 | round' <<<"$out")"
  exit 0
done

if [ "$tried" -eq 0 ]; then
  echo "ask.sh: не найдено ни одного каталога аккаунта Claude (${ACCOUNTS:-пусто})" >&2
  exit 1
fi

echo "ask.sh: лимит исчерпан на всех аккаунтах (${ACCOUNTS//:/, }). Последнее сообщение: ${last_msg:-нет}" >&2
exit 3
