# Плагины профиля default

Pack охватывает **95 регистраций** при pin Hermes `caafe5389ae585ef77387a962aee05b1bcf17029` (`v0.23.3`). В [каталоге](catalog.json) указаны имя, состояние, версия, источник, pin или Git blob и внешние требования **для каждой записи**. Он описывает состав, не успешное исполнение.

| Поставка | Записей | Что получает пользователь |
|---|---:|---|
| С закреплённым host | 63 | Штатные реализации, проверяемые по пути и blob манифеста. 58 включены штатно, 5 не активированы. Переустановка копий не нужна. |
| Установка с upstream | 18 | 12 записей каталога Hermes, пять плагинов форка `oshapovalovmail-dot/hermes-agent` и исходный hook `rtk-rewrite`. Весь пакет по конкретному SHA; не переписанные заглушки. |
| Собственные пакеты | 12 | `agents-board`, `cache-monitor`, `codemode`, `compaction`, `data-toolkit`, `harness-runner`, `heartbeat`, `keep-going`, `recall`, `soul-composer`, `subagents`, `workflows`. Исполняемые исходники и общие шаблоны из проверенного дерева (Git-снимок или принятое живое дерево), без содержимого профиля. |
| Исходные варианты базовых плагинов | 2 | Нативные `llm-wiki` и `memory-bank` с исходным skill/guard и соответствующими изменениями runtime. Не путать с адаптированными версиями базового Workbench. |

Для внешней части исходные флаги: **21 включены, 6 отключены явно, 5 установлены без активации**. Полный список — [profile.defaults.json](profile.defaults.json). Шесть явно отключённых — `agentmemory`, `autorag`, `claude-subscription-directsdk-experimental`, `hermes-teammates`, `openviking`, `project-memory-bank`. Никогда не включаем `meeting-context`, `qyp-delegate`, `reminder-actions` лишь потому, что их установили. Включение плагина не даёт сервису ключ или права на документы.

## Установка

Для единой новой установки используйте `python3.14 -IB install.py --prefix "$WB" --full-profile --with-tui --with-executors` из корня Workbench на macOS. Из 32 внешних регистраций эта команда запрашивает 29 с `--no-enable`; 63 штатные регистрации повторно не устанавливаются. Это не отчёт об активации. Пакет выбирает `$WB/profile` и `$WB/home` по receipt; launcher — `$WB/workbench`. В этом режиме подмена на `--profile pack` или `--profile base` запрещена, а `omh`, `soul-composer` и `workflows` удерживаются вне активного профиля (скан `caution`). `prepare-runtimes` уже выполнен основной командой; не повторяйте его. Примеры отдельного pack-профиля ниже относятся **только к прежней базовой установке без `--full-profile`**.

Нужен существующий отдельный Workbench `base` или `tui`; для Workflows — Node из TUI или отдельно установленный в `tool-bin`. Используйте **свежий prefix** для полного набора: каталог и venv принадлежат этому Workbench. Из checkout дистрибутива:

```sh
WB="$HOME/workbench-local"
pack() { python3.14 -I -B plugin-pack/install.py --prefix "$WB" "$@"; }
pack inventory                   # только упаковка; без Hermes, сети и плагинов
pack prepare-runtimes             # один раз: код MB, Wiki, Recall, не данные
pack install all                  # штатный Hermes PM, pinned, без автовключения
pack deps codemode                # проверенные по hash Monty wheels, CPython 3.14
pack deps rtk-rewrite             # только macOS arm64: RTK OSS 1.2.0, без init
# После проверки источников, зависимостей и настройки выбранных ниже сервисов:
pack enable covsift --accept-activation
# Если действительно нужны все исходно включённые плагины, с их доступом:
pack enable all --accept-activation
pack status                       # файлы и состояние, не функциональная приёмка
pack run --                       # запустить именно этот профиль по желанию
```

