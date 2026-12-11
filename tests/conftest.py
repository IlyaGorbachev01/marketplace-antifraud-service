from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Sequence
from uuid import UUID, uuid4

import pytest

from src.application.ports.jev import BudgetSnapshot
from src.application.ports.moderation import AdGateway, AuthGateway, ModerationStore
from src.domain.decisions import ModerationDecision
from src.domain.entities import (
    AccountEnforcement,
    AdContentStatus,
    AdSnapshot,
    ApplicationOutcome,
    ApplicationStatus,
    ApplyResult,
    EnforcementStatus,
    EnqueueResult,
    ModerationApplicationRequest,
    ModerationCheck,
    ModerationTask,
    QueueStats,
    TaskStatus,
)
from src.domain.moderation import CATEGORY_ORDER, JevAssessment, JevUsage


def make_snapshot(
    ad_id: int = 1,
    *,
    user_id: int = 1,
    status: AdContentStatus = AdContentStatus.PENDING,
    content_version: int = 1,
    content_hash: str = "hash-1",
    title: str = "Продам телефон",
    description: str = "Хорошее состояние",
) -> AdSnapshot:
    now = datetime.now(UTC)
    return AdSnapshot(
        ad_id=ad_id,
        user_id=user_id,
        status=status,
        content_version=content_version,
        content_hash=content_hash,
        title=title,
        description=description,
        price=1000,
        category="Электроника",
        city="Москва",
        created_at=now,
        updated_at=now,
    )


def make_assessment(
    scores: dict[str, float] | None = None,
    *,
    attempt_id: str = "attempt-1",
) -> JevAssessment:
    values = {category.value: 0.01 for category in CATEGORY_ORDER}
    values.update(scores or {})
    return JevAssessment(
        model="jev-test",
        scores={category: values[category.value] for category in CATEGORY_ORDER},
        usage=JevUsage(
            input_tokens=10,
            output_tokens=5,
            requests_charged=5,
            remaining_requests=100,
        ),
        attempt_id=attempt_id,
        raw_answers={
            category.value: {"type": "noul", "noul": values[category.value]}
            for category in CATEGORY_ORDER
        },
    )


