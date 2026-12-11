import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import uuid4

from src.application.exceptions import (
    AdServiceError,
    AdUnavailable,
    JevAuthError,
    JevBudgetExhausted,
    JevConfigurationError,
    JevError,
    JevRateLimited,
    JevRequestError,
)
from src.application.ports.jev import JevClient
from src.application.ports.moderation import AdGateway, ModerationStore
from src.application.services.enforcement import EnforcementService
from src.domain.decisions import ModerationDecision, ModerationPolicy
from src.domain.entities import (
    AdContentStatus,
    AdSnapshot,
    ApplicationStatus,
    ApplyResult,
    ModerationApplicationRequest,
    ModerationCheck,
    ModerationTask,
)
from src.domain.moderation import CATEGORY_ORDER
from src.observability.metrics import (
    AntifraudMetrics,
    classify_error,
    decision_metrics,
)
from src.observability.metrics import (
    metrics as default_metrics,
)

logger = logging.getLogger(__name__)


TERMINAL_APPLICATION_STATUSES = frozenset(
    {
        ApplicationStatus.APPLIED,
        ApplicationStatus.ALREADY_BLOCKED,
        ApplicationStatus.IGNORED,
        ApplicationStatus.STALE,
        ApplicationStatus.ARCHIVED,
    }
)


@dataclass(frozen=True)
class WorkerConfig:
    worker_id: str
    lease_seconds: int = 180
    max_attempts: int = 5
    retry_base_seconds: float = 5.0
    retry_max_seconds: float = 300.0
    poll_seconds: float = 1.0
    sweeper_interval_seconds: float = 30.0
    enforcement_interval_seconds: float = 30.0
    global_block_retry_seconds: float = 900.0

    def __post_init__(self) -> None:
        if self.lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        if self.retry_base_seconds < 0 or self.retry_max_seconds < 0:
            raise ValueError("retry delays must be non-negative")
        if self.poll_seconds < 0:
            raise ValueError("poll_seconds must be non-negative")