`install` и `enable` также принимают одно или несколько точных имён. По умолчанию используется новый `$WB/plugin-pack/profile` и отдельный `$WB/plugin-pack/home`; хост, его venv и `tool-bin` принадлежат указанному prefix. Для этого профиля запускайте Hermes через `pack run -- …` — не через launcher базового профиля. Установщик не копирует конфигурацию, список skill-ов, ключи или сессии из соседнего профиля. Для интегратора: поставьте обычный skill pack и его чистую стартовую конфигурацию **в этот же профиль**. `--profile base` позволяет установить отдельные дополнительные плагины в прежний профиль; имена `llm-wiki` и `memory-bank` там принадлежат базовому receipt и заменяться не будут. Исходная версия Wiki вновь поддерживает проектные области: выбирайте только те рабочие каталоги, доступ к которым разрешаете.

Установщик возьмёт внешние пакеты из GitHub, а локальные исходники соберёт в собственные детерминированные Git-репозитории под `$WB/plugin-pack/packages`. Полный результат передаётся в `hermes plugins install … --ref <sha> --no-enable --no-deps`. Для каталожных пакетов сохраняется штатная идентичность каталога. При расхождении receipt, отказе admission, удалении записи из каталога или конфликте зависимостей результат **не считается установкой**. Нет `--force`, принятия предупреждений, выдачи tool override или прямого копирования в `profile/plugins`. `install all` перечисляет отказы и возвращает ненулевой код; уже принятые пакеты сохраняются. При сомнениях не включайте их и не ослабляйте защиту. `enable` может запросить отдельное согласие штатного PM на зависимость. `status` сравнивает целевые флаги/присутствие, а не доказывает идентичность произвольно изменённых файлов установленного плагина.

## Автономный Harnessrunner

Поставляется автоматически с `--full-profile`. Для базового или TUI-профиля **этого выпуска** вызовите `pack install-runtime harness-runner`. Установка сверяет файлы в `$WB/plugin-pack/harness-runner` и ставит в venv пять закреплённых зависимостей валидатора JSON Schema из lock Hermes. Тот же код зарегистрирован и как плагин `harness-runner` (не включается автоматически). Pi запускается по вашей команде `start`.

В Workbench прежнего выпуска сохранены штатные команды. Для Harnessrunner создайте новый prefix с нужными параметрами `install.py`. Если передать прежний prefix в `install-runtime`, установщик выведет команду для того же режима установки.

Понадобится Pi Workbench 1.6.1. Выберите доверенные исполняемые файлы Pi и Node в `$WB/tool-bin` под именами `pi` и `node`. TUI уже добавляет Node. Настройте отдельный агент-профиль Pi и провайдер явно. Например, для OAuth OpenAI в новом профиле:

```sh
umask 077
PI_PROFILE="$WB/home/.pi/agent"
MB_RUNTIME="$WB/memory-bank"
if [ -f "$WB/.workbench-full-profile.json" ]; then
  MB_RUNTIME="$WB/plugin-pack/runtime/memory-bank"
fi
mkdir -p "$PI_PROFILE/skills" "$WB/profile/harness"
ln -s "$MB_RUNTIME" "$PI_PROFILE/skills/memory-bank"
(set -C; cat > "$WB/profile/harness/pi.yaml" <<'YAML'
oauth_allowlist: [openai]
paid_api_allowlist: []
fallback_chain: []
YAML
)
/usr/bin/env -i HOME="$WB/home" PI_CODING_AGENT_DIR="$PI_PROFILE" \
  PATH="$WB/tool-bin:/usr/bin:/bin" "$WB/tool-bin/pi" auth login openai
```

Для примера ниже укажите модель, которую ваш аккаунт показывает для провайдера `openai`. Команда создаёт отдельное задание для текущего рабочего каталога и передаёт ему банк профиля. При `start` выбранная модель получает указанный `prompt`.

