# Antifraud service

Сервис проверки объявлений Маркета с помощью Jev AI.

## Текущий статус

Реализованы этапы 3 и 4:

- изолированный клиент Jev: prompt `v3`, пять вопросов `noul`, строгая
  валидация ответа, timeout, retry, `429`/`Retry-After`, budget guard;
- PostgreSQL-очередь `moderation_tasks` с `FOR UPDATE SKIP LOCKED`, lease,
  ограниченным exponential backoff и sweeper-ом зависших задач;
- worker: получает снимок объявления из Ad, проверяет версию и hash,
  вызывает Jev, применяет трёхзонную политику и отправляет решение в Ad;
- идемпотентность по ключу
  `ad_id + content_version + content_hash + prompt_version`;
- история `moderation_checks` с решением, категориями, причиной, usage,
  prompt/version/hash и статусом применения;
- учёт повторных fraud-нарушений по `DISTINCT ad_id` за 7 дней и
  `account_enforcements` для идемпотентной санкции;
- Kafka consumer событий `ad.created` / `ad.updated`; остальные события
  игнорируются;
- endpoints `GET /health`, `GET /ready`, `POST /internal/checks`,
  `GET /internal/checks/{ad_id}`;
- общий budget guard в БД, пригодный для нескольких worker-процессов.

Пока не реализованы изменения в Ad, Auth и Search, поэтому сквозной сценарий
заработает после следующих этапов. Antifraud ожидает от Ad поля
`content_version`, `content_hash`, `status`, `reason` и внутренние endpoints
применения модерации и архивации объявлений пользователя.

## Переменные окружения

| Переменная | По умолчанию | Назначение |
| --- | --- | --- |
| `LMS_LLM_API_KEY` | — | ключ LLM-шлюза LMS; без него `/ready` отвечает `503` |
| `LMS_LLM_ENDPOINT` | `https://llm.python-labs.ru/v1/answers` | endpoint Jev |
| `LLM_TIMEOUT_SECONDS` | `120` | timeout одного HTTP-запроса |
| `LLM_MAX_ATTEMPTS` | `3` | максимум попыток в клиенте |
| `LLM_BACKOFF_BASE_SECONDS` | `1` | база exponential backoff |
| `LLM_BACKOFF_MAX_SECONDS` | `30` | предел backoff |
| `LLM_MAX_RETRY_AFTER_INLINE_SECONDS` | `10` | максимальная пауза `429`, которую клиент ждёт сам |
| `LLM_BUDGET_TOTAL_REQUESTS` | — | локальный лимит вопросов; если не задан, используется `remaining_requests` Jev |
| `LLM_BUDGET_RESERVE_REQUESTS` | `20` | неснижаемый остаток бюджета |
| `POSTGRES_*` | `localhost`, `antifraud_db` | параметры PostgreSQL |
| `POSTGRES_CONNECTION_STRING` | — | альтернативная строка подключения платформы |
| `AD_SERVICE_URL` | `http://localhost:8002` | внутренний URL Ad |
| `AUTH_SERVICE_URL` | `http://localhost:8000` | внутренний URL Auth |
| `KAFKA_BOOTSTRAP_SERVERS` | `localhost:9092` | брокеры Kafka |
| `KAFKA_TOPIC_ADS` | `ads` | topic событий Ad |
| `KAFKA_CONSUMER_GROUP` | `antifraud-service` | consumer group |
| `MODERATION_BLOCK_THRESHOLD` | `0.5` | порог блокировки |
| `MODERATION_APPROVE_THRESHOLD` | `0.2` | верхняя граница зоны одобрения |
| `WORKER_LEASE_SECONDS` | `180` | lease задачи |
| `WORKER_MAX_ATTEMPTS` | `5` | попыток до статуса `failed` |
| `WORKER_RETRY_BASE_SECONDS` | `5` | база backoff worker-а |
| `WORKER_RETRY_MAX_SECONDS` | `300` | предел backoff worker-а |
| `FRAUD_SANCTION_THRESHOLD` | `3` | уникальных fraud-объявлений для санкции |
| `FRAUD_SANCTION_WINDOW_DAYS` | `7` | окно по `ad.created_at` |
| `ENFORCEMENT_MAX_ATTEMPTS` | `10` | попыток выполнения санкции |
| `PORT` | `8000` | порт HTTP-сервера |

