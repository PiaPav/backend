# Контракты данных микросервисов

Документ описывает контракт S3 и предшествующий файловый обмен в pipeline анализа.

## Контракты до перехода на S3

Gateway, Parser, Metrics и Harness использовали общий bind mount `./data:/data`. RabbitMQ передавал события со ссылками `file://` и метаданными. Содержимое артефактов сервисы читали из общего каталога.

| Производитель → потребитель | Событие | Поля `payload` | Данные |
| --- | --- | --- | --- |
| Gateway → Parser | `parser.start.v1` | `source_uri`, `requested_graph` | `source_uri` указывает на распакованный снимок репозитория в `/data/sources`. `requested_graph` содержит `schema_version` и `parser_semantics_version`. [Контракт команды](app/parser/src/parser_service/contracts/commands.py) |
| Parser → Metrics | `graph.ready.v1` | `source_uri`, `graph`, опциональный `source_index` | Граф и индекс записываются в `/data/graphs`. Parser публикует оба дескриптора. [Контракт события](app/parser/src/parser_service/contracts/events.py), [обработчик Parser](app/parser/src/parser_service/application/handler.py) |
| Metrics → Harness | `metrics.ready.v1` | `source_uri`, `graph`, `metrics`, опциональный `source_index` | Метрики записываются в `/data/metrics`. Адаптер Harness требует `source_index` и формирует внутреннее событие `harness.start.v1`. [Контракт Metrics](app/metrics/src/metrics_service/contracts/events.py), [адаптер Harness](app/harness-micro/src/harness_service/main.py) |
| Harness → Gateway | `harness.completed.v1` | `result`, опциональный `unique_id` | `result` содержит `uri`, `sha256`, `size_bytes`, `schema_version`. Gateway сохраняет URI результата и ID запуска, затем читает JSON из `/data/results` при запросе проекта. [Публикация Harness](app/harness-micro/src/harness_service/harness_handler.py), [приём Gateway](app/gateway/src/infrastructure/broker_adapters.py), [чтение результата](app/gateway/src/services/project_service.py) |

Parser и Metrics публикуют `parser.failed.v1` и `metrics.failed.v1`. Их `payload` содержит `stage`, `failed_event_id`, `error_code`, `message` и `retryable`. Gateway по этим событиям переводит проект в статус `failed`. Harness сообщает о сбое через решение `REJECT` или `RETRY` для текущей доставки. [Parser](app/parser/src/parser_service/application/handler.py), [Metrics](app/metrics/src/metrics_service/application/handler.py), [Gateway](app/gateway/src/infrastructure/broker_adapters.py), [Harness](app/harness-micro/src/harness_service/harness_handler.py)

## Контракты для S3

### Конверт события

Сохраняются поля `event_id`, `event_type`, `schema_version`, `occurred_at`, `correlation_id`, `causation_id`, `tenant_id`, `producer` и `payload`. `correlation_id` связывает этапы одного запуска анализа. `event_id` идентифицирует сообщение, `causation_id` указывает на вызвавшее его событие, `tenant_id` задаёт область доступа. `producer` содержит `service` и `version`. Версия схемы конверта и версия схемы артефакта независимы. [Текущий конверт](app/parser/src/parser_service/contracts/envelope.py)

### Дескриптор артефакта

| Поле | Значение |
| --- | --- |
| `uri` | Строка вида `s3://<bucket>/analysis/<tenant_id>/<kind>/<name>`, указывающая на один объект. Виды объектов: `sources`, `graphs`, `source-index`, `metrics`, `results`. |
| `sha256` | SHA-256 точных байтов объекта в виде 64 шестнадцатеричных символов нижнего регистра. |
| `size_bytes` | Размер объекта в байтах, целое неотрицательное число. |
| `schema_version` | Версия формата объекта, целое положительное число. |