```sh
MODEL="openai/gpt-6.2-sol"
TASK_ID=$(python3.14 -IB - "$WB" "$MODEL" <<'PY'
import json
import sys
from pathlib import Path
from uuid import uuid4

profile = Path(sys.argv[1]).resolve() / "profile"
task_id = "sample-" + uuid4().hex
spec = dict(
    task_id=task_id, role="executor", harness="pi", model=sys.argv[2],
    effort="low", prompt="Reply with READY.", agent_type=None, output_schema=None,
    step_file=str(profile / (task_id + ".md")), cwd=str(Path.cwd()),
    mb_path=str(profile / ".memory-bank"), read_only=True, idle_timeout=60,
    hard_timeout=120, session_id=None, lane="standalone", risk="low",
)
(profile / (task_id + ".json")).write_text(json.dumps(spec), encoding="utf-8")
print(task_id)
PY
)
"$WB/workbench" harnessrunner start --spec "$WB/profile/$TASK_ID.json"
REQUEST_ID=$(python3.14 -IB -c 'from uuid import uuid4; print(uuid4().hex)')
"$WB/workbench" harnessrunner state --task-id "$TASK_ID" --request-id "$REQUEST_ID"
```

Сохраните `$WB` и `$TASK_ID` для следующего клиента. Запуск асинхронный. Пока Pi готовится, повторяйте только `state` с новым `REQUEST_ID`. После завершения смотрите `$WB/profile/harness/ledger.jsonl` и журнал соответствующего задания в `$WB/profile/harness/runs/`. Ограничения подключения и исполнения применяются в профиле Workbench. Задание выполняется с правами вашей учётной записи ОС.

## Что настраивается отдельно

- **CodeMode** — исходный Monty + типизированный Hermes SDK, не compute CLI. Общий режим `optin`. Установщик не применяет необязательный патч к старой базе и не запускает eval или модели. Если нужны `only`/session tool filters, сначала установите совместимость этих API с pin хоста. Не переносите `.deps` с чужой машины.
- **Recall** — самостоятельный `recall_search` с lifecycle hooks; [исходники отдельного сервиса](services/recall) не являются второй регистрацией. В поставке нет service URL по умолчанию. Владелец разворачивает собственный loopback-сервис с отдельным `HERMES_HOME`, разрешает нужные области индексации, затем задаёт `plugins.entries.recall.settings.service_url`. Не направляйте его на произвольный уже запущенный локальный сервис: loopback сам по себе не подтверждает принадлежность профилю. Для семантического поиска нужны отдельные совместимые лицензированные веса и tokenizer. Точность заметно поднимает необязательная модель повторной сортировки: `python -m hermes_recall.reranker fetch` (136 МБ, Apache-2.0). **Хранитель памяти** (отдельное включение: `hermes recall install-keeper`) дважды в день читает новые чаты и заметки, складывает решения, ошибки, итоги, предпочтения и факты карточками в `llm-wiki/wiki/memory/` и присылает дайджест; модели задаются в `auxiliary.memory_extract` и `auxiliary.memory_judge`, тексты уходят в них без ключей и паролей. Адрес дайджеста и расписание: `keeper_deliver`, `keeper_schedule` в настройках плагина. Пин хоста, FTS5 и прямые зависимости сервиса — условия его эксплуатации, не доказательство работы. Без выбора владельца служба, обработка вложений и модели не запускаются установщиком.
- **Tavily** — hosted MCP, свой ключ/поддерживаемый вход и совместимый HTTP MCP transport. **OMH** — реальный bridge с закреплённой ревизии; CLI/каталог ролей и необязательный Jev — отдельные компоненты. Свою OMH home задайте отдельно. У **RTK** нужен именно бинарник с `rewrite` в пути Workbench, а не оболочка, разрешающая только несколько команд; на другой платформе в этом выпуске нет проверенного asset pin. Свои токены, SSH/account bindings, каталоги документов и модельные aliases не переносились.
- **Workflows** использует Node и исходный `subagents`. Для полного runtime при установке извлекается один неизменённый файл из integrity-pinned npm-архива; можно передать его как `--workflows-archive PATH`. Это чтение данных, не `npm install`. У **Soul Composer** есть оригинальный механизм сборки, но нет личного SOUL, team/recipes и bricks. Не используйте его против действующего домашнего профиля.
- `data-toolkit` передаёт исходный `python_dependencies` в штатный PM (список в каталоге). Эти диапазоны — не lock всех транзитивных библиотек; при конфликте с зависимостями данного Hermes устраните несовместимость, не подменяйте пакет. OCR и модели Docling не скачиваются упаковкой. Для `keep-going` и `heartbeat` переданы общие параметры, но не cron или адреса доставки. У `project-memory-bank` внутренний `enabled` не отменяет внешнего `disabled`.
- **Heartbeat 0.4:** тишина не останавливает запуск. Адресный сигнал требует `plugins.entries.heartbeat.allow_gateway_injection: true`, встроенного Kanban-диспетчера и подтверждённого владельца; иначе — одно уведомление без смены назначения.
- **Незавершённые поручения:** выключены по умолчанию. В обслуживающем профиле `plugins.entries.heartbeat.settings.obligation_followup` требует `enabled: true`, `routes` (точный ключ сессии → список ID пользователей строками) и, для привязки карточек, `boards` (список разрешённых досок). Нужны штатная очередь gateway, heartbeat cron и toolset `heartbeat`. Агент фиксирует критерии через `heartbeat_obligation` до обещания. Подтверждённое изменение файла в ходе одного однозначно связанного поручения откладывает проверку на 30 минут; свежий артефакт на связанной карточке тоже откладывает проверку. `/stop` отменяет поручения текущей сессии даже при временно выключенной настройке; есть и адресная отмена `obligation cancel <id>`. Передача ограниченного фрагмента диалога в DeepSeek Flash через OpenCode Go требует отдельного `share_excerpt_with_deepseek: true` в той же секции.
- **Явное делегирование Kanban (Harness Runner 0.2):** в обслуживающем профиле задайте `plugins.entries.harness-runner.settings.kanban_delegation` с `enabled: true`, точными `profile`, `route`, `actor` (строка), `board`, абсолютным `workspace` с `.memory-bank` и `pi_model` формата `provider/id` (только OAuth). `harness_delegate_kanban(board, task_id, backend)` принимает `pi` или `claude-code` и только готовые карточки `harness:manual`. `dispatched` означает очередь, не старт; выход процесса не закрывает карточку. Без этой настройки инструмент не регистрируется.
- В исходной настройке Recall были ограничения model/provider overrides. Их значения привязаны к оператору: не переносим ни разрешения на override, ни пустой список с более широким смыслом. Wiki runtime_root вычисляется внутри prefix. OMH home, частные адреса и ключи оставлены владельцу; никакой автоматической привязки к чужому сервису.

