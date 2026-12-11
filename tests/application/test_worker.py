import asyncio
from datetime import UTC, datetime, timedelta

from src.application.exceptions import (
    AdUnavailable,
    JevBudgetExhausted,
    JevConfigurationError,
    JevRateLimited,
    JevTimeout,
)
from src.application.services.enforcement import EnforcementConfig, EnforcementService
from src.application.services.worker import ModerationWorker, WorkerConfig
from src.domain.decisions import ModerationDecision, ModerationPolicy
from src.domain.entities import (
    AdContentStatus,
    ApplicationStatus,
    ApplyResult,
    TaskStatus,
)
from src.observability.metrics import AntifraudMetrics, build_metrics
from tests.conftest import (
    FakeAdGateway,
    FakeAuthGateway,
    FakeJevClient,
    FakeModerationStore,
    check_for,
    make_assessment,
    make_snapshot,
)


def build_worker(
    store: FakeModerationStore,
    ad: FakeAdGateway,
    jev: FakeJevClient,
    auth: FakeAuthGateway | None = None,
    *,
    max_attempts: int = 5,
    retry_base_seconds: float = 0.0,
    threshold: int = 3,
    metrics: AntifraudMetrics | None = None,
) -> ModerationWorker:
    enforcement = EnforcementService(
        store,
        auth or FakeAuthGateway(),
        ad,
        EnforcementConfig(fraud_sanction_threshold=threshold),
        metrics=metrics,
    )
    return ModerationWorker(
        store,
        jev,
        ad,
        enforcement,
        ModerationPolicy(),
        WorkerConfig(
            worker_id="test-worker",
            max_attempts=max_attempts,
            retry_base_seconds=retry_base_seconds,
            retry_max_seconds=1.0,
            poll_seconds=0.0,
            sweeper_interval_seconds=3600,
            enforcement_interval_seconds=3600,
        ),
        metrics=metrics,
    )


async def test_approved_check_is_applied_to_ad() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient(make_assessment())
    worker = build_worker(store, ad, jev)
    await store.enqueue_task(make_snapshot(), "v3")

    assert await worker.run_once() is True

    task = next(iter(store.tasks.values()))
    check = await store.get_check(1, 1, "hash-1", "v3")
    assert task.status == TaskStatus.DONE
    assert check is not None
    assert check.decision == ModerationDecision.APPROVED
    assert check.application_status == ApplicationStatus.APPLIED
    assert ad.apply_calls[0][1].decision == ModerationDecision.APPROVED
    assert jev.calls == ["Продам телефон\n\nХорошее состояние"]


async def test_active_snapshot_is_moderated() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot(status=AdContentStatus.ACTIVE)})
    jev = FakeJevClient(make_assessment({"fraud": 0.9}))
    worker = build_worker(store, ad, jev)
    await store.enqueue_task(make_snapshot(status=AdContentStatus.ACTIVE), "v3")

    await worker.run_once()

    check = await store.get_check(1, 1, "hash-1", "v3")
    assert check is not None
    assert check.decision == ModerationDecision.BLOCKED
    assert ad.apply_calls[0][1].decision == ModerationDecision.BLOCKED


async def test_blocked_check_saves_reason_and_categories() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient(make_assessment({"fraud": 0.9, "spam": 0.6}))
    worker = build_worker(store, ad, jev)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    check = await store.get_check(1, 1, "hash-1", "v3")
    assert check is not None
    assert check.decision == ModerationDecision.BLOCKED
    assert [category.value for category in check.categories] == ["fraud", "spam"]
    assert check.is_fraud is True
    assert check.reason == "Объявление заблокировано: мошенничество, спам."
    request = ad.apply_calls[0][1]
    assert request.decision == ModerationDecision.BLOCKED
    assert request.reason == check.reason
    assert request.expected_content_hash == "hash-1"


async def test_uncertain_keeps_ad_pending_without_apply() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient(make_assessment({"fraud": 0.3}))
    worker = build_worker(store, ad, jev)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    check = await store.get_check(1, 1, "hash-1", "v3")
    assert check is not None
    assert check.decision == ModerationDecision.UNCERTAIN
    assert check.application_status == ApplicationStatus.IGNORED
    assert ad.apply_calls == []
    assert next(iter(store.tasks.values())).status == TaskStatus.DONE


