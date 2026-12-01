# Wiki curator: capture → analysis

Двухслойный куратор LLM Wiki. Слой 1 — дешёвый детерминированный **capture** (хук, без LLM):
пишет факт завершения задачи в очередь `<root>/.inbox/`. Слой 2 — **analysis** (`curate.py`):
читает очередь и Memory Bank, предлагает тематические страницы.

```
hook (no LLM) ──► <root>/.inbox/<date>/<id>.json ──► curate.py ──► <root>/.proposed/*.md
                  <root>/raw/artifacts/<date>/        └─ --apply ──► wiki/ + index + lint
```

Файлы плагина (относительно `skills/work-with-wiki/`): `scripts/capture.py` — детерминированный
capture (слой 1, вызывается хуком `on_session_end`); `scripts/curate.py` — анализ; `references/capture.md`
и `references/curator.md` — контракты. `SKILL.md` ссылается на оба reference.

## Запуск

```bash
S=<plugin>/skills/work-with-wiki/scripts
python3 "$S/curate.py" --root ~/.hermes/llm-wiki          # propose (default)
python3 "$S/curate.py" --root ~/.hermes/llm-wiki --apply  # применить одобренное
python3 "$S/curate.py" --root ~/.hermes/llm-wiki --consolidate        # отчёт аудита
python3 "$S/curate.py" --root ~/.hermes/llm-wiki --consolidate --apply
python3 "$S/curate.py" --no-model                         # только payload
```

`--root` задаёт вики; `--inbox` переопределяет очередь (по умолчанию `<root>/.inbox`);
`--bank`, `--skills` — пути к Memory Bank и скиллам; `--date YYYY-MM-DD` — день среза.
Модель — one-shot `hermes -z "<payload>" -t "" -m deepseek-v4.1-flash`; при недоступности CLI
payload остаётся в `.proposed/payload-<date>.md`, и страницы готовит агент.

## Формат очереди capture

Один JSON на одну завершённую задачу/сессию. Канонический путь —
`<root>/.inbox/<YYYY-MM-DD>/<session8>-<turn8>.json`; запись атомарная (`*.part` →
`os.replace()`), и рядом в `.inbox/` лежит hardlink-алиас с тем же именем для читателей,
которые глобят `.inbox/*.json`. Хук не пишет секреты и не копирует бинарь.

```json
{
  "schema": "wiki-capture/v1",
  "id": "6f1c2ab9-9d0e4f31",
  "created_at": "2026-12-01T17:45:12+03:00",
  "session_id": "local-…",
  "task": {"summary": "что сделано, 1–3 строки", "goal": "зачем", "status": "completed"},
  "files_touched": [{"path": "plugin/…/search.py", "action": "write", "bytes": 1234}],
  "artifacts": [{"src": "/home/u/report.md",
                 "stored": "raw/artifacts/2026-12-01/report-4f2a9c11.md",
                 "path": "raw/artifacts/2026-12-01/report-4f2a9c11.md",
                 "kind": "markdown", "bytes": 4321, "sha256": "…"}],
  "commands": [{"cmd": "pytest -q", "exit": 0, "summary": "9 passed"}],
  "decisions": [{"decision": "оставить dense reranker незадействованным",
                 "rationale": "regress top@1", "scope": "recall"}],
  "notes": "что осталось, чего не делать"
}
```

`status` из capture — `completed` / `interrupted` / `stopped`; curator не падает на
значении из другого словаря.

Поля и лимиты (превышение = запись пропускается с предупреждением):

| Поле | Тип | Лимит |
|---|---|---|
| `schema` | строка | обязательно `wiki-capture/v1` |
| `id` | строка | ≤64, уникальное, filename-safe |
| `created_at` | ISO8601 | обязателен; дата = день среза |
| `session_id` | строка | ≤128 |
| `task.summary` / `task.goal` | строка | ≤2000 символов каждое |
| `task.status` | enum | `completed` / `interrupted` / `stopped` (curator печатает как есть) |
| `files_touched` | массив | ≤50; `path` ≤300, `action` created/modified/deleted |
| `artifacts` | массив | ≤20; `path` относительно `<root>` (`raw/artifacts/…`) |
| `commands` | массив | ≤30; `cmd` ≤300, `exit` int/null, `summary` ≤300 |
| `decisions` | массив | ≤20; `decision`/`rationale` ≤500 |
| `notes` | строка | ≤2000 |

Жёсткие caps записи: **JSON ≤128 KB** (capture ограничивает ход 50 файлами, 120 tool-записями и
200-символьными командами, так что запись укладывается с запасом). Артефакт capture копирует до
`max_file_bytes` (по умолчанию **5 MB**); куратор запись из-за размера артефакта **не отбрасывает** —
он читает усечённый префикс: **≤4 KB на артефакт и ≤8 KB на запись**, только текстовые расширения
(`.md .txt .json .yaml .py .sh .diff .patch .log …`). Артефакты вне `<root>` игнорируются.
Очередь не удаляется анализом: хранить 14 дней, чистит хук/отдельный cron.

