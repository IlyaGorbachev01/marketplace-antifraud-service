from src.application.exceptions import AdUnavailable, AuthUnavailable
from src.application.services.enforcement import EnforcementConfig, EnforcementService
from tests.conftest import FakeAdGateway, FakeAuthGateway, FakeModerationStore


def build_service(
    store: FakeModerationStore,
    auth: FakeAuthGateway,
    ad: FakeAdGateway,
    *,
    max_attempts: int = 3,
) -> EnforcementService:
    return EnforcementService(
        store,
        auth,
        ad,
        EnforcementConfig(max_attempts=max_attempts),
    )


async def test_auth_failure_keeps_enforcement_pending() -> None:
    store = FakeModerationStore()
    auth = FakeAuthGateway()
    auth.error = AuthUnavailable("down")
    ad = FakeAdGateway()
    service = build_service(store, auth, ad)
    enforcement = await store.ensure_enforcement(1, "fraud_ads_7d_3")

    assert await service.process(enforcement) is False

    stored = store.enforcements[(1, "fraud_ads_7d_3")]
    assert stored.attempts == 1
    assert stored.status.value == "pending"
    assert "AuthUnavailable" in (stored.last_error or "")
    assert ad.archive_calls == []


async def test_ad_failure_after_auth_is_resumed_idempotently() -> None:
    store = FakeModerationStore()
    auth = FakeAuthGateway()
    ad = FakeAdGateway()
    ad.archive_error = AdUnavailable("down")
    service = build_service(store, auth, ad)
    enforcement = await store.ensure_enforcement(1, "fraud_ads_7d_3")

    assert await service.process(enforcement) is False
    stored = store.enforcements[(1, "fraud_ads_7d_3")]
    assert stored.status.value == "pending"

    ad.archive_error = None
    assert await service.process(stored) is True

    assert auth.calls == [1, 1]
    assert ad.archive_calls == [1, 1]
    stored = store.enforcements[(1, "fraud_ads_7d_3")]
    assert stored.status.value == "done"
    assert stored.completed_at is not None


async def test_enforcement_is_marked_failed_after_max_attempts() -> None:
    store = FakeModerationStore()
    auth = FakeAuthGateway()
    auth.error = AuthUnavailable("down")
    ad = FakeAdGateway()
    service = build_service(store, auth, ad, max_attempts=1)
    enforcement = await store.ensure_enforcement(1, "fraud_ads_7d_3")

    await service.process(enforcement)

    stored = store.enforcements[(1, "fraud_ads_7d_3")]
    assert stored.status.value == "failed"
    assert stored.attempts == 1


async def test_process_pending_once_processes_due_enforcements() -> None:
    store = FakeModerationStore()
    auth = FakeAuthGateway()
    ad = FakeAdGateway()
    service = build_service(store, auth, ad)
    await store.ensure_enforcement(1, "fraud_ads_7d_3")
    await store.ensure_enforcement(2, "fraud_ads_7d_3")

    processed = await service.process_pending_once()

    assert processed == 2
    assert auth.calls == [1, 2]
    assert all(
        enforcement.status.value == "done"
        for enforcement in store.enforcements.values()
    )


async def test_completed_enforcement_is_not_applied_twice() -> None:
    store = FakeModerationStore()
    auth = FakeAuthGateway()
    ad = FakeAdGateway()
    service = build_service(store, auth, ad)
    enforcement = await store.ensure_enforcement(1, "fraud_ads_7d_3")

    assert await service.process(enforcement) is True
    stored = store.enforcements[(1, "fraud_ads_7d_3")]
    assert await service.process(stored) is True

    assert auth.calls == [1]
    assert ad.archive_calls == [1]
    assert stored.status.value == "done"
