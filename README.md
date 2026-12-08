# Antifraud service

Сервис проверки объявлений Маркета с помощью Jev AI.

## Текущий статус

Реализован этап 3 — изолированный модуль взаимодействия с Jev:

- промпт `v3` и пять независимых вопросов `noul` по категориям
  `fraud`, `spam`, `unwanted_ads`, `threats`, `violence`;
- строгая проверка схемы ответа: наличие всех категорий, тип `noul`,
  вероятность в диапазоне `0..1`, корректный `usage`;
- timeout, повторные попытки с ограниченным exponential backoff;
- обработка `429` с `Retry-After`, `5xx`, ошибок сети и авторизации;
- budget guard по количеству вопросов Jev и `remaining_requests`;
- `GET /health` и `GET /ready`;
- журналирование без текста объявления и API-ключа.

Очередь задач, PostgreSQL, Kafka consumer, worker, история проверок,
применение модерации в Ad и санкции аккаунтов будут добавлены на следующих
этапах. Публичного API проверки пока нет.

## Переменные окружения

| Переменная | По умолчанию | Назначение |
| --- | --- | --- |
| `LMS_LLM_API_KEY` | — | ключ LLM-шлюза LMS; без него `/ready` отвечает `503` |
| `LMS_LLM_ENDPOINT` | `https://llm.python-labs.ru/v1/answers` | endpoint Jev |
| `LLM_TIMEOUT_SECONDS` | `120` | timeout одного HTTP-запроса |
| `LLM_MAX_ATTEMPTS` | `3` | максимум попыток в клиенте |
| `LLM_BACKOFF_BASE_SECONDS` | `1` | база exponential backoff |
| `LLM_BACKOFF_MAX_SECONDS` | `30` | предел backoff |
| `LLM_MAX_RETRY_AFTER_INLINE_SECONDS` | `10` | максимальная пауза `429`, которую клиент ждёт сам; больший `Retry-After` возвращается worker-у |
| `LLM_BUDGET_TOTAL_REQUESTS` | — | локальный лимит вопросов; если не задан, используется `remaining_requests` Jev |
| `LLM_BUDGET_RESERVE_REQUESTS` | `20` | неснижаемый остаток бюджета |
| `PORT` | `8000` | порт HTTP-сервера |

Секрет передаётся только через окружение и не попадает в логи и тесты.

## Запуск

Из корня рабочего пространства (Compose передаёт `LMS_LLM_API_KEY` из окружения):

```bash
docker compose up -d --build antifraud-service
docker compose logs -f antifraud-service
```

Порт наружу не публикуется. Проверить health из контейнера:

```bash
docker compose exec antifraud-service \
  python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/health').read().decode())"
```

Локально:

```bash
uv sync --python 3.13
uv run python -m bin.api
curl http://localhost:8000/health
```

## Проверки

```bash
uv sync --frozen --python 3.13
uv run ruff check src/ bin/
uv run ruff format --check src/ bin/
uv run pytest tests/ -q
```

Тесты используют `httpx.MockTransport` и не обращаются к реальному Jev, поэтому
не расходуют бюджет. Проверяются успешный разбор, schema errors, timeout,
`429`/`Retry-After`, `5xx`, `401`, budget guard и отсутствие секретов в логах.

## Структура

```text
src/
  settings.py                 # конфигурация
  fastapi.py                  # приложение, /health и /ready
  domain/moderation.py        # категории, usage, результат проверки
  application/
    exceptions.py             # типы ошибок Jev
    ports/jev.py              # порты JevClient и BudgetGuard
  infrastructure/jev/
    prompts.py                # промпт v3 и вопросы
    client.py                 # HTTP-клиент, retry, 429, валидация
    budget.py                 # локальный budget guard
bin/api.py                    # точка входа
tests/                        # unit-тесты без реальных запросов
```
