# PiaPav MCP adapter

Отдельный MCP-сервер поверх REST API Gateway. Предоставляет три инструмента:

| Инструмент | Аргументы | Gateway |
|---|---|---|
| `start_analysis` | `name`, `repository_url`, `branch` | `POST /v1/project` |
| `get_analysis` | `project_id` | `GET /v1/project/{project_id}` |
| `list_analyses` | — | `GET /v1/project` |

Адаптер не импортирует компоненты Gateway и не подключается к PostgreSQL, RabbitMQ или `/data`.
Состояние и результат анализа хранят существующие сервисы. Результаты инструментов содержат
`project_id` вместо REST-поля `id`, остальные данные проекта сохраняются.

## Установка

Из этой директории, Python 3.13+ и установленный `uv`:

```bash
uv sync --extra test --locked
```

Окружение создаётся в `app/mcp-server/.venv`. Runtime-зависимости описаны в `pyproject.toml`,
разрешённые версии зафиксированы в `uv.lock`. Используется официальный Python SDK MCP 1.x.
Проверки не требуют запущенных PostgreSQL, RabbitMQ, Gateway или LLM:

```bash
uv run --no-sync pytest
```

## API-ключ Gateway

Пользователь входит в Gateway через `/v1/auth/login`, получает JWT и создаёт отдельный ключ:

```http
POST /v1/api-keys
Authorization: Bearer <JWT>
Content-Type: application/json

{"name": "MCP integration", "expires_in_days": 90}
```

Полный ключ находится в поле `key` ответа создания и больше не возвращается списком ключей.
Gateway проверяет ключ, срок действия и отзыв при каждом REST-запросе адаптера.
Сейчас ключ имеет доступ к проектам всего аккаунта: `project_ids` у ключа отражает создание
заявок, а не ограничения чтения. Отзыв: `DELETE /v1/api-keys/{key_id}` с JWT.

Ни ключи, ни JWT не передаются аргументами MCP-инструментов. Не добавляйте их в репозиторий,
запрос модели или URL. `.env` автоматически не загружается адаптером: используйте окружение
процесса, настройки клиента или менеджер секретов.

## Локальный запуск: stdio

MCP-клиент запускает отдельный процесс для пользователя. `PIAPAV_API_KEY` — его ключ Gateway.
Например, после задания переменных окружения:

```bash
export PIAPAV_GATEWAY_URL=http://localhost:8000
read -rs -p 'Gateway API key: ' PIAPAV_API_KEY
export PIAPAV_API_KEY
uv run --no-sync piapav-mcp
```

Все сообщения MCP идут через stdout, диагностика — через stderr. Клиент должен использовать
полный путь к установленному executable. Пример настроек клиента (имена и механизм подстановки
переменных зависят от клиента; замените placeholders в защищённых настройках):

```json
{
  "mcpServers": {
    "piapav": {
      "command": "/absolute/path/backend/app/mcp-server/.venv/bin/piapav-mcp",
      "args": ["--transport", "stdio"],
      "env": {
        "PIAPAV_GATEWAY_URL": "http://localhost:8000",
        "PIAPAV_API_KEY": "<personal Gateway API key>"
      }
    }
  }
}
```

Можно также запускать `.venv/bin/python -m piapav_mcp`.

## Сетевой запуск: Streamable HTTP

Endpoint: `http://127.0.0.1:8001/mcp`. Каждый HTTP-запрос, включая discovery и инициализацию,
требует ровно один заголовок `X-MCP-Key`. Для разных пользователей настраивается отображение
внешнего MCP-ключа в персональный ключ Gateway через `PIAPAV_MCP_CREDENTIALS`:

```text
{"<MCP key of user A>": "<Gateway key of user A>", "<MCP key of user B>": "<Gateway key of user B>"}
```

Это JSON-объект в переменной окружения, а не файл в репозитории. Задайте его средствами
менеджера секретов или окружения развёртывания, затем запустите:

```bash
export PIAPAV_GATEWAY_URL=http://localhost:8000
uv run --no-sync piapav-mcp --transport streamable-http
```

