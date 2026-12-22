[English version](README.en.md)

# Agent Orchestration

Глобальные Skills для ручного делегирования между Antigravity, Cursor, Codex, Claude Code и OpenCode. Например, Gemini Neon в Antigravity ведёт задачу, а Grok через Cursor выполняет правки в отдельных worktree. Cursor и другие хосты могут оркестрировать эту же команду и обращаться к самостоятельным CLI.

Главный агент сохраняет контекст, выдаёт задания, проверяет изменения и принимает результат. Внешний агент запускается только по явной команде пользователя. Обычная работа продолжается силами главного агента и доступных ему встроенных субагентов.

## Skills и команды

| Skill | CLI | Учётная запись |
| --- | --- | --- |
| [team](skills/team/SKILL.md) | Выбирает команду, изолирует правки, организует проверку | Разрешённые пользователем продукты |
| [cursor-grok](skills/cursor-grok/SKILL.md) | `cursor-worker --family grok` | Cursor, модели Grok |
| [cursor-openai](skills/cursor-openai/SKILL.md) | `cursor-worker --family openai` | Cursor, модели OpenAI |
| [cursor-anthropic](skills/cursor-anthropic/SKILL.md) | `cursor-worker --family anthropic` | Cursor, модели Anthropic |
| [cursor-composer](skills/cursor-composer/SKILL.md) | `cursor-worker --family composer` | Cursor, модели Composer |
| [cursor-google](skills/cursor-google/SKILL.md) | `cursor-worker --family google` | Cursor, модели Google |
| [agy](skills/agy/SKILL.md) | `agy-agent` | Google Antigravity |
| [opencode](skills/opencode/SKILL.md) | `opencode-worker` | OpenCode (официальный пул Google AI Ultra Gemini 4) |
| [codex](skills/codex/SKILL.md) | `codex-agent` | OpenAI Codex |
| [codex-review](skills/codex-review/SKILL.md) | `codex-review` | OpenAI Codex, отдельный Claude Code по явному выбору |
| [claude](skills/claude/SKILL.md) | `claude-ask` | Claude Code |

Все Cursor Skills используют один `cursor-worker` и учётные данные **Cursor CLI**. OpenAI и Anthropic через Cursor расходуют доступный этому аккаунту пул или предоплаченный кредит Cursor согласно его плану. Подписки Codex и Claude Code применяются при использовании их самостоятельных CLI. OpenCode может быть главным агентом.

## Установка и обновление

Нужны Git, Bash и Python 3.10+ на POSIX-системе, а также `jq` для `claude-ask`. Установи и авторизуй CLI, которые нужны для задач. Для `cursor-worker` нужна версия Cursor CLI с поддержкой stream-json, песочницы и ограничений инструментов. Командная строка проверена на `2026.12.01-2cce722`.

```bash
git clone https://github.com/Ravenger2709/agent-orchestration.git
cd agent-orchestration
./install.sh --cursor --antigravity
```

- `./install.sh --all` устанавливает Skills для всех хостов. Можно использовать отдельные флаги `--cursor`, `--antigravity`, `--codex`, `--claude`, `--opencode` или их сочетания. Без флагов установщик обнаруживает существующие каталоги хостов.
- `./install.sh --all --dry-run` показывает план. `--link` привязывает постоянный checkout вместо копирования. Обычная установка копирует пакеты в `~/.local/share/agent-orchestration`. Команды появляются в `~/.local/bin`. Если этого каталога нет в `PATH`, добавь `export PATH="$HOME/.local/bin:$PATH"` в профиль оболочки.
- Если терминал IDE не видит команды в `PATH`, используй `"$HOME/.local/bin/cursor-worker" --models`.
- Для обновления выполни `git pull --ff-only` и повтори установку с нужными флагами. `./install.sh --uninstall --dry-run` показывает удаление, `./install.sh --uninstall` удаляет управляемые файлы и ссылки. Установщик сохраняет пользовательские Skills, предварительно существовавшие ссылки, конфигурацию, журналы и настройки подписок. Установка поверх модифицированного управляемого пакета останавливается.
- `--bin-dir DIR` или `BIN_DIR` задаёт каталог команд, `AGENT_ORCHESTRATION_HOME` меняет хранилище, `--target-dir DIR` задаёт каталог Skills Antigravity. При обновлении старой установки с нестандартными путями передай те же параметры, чтобы распознать её ссылки.