class FakeModerationStore(ModerationStore):
    def __init__(self) -> None:
        self.tasks: dict[UUID, ModerationTask] = {}
        self.checks: dict[tuple[int, int, str, str], ModerationCheck] = {}
        self.enforcements: dict[tuple[int, str], AccountEnforcement] = {}
        self.ping_error: Exception | None = None
        self.budget_total: int | None = 1000
        self.budget_remaining: int | None = 1000
        self.budget_spent = 0
        self.budget_in_flight = 0
        self.budget_reserve_calls: list[tuple[int, int]] = []

    async def ping(self) -> None:
        if self.ping_error is not None:
            raise self.ping_error

    async def enqueue_task(
        self,
        snapshot: AdSnapshot,
        prompt_version: str,
        *,
        force: bool = False,
    ) -> EnqueueResult:
        key = (
            snapshot.ad_id,
            snapshot.content_version,
            snapshot.content_hash,
            prompt_version,
        )
        for task in self.tasks.values():
            if (
                task.ad_id,
                task.content_version,
                task.content_hash,
                task.prompt_version,
            ) == key:
                if force:
                    updated = replace(
                        task,
                        force=True,
                        status=TaskStatus.PENDING
                        if task.status in (TaskStatus.DONE, TaskStatus.FAILED)
                        else task.status,
                        attempts=0
                        if task.status in (TaskStatus.DONE, TaskStatus.FAILED)
                        else task.attempts,
                        next_attempt_at=datetime.now(UTC)
                        if task.status in (TaskStatus.DONE, TaskStatus.FAILED)
                        else task.next_attempt_at,
                        locked_at=None,
                        locked_by=None,
                        lease_expires_at=None,
                    )
                    self.tasks[task.id] = updated
                    return EnqueueResult(task=updated, created=False)
                return EnqueueResult(task=task, created=False)
        task = ModerationTask(
            id=uuid4(),
            ad_id=snapshot.ad_id,
            user_id=snapshot.user_id,
            content_version=snapshot.content_version,
            content_hash=snapshot.content_hash,
            prompt_version=prompt_version,
            ad_created_at=snapshot.created_at,
            force=force,
        )
        self.tasks[task.id] = task
        return EnqueueResult(task=task, created=True)

    async def claim_next_task(
        self,
        worker_id: str,
        lease_seconds: int,
    ) -> ModerationTask | None:
        now = datetime.now(UTC)
        candidates = sorted(
            (
                task
                for task in self.tasks.values()
                if task.status == TaskStatus.PENDING and task.next_attempt_at <= now
            ),
            key=lambda task: task.created_at,
        )
        if not candidates:
            return None
        task = candidates[0]
        claimed = replace(
            task,
            status=TaskStatus.PROCESSING,
            attempts=task.attempts + 1,
            locked_at=now,
            locked_by=worker_id,
            lease_expires_at=now + timedelta(seconds=lease_seconds),
        )
        self.tasks[task.id] = claimed
        return claimed

    async def mark_task_done(
        self,
        task_id: UUID,
        *,
        note: str | None = None,
    ) -> None:
        task = self.tasks[task_id]
        self.tasks[task_id] = replace(
            task,
            status=TaskStatus.DONE,
            last_error=note,
            locked_at=None,
            locked_by=None,
            lease_expires_at=None,
        )

    async def schedule_task_retry(
        self,
        task_id: UUID,
        *,
        next_attempt_at: datetime,
        error: str,
        failed: bool,
    ) -> None:
        task = self.tasks[task_id]
        self.tasks[task_id] = replace(
            task,
            status=TaskStatus.FAILED if failed else TaskStatus.PENDING,
            next_attempt_at=next_attempt_at,
            last_error=error,
            locked_at=None,
            locked_by=None,
            lease_expires_at=None,
        )

    async def release_expired_leases(self) -> int:
        now = datetime.now(UTC)
        released = 0
        for task_id, task in list(self.tasks.items()):
            if (
                task.status == TaskStatus.PROCESSING
                and task.lease_expires_at is not None
                and task.lease_expires_at < now
            ):
                self.tasks[task_id] = replace(
                    task,
                    status=TaskStatus.PENDING,
                    next_attempt_at=now,
                    locked_at=None,
                    locked_by=None,
                    lease_expires_at=None,
                    last_error="lease_expired",
                )
                released += 1
        return released

    async def queue_stats(self) -> QueueStats:
        counts = {status.value: 0 for status in TaskStatus}
        for task in self.tasks.values():
            counts[task.status.value] += 1
        pending = [
            task.created_at
            for task in self.tasks.values()
            if task.status == TaskStatus.PENDING
        ]
        return QueueStats(
            counts=counts,
            oldest_pending_at=min(pending) if pending else None,
        )

    async def get_check(
        self,
        ad_id: int,
        content_version: int,
        content_hash: str,
        prompt_version: str,
    ) -> ModerationCheck | None:
        return self.checks.get((ad_id, content_version, content_hash, prompt_version))

    async def save_check(self, check: ModerationCheck) -> ModerationCheck:
        key = (
            check.ad_id,
            check.content_version,
            check.content_hash,
            check.prompt_version,
        )
        if key in self.checks:
            return self.checks[key]
        self.checks[key] = check
        return check

    async def update_check_application(
        self,
        check_id: UUID,
        status: ApplicationStatus,
        *,
        error: str | None = None,
    ) -> None:
        for key, check in list(self.checks.items()):
            if check.id == check_id:
                applied_at = check.applied_at
                if status in (
                    ApplicationStatus.APPLIED,
                    ApplicationStatus.ALREADY_BLOCKED,
                ):
                    applied_at = datetime.now(UTC)
                self.checks[key] = replace(
                    check,
                    application_status=status,
                    applied_at=applied_at,
                    error=error,
                )
                return
        raise KeyError(check_id)

    async def list_checks(
        self,
        ad_id: int,
        *,
        limit: int = 50,
    ) -> Sequence[ModerationCheck]:
        checks = [check for check in self.checks.values() if check.ad_id == ad_id]
        checks.sort(key=lambda check: check.created_at, reverse=True)
        return checks[:limit]

    async def count_fraud_ads(
        self,
        user_id: int,
        *,
        ad_created_since: datetime,
    ) -> int:
        ad_ids = {
            check.ad_id
            for check in self.checks.values()
            if check.user_id == user_id
            and check.decision == ModerationDecision.BLOCKED
            and check.is_fraud
            and check.application_status
            in (ApplicationStatus.APPLIED, ApplicationStatus.ALREADY_BLOCKED)
            and check.ad_created_at >= ad_created_since
        }
        return len(ad_ids)

    async def ensure_enforcement(
        self,
        user_id: int,
        rule: str,
    ) -> AccountEnforcement:
        key = (user_id, rule)
        if key not in self.enforcements:
            self.enforcements[key] = AccountEnforcement(
                id=uuid4(),
                user_id=user_id,
                rule=rule,
            )
        return self.enforcements[key]

    async def list_pending_enforcements(
        self,
        *,
        limit: int = 10,
    ) -> Sequence[AccountEnforcement]:
        pending = [
            enforcement
            for enforcement in self.enforcements.values()
            if enforcement.status == EnforcementStatus.PENDING
        ]
        return pending[:limit]

    async def mark_enforcement_done(self, enforcement_id: UUID) -> None:
        for key, enforcement in list(self.enforcements.items()):
            if enforcement.id == enforcement_id:
                self.enforcements[key] = replace(
                    enforcement,
                    status=EnforcementStatus.DONE,
                    completed_at=datetime.now(UTC),
                )

    async def mark_enforcement_failed(
        self,
        enforcement_id: UUID,
        *,
        error: str,
        failed: bool,
    ) -> None:
        for key, enforcement in list(self.enforcements.items()):
            if enforcement.id == enforcement_id:
                self.enforcements[key] = replace(
                    enforcement,
                    status=EnforcementStatus.FAILED
                    if failed
                    else EnforcementStatus.PENDING,
                    attempts=enforcement.attempts + 1,
                    last_error=error,
                )

    async def budget_reserve(self, questions: int, reserve_requests: int) -> bool:
        self.budget_reserve_calls.append((questions, reserve_requests))
        if (
            self.budget_remaining is not None
            and self.budget_remaining - questions < reserve_requests
        ):
            return False
        if self.budget_remaining is not None:
            self.budget_remaining -= questions
        self.budget_in_flight += questions
        return True

    async def budget_settle(self, questions: int, usage: JevUsage) -> None:
        self.budget_in_flight = max(0, self.budget_in_flight - questions)
        self.budget_spent += usage.requests_charged
        if usage.remaining_requests is not None:
            self.budget_remaining = usage.remaining_requests
        elif self.budget_remaining is not None:
            self.budget_remaining = (
                self.budget_remaining + questions - usage.requests_charged
            )

    async def budget_refund(self, questions: int) -> None:
        self.budget_in_flight = max(0, self.budget_in_flight - questions)
        if self.budget_remaining is not None:
            self.budget_remaining += questions

    async def budget_charge_possibly_charged(self, questions: int) -> None:
        self.budget_in_flight = max(0, self.budget_in_flight - questions)
        self.budget_spent += questions

    async def budget_snapshot(self) -> BudgetSnapshot:
        return BudgetSnapshot(
            total_requests=self.budget_total,
            remaining_requests=self.budget_remaining,
            spent_requests=self.budget_spent,
            in_flight_questions=self.budget_in_flight,
            reserve_requests=0,
        )


