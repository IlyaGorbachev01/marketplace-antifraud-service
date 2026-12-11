from datetime import UTC, datetime, timedelta
from typing import Any, Sequence
from uuid import UUID, uuid4

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.application.ports.jev import BudgetSnapshot
from src.application.ports.moderation import ModerationStore
from src.domain.decisions import ModerationDecision
from src.domain.entities import (
    AccountEnforcement,
    AdSnapshot,
    ApplicationStatus,
    EnforcementStatus,
    EnqueueResult,
    ModerationCheck,
    ModerationTask,
    QueueStats,
    TaskStatus,
)
from src.domain.moderation import JevUsage, ViolationCategory
from src.infrastructure.persistence.models import (
    AccountEnforcementModel,
    JevBudgetModel,
    ModerationCheckModel,
    ModerationTaskModel,
)


class SQLAlchemyModerationStore(ModerationStore):
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def ping(self) -> None:
        async with self._session_factory() as session:
            await session.execute(text("SELECT 1"))

    async def enqueue_task(
        self,
        snapshot: AdSnapshot,
        prompt_version: str,
        *,
        force: bool = False,
    ) -> EnqueueResult:
        now = datetime.now(UTC)
        values = {
            "id": uuid4(),
            "ad_id": snapshot.ad_id,
            "user_id": snapshot.user_id,
            "content_version": snapshot.content_version,
            "content_hash": snapshot.content_hash,
            "prompt_version": prompt_version,
            "ad_created_at": snapshot.created_at,
            "status": TaskStatus.PENDING.value,
            "attempts": 0,
            "next_attempt_at": now,
            "force": force,
            "created_at": now,
            "updated_at": now,
        }
        statement = (
            pg_insert(ModerationTaskModel)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[
                    "ad_id",
                    "content_version",
                    "content_hash",
                    "prompt_version",
                ]
            )
            .returning(ModerationTaskModel)
        )
        async with self._session_factory() as session, session.begin():
            task = (await session.execute(statement)).scalars().one_or_none()
            created = task is not None
            if task is None:
                task = (
                    await session.execute(
                        select(ModerationTaskModel).where(
                            ModerationTaskModel.ad_id == snapshot.ad_id,
                            ModerationTaskModel.content_version
                            == snapshot.content_version,
                            ModerationTaskModel.content_hash == snapshot.content_hash,
                            ModerationTaskModel.prompt_version == prompt_version,
                        )
                    )
                ).scalar_one()
                if force and not task.force:
                    task.force = True
                if force and task.status in (
                    TaskStatus.DONE.value,
                    TaskStatus.FAILED.value,
                ):
                    task.status = TaskStatus.PENDING.value
                    task.attempts = 0
                    task.locked_at = None
                    task.locked_by = None
                    task.lease_expires_at = None
                    task.next_attempt_at = now
                task.updated_at = now
                await session.flush()
            return EnqueueResult(task=self._to_task(task), created=created)

    async def claim_next_task(
        self,
        worker_id: str,
        lease_seconds: int,
    ) -> ModerationTask | None:
        now = datetime.now(UTC)
        lease_until = now + timedelta(seconds=lease_seconds)
        candidate = (
            select(ModerationTaskModel.id)
            .where(
                ModerationTaskModel.status == TaskStatus.PENDING.value,
                ModerationTaskModel.next_attempt_at <= now,
            )
            .order_by(ModerationTaskModel.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
            .cte("candidate")
        )
        statement = (
            update(ModerationTaskModel)
            .where(ModerationTaskModel.id == candidate.c.id)
            .values(
                status=TaskStatus.PROCESSING.value,
                attempts=ModerationTaskModel.attempts + 1,
                locked_at=now,
                locked_by=worker_id,
                lease_expires_at=lease_until,
                updated_at=now,
            )
            .returning(ModerationTaskModel)
            .execution_options(synchronize_session=False)
        )
        async with self._session_factory() as session, session.begin():
            task = (await session.execute(statement)).scalars().one_or_none()
            return self._to_task(task) if task is not None else None

    async def mark_task_done(
        self,
        task_id: UUID,
        *,
        note: str | None = None,
    ) -> None:
        await self._update_task(
            task_id,
            status=TaskStatus.DONE.value,
            locked_at=None,
            locked_by=None,
            lease_expires_at=None,
            last_error=note,
        )

    async def schedule_task_retry(
        self,
        task_id: UUID,
        *,
        next_attempt_at: datetime,
        error: str,
        failed: bool,
    ) -> None:
        await self._update_task(
            task_id,
            status=(TaskStatus.FAILED if failed else TaskStatus.PENDING).value,
            next_attempt_at=next_attempt_at,
            locked_at=None,
            locked_by=None,
            lease_expires_at=None,
            last_error=error,
        )

    async def _update_task(self, task_id: UUID, **values: Any) -> None:
        values["updated_at"] = datetime.now(UTC)
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(ModerationTaskModel)
                .where(ModerationTaskModel.id == task_id)
                .values(**values)
            )

    async def release_expired_leases(self) -> int:
        now = datetime.now(UTC)
        async with self._session_factory() as session, session.begin():
            result = await session.execute(
                update(ModerationTaskModel)
                .where(
                    ModerationTaskModel.status == TaskStatus.PROCESSING.value,
                    ModerationTaskModel.lease_expires_at.is_not(None),
                    ModerationTaskModel.lease_expires_at < now,
                )
                .values(
                    status=TaskStatus.PENDING.value,
                    next_attempt_at=now,
                    locked_at=None,
                    locked_by=None,
                    lease_expires_at=None,
                    last_error="lease_expired",
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            return int(result.rowcount or 0)

    async def queue_stats(self) -> QueueStats:
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(
                        ModerationTaskModel.status,
                        func.count(ModerationTaskModel.id),
                    ).group_by(ModerationTaskModel.status)
                )
            ).all()
            counts = {status.value: 0 for status in TaskStatus}
            counts.update({status: int(count) for status, count in rows})
            oldest = await session.scalar(
                select(func.min(ModerationTaskModel.created_at)).where(
                    ModerationTaskModel.status == TaskStatus.PENDING.value
                )
            )
        return QueueStats(counts=counts, oldest_pending_at=oldest)

    async def get_check(
        self,
        ad_id: int,
        content_version: int,
        content_hash: str,
        prompt_version: str,
    ) -> ModerationCheck | None:
        async with self._session_factory() as session:
            model = (
                await session.execute(
                    select(ModerationCheckModel).where(
                        ModerationCheckModel.ad_id == ad_id,
                        ModerationCheckModel.content_version == content_version,
                        ModerationCheckModel.content_hash == content_hash,
                        ModerationCheckModel.prompt_version == prompt_version,
                    )
                )
            ).scalar_one_or_none()
            return self._to_check(model) if model is not None else None

    async def save_check(self, check: ModerationCheck) -> ModerationCheck:
        statement = (
            pg_insert(ModerationCheckModel)
            .values(
                id=check.id,
                task_id=check.task_id,
                ad_id=check.ad_id,
                user_id=check.user_id,
                content_version=check.content_version,
                content_hash=check.content_hash,
                prompt_version=check.prompt_version,
                ad_created_at=check.ad_created_at,
                decision=(check.decision.value if check.decision is not None else None),
                categories=[category.value for category in check.categories],
                is_fraud=check.is_fraud,
                reason=check.reason,
                scores=check.scores,
                model=check.model,
                raw_answers=check.raw_answers,
                usage=check.usage,
                attempt_id=check.attempt_id,
                application_status=(
                    check.application_status.value
                    if check.application_status is not None
                    else None
                ),
                applied_at=check.applied_at,
                error=check.error,
                created_at=check.created_at,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    "ad_id",
                    "content_version",
                    "content_hash",
                    "prompt_version",
                ]
            )
            .returning(ModerationCheckModel)
        )
        async with self._session_factory() as session, session.begin():
            stored = (await session.execute(statement)).scalars().one_or_none()
            if stored is None:
                stored = (
                    await session.execute(
                        select(ModerationCheckModel).where(
                            ModerationCheckModel.ad_id == check.ad_id,
                            ModerationCheckModel.content_version
                            == check.content_version,
                            ModerationCheckModel.content_hash == check.content_hash,
                            ModerationCheckModel.prompt_version == check.prompt_version,
                        )
                    )
                ).scalar_one()
            return self._to_check(stored)

    async def update_check_application(
        self,
        check_id: UUID,
        status: ApplicationStatus,
        *,
        error: str | None = None,
    ) -> None:
        values: dict[str, Any] = {
            "application_status": status.value,
            "error": error,
        }
        if status in (
            ApplicationStatus.APPLIED,
            ApplicationStatus.ALREADY_BLOCKED,
        ):
            values["applied_at"] = datetime.now(UTC)
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(ModerationCheckModel)
                .where(ModerationCheckModel.id == check_id)
                .values(**values)
            )

    async def list_checks(
        self,
        ad_id: int,
        *,
        limit: int = 50,
    ) -> Sequence[ModerationCheck]:
        async with self._session_factory() as session:
            models = (
                (
                    await session.execute(
                        select(ModerationCheckModel)
                        .where(ModerationCheckModel.ad_id == ad_id)
                        .order_by(ModerationCheckModel.created_at.desc())
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            return [self._to_check(model) for model in models]

    async def count_fraud_ads(
        self,
        user_id: int,
        *,
        ad_created_since: datetime,
    ) -> int:
        async with self._session_factory() as session:
            value = await session.scalar(
                select(func.count(func.distinct(ModerationCheckModel.ad_id))).where(
                    ModerationCheckModel.user_id == user_id,
                    ModerationCheckModel.decision == ModerationDecision.BLOCKED.value,
                    ModerationCheckModel.is_fraud.is_(True),
                    ModerationCheckModel.application_status.in_(
                        [
                            ApplicationStatus.APPLIED.value,
                            ApplicationStatus.ALREADY_BLOCKED.value,
                        ]
                    ),
                    ModerationCheckModel.ad_created_at >= ad_created_since,
                )
            )
            return int(value or 0)

    async def ensure_enforcement(
        self,
        user_id: int,
        rule: str,
    ) -> AccountEnforcement:
        now = datetime.now(UTC)
        statement = (
            pg_insert(AccountEnforcementModel)
            .values(
                id=uuid4(),
                user_id=user_id,
                rule=rule,
                status=EnforcementStatus.PENDING.value,
                attempts=0,
                created_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=["user_id", "rule"],
            )
            .returning(AccountEnforcementModel)
        )
        async with self._session_factory() as session, session.begin():
            model = (await session.execute(statement)).scalars().one_or_none()
            if model is None:
                model = (
                    await session.execute(
                        select(AccountEnforcementModel).where(
                            AccountEnforcementModel.user_id == user_id,
                            AccountEnforcementModel.rule == rule,
                        )
                    )
                ).scalar_one()
            return self._to_enforcement(model)

    async def list_pending_enforcements(
        self,
        *,
        limit: int = 10,
    ) -> Sequence[AccountEnforcement]:
        async with self._session_factory() as session:
            models = (
                (
                    await session.execute(
                        select(AccountEnforcementModel)
                        .where(
                            AccountEnforcementModel.status
                            == EnforcementStatus.PENDING.value
                        )
                        .order_by(AccountEnforcementModel.created_at)
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            return [self._to_enforcement(model) for model in models]

    async def mark_enforcement_done(self, enforcement_id: UUID) -> None:
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(AccountEnforcementModel)
                .where(AccountEnforcementModel.id == enforcement_id)
                .values(
                    status=EnforcementStatus.DONE.value,
                    completed_at=datetime.now(UTC),
                    last_error=None,
                )
            )

    async def mark_enforcement_failed(
        self,
        enforcement_id: UUID,
        *,
        error: str,
        failed: bool,
    ) -> None:
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(AccountEnforcementModel)
                .where(AccountEnforcementModel.id == enforcement_id)
                .values(
                    status=(
                        EnforcementStatus.FAILED
                        if failed
                        else EnforcementStatus.PENDING
                    ).value,
                    attempts=AccountEnforcementModel.attempts + 1,
                    last_error=error,
                )
            )

    async def budget_reserve(self, questions: int, reserve_requests: int) -> bool:
        statement = (
            update(JevBudgetModel)
            .where(
                JevBudgetModel.id == 1,
                (
                    JevBudgetModel.remaining_requests.is_(None)
                    | (
                        JevBudgetModel.remaining_requests - questions
                        >= reserve_requests
                    )
                ),
            )
            .values(
                remaining_requests=JevBudgetModel.remaining_requests - questions,
                in_flight_questions=JevBudgetModel.in_flight_questions + questions,
                updated_at=func.now(),
            )
            .returning(JevBudgetModel.id)
        )
        async with self._session_factory() as session, session.begin():
            return (await session.execute(statement)).scalar_one_or_none() is not None

    async def budget_settle(self, questions: int, usage: JevUsage) -> None:
        values: dict[str, Any] = {
            "in_flight_questions": func.greatest(
                JevBudgetModel.in_flight_questions - questions, 0
            ),
            "spent_requests": JevBudgetModel.spent_requests + usage.requests_charged,
            "updated_at": func.now(),
        }
        if usage.remaining_requests is not None:
            values["remaining_requests"] = usage.remaining_requests
        else:
            values["remaining_requests"] = (
                JevBudgetModel.remaining_requests + questions - usage.requests_charged
            )
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(JevBudgetModel).where(JevBudgetModel.id == 1).values(**values)
            )

    async def budget_refund(self, questions: int) -> None:
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(JevBudgetModel)
                .where(JevBudgetModel.id == 1)
                .values(
                    in_flight_questions=func.greatest(
                        JevBudgetModel.in_flight_questions - questions, 0
                    ),
                    remaining_requests=JevBudgetModel.remaining_requests + questions,
                    updated_at=func.now(),
                )
            )

    async def budget_charge_possibly_charged(self, questions: int) -> None:
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(JevBudgetModel)
                .where(JevBudgetModel.id == 1)
                .values(
                    in_flight_questions=func.greatest(
                        JevBudgetModel.in_flight_questions - questions, 0
                    ),
                    spent_requests=JevBudgetModel.spent_requests + questions,
                    updated_at=func.now(),
                )
            )

    async def budget_snapshot(self) -> BudgetSnapshot:
        async with self._session_factory() as session:
            model = await session.get(JevBudgetModel, 1)
            if model is None:
                return BudgetSnapshot(
                    total_requests=None,
                    remaining_requests=None,
                    spent_requests=0,
                    in_flight_questions=0,
                    reserve_requests=0,
                )
            return BudgetSnapshot(
                total_requests=model.total_requests,
                remaining_requests=model.remaining_requests,
                spent_requests=model.spent_requests,
                in_flight_questions=model.in_flight_questions,
                reserve_requests=0,
            )

    @staticmethod
    def _to_task(model: ModerationTaskModel) -> ModerationTask:
        return ModerationTask(
            id=model.id,
            ad_id=model.ad_id,
            user_id=model.user_id,
            content_version=model.content_version,
            content_hash=model.content_hash,
            prompt_version=model.prompt_version,
            ad_created_at=model.ad_created_at,
            status=TaskStatus(model.status),
            attempts=model.attempts,
            next_attempt_at=model.next_attempt_at,
            last_error=model.last_error,
            locked_at=model.locked_at,
            locked_by=model.locked_by,
            lease_expires_at=model.lease_expires_at,
            force=model.force,
            created_at=model.created_at,
            updated_at=model.updated_at,
        )

    @staticmethod
    def _to_check(model: ModerationCheckModel) -> ModerationCheck:
        return ModerationCheck(
            id=model.id,
            task_id=model.task_id,
            ad_id=model.ad_id,
            user_id=model.user_id,
            content_version=model.content_version,
            content_hash=model.content_hash,
            prompt_version=model.prompt_version,
            ad_created_at=model.ad_created_at,
            decision=(
                ModerationDecision(model.decision)
                if model.decision is not None
                else None
            ),
            categories=tuple(
                ViolationCategory(value) for value in (model.categories or [])
            ),
            is_fraud=model.is_fraud,
            reason=model.reason,
            scores=model.scores or {},
            model=model.model,
            raw_answers=model.raw_answers,
            usage=model.usage,
            attempt_id=model.attempt_id,
            application_status=(
                ApplicationStatus(model.application_status)
                if model.application_status is not None
                else None
            ),
            applied_at=model.applied_at,
            error=model.error,
            created_at=model.created_at,
        )

    @staticmethod
    def _to_enforcement(
        model: AccountEnforcementModel,
    ) -> AccountEnforcement:
        return AccountEnforcement(
            id=model.id,
            user_id=model.user_id,
            rule=model.rule,
            status=EnforcementStatus(model.status),
            attempts=model.attempts,
            last_error=model.last_error,
            created_at=model.created_at,
            completed_at=model.completed_at,
        )
