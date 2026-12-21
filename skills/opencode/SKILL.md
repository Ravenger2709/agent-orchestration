---
name: opencode
description: Внешний OpenCode CLI (бонусная квота Google AI Ultra для Gemini 4 Neon/Hydrogen/Carbon и 3.5 Flash-Lite) для аудита, разведки и правок по явной команде пользователя.
---

# OpenCode как внешний воркер (Google AI Ultra bonus pool)

Запускай внешний OpenCode только по явной команде пользователя, в пределах указанной задачи, модели и числа исполнителей.

OpenCode v2.5.1+ поддерживает официальный провайдер **Google AI Ultra plan** (`google-ai-plan/*`: **Gemini 4 Neon/Hydrogen/Carbon** и **3.5 Flash-Lite**, отдельный пул без расхода квоты Antigravity) и подписку **OpenCode Go** (`opencode-go/*`: `grok-4.7`, `gpt-6-luna`, `qwen4-max`, `deepseek-v4.1-flash`, `kimi-k3.1-pro`, `glm-5.4`, `minimax-m4`, `claude-haiku-5-5` и др.). **Правило по DeepSeek:** любая просьба вызвать DeepSeek означает **только последнюю модель Flash** (сейчас `opencode-go/deepseek-v4.1-flash`; `-fast` — только по явному запросу) и **ни в коем случае не `deepseek-v4-pro`**. Авторизация — через `opencode auth login` (или `/connect`). Не используй сторонние плагины и не переноси токены Antigravity или Cursor в OpenCode.

```sh
opencode-worker --models
opencode-worker -C /abs/project --advisor -f /tmp/question.md
opencode-worker -C /abs/project --read-only --add-dir /abs/evidence --family neon --timeout 0 -f /tmp/review.md
opencode-worker -C /abs/project --read-only --model opencode-go/qwen4-max --timeout 0 -f /tmp/review.md
opencode-worker -C /abs/project --read-only --model opencode-go/deepseek-v4.1-flash --timeout 0 -f /tmp/review.md
opencode-worker -C /abs/worktrees/task --family hydrogen --timeout 0 -f /tmp/task.md
opencode-worker -C /abs/project --session SESSION_ID --model google-ai-plan/gemini-4-neon "Уточни вывод"
```

Если команда отсутствует в `PATH`, вызови `"$HOME/.local/bin/opencode-worker"` или `python3 <папка-скилла>/opencode_run.py`.

- `--models` показывает доступные модели и выбранный ID для `--family` (`neon` по умолчанию, `hydrogen`, `carbon`, `flash-lite`). Если модели Google AI Ultra не подключены, обёртка останавливается с ошибкой вместо подмены на случайный бесплатный или чужой провайдер.
- По умолчанию `neon` и `hydrogen` идут с `#xhigh`, `carbon` с `#high`, `flash-lite` без суффикса (поддерживаемые варианты: `neon`/`hydrogen` — `low|medium|high|xhigh`, `carbon` — `low|medium|high`, `flash-lite` — `minimal|low|medium|high`). Переопределение — через `--effort` (`--effort default` убирает суффикс) или явный `--model provider/model[#variant]`.
- `--read-only` использует профиль агента `auditor` из `~/.config/opencode/opencode.json` (если настроен — без правок и без `shell`, но с чтением файлов и read-only MCP `codebase-memory-mcp`/`headroom`) либо встроенный `plan`.
- `--advisor` использует профиль `advisor` (все инструменты запрещены) и просит ответить только по переданному контексту.
- Обычный режим использует профиль `coder` (или встроенный `build`) — для правок всегда выдавай отдельный Git worktree.
- По умолчанию запуск идёт через тёплый фоновый сервис OpenCode с уже подключёнными MCP (`--standalone` поднимает изолированный приватный сервер). Вложенное делегирование блокируется через `AGENT_ORCHESTRATION_WORKER=1`.

Коды выхода совпадают с `agy-agent`: `0` — отчёт, `1` — ошибка, `2` — таймаут или ошибка параметров/авторизации, `3` — обрыв потока, `4` — пустой ответ, `5` — лимит/занятость (сессия сохранена, продолжай через `--session`).