async def test_stale_snapshot_is_not_sent_to_jev() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot(content_version=2, content_hash="hash-2")})
    jev = FakeJevClient()
    worker = build_worker(store, ad, jev)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    assert jev.calls == []
    task = next(iter(store.tasks.values()))
    assert task.status == TaskStatus.DONE
    assert task.last_error == "stale_content"


async def test_missing_ad_closes_task_without_jev() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({})
    jev = FakeJevClient()
    worker = build_worker(store, ad, jev)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    assert jev.calls == []
    assert next(iter(store.tasks.values())).last_error == "ad_not_found"


async def test_ad_unavailable_schedules_retry_before_jev() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    ad.get_error = AdUnavailable("down")
    jev = FakeJevClient()
    worker = build_worker(store, ad, jev)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    task = next(iter(store.tasks.values()))
    assert task.status == TaskStatus.PENDING
    assert "ad_unavailable" in (task.last_error or "")
    assert jev.calls == []
    assert await store.get_check(1, 1, "hash-1", "v3") is None


async def test_jev_timeout_schedules_retry() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient()
    jev.error = JevTimeout("timed out")
    worker = build_worker(store, ad, jev)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    task = next(iter(store.tasks.values()))
    assert task.status == TaskStatus.PENDING
    assert "jev_error" in (task.last_error or "")
    assert await store.get_check(1, 1, "hash-1", "v3") is None


async def test_jev_rate_limit_respects_retry_after_beyond_max_backoff() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient()
    jev.error = JevRateLimited("rate limited", retry_after=600)
    worker = build_worker(store, ad, jev)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    task = next(iter(store.tasks.values()))
    assert task.status == TaskStatus.PENDING
    assert task.next_attempt_at >= datetime.now(UTC) + timedelta(seconds=590)


async def test_jev_exhausts_attempts_into_failed() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient()
    jev.error = JevTimeout("timed out")
    worker = build_worker(store, ad, jev, max_attempts=1)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    assert next(iter(store.tasks.values())).status == TaskStatus.FAILED


async def test_budget_exhaustion_keeps_task_retryable() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient()
    jev.error = JevBudgetExhausted("no budget")
    worker = build_worker(store, ad, jev, max_attempts=1)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    task = next(iter(store.tasks.values()))
    assert task.status == TaskStatus.PENDING
    assert "jev_budget_exhausted" in (task.last_error or "")


async def test_configuration_error_fails_task() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient()
    jev.error = JevConfigurationError("no key")
    worker = build_worker(store, ad, jev)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    assert next(iter(store.tasks.values())).status == TaskStatus.FAILED


async def test_existing_check_is_reused_without_second_jev_call() -> None:
    store = FakeModerationStore()
    existing = check_for(application_status=ApplicationStatus.FAILED)
    await store.save_check(existing)
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient()
    worker = build_worker(store, ad, jev)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    assert jev.calls == []
    assert ad.apply_calls
    check = await store.get_check(1, 1, "hash-1", "v3")
    assert check is not None
    assert check.application_status == ApplicationStatus.APPLIED


async def test_ad_apply_unavailable_retries_without_second_jev_call() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    ad.apply_result = ApplyResult.UNAVAILABLE
    jev = FakeJevClient()
    worker = build_worker(store, ad, jev)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    check = await store.get_check(1, 1, "hash-1", "v3")
    task = next(iter(store.tasks.values()))
    assert check is not None
    assert check.application_status == ApplicationStatus.FAILED
    assert task.status == TaskStatus.PENDING
    assert len(jev.calls) == 1

    ad.apply_result = ApplyResult.APPLIED
    await worker.run_once()

    check = await store.get_check(1, 1, "hash-1", "v3")
    assert check is not None
    assert check.application_status == ApplicationStatus.APPLIED
    assert len(jev.calls) == 1


