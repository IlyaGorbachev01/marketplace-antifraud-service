import json
import logging
import uuid

import httpx
import pytest

from src.application.exceptions import (
    JevAuthError,
    JevBudgetExhausted,
    JevConfigurationError,
    JevInvalidResponse,
    JevRateLimited,
    JevRequestError,
    JevTimeout,
    JevUnavailable,
)
from src.domain.moderation import CATEGORY_ORDER, ViolationCategory
from src.infrastructure.jev.budget import InMemoryBudgetGuard
from src.infrastructure.jev.client import HttpJevClient, JevHttpConfig


def _payload(
    scores: dict[str, float] | None = None,
    usage: dict | None = None,
    model: str | None = "jev-test",
) -> dict:
    values = {category.value: 0.01 for category in CATEGORY_ORDER}
    values.update(scores or {})
    return {
        "model": model,
        "answers": {
            category.value: {"type": "noul", "noul": values[category.value]}
            for category in CATEGORY_ORDER
        },
        "usage": usage
        if usage is not None
        else {
            "input_tokens": 100,
            "output_tokens": 50,
            "requests_charged": 5,
            "remaining_requests": 100,
        },
    }


def _config(**overrides) -> JevHttpConfig:
    values = {
        "endpoint": "https://jev.test/v1/answers",
        "api_key": "test-key",
        "timeout_seconds": 5.0,
        "max_attempts": 3,
        "backoff_base_seconds": 0.1,
        "backoff_max_seconds": 1.0,
        "max_retry_after_inline_seconds": 10.0,
    }
    values.update(overrides)
    return JevHttpConfig(**values)


def _client(
    handler,
    *,
    config: JevHttpConfig | None = None,
    total_requests: int | None = 1000,
    reserve_requests: int = 0,
):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    budget = InMemoryBudgetGuard(
        total_requests=total_requests,
        reserve_requests=reserve_requests,
    )
    sleeps: list[float] = []

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    client = HttpJevClient(
        http,
        config or _config(),
        budget,
        sleep=sleep,
    )
    return client, budget, sleeps, http


async def test_assess_sends_v3_questions_and_parses_response() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_payload({"fraud": 0.87}))

    client, _, _, http = _client(handler)
    try:
        result = await client.assess("Продам телефон")
    finally:
        await http.aclose()

    assert len(requests) == 1
    assert requests[0].headers["x-api-key"] == "test-key"
    body = json.loads(requests[0].content.decode("utf-8"))
    assert body["state"] == "Продам телефон"
    assert set(body["questions"]) == {category.value for category in CATEGORY_ORDER}
    assert result.model == "jev-test"
    assert result.scores[ViolationCategory.FRAUD] == 0.87
    assert set(result.scores) == set(CATEGORY_ORDER)
    assert result.usage.requests_charged == 5
    assert result.usage.remaining_requests == 100
    assert uuid.UUID(result.attempt_id)


async def test_retries_server_error_and_reports_backoff() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(500)
        return httpx.Response(200, json=_payload())

    client, _, sleeps, http = _client(handler)
    try:
        result = await client.assess("Товар")
    finally:
        await http.aclose()

    assert calls == 2
    assert sleeps == [0.1]
    assert result.scores[ViolationCategory.FRAUD] == 0.01


async def test_429_respects_retry_after_inline() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, json=_payload())

    client, _, sleeps, http = _client(handler)
    try:
        await client.assess("Товар")
    finally:
        await http.aclose()

    assert calls == 2
    assert sleeps == [2.0]


async def test_long_retry_after_is_returned_to_worker() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "60"})

    client, budget, sleeps, http = _client(
        handler,
        config=_config(max_retry_after_inline_seconds=1.0),
    )
    try:
        with pytest.raises(JevRateLimited) as exc_info:
            await client.assess("Товар")
    finally:
        await http.aclose()

    assert calls == 1
    assert sleeps == []
    assert exc_info.value.retry_after == 60.0
    assert (await budget.snapshot()).spent_requests == 0


async def test_timeout_is_retried_and_contains_attempt_id() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, json=_payload())

    client, _, sleeps, http = _client(
        handler,
        config=_config(backoff_base_seconds=0.1, max_attempts=3),
    )
    try:
        result = await client.assess("Товар")
    finally:
        await http.aclose()

    assert calls == 3
    assert sleeps == [0.1, 0.2]
    assert uuid.UUID(result.attempt_id)


