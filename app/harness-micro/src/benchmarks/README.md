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
- `prompts/judge.md` — версия `0.2.0`, статус `uncalibrated`;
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
всех трёх стартовых пар, но не входит в репозиторий. Manifest описывает готовый
producer export и не доказывает его происхождение. Staging не изменяет
исходный source index и не строит профили; прямой контур проверяет данные при подготовке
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
и публикует рядом `runtime_telemetry.json` и канонический `run_result.json`.
Три файла проверяются и публикуются вместе; существующий результат не
перезаписывается. Старые результаты без sidecar остаются валидными: его
отсутствие не означает нулевые метрики.

Sidecar хранит монотонные длительности и исходы операций connector и сессии,
usage и известный `finish_reason`, вызовы инструментов и пропуски по бюджету,
наблюдаемые счётчики и причину финализации. Явный ноль в usage отличается от
отсутствующего значения. Сырые ответы, prompt, исходники, аргументы, tool
payloads и строки исключений в sidecar не записываются. Трейсы ограничены,
усечение отмечается явно. Для технических ошибок сохраняется доступная часть
телеметрии; внешняя отмена не публикует результат. Вызов `retry_send` не равен
HTTP-повтору. Управляемый OpenAI-compatible коннектор измеряет HTTP-повторы;
для стороннего коннектора это значение неизвестно. Для усечённых трасс
неполные сводные значения записываются как `null`, а не как полные метрики.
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

Технические проверки сравнивают фактически отправленные стартовые профили,
схемы инструментов и пакеты сообщений, затем сверяют lifecycle, лимиты и
обязательные события оркестратора. В консоль benchmark передаёт только
очищенные записи; записи этого запуска не передаются в DB handler. Это не
проверка безопасности production-логов или доставки в БД. Детерминированная
оценка и кандидаты matcher формируются только при `passed`; судья не вызывается.

Один запуск с реальным провайдером можно явно разрешить флагом `--live`.
Получить список аргументов из `app/harness-micro/src`:

```powershell
& ../.venv/Scripts/python.exe -m benchmarks run --help
```

Ключ читается из переменной окружения, указанной в разрешённой конфигурации.
Код выхода `0` означает публикацию артефактов; технический статус нужно читать
из `run_result.json`.

Проверочная конфигурация `followup-single-location` доступна через тот же CLI
с `--configuration-id followup-single-location`. Она сохраняет модель,
профили и лимиты baseline, но использует отдельный версионированный промпт:
в `location` — один существующий относительный POSIX-путь или `null`, остальные
пути — в `evidence`. Для запуска нужны новый `run_id`, новый staging и свежий
runtime. Follow-up не входит в стандартную матрицу и не заменяет baseline.

## Корпус этапа 2

Каждый каталог `projects/<project_id>/` содержит исходники в `project/` и
версионированный эталон `benchmark.yml`. Сверка исходников не требует запуска
проектов. Семь эталонных замечаний распределены по пяти проектам; шестой —
отрицательный контроль.

| Проект | Якорь и наблюдаемый факт | Чего это не доказывает |
|---|---|---|
| `import_cycle` | `package_a/service.py:1` и `package_b/repository.py:1`: встречные импорты; оба ребра также видны в локальном `dependency.files` | Неизбежный `ImportError` или deadlock |
| `complex_function` | `checkout.py`, `prepare_checkout`: в одном цикле вложены проверки, скидки и расчёт; функция также выбирает доставку и формирует сообщения | Точное значение метрики или неверный итог каждого заказа |
| `coupled_class` | `operations.py`, `OperationsDesk`: четыре конкретных зависимости и две непересекающиеся группы полей для заказов и работы площадки | Точные CBO/RFC/WMC/LCOM или цикл между компонентами |
| `layer_violation` | `infrastructure.py:3,6`: docstring запрещает зависимость от `application`, но модуль импортирует `receipt_line` | Обратное направление импорта или цикл |
| `mixed_project` | `defaults.py::add_tag` использует общий список по умолчанию; `quantities.py::parse_quantity` превращает `ValueError` в ноль; `catalog.py::unique_codes` ищет в растущем списке, что даёт квадратичный худший случай | Общее состояние у явно переданных независимых списков, перехват всех исключений или измеренное замедление |
| `clean_project` | `report.py::render_timesheet` делегирует форматирование и суммирование; намеренных проблем нет | Что любое дополнительное замечание заведомо ложно |

