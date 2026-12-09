from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class ModerationTaskModel(Base):
    __tablename__ = "moderation_tasks"
    __table_args__ = (
        UniqueConstraint(
            "ad_id",
            "content_version",
            "content_hash",
            "prompt_version",
            name="uq_moderation_tasks_idempotency",
        ),
        CheckConstraint(
            "status IN ('pending', 'processing', 'done', 'failed')",
            name="ck_moderation_tasks_status",
        ),
        Index("ix_moderation_tasks_queue", "status", "next_attempt_at"),
        Index("ix_moderation_tasks_ad_id", "ad_id"),
        Index("ix_moderation_tasks_lease", "lease_expires_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    ad_id: Mapped[int] = mapped_column(Integer, nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    content_version: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    ad_created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="pending"
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    locked_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    force: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class ModerationCheckModel(Base):
    __tablename__ = "moderation_checks"
    __table_args__ = (
        UniqueConstraint(
            "ad_id",
            "content_version",
            "content_hash",
            "prompt_version",
            name="uq_moderation_checks_idempotency",
        ),
        CheckConstraint(
            "application_status IS NULL OR application_status IN "
            "('applied', 'already_blocked', 'ignored', 'stale', 'archived', "
            "'failed')",
            name="ck_moderation_checks_application_status",
        ),
        Index("ix_moderation_checks_user_fraud", "user_id", "is_fraud"),
        Index("ix_moderation_checks_ad_id", "ad_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    task_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    ad_id: Mapped[int] = mapped_column(Integer, nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    content_version: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    ad_created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    decision: Mapped[str | None] = mapped_column(String(16), nullable=True)
    categories: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    is_fraud: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    scores: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    raw_answers: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    usage: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    attempt_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    application_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AccountEnforcementModel(Base):
    __tablename__ = "account_enforcements"
    __table_args__ = (
        UniqueConstraint("user_id", "rule", name="uq_account_enforcements_rule"),
        CheckConstraint(
            "status IN ('pending', 'done', 'failed')",
            name="ck_account_enforcements_status",
        ),
        Index("ix_account_enforcements_status", "status", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    rule: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="pending"
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class JevBudgetModel(Base):
    __tablename__ = "jev_budget"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_jev_budget_single_row"),
        CheckConstraint(
            "spent_requests >= 0 AND in_flight_questions >= 0",
            name="ck_jev_budget_non_negative",
        ),
    )

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    total_requests: Mapped[int | None] = mapped_column(Integer, nullable=True)
    remaining_requests: Mapped[int | None] = mapped_column(Integer, nullable=True)
    spent_requests: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    in_flight_questions: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