async def test_timeout_after_all_attempts() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    client, _, _, http = _client(
        handler,
        config=_config(max_attempts=2, backoff_base_seconds=0.0),
    )
    try:
        with pytest.raises(JevTimeout) as exc_info:
            await client.assess("Товар")
    finally:
        await http.aclose()

    assert exc_info.value.attempt_id


async def test_auth_error_is_not_retried() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401)

    client, budget, _, http = _client(handler)
    try:
        with pytest.raises(JevAuthError):
            await client.assess("Товар")
    finally:
        await http.aclose()

    assert calls == 1
    assert (await budget.snapshot()).spent_requests == 0


async def test_request_error_is_not_retried() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400)

    client, _, _, http = _client(handler)
    try:
        with pytest.raises(JevRequestError):
            await client.assess("Товар")
    finally:
        await http.aclose()

    assert calls == 1


async def test_missing_category_retries_and_raises_invalid_response() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        payload = _payload()
        del payload["answers"]["violence"]
        return httpx.Response(200, json=payload)

    client, budget, sleeps, http = _client(
        handler,
        config=_config(max_attempts=2, backoff_base_seconds=0.3),
    )
    try:
        with pytest.raises(JevInvalidResponse):
            await client.assess("Товар")
    finally:
        await http.aclose()

    assert calls == 2
    assert sleeps == [0.3]
    assert (await budget.snapshot()).spent_requests == 10


async def test_invalid_json_is_rejected() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json")

    client, _, _, http = _client(
        handler,
        config=_config(max_attempts=1),
    )
    try:
        with pytest.raises(JevInvalidResponse):
            await client.assess("Товар")
    finally:
        await http.aclose()


@pytest.mark.parametrize("score", [True, "0.5", 1.1, -0.1])
async def test_invalid_score_is_rejected(score) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload({"fraud": score}))

    client, _, _, http = _client(
        handler,
        config=_config(max_attempts=1),
    )
    try:
        with pytest.raises(JevInvalidResponse):
            await client.assess("Товар")
    finally:
        await http.aclose()


async def test_usage_is_optional_and_defaults_to_question_count() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload() | {"usage": None})

    client, _, _, http = _client(handler)
    try:
        result = await client.assess("Товар")
    finally:
        await http.aclose()

    assert result.usage.requests_charged == 5
    assert result.usage.input_tokens == 0
    assert result.usage.remaining_requests is None


async def test_budget_guard_blocks_before_request() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=_payload(usage={"requests_charged": 5}))

    client, budget, _, http = _client(
        handler,
        total_requests=5,
        reserve_requests=0,
    )
    try:
        await client.assess("Товар")
        with pytest.raises(JevBudgetExhausted):
            await client.assess("Товар")
    finally:
        await http.aclose()

    assert calls == 1
    assert (await budget.snapshot()).spent_requests == 5


async def test_missing_api_key_fails_without_request() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=_payload())

    client, _, _, http = _client(handler, config=_config(api_key=""))
    try:
        with pytest.raises(JevConfigurationError):
            await client.assess("Товар")
    finally:
        await http.aclose()

    assert calls == 0


async def test_empty_text_is_rejected() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("request must not be sent")

    client, _, _, http = _client(handler)
    try:
        with pytest.raises(JevRequestError):
            await client.assess("   ")
    finally:
        await http.aclose()


async def test_logs_do_not_contain_text_or_api_key(caplog) -> None:
    text = "СЕКРЕТНЫЙ ТЕКСТ ОБЪЯВЛЕНИЯ"
    caplog.set_level(logging.WARNING)

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = _payload()
        del payload["answers"]["fraud"]
        return httpx.Response(200, json=payload)

    client, _, _, http = _client(
        handler,
        config=_config(max_attempts=1, api_key="very-secret-key"),
    )
    try:
        with pytest.raises(JevInvalidResponse):
            await client.assess(text)
    finally:
        await http.aclose()

    assert text not in caplog.text
    assert "very-secret-key" not in caplog.text


async def test_all_server_errors_raise_unavailable() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    client, _, _, http = _client(
        handler,
        config=_config(max_attempts=2, backoff_base_seconds=0.0),
    )
    try:
        with pytest.raises(JevUnavailable):
            await client.assess("Товар")
    finally:
        await http.aclose()