Минимум для экспорта каждого проекта — `canonical.full` и `metrics.full` плюс
все три стартовые пары, если нужно прогнать все варианты:

| Конфигурации | Graph | Metrics |
|---|---|---|
| `baseline`, `budget-*`, `tools-*` | `aggregate.overview` | `metrics.overview` |
| `context-compact` | `inventory.minimal` | `metrics.aggregate` |
| `context-architecture` | `aggregate.packages` | `metrics.architecture` |

Для ручной сверки удобно дополнительно использовать `dependency.files` для
импортов, `metrics.quality` для сложности, `metrics.objects` и граф вызовов для
класса; это не обязательные стартовые профили. Тесты сверяют требования к
данным и конфигурации, а не способность модели найти дефект.

Приняты экспорты всех шести проектов. В `complex_function` метрики связывают
`prepare_checkout` с цикломатической сложностью 12; в `coupled_class` у
`OperationsDesk` в экспорте WMC 6 и RFC 4, а `calls.detailed` показывает семь
динамических мест вызова, не семь точных рёбер. В `layer_violation` подтверждено
направление импорта, в `mixed_project` — три исходных фрагмента, в
`clean_project` — два точных вызова из `render_timesheet`. Числа фиксируют
содержимое принятого экспорта, а не обязательный текст ответа модели.

Для воспроизводимой упаковки предоставленного экспорта выполните из
`app/harness-micro/src` (целевой каталог должен отсутствовать):

```powershell
& ../.venv/Scripts/python.exe -m benchmarks.package_stage2_export `
  benchmarks/producer_exports/complex_function `
  benchmarks/projects/complex_function/benchmark.yml `
  benchmarks/runs/bundle-complex_function