## Смежные поверхности — не прибавлять к 95

- **6 Desktop:** `autorag`, `board-insights`, `kanban-gantt`, `memory-wiki`, `omh`, `quota`. Это `desktop/` тех же pinned-пакетов; исходные JS-файлы сверены отдельно. У автора установка наблюдалась, активация не установлена. Для собственного Desktop/webapp с тем же изолированным home: `pack desktop-install all --accept-activation` (или имя) вызывает штатный Desktop installer по commit; Desktop может загрузить код при следующем сканировании. Персональные `.hermes-package.json` не копируются.
- **43 provider-plugin:** отдельно проверяются blob-ы закреплённого host; `available` не означает выбранный провайдер или действующую подписку. **3 службы:** gateway, Recall, неклассифицированная vendor-служба. Никакой launchd-регистрации, личных plist или работающих процессов не воспроизводится. Для последней сначала установите её назначение и владельца; не запускайте её от имени pack.
- **16 plugin skills** остаются у исходных пакетов (список `separate.plugin-skill` в каталоге), а не у отдельного установщика навыков. Отметки `visible`, `installed-not-visible` и `owner-disabled` не нужно выравнивать принудительным глобальным копированием: видимость задают host, состояние и регистрация владельца. Включены оригинальные `data-toolkit:analysis`, `workflows:workflow-patterns`, `llm-wiki:work-with-wiki`, шесть Tavily, четыре AutoRAG, два Teammates и один Quota.

[Права и источники](NOTICE.md). Базой аудита были инвентаризация default и закреплённые исходники перечисленных компонентов. В этом переносе проверялись только состав, источники, Git/SHA, упаковка, лицензии и отсутствие локальных параметров; плагины, upstream installers, модели, Claude Code и функциональные тесты **не запускались**.
