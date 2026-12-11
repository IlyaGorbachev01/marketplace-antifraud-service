from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from src.domain.decisions import ModerationDecision
from src.domain.moderation import ViolationCategory


class AdContentStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    BLOCKED = "blocked"
    ARCHIVED = "archived"


class TaskStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"


class ApplicationStatus(StrEnum):
    APPLIED = "applied"
    ALREADY_BLOCKED = "already_blocked"
    IGNORED = "ignored"
    STALE = "stale"
    ARCHIVED = "archived"
    FAILED = "failed"


class ApplyResult(StrEnum):
    APPLIED = "applied"
    ALREADY_ACTIVE = "already_active"
    ALREADY_BLOCKED = "already_blocked"
    BLOCKED_REQUIRES_EDIT = "blocked_requires_edit"
    STALE = "stale"
    ARCHIVED = "archived"
    NOT_FOUND = "not_found"
    IGNORED = "ignored"
    UNAVAILABLE = "unavailable"


class EnforcementStatus(StrEnum):
    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"


@dataclass(frozen=True)
class AdSnapshot:
    ad_id: int
    user_id: int
    status: AdContentStatus
    content_version: int
    content_hash: str
    title: str
    description: str
    price: int
    category: str
    city: str
    created_at: datetime
    updated_at: datetime
    reason: str | None = None
    moderated_at: datetime | None = None

    @property
    def moderation_text(self) -> str:
        return f"{self.title}\n\n{self.description}".strip()


@dataclass(frozen=True)
class ModerationTask:
    id: UUID
    ad_id: int
    user_id: int
    content_version: int
    content_hash: str
    prompt_version: str
    ad_created_at: datetime
    status: TaskStatus = TaskStatus.PENDING
    attempts: int = 0
    next_attempt_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_error: str | None = None
    locked_at: datetime | None = None
    locked_by: str | None = None
    lease_expires_at: datetime | None = None
    force: bool = False
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class ModerationCheck:
    id: UUID
    task_id: UUID | None
    ad_id: int
    user_id: int
    content_version: int
    content_hash: str
    prompt_version: str
    ad_created_at: datetime
    decision: ModerationDecision | None
    categories: tuple[ViolationCategory, ...]
    is_fraud: bool
    reason: str | None
    scores: dict[str, float]
    model: str | None = None
    raw_answers: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None
    attempt_id: str | None = None
    application_status: ApplicationStatus | None = None
    applied_at: datetime | None = None
    error: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class AccountEnforcement:
    id: UUID
    user_id: int
    rule: str
    status: EnforcementStatus = EnforcementStatus.PENDING
    attempts: int = 0
    last_error: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None


@dataclass(frozen=True)
class QueueStats:
    counts: dict[str, int]
    oldest_pending_at: datetime | None


@dataclass(frozen=True)
class EnqueueResult:
    task: ModerationTask
    created: bool


@dataclass(frozen=True)
class ApplicationOutcome:
    result: ApplyResult
    status: str | None = None
    reason: str | None = None
    applied: bool = False
    detail: str | None = None


@dataclass(frozen=True)
class ModerationApplicationRequest:
    decision: ModerationDecision
    categories: tuple[ViolationCategory, ...]
    reason: str | None
    check_id: UUID
    expected_content_version: int
    expected_content_hash: str