```

Для остальных проектов замените ID. CLI возвращает путь к `manifest.json` для
runner. Упаковщик не запускает producers, сверяет исходники по байтам с
producer index, копирует готовые профили без изменений и адаптирует только
представление индекса. Проверка согласованности не доказывает происхождение
артефактов. Приёмочные bundles создаются в локальном временном каталоге pytest;
они, как и исходные экспорты, не входят в коммит.

Полная офлайн-приёмка локальных экспортов:

```powershell
$env:BENCHMARK_ACCEPT_LOCAL_EXPORT = '1'
$env:BENCHMARK_ACCEPT_STAGE2_EXPORTS = '1'
& ../.venv/Scripts/python.exe -m pytest benchmarks/tests -q --basetemp=benchmarks/runs/pytest-stage2-accept
```

## Автономное ядро Этапа 4a

- `evaluators/judge_client.py` реализует явный async lifecycle, ограниченные
  повторы только транспортных сбоев и строгую проверку ответа по judge schema;
- `evaluators/judge.py` формирует минимальный двухсообщенческий запрос,
  последовательные повторные оценки и консервативный majority consensus;
- unit-тесты используют только инъецируемый offline transport: live API не
  вызывается и ключи не записываются в результаты;
- rubric `0.2.0` остаётся `uncalibrated`; пять сохранённых live-серий относятся
  к `0.1.0` и служат только исторической точкой сравнения.

## Офлайн-постобработка этапов 4–6

- `saved_judging.judge_saved_run` принимает сохранённый `run_result.json`,
  карточку, соответствующую эффективную конфигурацию и явно переданный
  локальный evaluator. Сетевой клиент не создаётся. `write_judge_evidence`
  публикует отдельный JSON без перезаписи; исходный запуск не меняется.
- С `manifest_path=` судья получает ограниченные графовые и метрические
  свидетельства из проверенного bundle и сохраняет их в sidecar v2. Это
  ретроспективный пакет с теми же исходниками, а не доказательство того, что
  анализатор видел именно эти свидетельства. Наличие обязательных данных
  проверяется для каждой карточки; если их нет, находка остаётся в очереди
  ревью и не входит в оценённую выборку. Без manifest сохраняется режим v1.
- `run_result.json` сохраняет кандидатов matcher v1. Новые `judge_evidence`
  используют v4; отчёт воспроизводит также исторические v1–v3. Для
  двухфайлового цикла v3 ищет основное утверждение о цикле в заголовке или
  начале описания и требует оба точных пути и указание на импорт в `evidence`.
  Совпадение путей само по себе недостаточно. Два пути в одном `location`
  могут дать кандидата, но `invalid_location` сохраняется. Кандидат не
  подтверждает ни находку, ни доступность независимого графового свидетельства.
  v4 дополнительно распознаёт два точных пути через `;` при наличии обоих
  встречных Python-импортов и основного утверждения о цикле.
- `calibration.load_calibration_corpus()` загружает 20 примеров с черновой
  эталонной разметкой. Это материал для проверки, не результаты человеческой
  верификации или калибровки модели.
- `experiment_plan.build_plan(config, projects)` строит 156 слотов: сначала
  30 baseline, затем 126 однофакторных. Планирование не запускает модели.
- `reports.build_report.build_report(plan, projects, runs, judges)` принимает
  пути к сохранённым JSON и пересчитывает консенсус и сводку без повторной
  оценки. Для sidecar v2 передайте `manifests={run_id: manifest_path}`: отчёт
  повторно извлекает свидетельства и сверяет их с сохранёнными данными. Для v1
  mapping не нужен. `render_json` возвращает стабильное представление. Дельты с baseline
  описательные, по непарным выборкам. Неизвестная стоимость остаётся `null`,
  а fixture-отчёт не выдаёт shortlist или production-рекомендацию.

### MVP: обнаружение эталонной проблемы

- `build_report` публикует отдельный блок `mvp_detection`. На каждый
  технически успешный запуск и каждый эталонный ID приходится одно
  наблюдение. Разрешённый `confirmed` или `partial` с нужным ID даёт
  `detected`; дубликаты балл не увеличивают. Если обнаружения нет, кандидат
  в очереди ревью отмечается как `unresolved`, кандидат без артефакта судьи —
  как `missing_judge`, а отсутствие подходящего кандидата или совпадения —
  как `not_detected`. Все четыре статуса входят в знаменатель; покрытие
  плана, технический успех и стоимость показываются отдельно.
- Для `clean_project` отдельно показываются доля успешных запусков с любым
  замечанием и число запусков, где хотя бы одно разрешённое замечание получило
  `unsupported`. Это индикаторы, а не доказанная частота ложных срабатываний:
  в чистом проекте могут быть новые реальные проблемы. Покрытие оценками и
  прежние `quality` / `detection_by_issue` остаются в отчёте.
- Офлайн CLI `benchmarks.reports.calibration_report` добавляет
  `mvp_calibration` поверх тех же файлов: для положительных кейсов считает
  совпадение ID, для отрицательных — верный отказ и ложное принятие.
  Неразрешённые кейсы остаются в знаменателях; `exact_pair` не меняется.
- Для MVP можно начать сбор технического baseline без приёмки полной rubric.
  `benchmarks run --live` запускает только анализатор; сохранённый ответ
  оценивается отдельной командой. Не подменяйте live-оценки сценарными и не
  выбирайте конфигурацию автоматически по прежнему Q.

### Первая сквозная проверка baseline

Из `app/harness-micro/src`, с `BENCHMARK_JUDGE_API_KEY` в окружении и теми же
настройками судьи, которые сохранены в `run_result.json`:

```powershell
$id = 'mvp-baseline-import-cycle-9478ec59'
$dir = "benchmarks/runs/$id"
$manifest = 'benchmarks/producer_exports/import_cycle/manifest.json'
& ../.venv/Scripts/python.exe -B -m benchmarks.saved_judging judge --live `
  --config-dir benchmarks/configs --run "$dir/run_result.json" `
  --project-dir benchmarks/projects/import_cycle --manifest $manifest `
  --output "$dir/judge_evidence.json"
```