Клиент подключается к `/mcp`, передавая `X-MCP-Key: <его MCP-ключ>` в каждом запросе.
Адаптер выбирает соответствующий ключ Gateway и отправляет только его в `X-API-Key`.
Внешний `Authorization` и MCP-ключ не пересылаются Gateway. Ключи разных запросов не меняют
общие HTTP-заголовки клиента. Stateful MCP-сессии не используются.

`PIAPAV_API_KEY` не используется как общий fallback в HTTP-режиме. Если `PIAPAV_MCP_CREDENTIALS`
не задана или пуста, сервер не запустится. Изменение отображения требует перезапуска адаптера;
отзыв/истечение Gateway-ключа действует при следующем запросе без перезапуска.

`X-MCP-Key` — собственная авторизация для закрытых интеграций с клиентами, поддерживающими
настраиваемые заголовки. Это не реализация OAuth/discovery авторизации MCP. Для клиента,
который требует OAuth, нужен отдельный OAuth-слой на входе. При удалённом доступе используйте
HTTPS на reverse proxy и задайте разрешённые Host/Origin для публичного адреса. CORS для
браузерных клиентов в этой версии не настраивается.

## Настройки

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `PIAPAV_GATEWAY_URL` | `http://localhost:8000` | Фиксированный HTTP(S) адрес Gateway без учётных данных, query и fragment |
| `PIAPAV_API_KEY` | — | Обязательный Gateway-ключ для stdio |
| `PIAPAV_MCP_CREDENTIALS` | — | Обязательное JSON-отображение ключей для HTTP |
| `PIAPAV_REQUEST_TIMEOUT` | `30` | Тайм-аут сетевой операции чтения, секунды |
| `PIAPAV_START_TIMEOUT` | `180` | Тайм-аут сетевой операции запуска, секунды |
| `PIAPAV_POLL_AFTER_SECONDS` | `10` | Рекомендованный интервал повторной проверки |
| `PIAPAV_MCP_HOST` | `127.0.0.1` | Адрес HTTP-прослушивания |
| `PIAPAV_MCP_PORT` | `8001` | HTTP-порт |
| `PIAPAV_ALLOWED_HOSTS` | `127.0.0.1:*,localhost:*,[::1]:*` | Разрешённые Host, через запятую |
| `PIAPAV_ALLOWED_ORIGINS` | `http://127.0.0.1:*,http://localhost:*,http://[::1]:*` | Разрешённые Origin, через запятую |

CLI-флаги `--host` и `--port` имеют приоритет над окружением. Host/Origin-проверки SDK всегда
включены, в том числе при прослушивании `0.0.0.0`. Например, для reverse proxy:
`PIAPAV_ALLOWED_HOSTS=mcp.example.com` и `PIAPAV_ALLOWED_ORIGINS=https://mcp.example.com`.
Origin может отсутствовать у небраузерного клиента; если передан, он проверяется.

Тайм-ауты HTTPX ограничивают ожидание сетевых операций, а не общее время фонового анализа.
Редиректы Gateway не выполняются, чтобы не пересылать ключ на другой адрес.

## Асинхронный анализ

1. Вызвать `start_analysis(name, repository_url, branch)`.
2. Сохранить `project_id`. В текущем Gateway ответ 202 приходит после скачивания репозитория
   и публикации события. Сам анализ выполняется после этого в существующей цепочке сервисов.
3. При `pending` вызвать `get_analysis(project_id)` спустя `poll_after_seconds`.
4. При `completed` использовать поле `result`, при `failed` — поле `error`.

Пример pending-ответа (сокращён):

```json
{"project_id": 42, "status": "pending", "result": null, "error": null, "poll_after_seconds": 10}
```

Поле `poll_after_seconds` добавляет адаптер только для `pending`. Это рекомендация клиенту:
адаптер не планирует уведомления, не опрашивает Gateway в фоне и не показывает проценты или
внутренние стадии анализа. Планирование повторного вызова выполняет MCP-клиент/агент.
При необходимости клиент ограничивает общее время ожидания. Его истечение не означает
`failed` и не отменяет анализ. После отключения клиента или перезапуска адаптера можно снова
получить состояние по сохранённому `project_id`. Результат возвращается целиком, без усечения;
крупные результаты должны помещаться в ограничения выбранного MCP-клиента.

