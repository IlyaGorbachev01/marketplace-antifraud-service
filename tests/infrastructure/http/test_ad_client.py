import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest

from src.application.exceptions import AdContractError, AdUnavailable
from src.domain.decisions import ModerationDecision
from src.domain.entities import (
    AdContentStatus,
    ApplyResult,
    ModerationApplicationRequest,
)
from src.domain.moderation import ViolationCategory
from src.infrastructure.http.ad_client import HttpAdGateway


def snapshot_payload(**overrides):
    now = datetime.now(UTC).isoformat()
    payload = {
        "id": 7,
        "user_id": 3,
        "status": "pending",
        "content_version": 2,
        "content_hash": "abc",
        "title": "Товар",
        "description": "Описание",
        "price": 100,
        "category": "Электроника",
        "city": "Москва",
        "reason": None,
        "moderated_at": None,
        "created_at": now,
        "updated_at": now,
    }
    payload.update(overrides)
    return payload


def request() -> ModerationApplicationRequest:
    return ModerationApplicationRequest(
        decision=ModerationDecision.BLOCKED,
        categories=(ViolationCategory.FRAUD,),
        reason="Объявление заблокировано: мошенничество.",
        check_id=uuid4(),
        expected_content_version=2,
        expected_content_hash="abc",
    )


def client_for(handler) -> tuple[HttpAdGateway, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return HttpAdGateway(http, "http://ad.test", timeout_seconds=1), http


async def test_snapshot_is_parsed() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/internal/ads/7"
        return httpx.Response(200, json=snapshot_payload())

    gateway, http = client_for(handler)
    try:
        snapshot = await gateway.get_snapshot(7)
    finally:
        await http.aclose()

    assert snapshot is not None
    assert snapshot.ad_id == 7
    assert snapshot.status == AdContentStatus.PENDING
    assert snapshot.content_version == 2
    assert snapshot.content_hash == "abc"


async def test_snapshot_404_returns_none() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    gateway, http = client_for(handler)
    try:
        assert await gateway.get_snapshot(7) is None
    finally:
        await http.aclose()


async def test_snapshot_server_error_is_temporary() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    gateway, http = client_for(handler)
    try:
        with pytest.raises(AdUnavailable):
            await gateway.get_snapshot(7)
    finally:
        await http.aclose()


async def test_snapshot_without_version_is_contract_error() -> None:
    payload = snapshot_payload()
    del payload["content_version"]

    async def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    gateway, http = client_for(handler)
    try:
        with pytest.raises(AdContractError):
            await gateway.get_snapshot(7)
    finally:
        await http.aclose()


async def test_apply_sends_expected_fields() -> None:
    captured: list[dict] = []

    async def handler(req: httpx.Request) -> httpx.Response:
        captured.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "ad_id": 7,
                "status": "blocked",
                "applied": True,
                "result": "applied",
                "reason": "Объявление заблокировано: мошенничество.",
            },
        )

    gateway, http = client_for(handler)
    try:
        outcome = await gateway.apply_moderation(7, request())
    finally:
        await http.aclose()

    assert outcome.result == ApplyResult.APPLIED
    body = captured[0]
    assert body["decision"] == "blocked"
    assert body["categories"] == ["fraud"]
    assert body["expected_content_version"] == 2
    assert body["expected_content_hash"] == "abc"
    assert body["check_id"]


async def test_apply_derives_result_when_field_missing() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "blocked", "applied": False})

    gateway, http = client_for(handler)
    try:
        outcome = await gateway.apply_moderation(7, request())
    finally:
        await http.aclose()

    assert outcome.result == ApplyResult.ALREADY_BLOCKED


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"detail": "stale_moderation_result"}, ApplyResult.STALE),
        ({"detail": "ad_archived"}, ApplyResult.ARCHIVED),
        ({"detail": {"code": "stale_moderation_result"}}, ApplyResult.STALE),
    ],
)
async def test_apply_conflicts(body, expected) -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json=body)

    gateway, http = client_for(handler)
    try:
        outcome = await gateway.apply_moderation(7, request())
    finally:
        await http.aclose()

    assert outcome.result == expected


async def test_apply_server_error_is_retryable() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    gateway, http = client_for(handler)
    try:
        outcome = await gateway.apply_moderation(7, request())
    finally:
        await http.aclose()

    assert outcome.result == ApplyResult.UNAVAILABLE


async def test_apply_404_is_terminal() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    gateway, http = client_for(handler)
    try:
        outcome = await gateway.apply_moderation(7, request())
    finally:
        await http.aclose()

    assert outcome.result == ApplyResult.NOT_FOUND


async def test_apply_timeout_is_retryable() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=req)

    gateway, http = client_for(handler)
    try:
        outcome = await gateway.apply_moderation(7, request())
    finally:
        await http.aclose()

    assert outcome.result == ApplyResult.UNAVAILABLE


async def test_archive_is_idempotent_for_404() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/internal/users/3/archive-ads"
        return httpx.Response(404)

    gateway, http = client_for(handler)
    try:
        await gateway.archive_user_ads(3)
    finally:
        await http.aclose()


async def test_archive_server_error_is_retryable() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(502)

    gateway, http = client_for(handler)
    try:
        with pytest.raises(AdUnavailable):
            await gateway.archive_user_ads(3)
    finally:
        await http.aclose()