Секреты передаются только через окружение и не попадают в логи и тесты.

## Компоненты

| Процесс | Команда | Назначение |
| --- | --- | --- |
| API | `python -m bin.api` | health/ready и внутренние endpoints |
| Consumer | `python -m bin.consumer` | Kafka → `moderation_tasks` |
| Worker | `python -m bin.worker` | Jev, решение, Ad, санкции |
| Migrations | `alembic upgrade head` | схема PostgreSQL |

## Запуск

Из корня рабочего пространства:

```bash
docker compose up -d --build antifraud-postgres antifraud-migrate
docker compose up -d --build antifraud-service antifraud-worker antifraud-consumer
docker compose logs -f antifraud-worker antifraud-consumer
```

Локально:

```bash
uv sync --python 3.13
uv run alembic upgrade head
uv run python -m bin.api
uv run python -m bin.worker
uv run python -m bin.consumer
```

## Внутренний API

`POST /internal/checks` с телом `{"ad_id": 1, "force": false}` ставит
проверку в очередь. Для активного или заблокированного объявления нужен
`force: true`; архивное объявление отклоняется. Повторная постановка
использует текущую версию prompt: если проверка с тем же ключом
`ad_id + content_version + content_hash + prompt_version` уже есть, Jev
повторно не вызывается, а сохраняется прежний результат. Новая версия prompt
даёт новый ключ и полноценную повторную проверку. `GET /internal/checks/{ad_id}`
возвращает историю проверок без `raw_answers` и `usage`.

Внутренние endpoints пока не защищены service-to-service авторизацией: это
задача этапов 9–10. Не публикуйте их наружу.

## Контракты интеграции

### Antifraud → Ad

- `GET /internal/ads/{ad_id}` — снимок с `status`, `content_version`,
  `content_hash`, `reason`, `moderated_at`.
- `POST /internal/ads/{ad_id}/moderation` — решение с
  `expected_content_version`, `expected_content_hash`, `check_id`.
  Ожидаемые коды: `200` (`applied`, `already_active`, `already_blocked`,
  `blocked_requires_edit`), `409` (`stale_moderation_result`, `ad_archived`),
  `404`, временные `5xx`/timeout.
- `POST /internal/users/{user_id}/archive-ads` — архивация всех неархивных
  объявлений пользователя.

### Antifraud → Auth

- `DELETE /internal/users/{user_id}` — после этапа 6 выполняет мягкое удаление
  через `users.deleted_at`; повторный вызов идемпотентен.

### Ad → Antifraud

Consumer обрабатывает `ad.created` и `ad.updated`, получает актуальный снимок
из Ad и создаёт задачу по текущей версии. Повторная доставка события не
создаёт дубликат. `ad.moderated` и `ad.deleted` задачу не создают.

## Проверки

```bash
uv sync --frozen --python 3.13
uv run ruff check src/ bin/ tests/
uv run ruff format --check src/ bin/ tests/
uv run pytest tests/ -q
```

Тесты используют fake-хранилище, `httpx.MockTransport` и не обращаются к
реальному Jev, PostgreSQL или Kafka.

## Структура

```text
src/
  settings.py                      # конфигурация
  fastapi.py                       # приложение и внутренние endpoints
  domain/
    moderation.py                  # категории и ответ Jev
    decisions.py                   # пороги, решение и причина
    entities.py                    # задачи, проверки, снимок Ad, санкции
  application/
    exceptions.py                  # ошибки Jev, Ad, Auth
    ports/jev.py                   # порты Jev и budget guard
    ports/moderation.py            # store, Ad gateway, Auth gateway
    services/budget.py             # общий budget guard в БД
    services/consumer.py           # создание задач по Kafka-событиям
    services/worker.py             # обработка задач и применение решения
    services/enforcement.py        # санкции аккаунта
  infrastructure/
    jev/                           # prompt, HTTP-клиент, локальный guard
    http/                          # клиенты Ad и Auth
    messaging/                     # Kafka consumer
    persistence/                   # SQLAlchemy-модели, store, БД
bin/
  api.py                           # API
  consumer.py                      # Kafka consumer
  worker.py                        # moderation worker
migrations/                        # Alembic
tests/                             # unit-тесты без внешних сервисов
```