## Контракт артефактов (один для обоих слоёв)

`capture.py` кладёт допущенные артефакты в `<root>/raw/artifacts/<date>/<stem>-<sha8><ext>` и пишет
в запись **путь относительно корня вики** — `artifacts[].path` (и дублирующее `stored`) вида
`raw/artifacts/2026-12-01/report-4f2a9c11.md`. `curate.py` резолвит `artifacts[].path` от `--root`;
абсолютный путь принимается, только если после `resolve()` он остаётся внутри корня. Каталога
`.inbox/artifacts/` больше нет — `.inbox/` хранит только JSON-записи и не индексируется.

## Входы

1. Очередь capture за `--date` (приоритет).
2. `progress.md` — только секции с этой датой.
3. `notes/*.md`, изменённые в этот день.
4. `agreements.md`, `orchestrator-console.md`.
5. `SKILL.md` за последние 24 ч — только путь и `description`, не полный текст.

Если очередь пуста — fallback на Memory Bank (режим виден в отчёте и manifest). Payload жёстко
ограничен **30 000 байт UTF-8**; каждый источник обрезается по бюджету. Payload всегда пишется в
`.proposed/payload-<date>.md`.

## Группировка и имена

- Одна страница = одна устойчивая тема (архитектура компонента, решение и причина, рабочий
  рецепт, класс подводных камней), а не день/стадия/сессия.
- Имя — ASCII kebab-case, стабильное: `rag-recall-architecture.md`. Заголовок — по-русски,
  конкретный, без дат и `stage-N`.
- **Не более 6 страниц за запуск**; лишние темы откладываются.

## Контракт страницы

```yaml
---
type: topic
status: proposed        # при --apply → current-synthesis
updated: 2026-12-01
sources:
  - ../../.memory-bank/progress.md
---
```

Тело начинается с `# Заголовок`; ссылки — `[[Точный заголовок]]`. Неизвестные `[[…]]`
разворачиваются в текст до записи, чтобы не создавать `broken_link`. `sources` — существующие
файлы, пути относительно `wiki/`.

## `--apply`

1. Берёт `*.md` из `.proposed/`, ставит `status: current-synthesis`, `updated: <date>`.
2. Копирует в `wiki/`, добавляет `<!-- changelog: <date> wiki-curator apply -->`.
3. Добавляет записи в `index.md` и строку в `log.md`.
4. `wiki.py index`, затем `wiki.py lint`.
5. Любая lint-ошибка или сбой index → восстановление всех затронутых файлов из снимка,
   переиндексация, отчёт об откате. Warnings/info не блокируют.

## `--consolidate`

- Дубли/near-дубли: совпадение заголовка, Jaccard ≥ `--dup-threshold` (0.55) или текст ≥0.82.
- Пару разрешает в пользу более свежей страницы; старая получает `status: superseded`.
  Одиночные stale (≥`--stale-days`, 60) только в отчёт: нельзя объявить superseded без замены.
- Однозначные битые `[[ссылки]]` чинятся по точному заголовку; ambiguous — в отчёт.
- Orphans закрываются записью в `index.md`; остаток — в отчёт.
- Без `--apply` — только отчёт `.proposed/consolidate-<date>.md`, вики не меняется.
- С `--apply` — правки, `index` + `lint`, тот же rollback.

## Граница с Memory Bank

| LLM Wiki | Memory Bank |
|---|---|
| Долговременные переиспользуемые знания | Состояние работы |
| Архитектура и устройство компонентов | Текущая стадия, чеклист, DoD |
| Решения и почему они приняты | Прогресс «что сделано» |
| Рабочие команды, конфиги, рецепты | Планы и следующие шаги |
| Подводные камни и симптомы | Открытые вопросы и блокеры |

Факт, который переживёт текущий план, — вики. Факт «где мы сейчас и что дальше» — банк.
Stage-таблицы, счётчики DoD и датированные отчёты в вики не переносятся; максимум — ссылка
на заметку-источник.

## Capture in the moment

Пиши страницу сразу, не жди ночного прохода, если найдена причина бага или неочевидный обход.
Пиши сразу, если принято решение с причиной, которое будут переспрашивать.
Пиши сразу, если команда/конфиг проверены и понадобятся снова.
Не пиши статус, прогресс, stage-таблицу или разовое наблюдение без переиспользуемой ценности.
Сомневаешься между вики и банком — сначала банк; в вики только устойчивый вывод.

## Ограничения

- `wiki.py ingest` не использовать для синтеза: он создаёт только unreviewed-инвентарь.
- Не трогать `raw/`, не переписывать источники, не удалять старые записи `log.md`.
- Не запускать два `--apply` параллельно; `.proposed/` и `.inbox/` вне `wiki/`, индекс их не видит.
- Lint проверяет структуру, не истинность: противоречия фиксировать явно.
- Секреты в очередь и страницы не попадают; в отчёте ключи не печатать.
