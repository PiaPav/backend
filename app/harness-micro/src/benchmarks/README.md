# LLM benchmark

Пакет содержит изолированную benchmark-систему харнесса. Продуктовые пакеты не
должны содержать специальных ветвей для benchmark; последующие runner и
evaluator используют публичные контракты харнесса.

## Контракты Этапа 1

- `config.py` строго загружает несекретные YAML-конфигурации без import-time I/O;
- `configs/` фиксирует baseline, однофакторные варианты, анализирующую модель и
  отключённую по умолчанию конфигурацию судьи;
- `schemas/` содержит JSON Schema Draft 2020-12 для карточки проекта, результата
  запуска и решения судьи;
- `prompts/judge.md` — версия `0.1.0`, статус `uncalibrated`;
- `runs/` предназначен только для локальных результатов и игнорируется Git.

## Пилот Этапов 2–3

- `projects/import_cycle/` содержит первый синтетический проект и карточку
  `benchmark.yml` с подтверждаемым по исходникам циклом импортов;
- `project.py` строго загружает карточку, проверяет межполевые инварианты,
  существование locations и вычисляет воспроизводимый digest проекта;
- `evaluators/matcher.py` формирует только кандидатов соответствия по точному
  location и лексическому meaning, не выставляя семантический verdict;
- `evaluators/deterministic.py` офлайн проверяет locations, порядок severity,
  буквальные запрещённые утверждения и точные дубликаты findings.
- `artifact_manifest.schema.json` и `artifacts.py` строго проверяют локальный
  export штатного producer, его fingerprints, размеры, SHA-256 и безопасные
  пути, после чего копируют его в отдельный staging-каталог;
- `event.py` и `runners/prepare_input.py` формируют детерминированное профильное
  событие `harness.start.v1`, совместимое с публичным `HarnessHandler`, но не
  запускают LLM или `Core`.

Локальный export пилота в `producer_exports/import_cycle/` прошёл офлайн-приёмку
baseline, но не входит в репозиторий. Manifest описывает готовый producer export
и не доказывает его происхождение. Staging не изменяет исходный source index и
не строит профили; прямой контур проверяет используемые данные при подготовке
входа и чтении инструментами.

`runners/run_configuration.py` разрешает baseline и однофакторные варианты в
неизменяемую эффективную конфигурацию, вычисляет её несекретный SHA-256 и до
запуска строго проверяет наличие выбранных профилей в staged bundle. Для
вариантов контекста обязательны полные профили и выбранная стартовая пара без
fallback на overview. Выбранные context и toolset применяет прямая composition.

`runners/technical_run.py` выполняет один наблюдаемый offline-вызов через
публичный `HarnessHandler` с инъецируемыми runner и materializer. Отдельный
technical envelope фиксирует решение доставки, проверки save/publish lifecycle,
валидность `LLMAnalysis` и статус `passed`, `failed` либо
`infrastructure_error`, не выдавая этот результат за оценку качества анализа.
`run_store.py` валидирует envelope по отдельной JSON Schema и сохраняет его
write-once в `runs/<run_id>/technical_run.json`. Этот контур не использует live
LLM, не заменяет штатную materialization и пока не собирает недоступные через
публичный runner provider usage и tool trace.

`runners/direct_input.py`, `direct_composition.py` и `direct_run.py` образуют
целевой прямой offline-контур без `HarnessHandler`, broker, materializer,
publisher и completion event. Контур повторно проверяет staged bundle, создаёт
write-once source index с корнем staged source, применяет точные context,
toolset, tool budget и runtime limits, после чего запускает настоящие
`Core`/`Orchestrator`/`ToolsEngine` с инъецируемым connector. Результат
валидируется как `LLMAnalysis` и сохраняется в отдельном безопасном technical
envelope со статусом `passed`, `failed` или `infrastructure_error`.

Асинхронный `benchmarks.runners.run_benchmark.run_benchmark(...)` связывает
карточку и явно переданный manifest в один запуск. Он сверяет `project_id` с
карточкой и проверяет точное совпадение путей и байтов staged source с её
исходниками. Вызывающая сторона передаёт новый staging-каталог, существующие
runtime и runs-каталоги, конфигурацию, идентификаторы запуска и connector.
Конфликт выходных путей отклоняется до staging. Ошибки preflight не открывают
LLM-сессию и не создают технический результат; уже подготовленный staging
может остаться. Функция возвращает путь `runs/<run_id>/direct_technical_run.json`
и публикует рядом `runtime_telemetry.json` (схема v1). Оба файла проверяются и
публикуются вместе; существующий результат не перезаписывается. Старые
результаты без sidecar остаются валидными: его отсутствие не означает нулевые
метрики.