async def test_stale_apply_result_does_not_count_fraud() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    ad.apply_result = ApplyResult.STALE
    jev = FakeJevClient(make_assessment({"fraud": 0.9}))
    auth = FakeAuthGateway()
    worker = build_worker(store, ad, jev, auth, threshold=1)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    check = await store.get_check(1, 1, "hash-1", "v3")
    assert check is not None
    assert check.application_status == ApplicationStatus.STALE
    assert auth.calls == []
    assert ad.archive_calls == []


async def test_three_fraud_ads_trigger_enforcement() -> None:
    store = FakeModerationStore()
    now = datetime.now(UTC)
    await store.save_check(check_for(ad_id=2, ad_created_at=now))
    await store.save_check(check_for(ad_id=3, ad_created_at=now))
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient(make_assessment({"fraud": 0.9}))
    auth = FakeAuthGateway()
    worker = build_worker(store, ad, jev, auth, threshold=3)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    assert auth.calls == [1]
    assert ad.archive_calls == [1]
    enforcement = next(iter(store.enforcements.values()))
    assert enforcement.status.value == "done"


async def test_two_fraud_ads_do_not_trigger_enforcement() -> None:
    store = FakeModerationStore()
    now = datetime.now(UTC)
    await store.save_check(check_for(ad_id=2, ad_created_at=now))
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient(make_assessment({"fraud": 0.9}))
    auth = FakeAuthGateway()
    worker = build_worker(store, ad, jev, auth, threshold=3)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    assert auth.calls == []
    assert ad.archive_calls == []


async def test_expired_lease_releases_task() -> None:
    store = FakeModerationStore()
    await store.enqueue_task(make_snapshot(), "v3")
    task_id = next(iter(store.tasks))
    task = store.tasks[task_id]
    store.tasks[task_id] = task.__class__(
        **{
            **task.__dict__,
            "status": TaskStatus.PROCESSING,
            "lease_expires_at": datetime.now(UTC) - timedelta(seconds=1),
        }
    )

    released = await store.release_expired_leases()

    assert released == 1
    assert store.tasks[task_id].status == TaskStatus.PENDING


async def test_worker_loop_stops_on_event() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({})
    worker = build_worker(store, ad, FakeJevClient())
    stop = asyncio.Event()
    stop.set()

    await asyncio.wait_for(worker.run(stop), timeout=1)


async def test_worker_reports_decision_and_block_metrics() -> None:
    metrics = build_metrics()
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient(make_assessment({"fraud": 0.9, "spam": 0.7}))
    worker = build_worker(store, ad, jev, metrics=metrics)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    assert metrics.decisions.value(decision="blocked") == 1
    assert metrics.blocked_ads.value(category="fraud") == 1
    assert metrics.blocked_ads.value(category="spam") == 1
    assert metrics.moderation_duration.render()[-1] == (
        "antifraud_moderation_duration_seconds_count 1"
    )


async def test_worker_reports_jev_errors_and_retries() -> None:
    metrics = build_metrics()
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient()
    jev.error = JevTimeout("timed out")
    worker = build_worker(store, ad, jev, metrics=metrics)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    assert metrics.jev_errors.value(kind="timeout") == 1
    assert metrics.task_retries.value(kind="jev_error", failed="false") == 1


async def test_worker_reports_stale_result_metrics() -> None:
    metrics = build_metrics()
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot(content_version=2, content_hash="hash-2")})
    worker = build_worker(store, ad, FakeJevClient(), metrics=metrics)
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    assert metrics.stale_results.value(stage="snapshot") == 1


async def test_worker_reports_enforcement_metric() -> None:
    metrics = build_metrics()
    store = FakeModerationStore()
    now = datetime.now(UTC)
    await store.save_check(check_for(ad_id=2, ad_created_at=now))
    await store.save_check(check_for(ad_id=3, ad_created_at=now))
    ad = FakeAdGateway({1: make_snapshot()})
    jev = FakeJevClient(make_assessment({"fraud": 0.9}))
    worker = build_worker(
        store,
        ad,
        jev,
        FakeAuthGateway(),
        threshold=3,
        metrics=metrics,
    )
    await store.enqueue_task(make_snapshot(), "v3")

    await worker.run_once()

    assert metrics.enforcements.value(outcome="done") == 1
