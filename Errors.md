При просмотре Gateway обнаружилось, что account_endpoints.py не подключён в endpoints/routers.py: там отсутствуют импорт и app.include_router(AccountRouter). Поэтому добавленный ранее GET /v1/account/token-usage сейчас, вероятно, недоступен, как и остальные account routes. До создания MCP-инструмента get_token_usage этот маршрут нужно подключить и проверить. Это вывод по статическому чтению текущей wiring-конфигурации; в этом ходе код не менял.
**Ревью текущего кода подтвердило следующие проблемы:**

1. **P1 — обход лимита расходов.**\
   Незавершённые анализы не резервируют бюджет; при отсутствии Harness DB расход считается нулевым. Проблема сохраняется в [project_service.py:37](/home/linola/PycharmProjects/backend/app/gateway/src/services/project_service.py:37).

2. **P1 — незавершённые заявки и неограниченные повторы Harness.**\
   Постоянные ошибки отклоняются без события завершения с ошибкой либо повторяются без ограничения попыток. Gateway может сохранять `pending`, а LLM — вызываться повторно. [harness_handler.py:320](/home/linola/PycharmProjects/backend/app/harness-micro/src/harness_service/harness_handler.py:320). Поведение обработчика заново воспроизведено.

3. **P2 — потеря идемпотентности Harness.**\
   Production-хранилище остаётся в памяти; повторный claim получает `NEW`, перезапуск допускает повторную обработку события. Свежие воспроизведения подтвердили проблему. [local_adapters.py:107](/home/linola/PycharmProjects/backend/app/harness-micro/src/harness_service/local_adapters.py:107).

4. **P2 — гонка регистрации логина.**\
   В ORM отсутствует ограничение уникальности, проверка и вставка разделены. Дубликаты приводят к ошибке входа. Внешние индексы действующей PostgreSQL не проверялись. [accounts.py:26](/home/linola/PycharmProjects/backend/app/gateway/src/database/accounts.py:26).

5. **Дополнительно обнаружено: утечка Bearer через редирект live judge-клиента.**\
   Реальный [`_UrlLibTransport`](idea://symbol/_UrlLibTransport) передал [`Authorization`](idea://symbol/Authorization) другому origin при HTTP 302 — подтверждено двумя локальными серверами с синтетическим токеном. **Offline fixture-режим не затронут.** [judge_client.py:50](/home/linola/PycharmProjects/backend/app/harness-micro/src/benchmarks/evaluators/judge_client.py:50).