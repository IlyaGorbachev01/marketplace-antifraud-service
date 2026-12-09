import pytest

from src.application.exceptions import JevBudgetExhausted
from src.application.services.budget import StoreBudgetGuard
from src.domain.moderation import JevUsage
from tests.conftest import FakeModerationStore


def usage(charged: int = 0, remaining: int | None = None) -> JevUsage:
    return JevUsage(
        input_tokens=0,
        output_tokens=0,
        requests_charged=charged,
        remaining_requests=remaining,
    )


async def test_reserve_and_settle_tracks_shared_budget() -> None:
    store = FakeModerationStore()
    store.budget_total = 20
    store.budget_remaining = 20
    guard = StoreBudgetGuard(store, reserve_requests=5)

    await guard.before_request(5)
    await guard.after_response(5, usage(charged=5))

    snapshot = await guard.snapshot()
    assert snapshot.remaining_requests == 15
    assert snapshot.spent_requests == 5
    assert snapshot.in_flight_questions == 0
    assert snapshot.reserve_requests == 5


async def test_reserve_blocks_when_reserve_would_be_touched() -> None:
    store = FakeModerationStore()
    store.budget_total = 10
    store.budget_remaining = 9
    guard = StoreBudgetGuard(store, reserve_requests=5)

    with pytest.raises(JevBudgetExhausted):
        await guard.before_request(5)


async def test_failed_uncharged_request_refunds_budget() -> None:
    store = FakeModerationStore()
    store.budget_total = 10
    store.budget_remaining = 10
    guard = StoreBudgetGuard(store, reserve_requests=0)

    await guard.before_request(5)
    await guard.after_failed_request(5, possibly_charged=False)

    snapshot = await guard.snapshot()
    assert snapshot.remaining_requests == 10
    assert snapshot.spent_requests == 0


async def test_possibly_charged_request_stays_spent() -> None:
    store = FakeModerationStore()
    store.budget_total = 10
    store.budget_remaining = 10
    guard = StoreBudgetGuard(store, reserve_requests=0)

    await guard.before_request(5)
    await guard.after_failed_request(5, possibly_charged=True)

    snapshot = await guard.snapshot()
    assert snapshot.remaining_requests == 5
    assert snapshot.spent_requests == 5


async def test_server_remaining_is_authoritative() -> None:
    store = FakeModerationStore()
    store.budget_total = None
    store.budget_remaining = None
    guard = StoreBudgetGuard(store, reserve_requests=0)

    await guard.before_request(5)
    await guard.after_response(5, usage(charged=5, remaining=42))

    snapshot = await guard.snapshot()
    assert snapshot.remaining_requests == 42