Sidecar хранит монотонные длительности и исходы операций connector и сессии,
usage и известный `finish_reason`, вызовы инструментов и пропуски по бюджету,
наблюдаемые счётчики и причину финализации. Явный ноль в usage отличается от
отсутствующего значения. Сырые ответы, prompt, исходники, аргументы, tool
payloads и строки исключений в sidecar не записываются. Трейсы ограничены,
усечение отмечается явно. Для технических ошибок сохраняется доступная часть
телеметрии; внешняя отмена не публикует результат. Вызов `retry_send` не равен
HTTP-повтору SDK. Production-логирование и доставка логов в БД не проверяются.
У подключения отдельный `timeout_seconds`; закрытие сессии ограничено 250 мс.
Эти ограничения требуют, чтобы коннектор реагировал на отмену. В трассе
операция, прерванная дедлайном, отмечается как `cancelled`.

Чтобы собрать метаданные ответов, передайте новый `ResponseCollector()` из
`benchmarks.runners.response_collector` через `collector=`. `snapshot()` возвращает
неизменяемый снимок: порядок возврата, этап сессии, известный `finish_reason` и
счётчики prompt, completion и total tokens. Ноль отличается от отсутствующего
значения. Возврат `None` учитывается без метаданных, исключения и отмены вызовов
не записываются. Коллектор одноразовый, данные остаются в памяти и не содержат
сырых ответов. `retry_send` наблюдается отдельно, но это не счётчик HTTP-повторов
SDK. Коллектор не меняет существующее логирование харнесса.

Для context-вариантов benchmark-owned adapter выбирает профиль по его реальному
ID и не подменяет compact/architecture данные под overview-ID. Validator и
engine получают один отфильтрованный registry. Формат direct envelope не
изменился; runtime telemetry хранится в соседнем файле.

## Автономное ядро Этапа 4a

- `evaluators/judge_client.py` реализует явный async lifecycle, ограниченные
  повторы только транспортных сбоев и строгую проверку ответа по judge schema;
- `evaluators/judge.py` формирует минимальный двухсообщенческий запрос,
  последовательные повторные оценки и консервативный majority consensus;
- unit-тесты используют только инъецируемый offline transport: live API не
  вызывается и ключи не записываются в результаты;
- этап не включает calibration судьи и integration с benchmark runner. Rubric
  остаётся `uncalibrated`.

## Версионирование

- schema-контракты используют целочисленный `schema_version`; несовместимое
  изменение повышает major-версию схемы;
- конфигурации, проекты и prompts используют SemVer;
- каждый prompt хранится вместе с SHA-256, а результат запуска должен содержать
  hash разрешённой конфигурации, карточки проекта и использованных prompts;
- изменение исходников проекта или эталонных findings требует новой версии
  проекта; после первого запуска смысл существующего baseline не меняется
  молча;
- judge rubric остаётся в `0.x` и `uncalibrated`, пока вручную не размечено и не
  проверено не менее 20 findings.

## Секреты и результаты

- API key передаётся только через имя переменной окружения из конфигурации;
- ключи, environment dumps, полный judge prompt и чувствительные payload не
  сохраняются в сводных результатах или общих логах;
- один запуск хранится в отдельной неизменяемой директории `runs/<run_id>/`;
- большие профили и tool payload не копируются в сводный JSON; raw judge answer
  допустим только в локальной директории конкретного запуска;
- в репозитории допускаются только небольшие проверяемые fixtures и исходники
  синтетических проектов.

## Проверка

Из `app/harness-micro/src`:

```text
../.venv/Scripts/python.exe -m pytest benchmarks/tests -q
```

Тесты требуют `pytest`, `PyYAML` и `jsonschema`.

Для приёмки локального export разместите его manifest по пути
`benchmarks/producer_exports/import_cycle/manifest.json` и в PowerShell запустите:

```powershell
$env:BENCHMARK_ACCEPT_LOCAL_EXPORT = '1'
& ../.venv/Scripts/python.exe -m pytest benchmarks/tests/test_run_benchmark.py -q -rs -k local_import_cycle_export_acceptance
```

Без флага или при отсутствии manifest эта проверка пропускается. С имеющимся
export тест использует реальные инструменты графа и чтения исходника, но
сценарный LLM-коннектор. Это не оценка качества модели; судья не вызывается.
