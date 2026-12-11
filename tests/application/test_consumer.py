import json

import pytest

from src.application.exceptions import AdUnavailable
from src.application.services.consumer import (
    ConsumerOutcome,
    ModerationEventConsumer,
)
from src.domain.entities import AdContentStatus
from tests.conftest import FakeAdGateway, FakeModerationStore, make_snapshot


def envelope(event: str, **payload) -> bytes:
    return json.dumps({"event": event, "payload": payload}).encode("utf-8")


@pytest.fixture
def handler() -> ModerationEventConsumer:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    consumer = ModerationEventConsumer(store, ad, "v3")
    consumer.store = store  # type: ignore[attr-defined]
    consumer.ad = ad  # type: ignore[attr-defined]
    return consumer


async def test_created_event_queues_task(handler: ModerationEventConsumer) -> None:
    raw = envelope(
        "ad.created",
        event_id="e1",
        ad_id=1,
        user_id=1,
        content_version=1,
        content_hash="hash-1",
    )

    result = await handler.handle_message(raw)

    assert result.outcome == ConsumerOutcome.QUEUED
    assert result.ad_id == 1
    store: FakeModerationStore = handler.store  # type: ignore[attr-defined]
    task = next(iter(store.tasks.values()))
    assert task.content_version == 1
    assert task.prompt_version == "v3"


async def test_duplicate_event_is_idempotent(handler: ModerationEventConsumer) -> None:
    raw = envelope("ad.created", ad_id=1, content_version=1, content_hash="hash-1")

    first = await handler.handle_message(raw)
    second = await handler.handle_message(raw)

    assert first.outcome == ConsumerOutcome.QUEUED
    assert second.outcome == ConsumerOutcome.EXISTING
    store: FakeModerationStore = handler.store  # type: ignore[attr-defined]
    assert len(store.tasks) == 1


async def test_updated_event_is_consumed(handler: ModerationEventConsumer) -> None:
    result = await handler.handle_message(
        envelope("ad.updated", ad_id=1, content_version=1, content_hash="hash-1")
    )

    assert result.outcome == ConsumerOutcome.QUEUED


@pytest.mark.parametrize("event", ["ad.moderated", "ad.deleted"])
async def test_non_moderation_events_are_ignored(
    handler: ModerationEventConsumer,
    event: str,
) -> None:
    result = await handler.handle_message(envelope(event, ad_id=1))

    assert result.outcome == ConsumerOutcome.IGNORED
    assert result.reason == f"event_not_consumed:{event}"


async def test_malformed_message_is_ignored(
    handler: ModerationEventConsumer,
) -> None:
    assert (await handler.handle_message(b"not-json")).reason == "invalid_message"
    assert (
        await handler.handle_message(b'{"event": "ad.created"}')
    ).reason == "invalid_message"
    assert (
        await handler.handle_message(
            b'{"event": "ad.created", "payload": {"ad_id": true}}'
        )
    ).reason == "invalid_ad_id"


async def test_unsupported_snapshot_status_is_ignored(
    handler: ModerationEventConsumer,
) -> None:
    handler.ad.snapshots[1] = make_snapshot(status=AdContentStatus.ARCHIVED)  # type: ignore[attr-defined]

    result = await handler.handle_message(envelope("ad.updated", ad_id=1))

    assert result.outcome == ConsumerOutcome.IGNORED
    assert result.reason == "unsupported_status:archived"


async def test_active_snapshot_is_queued_for_moderation(
    handler: ModerationEventConsumer,
) -> None:
    handler.ad.snapshots[1] = make_snapshot(status=AdContentStatus.ACTIVE)  # type: ignore[attr-defined]

    result = await handler.handle_message(envelope("ad.updated", ad_id=1))

    assert result.outcome == ConsumerOutcome.QUEUED
    assert result.ad_id == 1


async def test_deleted_ad_is_ignored(handler: ModerationEventConsumer) -> None:
    handler.ad.snapshots.clear()  # type: ignore[attr-defined]

    result = await handler.handle_message(envelope("ad.created", ad_id=1))

    assert result.outcome == ConsumerOutcome.IGNORED
    assert result.reason == "ad_not_found"


async def test_stale_event_queues_current_snapshot(
    handler: ModerationEventConsumer,
) -> None:
    handler.ad.snapshots[1] = make_snapshot(  # type: ignore[attr-defined]
        content_version=3,
        content_hash="hash-3",
    )

    result = await handler.handle_message(
        envelope("ad.updated", ad_id=1, content_version=1, content_hash="hash-1")
    )

    assert result.outcome == ConsumerOutcome.QUEUED
    store: FakeModerationStore = handler.store  # type: ignore[attr-defined]
    task = next(iter(store.tasks.values()))
    assert task.content_version == 3
    assert task.content_hash == "hash-3"


async def test_ad_unavailable_propagates_for_retry(
    handler: ModerationEventConsumer,
) -> None:
    handler.ad.get_error = AdUnavailable("down")  # type: ignore[attr-defined]

    with pytest.raises(AdUnavailable):
        await handler.handle_message(envelope("ad.created", ad_id=1))
