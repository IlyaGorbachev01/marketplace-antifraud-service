from abc import ABC, abstractmethod
from datetime import datetime
from typing import Sequence
from uuid import UUID

from src.application.ports.jev import BudgetSnapshot
from src.domain.entities import (
    AccountEnforcement,
    AdSnapshot,
    ApplicationOutcome,
    ApplicationStatus,
    EnqueueResult,
    ModerationApplicationRequest,
    ModerationCheck,
    ModerationTask,
    QueueStats,
)
from src.domain.moderation import JevUsage


class ModerationStore(ABC):
    """Хранилище очереди, истории проверок, санкций и бюджета."""

    @abstractmethod
    async def ping(self) -> None: ...

    @abstractmethod
    async def enqueue_task(
        self,
        snapshot: AdSnapshot,
        prompt_version: str,
        *,
        force: bool = False,
    ) -> EnqueueResult: ...

    @abstractmethod
    async def claim_next_task(
        self,
        worker_id: str,
        lease_seconds: int,
    ) -> ModerationTask | None: ...

    @abstractmethod
    async def mark_task_done(
        self,
        task_id: UUID,
        *,
        note: str | None = None,
    ) -> None: ...

    @abstractmethod
    async def schedule_task_retry(
        self,
        task_id: UUID,
        *,
        next_attempt_at: datetime,
        error: str,
        failed: bool,
    ) -> None: ...

    @abstractmethod
    async def release_expired_leases(self) -> int: ...

    @abstractmethod
    async def queue_stats(self) -> QueueStats: ...

    @abstractmethod
    async def get_check(
        self,
        ad_id: int,
        content_version: int,
        content_hash: str,
        prompt_version: str,
    ) -> ModerationCheck | None: ...

    @abstractmethod
    async def save_check(self, check: ModerationCheck) -> ModerationCheck: ...

    @abstractmethod
    async def update_check_application(
        self,
        check_id: UUID,
        status: ApplicationStatus,
        *,
        error: str | None = None,
    ) -> None: ...

    @abstractmethod
    async def list_checks(
        self,
        ad_id: int,
        *,
        limit: int = 50,
    ) -> Sequence[ModerationCheck]: ...

    @abstractmethod
    async def count_fraud_ads(
        self,
        user_id: int,
        *,
        ad_created_since: datetime,
    ) -> int: ...

    @abstractmethod
    async def ensure_enforcement(
        self,
        user_id: int,
        rule: str,
    ) -> AccountEnforcement: ...

    @abstractmethod
    async def list_pending_enforcements(
        self,
        *,
        limit: int = 10,
    ) -> Sequence[AccountEnforcement]: ...

    @abstractmethod
    async def mark_enforcement_done(self, enforcement_id: UUID) -> None: ...

    @abstractmethod
    async def mark_enforcement_failed(
        self,
        enforcement_id: UUID,
        *,
        error: str,
        failed: bool,
    ) -> None: ...

    @abstractmethod
    async def budget_reserve(self, questions: int, reserve_requests: int) -> bool: ...

    @abstractmethod
    async def budget_settle(self, questions: int, usage: JevUsage) -> None: ...

    @abstractmethod
    async def budget_refund(self, questions: int) -> None: ...

    @abstractmethod
    async def budget_charge_possibly_charged(self, questions: int) -> None: ...

    @abstractmethod
    async def budget_snapshot(self) -> BudgetSnapshot: ...


class AdGateway(ABC):
    @abstractmethod
    async def get_snapshot(self, ad_id: int) -> AdSnapshot | None: ...

    @abstractmethod
    async def apply_moderation(
        self,
        ad_id: int,
        request: ModerationApplicationRequest,
    ) -> ApplicationOutcome: ...

    @abstractmethod
    async def archive_user_ads(self, user_id: int) -> None: ...


class AuthGateway(ABC):
    @abstractmethod
    async def delete_account(self, user_id: int) -> None: ...