class FakeAdGateway(AdGateway):
    def __init__(self, snapshots: dict[int, AdSnapshot] | None = None) -> None:
        self.snapshots = dict(snapshots or {})
        self.get_calls: list[int] = []
        self.get_error: Exception | None = None
        self.apply_calls: list[tuple[int, ModerationApplicationRequest]] = []
        self.apply_error: Exception | None = None
        self.apply_result = ApplyResult.APPLIED
        self.archive_calls: list[int] = []
        self.archive_error: Exception | None = None

    async def get_snapshot(self, ad_id: int) -> AdSnapshot | None:
        self.get_calls.append(ad_id)
        if self.get_error is not None:
            raise self.get_error
        return self.snapshots.get(ad_id)

    async def apply_moderation(
        self,
        ad_id: int,
        request: ModerationApplicationRequest,
    ) -> ApplicationOutcome:
        self.apply_calls.append((ad_id, request))
        if self.apply_error is not None:
            raise self.apply_error
        return ApplicationOutcome(result=self.apply_result)

    async def archive_user_ads(self, user_id: int) -> None:
        self.archive_calls.append(user_id)
        if self.archive_error is not None:
            raise self.archive_error


class FakeAuthGateway(AuthGateway):
    def __init__(self) -> None:
        self.calls: list[int] = []
        self.error: Exception | None = None

    async def delete_account(self, user_id: int) -> None:
        self.calls.append(user_id)
        if self.error is not None:
            raise self.error


class FakeJevClient:
    def __init__(self, assessment: JevAssessment | None = None) -> None:
        self.assessment = assessment or make_assessment()
        self.error: Exception | None = None
        self.calls: list[str] = []

    async def assess(self, text: str) -> JevAssessment:
        self.calls.append(text)
        if self.error is not None:
            raise self.error
        return self.assessment


@pytest.fixture
def fake_store() -> FakeModerationStore:
    return FakeModerationStore()


@pytest.fixture
def fake_ad() -> FakeAdGateway:
    return FakeAdGateway({1: make_snapshot()})


@pytest.fixture
def fake_auth() -> FakeAuthGateway:
    return FakeAuthGateway()


@pytest.fixture
def fake_jev() -> FakeJevClient:
    return FakeJevClient()


def check_for(
    *,
    ad_id: int = 1,
    user_id: int = 1,
    content_version: int = 1,
    content_hash: str = "hash-1",
    decision: ModerationDecision = ModerationDecision.BLOCKED,
    is_fraud: bool = True,
    application_status: ApplicationStatus = ApplicationStatus.APPLIED,
    ad_created_at: datetime | None = None,
    reason: str | None = "Объявление заблокировано: мошенничество.",
) -> ModerationCheck:
    return ModerationCheck(
        id=uuid4(),
        task_id=None,
        ad_id=ad_id,
        user_id=user_id,
        content_version=content_version,
        content_hash=content_hash,
        prompt_version="v3",
        ad_created_at=ad_created_at or datetime.now(UTC),
        decision=decision,
        categories=(),
        is_fraud=is_fraud,
        reason=reason,
        scores={},
        application_status=application_status,
    )


def unused(*_: Any) -> None:
    pass