После успешной публикации sidecar соберите отчёт офлайн:

```powershell
& ../.venv/Scripts/python.exe -B -m benchmarks.reports.build_report `
  --config-dir benchmarks/configs --projects-root benchmarks/projects --baseline-only `
  --run "$dir/run_result.json" --judge "$dir/judge_evidence.json" --manifest $id $manifest `
  --output benchmarks/runs/mvp-baseline-first-report.json
```

Выходные файлы не перезаписываются. Проверяйте `reviewer_queue`,
`mvp_detection` и `technical` отдельно: публикация sidecar не гарантирует, что
судья разрешил все замечания. Затем повторите цепочку для одного технически
успешного `clean_project` и добавьте его к отчёту отдельными `--run`, `--judge`
и `--manifest RUN_ID PATH`. Для чистого проекта без замечаний запросов к судье
не будет. CLI не смешивает `fixture` и `live`; пропущенные слоты видны, но не
считаются неуспешными запусками. `--baseline-only` ограничивает план 30 слотами;
без него отчет включает и однофакторные варианты. Судья по-прежнему
`uncalibrated`, поэтому отчёт не выбирает production-конфигурацию.

### Пилот Judge v5 с полным исходным кодом

Флаг `--full-project-source` вместе с `--diagnostic-matcher` заменяет
фрагмент по `location` полным UTF-8 исходным снимком из проверенного bundle.
Файлы передаются с относительными путями. Снимок нужен только судье и не
означает, что анализатор видел этот код. Невалидный `location` по-прежнему
отмечается отдельно. При размере исходников больше 64 КиБ проверка завершается
до сетевых вызовов, без обрезки и без перехода к фрагментам. Исходный текст не
сохраняется в файле оценки или отчёте. Оценки по фрагментам и по полному коду
нужно сравнивать в двух отдельных отчётах.

Из `app/harness-micro/src` с `BENCHMARK_JUDGE_API_KEY` в окружении и уже
подготовленной копией исторической конфигурации:

```powershell
$config = 'benchmarks/runs/judge-config-historical/configs'
$cases = @{Project='complex_function'; Repeat=5},
         @{Project='coupled_class'; Repeat=1},
         @{Project='clean_project'; Repeat=1}