| Хост | Глобальный каталог |
| --- | --- |
| Cursor | [`~/.cursor/skills`](https://cursor.com/docs/skills), плюс совместимые каталоги при включённом импорте |
| Antigravity | [`~/.gemini/config/skills`](https://antigravity.google/docs/skills) |
| Codex | [`~/.agents/skills`](https://developers.openai.com/codex/skills), существующий `~/.codex/skills` поддерживается для старых установок |
| Claude Code | [`~/.claude/skills`](https://code.claude.com/docs/en/skills) |
| OpenCode | [`~/.config/opencode/skills`](https://opencode.ai/docs/skills) или каталог под `XDG_CONFIG_HOME` |

При совместной установке Cursor видит ссылки на общие файлы Skills через импорт Claude/Codex. Установщик убирает принадлежащие ему лишние ссылки Cursor и сохраняет независимые пользовательские Skills. Для такого варианта нужен включённый импорт сторонних Skills в Cursor. Новый одиночный `--cursor` без совместимых установок использует собственный каталог Cursor.

Шаблоны в [`rules/`](rules/) можно вручную добавить в глобальные инструкции хоста. Они тоже требуют явного делегирования. Создавать правила или настройки в каждом репозитории не нужно.

### Необязательные нативные плагины

Для локальной установки вместо прямого дублирования Skills собери отдельный пакет. В пакет входят Skills и MIT-лицензия.

```bash
mkdir -p "$HOME/.cursor/plugins/local"
python3 pack-plugin.py cursor "$HOME/.cursor/plugins/local/agent-orchestration"
python3 pack-plugin.py antigravity /tmp/agent-orchestration-antigravity
agy plugin validate /tmp/agent-orchestration-antigravity
agy plugin install /tmp/agent-orchestration-antigravity
```

Перезагрузи окно Cursor после копирования. Для команд можно использовать путь из Skill или заранее установленный `~/.local/bin`. Официальные инструкции по упаковке и установке. [Cursor](https://cursor.com/docs/reference/plugins), [Google Antigravity](https://antigravity.google/docs/build-plugins).

## Cursor CLI и выбор модели

```bash
cursor-agent login
cursor-worker --models

cursor-worker -C /abs/project --family grok --effort high --speed standard -f /tmp/task.md
cursor-worker -C /abs/project --family openai --model MODEL_ID --role researcher "Найди причину регрессии"
cursor-worker -C /abs/project --family anthropic --role reviewer --mode read "Проверь изменение"
cursor-worker -C /abs/worktrees/task --family composer --role developer --mode edit "Исправь ошибку"
cursor-worker --resume RUN_ID "Проверь граничный случай и уточни результат"
```

В настольном Antigravity запускай `cursor-worker` через штатное разрешение терминала на выполнение вне Terminal Sandbox. Обёртке нужны конфигурация хоста и доступ к сети. Для запроса каталога можно разрешить точную команду `/абсолютный/путь/cursor-worker --models`. Остальные команды используют обычные разрешения Antigravity. [Разрешения Antigravity](https://antigravity.google/docs/permissions?app=antigravity)

Если ты используешь личный ключ из Cursor Dashboard, передай `CURSOR_API_KEY` через окружение. Для одного запуска укажи `cursor-worker --auth api-key --models`. Для делегирования из IDE задай `"auth": "api-key"` в конфигурации обёртки. Для постоянного доступа сохрани сам ключ одной строкой в `${XDG_CONFIG_HOME:-$HOME/.config}/agent-orchestration/cursor-api-key` с правами `0600`. Обёртка читает файл, когда `CURSOR_API_KEY` отсутствует в окружении. Для обычного браузерного входа действует `"auth": "login"`. Ключ передаётся только в окружении процесса Cursor CLI. Не записывай его в JSON профилей или текст задачи. [Аутентификация Cursor CLI](https://prod.cursor.com/docs/cli/reference/authentication)

Для headless-запусков на проектах и изолированных Git worktree Cursor CLI требует подтверждения доверия к workspace. Вместо интерактивного обхода каждого worktree задай корневой каталог проектов в `"trusted_workspaces"` внутри `${XDG_CONFIG_HOME:-$HOME/.config}/agent-orchestration/cursor-worker.json` (например, `["/abs/path/to/projects"]`) либо передай явный `--trust` для конкретного проверенного каталога проекта. Перед передачей `--trust` обёртка проверяет, что каталог существует, читается и не является системным корнем, `$HOME` или чувствительным dot-каталогом (`.config`, `.ssh` и т.п.). Флаги `--force`, `--yolo` и `--approve-mcps` не используются, а `--disable-project-configs`, sandbox и запрет shell/MCP остаются активными. При желании workspace можно также подтвердить интерактивно:

```bash
CURSOR_DATA_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/agent-orchestration/cursor-worker/cursor-data" \
  cursor-agent --mode ask --workspace /abs/project
```

Для краткого списка актуальных моделей используй `cursor-worker --models --latest` (или с фильтром, например `--family anthropic --latest`). Флаг `--latest` показывает последнее доступное поколение каждой модельной линейки в выбранных семействах и сохраняет все его варианты. Он влияет только на отображение каталога.

Профили закрепляют поколения и выбирают только варианты из текущего каталога аккаунта. `--models` обнаруживает новые поколения и определяет режим `standard` по структуре каталога (парные `-fast` варианты и одноуровневые линейки без Fast-тира), поэтому актуальные модели вроде `claude-opus-5-5-high`, `claude-sonnet-5-5-high`, `gpt-6.2-sol-high` или `gemini-4-neon-high` можно запускать по точному `--model`. Для запуска новой версии нужен точный `--model` или изменение профиля. При неоднозначном или неподтверждённом режиме запуск прекращается с указанием конкретной причины. Для Composer 2.5 обёртка передаёт документированный `[fast=false]`, когда в каталоге есть соответствующий базовый ID. CLI самостоятельно проверяет эту привязку. [Параметры Cursor](https://cursor.com/docs/cli/overview), [варианты модели](https://cursor.com/docs/subagents).

| Семейство | Профиль по умолчанию |
| --- | --- |
| Grok | Grok 4.7 High, Standard. На некоторых планах есть только Medium |
| OpenAI | GPT-5.6 Luna Low, Standard |
| Anthropic | Claude Haiku 5.5 Low, Standard. Может потребоваться включение модели в Cursor |
| Composer | Composer 2.5 Standard |
| Google | Gemini 3.8 Flash Low, Standard. Flash — название модели |

Наличие конкретного варианта зависит от плана, команды, региона и версии CLI. [Модели и цены Cursor](https://cursor.com/docs/models-and-pricing), [Grok 4.7](https://docs.grok.com/build/agents-window/models/grok-4-7).

Единая пользовательская конфигурация находится в `${XDG_CONFIG_HOME:-$HOME/.config}/agent-orchestration/cursor-worker.json`. `CURSOR_WORKER_CONFIG` переопределяет путь. Возьми за основу [файл профилей](skills/team/cursor-worker.json). Переопределённый профиль задаёт `base` для поколения или `model` для точного ID и необязательные `effort`, `speed` (Standard), `context`. Остальные семейства наследуют встроенные настройки. `--effort`, `--speed` и `--context` сопоставляются с доступными вариантами каталога. Для Fast нужен явный `--speed fast`. Увеличенный контекст требует явного выбора размера в профиле или запуске. Auto и Max Mode заблокированы.

`--role` принимает `architect`, `developer`, `researcher`, `reviewer`, `tester`. Режим по умолчанию `read` включает нативный Ask. Для записи требуется `--mode edit`. `-C` задаёт рабочий каталог, `-f` принимает UTF-8 файл задачи, `--timeout` задаёт секунды. По умолчанию `max_parallel=2`, `timeout=900`, `catalog_timeout=30`, `max_attempts=2`. `--attempts` ограничивает повтор локальной ошибки запуска процесса и по умолчанию равен 1. После запуска модели повторов нет.

## Ручная команда, продолжение и проверка

В любом поддерживаемом хосте можно написать «Возьми двух Гроков», «Подключи Грока на разработку и Claude на ревью», «Возьми две модели OpenAI через Cursor», «Подключи Codex для поиска причины бага» или «Работай только самостоятельно, без внешних агентов».

[Skill team](skills/team/SKILL.md) описывает декомпозицию, роли, параллельный запуск, изоляцию через Git Worktrees, доработку, независимое ревью, интеграцию и проверку. Разрешение на одно семейство не расширяет бюджет на другие. Для нескольких исполнителей с правом записи главный агент выдаёт отдельные рабочие деревья. Лимит слотов действует на запуски Cursor с общим каталогом состояния. Для смешанных команд главный агент ограничивает суммарное число процессов.

Запуск печатает RUN_ID, живой ответ и имена инструментов без аргументов. Локальный RUN_ID связывает отчёт с нативным session ID. `--resume` проверяет доступность того же варианта и использует прежний workspace, роль и режим. Для успеха нужны терминальное событие провайдера, подтверждение модели, ID сессии и явный итог воркера. Главный агент всё равно проверяет ответ, diff и тесты самостоятельно.

Команды исходных продуктов остаются доступны. [Codex](skills/codex/SKILL.md) по умолчанию читает, `--backend` включает запись в workspace. [Codex Review](skills/codex-review/SKILL.md) проверяет diff в отдельной копии. [Antigravity](skills/agy/SKILL.md) поддерживает нативный режим `--advisor`. [Claude Code](skills/claude/SKILL.md) использует одну выбранную учётную запись и останавливается при лимите.

## Безопасность и расход лимитов

- Обёртки используют нативные проверки разрешений. Cursor worker включает sandbox (`"sandbox": "enabled"` по умолчанию; на системах с ограничениями AppArmor/userns можно явно задать `"sandbox": "disabled"` в `cursor-worker.json` для режима allowlist), временную конфигурацию, политику запрета shell и MCP, список разрешённых файловых инструментов и локальный блокирующий hook для вложенных субагентов. Для сборок и тестов под OS sandbox можно передавать opt-in флаг `--allow-shell`: он работает **только** при `--mode edit` и `"sandbox": "enabled"` (переключает `readBoundary` на `"system"` для совместимости со средой выполнения Linux, как у `codex` `workspace-write`, сохраняя изоляцию записи и `network=deny`). В режиме `"shell_mode": "allowlist"` (по умолчанию) разрешён только белый список префиксов `"allowed_shell"` без `; & | $ ( ) < >`; в явном режиме `"shell_mode": "sandboxed"` доступны любые команды сборки/тестов и цепочки `&&`/`|` внутри OS sandbox с fail-closed хуком `beforeShellExecution` (требует `sandbox=true`, `cwd` внутри workspace и блокирует `sudo`, сетевые утилиты и опасные `git`-подкоманды). Команды push, merge, deploy, production и смена аккаунта запрещены. По умолчанию тесты запускает главный агент. Маркер окружения блокирует вложенные запуски обёрток. Используй доверенные рабочие копии. Нативные хуки проекта, доступы и поведение провайдера зависят от его версии и конфигурации.
- Отчёты `run.json` и журналы `events.jsonl` лежат в `${XDG_STATE_HOME:-$HOME/.local/state}/agent-orchestration/cursor-worker/runs/<RUN_ID>/`. Они содержат метаданные и типы событий. Задание, ответ, сырой stream, stderr и содержимое инструментов туда не записываются. Нативный Cursor хранит собственные транскрипты в приватном `cursor-data`; живой ответ виден в терминале. Не передавай секреты в промптах и не сохраняй живой вывод без необходимости.
- Ограничение запуска и режим Standard проверяются на стороне клиента. Финансовый лимит нужно настроить в Cursor Dashboard. Для legacy-плана открой **Spending → On-Demand Usage → Monthly Limit → Disabled** и сохрани. Для плана с дополнительными кредитами открой **Billing → Additional usage credits**, отключи **Auto Top-up** и проверь доступный месячный лимит. При лимите воркер завершает работу. [Настройки расходов](https://cursor.com/dashboard/spending), [документация Cursor](https://prod.cursor.com/help/account-and-billing/spend-limits).

## Проверки и upstream

```bash
python3 -m unittest discover -s tests -v
bash -n install.sh
```

Тесты используют mock CLI и временные рабочие каталоги. Для локальной проверки авторизации и текущего каталога без запроса к модели используй `cursor-worker --models`.

Форк сохраняет историю оригинального проекта и [лицензию MIT](LICENSE). В новом клоне можно подключить [upstream](https://github.com/kirillshsh/agent-orchestration) командой `git remote add upstream https://github.com/kirillshsh/agent-orchestration.git` и обновлять ссылки через `git fetch upstream`.
