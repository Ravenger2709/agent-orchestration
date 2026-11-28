[English version](README.en.md)

# Agent Orchestration

Один агент ведёт задачу и принимает результат. Остальные через CLI ищут причину бага, берут отдельные правки или независимо ревьюят дифф. Главный агент сохраняет контекст задачи, а черновая работа и вывод инструментов остаются в отдельных сессиях. Так проще использовать сильные стороны каждой модели и распределять расход лимитов.

## Кому что отдавать

| Модель | Роль |
| --- | --- |
| Gemini Neon (xhigh) | Оркестратор в Antigravity, второй взгляд на UX, продукт и решения |
| Claude Opus | Оркестратор в Claude Code, совет по архитектуре, дизайн и новый UI с нуля |
| GPT Terra (xhigh) | Разведка по коду и первый проход ревью на баги и регрессии |
| GPT Sol (high) | Бэкенд, тяжёлые баги и второй проход ревью на дубли, мёртвый код и нарушения границ |
| GPT Astra (high) | Сложная архитектура, миграции и случаи, где переплетаются несколько подсистем |

Обёртки подхватывают новые поколения семейств, когда они появляются в локальном кэше Codex или списке моделей Antigravity. Claude Code сам разрешает алиас `opus`. Для обычных задач хватит указанного effort. У Terra есть отдельный режим `max` для глубокого ревью.

## Что внутри

- [Codex](skills/codex/SKILL.md) — `codex-agent` для разведки и бэкенда с живым выводом и продолжением сессии.
- [Codex Review](skills/codex-review/SKILL.md) — `codex-review` для ревью рабочего дерева, файлов или истории. Проверяет в отдельной копии проекта и хранит находки и решения по ним.
- [Claude Code](skills/claude/SKILL.md) — `claude-ask` для совета и правок по явной задаче. Переключает настроенные аккаунты при 429 или исчерпании лимита.
- [Antigravity](skills/agy/SKILL.md) — `agy-agent` для совета, разведки и правок. Показывает ход работы, повторы и ошибки.
- [Шаблоны глобальных правил](rules/) помогают главному агенту выбрать исполнителя, задать рамки и проверить результат.

## Установка

Нужны Git, Bash, Python 3.10+, `jq` для `claude-ask` и авторизованные `codex`, `claude` и `agy` для тех обёрток, которыми будешь пользоваться.

```sh
git clone https://github.com/kirillshsh/agent-orchestration && cd agent-orchestration && ./install.sh
```

Если установку выполняет ИИ-агент по ссылке от пользователя: склонируй репозиторий во временный каталог, запусти `./install.sh`, убедись, что `~/.local/bin` есть в `PATH`, и допиши подходящий шаблон из [rules/](rules/) в глобальный файл инструкций текущего агента (не удаляя существующие правила пользователя).

Установщик найдёт существующие каталоги Claude Code, Antigravity, Codex и OpenCode. Если каталоги ещё не созданы, укажи `--all` или нужные флаги `--claude`, `--antigravity`, `--codex`, `--opencode`. Каждый агент получает скиллы остальных. Codex Review доступен всем.

Код и шаблоны копируются в `~/.local/share/agent-orchestration`, команды появляются в `~/.local/bin`. После обычной установки клон можно удалить. Установщик сохраняет существующие одноимённые файлы и ссылки пользователя. Если каталог команд отсутствует в PATH, добавь его в профиль оболочки:

```sh
export PATH="$HOME/.local/bin:$PATH"
```

`--dry-run` показывает пути без записи. `--bin-dir DIR` или `BIN_DIR` меняет каталог команд, `AGENT_ORCHESTRATION_HOME` меняет место хранения. `--target-dir DIR` переопределяет каталог скиллов Antigravity (по умолчанию `~/.gemini/config/skills`). Для постоянного клона есть `--link`, который использует файлы на месте. Для обновления запусти установщик снова.

## Подключение правил

Добавь текст нужного шаблона в глобальный файл инструкций. Можно отредактировать его под свой порядок работы.

| Агент | Шаблон | Куда добавить |
| --- | --- | --- |
| Antigravity | [rules/antigravity.md](rules/antigravity.md) | `~/.gemini/config/rules/orchestration.md` (или `~/.gemini/GEMINI.md`) |
| Claude Code | [rules/claude.md](rules/claude.md) | `~/.claude/CLAUDE.md` |
| Codex | [rules/codex.md](rules/codex.md) | `~/.codex/AGENTS.md` |

## Ручной запуск и настройка моделей

```sh
codex-agent -C /abs/project "Найди, где теряется ошибка, и укажи строки"
codex-agent -C /abs/project --backend --effort high -f /tmp/task.md
codex-agent --models

# Из каталога проекта
codex-review run --files src/api.py tests/test_api.py
codex-review run --last 2 --deep

claude-ask --cwd /abs/project --model opus -f /tmp/question.md
agy-agent -C /abs/project --advisor --family neon --effort xhigh -f /tmp/question.md
agy-agent --models
```

- Для Codex зафиксируй семейство через `CODEX_TERRA_MODEL`, `CODEX_SOL_MODEL` или `CODEX_ASTRA_MODEL`, либо передай `codex-agent --model MODEL --effort LEVEL` на один запуск. `CODEX_MODELS_CACHE` задаёт другой путь до кэша.
- Для ревью используй `--model` и `--effort` для первого прохода, `--design-model` для второго. Постоянные настройки `model`, `deep_model`, `design_model` и уровни effort можно задать в `~/.claude/codex-review/config.json`. Второй проход включается на достаточно крупном диффе. Чтобы запустить только его, укажи `--pass design`. `--no-context` исключает сообщения текущей сессии из промпта.
- Для Claude есть `CLAUDE_ASK_MODEL`, `CLAUDE_ASK_EFFORT`, `CLAUDE_ASK_DIRS` (каталоги аккаунтов через двоеточие) и `CLAUDE_ASK_BIN`. `--no-tools` подходит для совета по переданному контексту.
- Для Antigravity можно передать `--model MODEL` (или `AGY_MODEL`) либо выбрать семейство через `--family neon|carbon|hydrogen` и уровень через `--effort`. Доступные модели кэшируются на сутки.

Обёртки запускают CLI с широкими правами. Указывай, какие файлы разрешено менять, и проверяй `git diff` после работы. Для рискованных задач выделяй отдельную рабочую копию. `agy-agent --advisor` ограничивает задачу промптом. Копия для ревью отделяет изменения проекта, а процесс ревьюера по-прежнему имеет доступ к окружению.

Проверки репозитория:

```sh
python3 -m unittest discover -s tests -v
```

[Лицензия MIT](LICENSE)
