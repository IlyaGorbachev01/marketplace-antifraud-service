import pytest

from src.application.exceptions import JevBudgetExhausted
from src.domain.moderation import JevUsage
from src.infrastructure.jev.budget import InMemoryBudgetGuard


def _usage(
    charged: int = 0,
    remaining: int | None = None,
) -> JevUsage:
    return JevUsage(
        input_tokens=0,
        output_tokens=0,
        requests_charged=charged,
        remaining_requests=remaining,
    )


async def test_before_request_keeps_reserve() -> None:
    guard = InMemoryBudgetGuard(total_requests=20, reserve_requests=5)

    for _ in range(3):
        await guard.before_request(5)
        await guard.after_response(5, _usage(charged=5))

    with pytest.raises(JevBudgetExhausted):
        await guard.before_request(5)

    snapshot = await guard.snapshot()
    assert snapshot.remaining_requests == 5
    assert snapshot.spent_requests == 15


async def test_server_remaining_limits_new_requests() -> None:
    guard = InMemoryBudgetGuard(total_requests=None, reserve_requests=0)

    await guard.before_request(5)
    await guard.after_response(5, _usage(charged=5, remaining=0))

    with pytest.raises(JevBudgetExhausted):
        await guard.before_request(5)

    snapshot = await guard.snapshot()
    assert snapshot.remaining_requests == 0


async def test_failed_possibly_charged_request_spends_budget() -> None:
    guard = InMemoryBudgetGuard(total_requests=10, reserve_requests=0)

    await guard.before_request(5)
    await guard.after_failed_request(5, possibly_charged=True)

    snapshot = await guard.snapshot()
    assert snapshot.spent_requests == 5
    assert snapshot.remaining_requests == 5
    assert snapshot.in_flight_questions == 0


async def test_failed_uncharged_request_does_not_spend_budget() -> None:
    guard = InMemoryBudgetGuard(total_requests=10, reserve_requests=0)

    await guard.before_request(5)
    await guard.after_failed_request(5, possibly_charged=False)

    snapshot = await guard.snapshot()
    assert snapshot.spent_requests == 0
    assert snapshot.remaining_requests == 10
    assert snapshot.in_flight_questions == 0


async def test_snapshot_reports_configuration() -> None:
    guard = InMemoryBudgetGuard(total_requests=100, reserve_requests=7)

    snapshot = await guard.snapshot()

    assert snapshot.total_requests == 100
    assert snapshot.remaining_requests == 100
    assert snapshot.spent_requests == 0
    assert snapshot.reserve_requests == 7


def test_invalid_configuration_is_rejected() -> None:
    with pytest.raises(ValueError):
        InMemoryBudgetGuard(total_requests=-1)
    with pytest.raises(ValueError):
        InMemoryBudgetGuard(reserve_requests=-1)
