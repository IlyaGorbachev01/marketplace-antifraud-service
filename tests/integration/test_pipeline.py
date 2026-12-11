import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text

from src.application.services.consumer import (
    ConsumerOutcome,
    ModerationEventConsumer,
)
from src.application.services.enforcement import EnforcementConfig, EnforcementService
from src.application.services.worker import ModerationWorker, WorkerConfig
from src.domain.decisions import ModerationDecision, ModerationPolicy
from src.domain.entities import ApplicationStatus, ApplyResult, TaskStatus
from src.infrastructure.persistence.models import ModerationCheckModel
from src.infrastructure.persistence.store import SQLAlchemyModerationStore
from tests.conftest import (
    FakeAdGateway,
    FakeAuthGateway,
    FakeJevClient,
    make_assessment,
    make_snapshot,
)

pytestmark = pytest.mark.integration


def build_worker(
    store: SQLAlchemyModerationStore,
    ad: FakeAdGateway,
    jev: FakeJevClient,
    auth: FakeAuthGateway | None = None,
) -> ModerationWorker:
    auth = auth or FakeAuthGateway()
    enforcement = EnforcementService(
        store,
        auth,
        ad,
        EnforcementConfig(fraud_sanction_threshold=3),
    )
    return ModerationWorker(
        store,
        jev,
        ad,
        enforcement,
        ModerationPolicy(),
        WorkerConfig(
            worker_id="integration-worker",
            poll_seconds=0.0,
            retry_base_seconds=0.0,
            retry_max_seconds=0.0,
            sweeper_interval_seconds=3600,
            enforcement_interval_seconds=3600,
        ),
    )


async def test_worker_processes_task_end_to_end(session_factory) -> None:
    store = SQLAlchemyModerationStore(session_factory)
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient(make_assessment())
    worker = build_worker(store, ad, jev)
    await store.enqueue_task(make_snapshot(), "v3")

    assert await worker.run_once() is True

    check = await store.get_check(1, 1, "hash-1", "v3")
    assert check is not None
    assert check.decision == ModerationDecision.APPROVED
    assert check.application_status == ApplicationStatus.APPLIED
    assert ad.apply_calls[0][1].expected_content_version == 1
    stats = await store.queue_stats()
    assert stats.counts["done"] == 1


async def test_worker_skips_stale_snapshot(session_factory) -> None:
    store = SQLAlchemyModerationStore(session_factory)
    ad = FakeAdGateway({1: make_snapshot(content_version=2, content_hash="hash-2")})
    jev = FakeJevClient()
    worker = build_worker(store, ad, jev)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    assert jev.calls == []
    check = await store.get_check(1, 1, "hash-1", "v3")
    assert check is None
    stats = await store.queue_stats()
    assert stats.counts["done"] == 1


async def test_stale_apply_result_is_recorded_without_enforcement(
    session_factory,
) -> None:
    store = SQLAlchemyModerationStore(session_factory)
    ad = FakeAdGateway({1: make_snapshot()})
    ad.apply_result = ApplyResult.STALE
    jev = FakeJevClient(make_assessment({"fraud": 0.9}))
    auth = FakeAuthGateway()
    worker = build_worker(store, ad, jev, auth)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    check = await store.get_check(1, 1, "hash-1", "v3")
    assert check is not None
    assert check.application_status == ApplicationStatus.STALE
    assert auth.calls == []
    assert ad.archive_calls == []


async def test_worker_resumes_task_after_restart(session_factory) -> None:
    first_store = SQLAlchemyModerationStore(session_factory)
    await first_store.enqueue_task(make_snapshot(), "v3")
    claimed = await first_store.claim_next_task(
        "crashed-worker",
        lease_seconds=60,
    )
    assert claimed is not None
    assert claimed.status == TaskStatus.PROCESSING

    past = datetime.now(UTC) - timedelta(seconds=1)
    async with session_factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE moderation_tasks SET lease_expires_at = :past "
                "WHERE id = :task_id"
            ),
            {"past": past, "task_id": claimed.id},
        )

    second_store = SQLAlchemyModerationStore(session_factory)
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient(make_assessment())
    worker = build_worker(second_store, ad, jev)

    assert await second_store.release_expired_leases() == 1
    assert await worker.run_once() is True

    check = await second_store.get_check(1, 1, "hash-1", "v3")
    assert check is not None
    assert check.application_status == ApplicationStatus.APPLIED
    assert len(jev.calls) == 1
    async with session_factory() as session:
        count = await session.scalar(select(func.count(ModerationCheckModel.id)))
    assert count == 1


async def test_duplicate_kafka_event_creates_single_task(session_factory) -> None:
    store = SQLAlchemyModerationStore(session_factory)
    ad = FakeAdGateway({1: make_snapshot()})
    consumer = ModerationEventConsumer(store, ad, "v3")
    raw = json.dumps(
        {
            "event": "ad.created",
            "payload": {
                "ad_id": 1,
                "content_version": 1,
                "content_hash": "hash-1",
            },
        }
    ).encode()

    first = await consumer.handle_message(raw)
    second = await consumer.handle_message(raw)

    assert first.outcome == ConsumerOutcome.QUEUED
    assert second.outcome == ConsumerOutcome.EXISTING
    stats = await store.queue_stats()
    assert stats.counts["pending"] == 1