Ошибки авторизации, доступа, лимита, сети или формата ответа Gateway возвращаются как ошибки
инструмента MCP, а не как статус анализа `failed`. Текст транспортных ошибок и сырые error bodies
Gateway не передаются модели. `failed` относится только к сохранённому состоянию анализа.

Адаптер не повторяет POST автоматически. Если после запуска возник тайм-аут, сетевая ошибка,
ответ 5xx или некорректный успешный ответ, **исход запуска неизвестен**: проект мог быть создан.
Сначала проверьте `list_analyses`, прежде чем создавать ещё одну заявку. В текущем API нет
идемпотентности запуска, и список не гарантирует однозначного сопоставления потерянного запроса.

## Docker

Из корня репозитория:

```bash
docker build -t piapav-mcp ./app/mcp-server
docker run --rm --name piapav-mcp \
  --network <network-of-the-existing-compose-project> \
  -p 127.0.0.1:8001:8001 \
  -e PIAPAV_GATEWAY_URL=http://gateway:8000 \
  -e PIAPAV_MCP_CREDENTIALS \
  piapav-mcp
```

Перед запуском переменная `PIAPAV_MCP_CREDENTIALS` должна быть задана в окружении хоста.
Имя сети и внутренний порт Gateway проверьте в вашем Compose-развёртывании. Контейнер работает
от непривилегированного пользователя, слушает `0.0.0.0:8001`; наружу в примере порт опубликован
только на localhost. Для другого адреса клиента настройте allowlist Host/Origin как описано выше.
Основной `compose.yaml` менять не требуется, общих томов с остальными сервисами нет.

## Подключение ChatGPT через OAuth (новый режим)

Адаптер выступает OAuth resource server, а не authorization server. Нужен внешний
OAuth 2.1 провайдер с Authorization Code + PKCE, metadata discovery и RFC 7662
introspection. Настройте регистрацию клиента ChatGPT у провайдера согласно документации
OpenAI; провайдер должен выдавать токены с audience, равной полному URL MCP,
и scope `piapav`. Introspection должна возвращать `active`, `iss`, `aud`, `sub`, `scope`.

Пример конфигурации (секреты задаются через менеджер секретов):

```bash
export PIAPAV_OAUTH_ISSUER=https://auth.example.com
export PIAPAV_OAUTH_RESOURCE=https://mcp.example.com/mcp
export PIAPAV_OAUTH_INTROSPECTION_URL=https://auth.example.com/introspect
export PIAPAV_OAUTH_CLIENT_ID=piapav-resource-server
# PIAPAV_OAUTH_CLIENT_SECRET: секрет клиента introspection
# PIAPAV_MCP_CREDENTIALS: JSON {"<OAuth sub>": "<Gateway API key>"}
export PIAPAV_ALLOWED_HOSTS=mcp.example.com,mcp.example.com:443
uv run --no-sync piapav-mcp --transport streamable-http
```

В OAuth-режиме ключи отображения `PIAPAV_MCP_CREDENTIALS` — идентификаторы `sub`
одного доверенного issuer, а не MCP-ключи. Старый X-MCP-Key отключается в этом режиме.
Все пять OAuth-настроек обязательны одновременно. Без них сохраняется прежний режим.
Reverse proxy должен обслуживать HTTPS и проксировать `/mcp` и
`/.well-known/oauth-protected-resource/mcp` (также корневой discovery endpoint).
Не записывайте Authorization и тела introspection в журналы.

В веб-версии ChatGPT: Plugins → Add custom MCP server → URL `https://mcp.example.com/mcp`
→ OAuth → настройте клиентские данные провайдера → Create as a plugin → Install.
Доступность зависит от аккаунта и настроек рабочего пространства.

Документация: https://developers.openai.com/plugins/build/auth и
https://developers.openai.com/api/docs/guides/custom-mcp-server .

Провайдер и Gateway не входят в этот архив. Реальная сквозная авторизация требует
настройки и проверки обоих сервисов. Не публикуйте сервер без авторизации.
