from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from src.domain.entities import ApplicationStatus
from src.infrastructure.persistence.store import SQLAlchemyModerationStore
from tests.conftest import check_for, make_snapshot

pytestmark = pytest.mark.integration


async def test_enqueue_is_idempotent(session_factory) -> None:
    store = SQLAlchemyModerationStore(session_factory)
    snapshot = make_snapshot()

    first = await store.enqueue_task(snapshot, "v3")
    second = await store.enqueue_task(snapshot, "v3")

    assert first.created is True
    assert second.created is False
    stats = await store.queue_stats()
    assert stats.counts["pending"] == 1


async def test_claim_returns_distinct_tasks_and_skips_locked(
    session_factory,
) -> None:
    store = SQLAlchemyModerationStore(session_factory)
    await store.enqueue_task(make_snapshot(content_version=1), "v3")
    await store.enqueue_task(
        make_snapshot(content_version=2, content_hash="hash-2"), "v3"
    )

    first = await store.claim_next_task("worker-a", lease_seconds=60)
    second = await store.claim_next_task("worker-b", lease_seconds=60)

    assert first is not None
    assert second is not None
    assert first.id != second.id
    assert {first.content_version, second.content_version} == {1, 2}
    stats = await store.queue_stats()
    assert stats.counts["processing"] == 2


async def test_release_expired_leases_returns_task(session_factory) -> None:
    store = SQLAlchemyModerationStore(session_factory)
    await store.enqueue_task(make_snapshot(), "v3")
    claimed = await store.claim_next_task("worker-a", lease_seconds=60)
    assert claimed is not None

    past = datetime.now(UTC) - timedelta(seconds=1)
    async with session_factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE moderation_tasks SET lease_expires_at = :past "
                "WHERE id = :task_id"
            ),
            {"past": past, "task_id": claimed.id},
        )

    released = await store.release_expired_leases()

    assert released == 1
    stats = await store.queue_stats()
    assert stats.counts["pending"] == 1


async def test_check_history_is_idempotent(session_factory) -> None:
    store = SQLAlchemyModerationStore(session_factory)
    check = check_for()

    stored = await store.save_check(check)
    duplicate = await store.save_check(check)

    assert stored.id == duplicate.id
    loaded = await store.get_check(1, 1, "hash-1", "v3")
    assert loaded is not None
    assert loaded.decision == check.decision
    history = await store.list_checks(1)
    assert len(history) == 1


async def test_budget_reserve_settle_and_refund(session_factory) -> None:
    store = SQLAlchemyModerationStore(session_factory)
    async with session_factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE jev_budget SET remaining_requests = 100, "
                "total_requests = 100 WHERE id = 1"
            )
        )

    assert await store.budget_reserve(50, reserve_requests=10) is True
    assert await store.budget_reserve(50, reserve_requests=10) is False

    usage = await store.budget_snapshot()
    assert usage.in_flight_questions == 50

    from src.domain.moderation import JevUsage

    await store.budget_settle(
        50,
        JevUsage(
            input_tokens=1,
            output_tokens=1,
            requests_charged=5,
            remaining_requests=45,
        ),
    )
    snapshot = await store.budget_snapshot()
    assert snapshot.in_flight_questions == 0
    assert snapshot.remaining_requests == 45
    assert snapshot.spent_requests == 5

    assert await store.budget_reserve(10, reserve_requests=10) is True
    await store.budget_refund(10)
    assert (await store.budget_snapshot()).remaining_requests == 45


async def test_fraud_counter_deduplicates_ad_ids(session_factory) -> None:
    store = SQLAlchemyModerationStore(session_factory)
    now = datetime.now(UTC)
    await store.save_check(check_for(ad_id=1, content_version=1, ad_created_at=now))
    await store.save_check(
        check_for(
            ad_id=1,
            content_version=2,
            content_hash="hash-2",
            ad_created_at=now,
        )
    )
    await store.save_check(check_for(ad_id=2, ad_created_at=now))
    await store.save_check(
        check_for(
            ad_id=3,
            application_status=ApplicationStatus.STALE,
            ad_created_at=now,
        )
    )

    count = await store.count_fraud_ads(
        1,
        ad_created_since=now - timedelta(days=7),
    )

    assert count == 2
    assert (
        await store.count_fraud_ads(
            1,
            ad_created_since=now + timedelta(seconds=1),
        )
        == 0
    )


async def test_enforcement_is_idempotent(session_factory) -> None:
    store = SQLAlchemyModerationStore(session_factory)

    first = await store.ensure_enforcement(1, "fraud_ads_7d_3")
    second = await store.ensure_enforcement(1, "fraud_ads_7d_3")

    assert first.id == second.id
    pending = await store.list_pending_enforcements()
    assert len(pending) == 1


async def test_queue_stats_reports_oldest_pending(session_factory) -> None:
    store = SQLAlchemyModerationStore(session_factory)
    await store.enqueue_task(make_snapshot(), "v3")

    stats = await store.queue_stats()

    assert stats.counts["pending"] == 1
    assert stats.oldest_pending_at is not None