class ModerationWorker:
    def __init__(
        self,
        store: ModerationStore,
        jev: JevClient,
        ad: AdGateway,
        enforcement: EnforcementService,
        policy: ModerationPolicy,
        config: WorkerConfig,
        metrics: AntifraudMetrics | None = None,
    ) -> None:
        self._store = store
        self._jev = jev
        self._ad = ad
        self._enforcement = enforcement
        self._policy = policy
        self._config = config
        self._metrics = metrics or default_metrics

    async def run(self, stop: asyncio.Event) -> None:
        last_sweep = 0.0
        last_enforcement = 0.0
        while not stop.is_set():
            try:
                now = monotonic()
                if now - last_sweep >= self._config.sweeper_interval_seconds:
                    released = await self._store.release_expired_leases()
                    if released:
                        self._metrics.expired_leases.inc(released)
                        logger.warning(
                            "released expired moderation leases: %s", released
                        )
                    await self._refresh_metrics()
                    last_sweep = now
                if now - last_enforcement >= self._config.enforcement_interval_seconds:
                    await self._enforcement.process_pending_once()
                    last_enforcement = now

                processed = await self.run_once()
                if not processed:
                    await self._wait(stop, self._config.poll_seconds)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("moderation worker loop failed")
                await self._wait(stop, self._config.poll_seconds)

    async def run_once(self) -> bool:
        task = await self._store.claim_next_task(
            self._config.worker_id,
            self._config.lease_seconds,
        )
        if task is None:
            return False
        logger.info(
            "claimed moderation task ad_id=%s version=%s attempt=%s",
            task.ad_id,
            task.content_version,
            task.attempts,
        )
        started = monotonic()
        try:
            await self.process_task(task)
        finally:
            self._metrics.moderation_duration.observe(monotonic() - started)
        return True

    async def process_task(self, task: ModerationTask) -> None:
        try:
            snapshot = await self._ad.get_snapshot(task.ad_id)
        except AdUnavailable as exc:
            await self._retry(task, f"ad_unavailable: {exc}")
            return

        if snapshot is None:
            await self._store.mark_task_done(task.id, note="ad_not_found")
            return
        if not self._snapshot_matches(task, snapshot):
            self._metrics.stale_results.inc(stage="snapshot")
            await self._store.mark_task_done(task.id, note="stale_content")
            return
        if snapshot.status == AdContentStatus.ARCHIVED:
            await self._store.mark_task_done(task.id, note="ad_archived")
            return
        if (
            snapshot.status not in (AdContentStatus.PENDING, AdContentStatus.ACTIVE)
            and not task.force
        ):
            await self._store.mark_task_done(
                task.id,
                note=f"unsupported_status:{snapshot.status.value}",
            )
            return

        check = await self._store.get_check(
            task.ad_id,
            task.content_version,
            task.content_hash,
            task.prompt_version,
        )
        if check is None:
            check = await self._assess(task, snapshot)
            if check is None:
                return
            decision_metrics(
                self._metrics,
                decision=check.decision.value if check.decision else "none",
                categories=(category.value for category in check.categories),
            )
        else:
            logger.info(
                "reusing stored moderation check ad_id=%s version=%s prompt=%s",
                task.ad_id,
                task.content_version,
                task.prompt_version,
            )

        await self._apply_check(task, check)

    async def _assess(
        self,
        task: ModerationTask,
        snapshot: AdSnapshot,
    ) -> ModerationCheck | None:
        try:
            assessment = await self._jev.assess(snapshot.moderation_text)
        except JevBudgetExhausted as exc:
            self._metrics.jev_errors.inc(kind="budget_exhausted")
            await self._retry(
                task,
                f"jev_budget_exhausted: {exc}",
                delay=self._config.global_block_retry_seconds,
                failed=False,
            )
            return None
        except JevAuthError as exc:
            self._metrics.jev_errors.inc(kind="auth")
            logger.error("Jev authorization failed; moderation is paused: %s", exc)
            await self._retry(
                task,
                f"jev_auth_error: {exc}",
                delay=self._config.global_block_retry_seconds,
                failed=False,
            )
            return None
        except JevConfigurationError as exc:
            self._metrics.jev_errors.inc(kind="configuration")
            logger.error("Jev is not configured: %s", exc)
            await self._retry(task, f"jev_configuration_error: {exc}", failed=True)
            return None
        except JevRateLimited as exc:
            self._metrics.jev_errors.inc(kind="rate_limited")
            delay = exc.retry_after
            if delay is None or delay <= 0:
                delay = self._backoff(task.attempts)
            await self._retry(task, f"jev_rate_limited: {exc}", delay=delay)
            return None
        except JevRequestError as exc:
            self._metrics.jev_errors.inc(kind="request")
            await self._retry(task, f"jev_request_error: {exc}", failed=True)
            return None
        except JevError as exc:
            self._metrics.jev_errors.inc(
                kind={
                    "JevTimeout": "timeout",
                    "JevUnavailable": "unavailable",
                    "JevInvalidResponse": "invalid_response",
                }.get(type(exc).__name__, "error")
            )
            await self._retry(task, f"jev_error: {type(exc).__name__}: {exc}")
            return None
        except Exception as exc:  # noqa: BLE001 - задача не должна теряться
            self._metrics.jev_errors.inc(kind="unexpected")
            logger.exception("unexpected Jev client failure")
            await self._retry(task, f"jev_unexpected: {type(exc).__name__}: {exc}")
            return None

        try:
            outcome = self._policy.evaluate(assessment.scores)
        except ValueError as exc:
            await self._retry(task, f"invalid_scores: {exc}", failed=True)
            return None

        check = ModerationCheck(
            id=uuid4(),
            task_id=task.id,
            ad_id=task.ad_id,
            user_id=task.user_id,
            content_version=task.content_version,
            content_hash=task.content_hash,
            prompt_version=task.prompt_version,
            ad_created_at=task.ad_created_at,
            decision=outcome.decision,
            categories=outcome.categories,
            is_fraud=outcome.is_fraud,
            reason=outcome.reason,
            scores={
                category.value: assessment.scores[category]
                for category in CATEGORY_ORDER
            },
            model=assessment.model,
            raw_answers=assessment.raw_answers,
            usage={
                "input_tokens": assessment.usage.input_tokens,
                "output_tokens": assessment.usage.output_tokens,
                "requests_charged": assessment.usage.requests_charged,
                "remaining_requests": assessment.usage.remaining_requests,
            },
            attempt_id=assessment.attempt_id,
        )
        return await self._store.save_check(check)

    async def _apply_check(
        self,
        task: ModerationTask,
        check: ModerationCheck,
    ) -> None:
        if check.application_status in TERMINAL_APPLICATION_STATUSES:
            await self._store.mark_task_done(task.id)
            return
        if check.decision == ModerationDecision.UNCERTAIN:
            await self._store.update_check_application(
                check.id,
                ApplicationStatus.IGNORED,
            )
            await self._store.mark_task_done(task.id, note="uncertain")
            return
        if check.decision is None:
            await self._retry(task, "check_has_no_decision", failed=True)
            return

        request = ModerationApplicationRequest(
            decision=check.decision,
            categories=check.categories,
            reason=check.reason,
            check_id=check.id,
            expected_content_version=check.content_version,
            expected_content_hash=check.content_hash,
        )
        try:
            outcome = await self._ad.apply_moderation(check.ad_id, request)
        except AdServiceError as exc:
            await self._store.update_check_application(
                check.id,
                ApplicationStatus.FAILED,
                error=f"{type(exc).__name__}: {exc}",
            )
            await self._retry(task, f"ad_apply_failed: {exc}")
            return
        except Exception as exc:  # noqa: BLE001 - результат не должен теряться
            logger.exception("unexpected Ad apply failure")
            await self._store.update_check_application(
                check.id,
                ApplicationStatus.FAILED,
                error=f"{type(exc).__name__}: {exc}",
            )
            await self._retry(task, f"ad_apply_unexpected: {type(exc).__name__}")
            return

        if outcome.result == ApplyResult.UNAVAILABLE:
            await self._store.update_check_application(
                check.id,
                ApplicationStatus.FAILED,
                error=outcome.detail or "ad_unavailable",
            )
            await self._retry(task, outcome.detail or "ad_unavailable")
            return

        if outcome.result == ApplyResult.STALE:
            self._metrics.stale_results.inc(stage="ad_apply")

        application_status = self._application_status(outcome.result)
        await self._store.update_check_application(check.id, application_status)
        await self._store.mark_task_done(task.id, note=outcome.result.value)

        if (
            check.decision == ModerationDecision.BLOCKED
            and check.is_fraud
            and application_status
            in (ApplicationStatus.APPLIED, ApplicationStatus.ALREADY_BLOCKED)
        ):
            await self._enforcement.after_blocked_fraud(check)

    async def _retry(
        self,
        task: ModerationTask,
        error: str,
        *,
        delay: float | None = None,
        failed: bool | None = None,
    ) -> None:
        if delay is None:
            delay = self._backoff(task.attempts)
        if failed is None:
            failed = task.attempts >= self._config.max_attempts
        next_attempt_at = datetime.now(UTC) + timedelta(seconds=delay)
        self._metrics.task_retries.inc(
            kind=classify_error(error),
            failed=str(failed).lower(),
        )
        logger.warning(
            "moderation task retry ad_id=%s version=%s attempts=%s failed=%s: %s",
            task.ad_id,
            task.content_version,
            task.attempts,
            failed,
            error,
        )
        await self._store.schedule_task_retry(
            task.id,
            next_attempt_at=next_attempt_at,
            error=error,
            failed=failed,
        )

    def _backoff(self, attempts: int) -> float:
        exponent = max(0, attempts - 1)
        return min(
            self._config.retry_base_seconds * (2**exponent),
            self._config.retry_max_seconds,
        )

    async def _refresh_metrics(self) -> None:
        stats = await self._store.queue_stats()
        oldest = None
        if stats.oldest_pending_at is not None:
            oldest = (datetime.now(UTC) - stats.oldest_pending_at).total_seconds()
        self._metrics.update_queue(
            stats.counts,
            oldest_pending_seconds=oldest,
        )
        budget = await self._store.budget_snapshot()
        self._metrics.update_budget(
            remaining=budget.remaining_requests,
            spent=budget.spent_requests,
        )

    @staticmethod
    def _snapshot_matches(task: ModerationTask, snapshot: AdSnapshot) -> bool:
        return (
            snapshot.content_version == task.content_version
            and snapshot.content_hash == task.content_hash
        )

    @staticmethod
    def _application_status(result: ApplyResult) -> ApplicationStatus:
        match result:
            case ApplyResult.APPLIED:
                return ApplicationStatus.APPLIED
            case ApplyResult.ALREADY_BLOCKED:
                return ApplicationStatus.ALREADY_BLOCKED
            case ApplyResult.STALE:
                return ApplicationStatus.STALE
            case ApplyResult.ARCHIVED:
                return ApplicationStatus.ARCHIVED
            case _:
                return ApplicationStatus.IGNORED

    @staticmethod
    async def _wait(stop: asyncio.Event, timeout: float) -> None:
        try:
            await asyncio.wait_for(stop.wait(), timeout=timeout)
        except TimeoutError:
            pass