foreach ($case in $cases) {
    $project = $case.Project
    $dir = "benchmarks/runs/mvp-baseline-$project-r$($case.Repeat)"
    $output = "$dir/judge-v5-full-source-a1.json"
    Write-Host "Оцениваю $dir"
    & ../.venv/Scripts/python.exe -B -m benchmarks.saved_judging judge --live `
        --diagnostic-matcher --full-project-source --config-dir $config `
        --run "$dir/run_result.json" --project-dir "benchmarks/projects/$project" `
        --manifest "benchmarks/runs/bundle-$project/manifest.json" --output $output
    if ($LASTEXITCODE -ne 0) { throw "Пилот остановлен: $dir" }
    Write-Host "Файл записан: $output"
}
```

Сравните с `judge-v5-pilot-a1.json` этих же прогонов. Модель, настройки
консенсуса и исходные ответы анализатора остаются прежними. Код выхода `0`
подтверждает запись файла, а не успешность всех голосов. Для повторной попытки
укажите новое имя файла.

### Раздельная оценка Detection и Quality

Экспериментальный протокол `adjudicate` не заменяет историческую команду `judge`.
Он оценивает сохранённые замечания по всем эталонам и проверенному полному
снимку исходников. Два голоса за один результат Detection (при совпадении ID
для `match`) достаточны, даже если третий вызов завершился ошибкой. Оценки
качества и необходимость их ручной проверки считаются независимо.
Адаптивное голосование и автоматическая приёмка не включены.

Из `app/harness-micro/src`, с ранее настроенным `BENCHMARK_JUDGE_API_KEY`:

```powershell
$config = 'benchmarks/runs/judge-config-historical/configs'
$id = 'mvp-baseline-complex_function-r5'
$dir = "benchmarks/runs/$id"
$manifest = 'benchmarks/runs/bundle-complex_function/manifest.json'
$run = "$dir/run_result.json"
$output = "$dir/adjudication-v3-pilot-a1.json"

& ../.venv/Scripts/python.exe -B -m benchmarks.saved_judging adjudicate --live `
    --config-dir $config --run $run --project-dir benchmarks/projects/complex_function `
    --manifest $manifest --output $output

& ../.venv/Scripts/python.exe -B -m benchmarks.reports.adjudication_report `
    --config-dir $config --projects-root benchmarks/projects --run $run `
    --manifest $id $manifest --adjudication $output
```

Это smoke-проверка Judge, не независимая калибровка. Для калибровки заранее
зафиксируйте отдельную выборку, не использованную для настройки рубрики, и
разметьте её без просмотра решений Judge. Отчёт принимает повторяемые `--run`,
`--manifest`, `--adjudication`. Для создания незаполненного шаблона по одному
запуску используйте те же `--run` и `--manifest`, но вместо `--adjudication`
передайте `--create-holdout-template RUN_ID --output NEW_PATH`. Для общей
выборки объедините массивы `findings` шаблонов: заполните каждую метку выбранных
запусков (включая отрицательные), `author` и `date`. `match` требует правильного
`matched_issue_id`, `no_match` — `null`; обоснованную находку вне эталона можно
отметить `legitimate_novel: true`.

Передайте готовый `--holdout PATH`; для сопоставления на одних замечаниях
добавьте исторические v5 full-source файлы аргументами `--previous PATH`.
Отчёт показывает точечные оценки, а не утверждает, что пороги доказаны.
До независимой приёмки не переоценивайте все 145 сохранённых запусков.

### Калибровка реального судьи пользователем

Из `app/harness-micro/src` подготовьте офлайн-шаблон (выходной файл не должен
существовать, его родительский каталог должен существовать):

```powershell
& ../.venv/Scripts/python.exe -B -m benchmarks.stage4_calibration review `
  --config-dir benchmarks/configs --output benchmarks/runs/stage4-review.json
```

Сверьте каждый ID с `calibration_corpus.yml`, исходниками и rubric. Только
после проверки заполните `reviewer`, `reviewed_at` и `accepted: true` для
принятых кейсов. Пустые или непринятые строки блокируют онлайн-запуск, даже
если выбран один кейс. Если разметку надо исправить, пересоздайте шаблон для
новых хешей; не подменяйте хеши вручную.

В выбранном `judge.yml` задайте `enabled: true`, полный HTTPS URL endpoint
Chat Completions (клиент использует его как есть), точный ID модели и имя
переменной ключа `BENCHMARK_JUDGE_API_KEY`. Ключ задаётся только в окружении
пользовательского процесса, не в YAML. Сохраните неизменными rubric и её хеш.
Сначала проверьте один кейс, затем уберите `--case` и задайте новый `--output`
для полного корпуса:

```powershell
& ../.venv/Scripts/python.exe -B -m benchmarks.stage4_calibration calibrate --live `
  --config-dir benchmarks/configs --review benchmarks/runs/stage4-review.json `
  --case tags-correct --output benchmarks/runs/stage4-smoke.json
```

Текущим 20 кейсам достаточно исходных фрагментов. Для кейсов, где карточка
требует граф или метрики (например `import_cycle`), передайте
`--bundle-root benchmarks/producer_exports`: ожидается
`<bundle-root>/<project_id>/manifest.json`. Один кейс — три оценки, весь
корпус — 60 оценок без учёта транспортных повторов. В `agreement` точное
совпадение считается по паре verdict/ID; неразрешённые случаи не дают
совпадения в метрике по всем попыткам. Это согласие с проверенной разметкой при
штатном входе с карточками, а не независимый тест точности. CLI не объявляет
модель калиброванной автоматически. Live-оценка сохранённых ответов анализатора
этой командой не запускается: она предназначена для калибровочного корпуса.

### Следующая итерация этапа 4

1. **Адресная перепроверка.** Из `app/harness-micro/src` создайте новый шаблон
   и подтвердите все 20 разметок для rubric `0.2.0`. Review от `0.1.0` не подойдёт.
   `--targeted` выбирает ровно пять `*-partial` и три проблемных `*-false`.
   Каждая серия — 24 оценки без учёта транспортных повторов:

   ```powershell
   & ../.venv/Scripts/python.exe -B -m benchmarks.stage4_calibration review `
     --config-dir benchmarks/configs --output benchmarks/runs/stage4-v020-review.json
   # После ручного подтверждения review и настройки ключа в окружении:
   foreach ($n in 1..3) {
     & ../.venv/Scripts/python.exe -B -m benchmarks.stage4_calibration calibrate --live `
       --config-dir benchmarks/configs --review benchmarks/runs/stage4-v020-review.json `
       --targeted --output "benchmarks/runs/stage4-v020-targeted-r$n.json"
     if ($LASTEXITCODE -ne 0) { break }
   }
   ```

   Офлайн-сравнение на тех же восьми кейсах:

   ```powershell
   $old = @('benchmarks/runs/stage4-calibration.json') + @(2..5 | ForEach-Object { "benchmarks/runs/stage4-calibration-r$_.json" })
   $new = @(1..3 | ForEach-Object { "benchmarks/runs/stage4-v020-targeted-r$_.json" })
   & ../.venv/Scripts/python.exe -B -m benchmarks.reports.calibration_report --targeted --baseline $old --candidate $new
   ```

   Отчёт отдельно считает голоса, неразрешённые кейсы и точную пару «вердикт +
   ID»: основной знаменатель — все кейс-прогоны, а не только разрешённые.
   Три новых кода: `provider_response_shape`, `invalid_json`,
   `schema_violation`. Старый `invalid_judge_response` не раскладывается задним
   числом. Отчёт также показывает, какие настройки не записывались в v1:
   для сравнения удерживайте их неизменными. Три серии по восемь кейсов —
   восемь уникальных кейсов, не 24 независимых примера.

2. **Контроль после адресной проверки.** Не используйте `acceptance_control.yml`
   для дальнейшей настройки rubric. Сначала согласуйте пороги, затем при
   неизменной rubric подтвердите все девять черновых разметок отдельно от
   tuning-корпуса. Для этой выборки не нужен `--bundle-root`.

   ```powershell
   & ../.venv/Scripts/python.exe -B -m benchmarks.stage4_calibration review --control `
     --config-dir benchmarks/configs --output benchmarks/runs/stage4-v020-control-review.json
   # После ручной проверки, не подставляя прежние хеши или подтверждения:
   & ../.venv/Scripts/python.exe -B -m benchmarks.stage4_calibration calibrate --live --control `
     --config-dir benchmarks/configs --review benchmarks/runs/stage4-v020-control-review.json `
     --output benchmarks/runs/stage4-v020-control.json
   & ../.venv/Scripts/python.exe -B -m benchmarks.reports.calibration_report `
     --baseline benchmarks/runs/stage4-v020-control.json
   ```

   **Предложение для предварительного согласования:** для трёх адресных серий —
   не менее 2/3 точных итоговых пар на каждом из восьми кейсов и 69/72
   технически валидных ответов. Для контроля — не менее 8/9 точных пар по всем
   кейсам, не менее 2/3 в каждом классе и 3/3 для `unsupported`, не более
   1/9 без решения и не менее 26/27 технически валидных ответов. Это малая
   проверка приёмки на тех же типах задач, не оценка production-точности.
   CLI не принимает решение о калибровке. Эта приёмка нужна для полной rubric,
   но не блокирует технические замеры MVP.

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
export тест запрашивает `dependency.files` и использует реальные инструменты
графа и чтения исходника, но
сценарный LLM-коннектор. Это не оценка качества модели; судья не вызывается.
