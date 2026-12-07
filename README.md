# Antifraud service

Сервис проверки объявлений Маркета с помощью Jev AI.

## Статус

Сейчас в репозитории находится минимальная заготовка: контейнер отвечает на
`GET /health`. Проверка объявлений, интеграция с Jev и хранение результатов
будут добавлены отдельными изменениями. Заготовка нужна, чтобы сервис был
подключён к рабочему пространству и запускался вместе с остальными.

## План

- `POST /internal/check` — проверить текст объявления и вернуть решение
  (`approved` / `blocked`, категории и причину).
- PostgreSQL — результаты проверок.
- Jev через LLM-шлюз LMS (`POST https://llm.python-labs.ru/v1/answers`,
  ключ в `LMS_LLM_API_KEY`).
- Интеграция с Ad: статус `blocked`, поле `reason`, soft delete аккаунта
  после трёх объявлений с признаками мошенничества за неделю.

## Переменные окружения

| Переменная | Назначение |
| --- | --- |
| `POSTGRES_HOST` | хост PostgreSQL |
| `POSTGRES_PORT` | порт PostgreSQL |
| `POSTGRES_USERNAME` | пользователь PostgreSQL |
| `POSTGRES_PASSWORD` | пароль PostgreSQL |
| `POSTGRES_DATABASE_NAME` | имя базы |
| `LMS_LLM_API_KEY` | ключ LLM-шлюза LMS для Jev |
| `PORT` | порт HTTP-сервера (по умолчанию 8000) |

## Запуск

Сервис запускается из корня рабочего пространства вместе с остальными:

```bash
docker compose up -d --build antifraud-service
```