| Поле `payload` | Объект | Дополнительные поля дескриптора |
| --- | --- | --- |
| `source` | ZIP со снимком одного Git-коммита. Пути внутри архива относительны корню проекта. Контрольная сумма и размер относятся к ZIP. Первая версия формата снимка — `1`. | `commit_sha` |
| `graph` | Канонический Graph DTO v1. [Формат графа](app/algorithm/src/graph_dto/CONTRACT.md) | `parser_semantics_version`, `graph_fingerprint` |
| `source_index` | JSON-индекс файлов и символов v1 с относительными путями. [Построение индекса](app/parser/src/parser/logic/source_index.py) | `project_fingerprint` |
| `metrics` | Канонический JSON метрик v1. `metrics.graph_fingerprint` совпадает с `graph.graph_fingerprint`. [Формат метрик](app/metrics/src/metrics/CONTRACT.md) | `metrics_semantics_version`, `graph_fingerprint` |
| `result` | JSON-объект результата Harness. [Модель результата в REST](app/gateway/src/models/project_models.py) | Общие поля дескриптора |

Опубликованный индекс содержит `project.root = "."`. При чтении Harness подставляет корень локально распакованного снимка в рабочую копию индекса. Это позволяет повторно получить те же байты опубликованного индекса при распаковке в другой временный каталог. [Подстановка корня в Harness](app/harness-micro/src/harness_service/local_adapters.py)

### События между сервисами

| Производитель → потребитель | Событие | Обязательные поля `payload` | Опциональные поля `payload` |
| --- | --- | --- | --- |
| Gateway → Parser | `parser.start.v2` | `source`, `requested_graph` | — |
| Parser → Metrics | `graph.ready.v2` | `source`, `graph`, `source_index` | — |
| Metrics → Harness | `metrics.ready.v2` | `source`, `graph`, `source_index`, `metrics` | — |
| Harness → Gateway | `harness.completed.v1` | `result` | `unique_id` |

У событий с суффиксом `.v2` значение `schema_version` равно `2`. Их очереди — `parser.input.v2`, `metrics.input.v2` и `harness.input.v2`.

Поля `requested_graph.schema_version` и `requested_graph.parser_semantics_version` сохраняют смысл. Схема `harness.completed.v1` уже описывает `result.uri` как строку и подходит для S3. Gateway сохраняет полный дескриптор `result` и проверяет размер и SHA-256 объекта до разбора JSON. [Запрос графа](app/parser/src/parser_service/contracts/commands.py), [контракт результата](app/harness-micro/src/harness_service/harness_handler.py)

Производитель публикует событие после успешной записи всех объектов, на которые оно ссылается. При повторной обработке опубликованный объект по тому же ключу сохраняет содержимое. Совпадение размера и SHA-256 допускает повторную публикацию ссылки. Расхождение считается конфликтом артефакта. Потребитель проверяет схему, доступ в рамках `tenant_id` и целостность скачанного объекта по дескриптору. [Текущая проверка артефактов Parser](app/parser/src/parser_service/application/handler.py), [текущая проверка входов Harness](app/harness-micro/src/harness_service/local_adapters.py)

### Переход и будущие потребители

- Для чистого перехода схема S3 применяется к новым запускам. Перенос старых файлов, поддержка `file://` и обработка старых сообщений исключены из объёма перехода. После переключения обмен артефактами через `./data` прекращается. Для распаковки и вычислений сервисы используют собственные рабочие каталоги.
- Потребитель канонического графа может подписаться на `graph.ready.v2`. Потребитель метрик может подписаться на `metrics.ready.v2`. Оба используют опубликованные дескрипторы для чтения объектов.
- Если появится отдельный производитель профилей, для входа Harness можно использовать существующие структуры `graph_profiles` и `metrics_profiles`, где имя профиля сопоставляется с его дескриптором. [Контракт профилей Harness](app/harness-micro/src/harness_service/harness_handler.py)
- MCP получает результат через REST Gateway. URI внутреннего хранилища остаётся внутри pipeline. [Интеграция MCP с Gateway](app/mcp-server/README.md)
- Контракты `parser.failed.v1` и `metrics.failed.v1` продолжают действовать. Событие о терминальной ошибке Harness оформляется отдельным изменением, если оно потребуется.
