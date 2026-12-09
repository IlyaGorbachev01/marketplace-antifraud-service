"""create antifraud tables

Revision ID: 0001
Revises:
Create Date: 2026-12-09

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "moderation_tasks",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("ad_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("content_version", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("prompt_version", sa.String(length=32), nullable=False),
        sa.Column(
            "ad_created_at", sa.DateTime(timezone=True), nullable=False
        ),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="pending",
        ),
        sa.Column(
            "attempts", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("locked_by", sa.String(length=128), nullable=True),
        sa.Column(
            "lease_expires_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column(
            "force", sa.Boolean(), nullable=False, server_default="false"
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "ad_id",
            "content_version",
            "content_hash",
            "prompt_version",
            name="uq_moderation_tasks_idempotency",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'done', 'failed')",
            name="ck_moderation_tasks_status",
        ),
    )
    op.create_index(
        "ix_moderation_tasks_queue",
        "moderation_tasks",
        ["status", "next_attempt_at"],
    )
    op.create_index(
        "ix_moderation_tasks_ad_id", "moderation_tasks", ["ad_id"]
    )
    op.create_index(
        "ix_moderation_tasks_lease",
        "moderation_tasks",
        ["lease_expires_at"],
    )

    op.create_table(
        "moderation_checks",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("ad_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("content_version", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("prompt_version", sa.String(length=32), nullable=False),
        sa.Column(
            "ad_created_at", sa.DateTime(timezone=True), nullable=False
        ),
        sa.Column("decision", sa.String(length=16), nullable=True),
        sa.Column(
            "categories",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "is_fraud", sa.Boolean(), nullable=False, server_default="false"
        ),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "scores",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("raw_answers", postgresql.JSONB(), nullable=True),
        sa.Column("usage", postgresql.JSONB(), nullable=True),
        sa.Column("attempt_id", sa.String(length=64), nullable=True),
        sa.Column("application_status", sa.String(length=24), nullable=True),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "ad_id",
            "content_version",
            "content_hash",
            "prompt_version",
            name="uq_moderation_checks_idempotency",
        ),
        sa.CheckConstraint(
            "application_status IS NULL OR application_status IN "
            "('applied', 'already_blocked', 'ignored', 'stale', 'archived', "
            "'failed')",
            name="ck_moderation_checks_application_status",
        ),
    )
    op.create_index(
        "ix_moderation_checks_user_fraud",
        "moderation_checks",
        ["user_id", "is_fraud"],
    )
    op.create_index(
        "ix_moderation_checks_ad_id", "moderation_checks", ["ad_id"]
    )

    op.create_table(
        "account_enforcements",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("rule", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="pending",
        ),
        sa.Column(
            "attempts", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "completed_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.UniqueConstraint(
            "user_id", "rule", name="uq_account_enforcements_rule"
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'done', 'failed')",
            name="ck_account_enforcements_status",
        ),
    )
    op.create_index(
        "ix_account_enforcements_status",
        "account_enforcements",
        ["status", "created_at"],
    )

    op.create_table(
        "jev_budget",
        sa.Column("id", sa.SmallInteger(), primary_key=True),
        sa.Column("total_requests", sa.Integer(), nullable=True),
        sa.Column("remaining_requests", sa.Integer(), nullable=True),
        sa.Column(
            "spent_requests", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column(
            "in_flight_questions",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("id = 1", name="ck_jev_budget_single_row"),
        sa.CheckConstraint(
            "spent_requests >= 0 AND in_flight_questions >= 0",
            name="ck_jev_budget_non_negative",
        ),
    )
    op.execute(
        "INSERT INTO jev_budget (id, total_requests, remaining_requests, "
        "spent_requests, in_flight_questions) VALUES (1, NULL, NULL, 0, 0)"
    )


def downgrade() -> None:
    op.drop_table("jev_budget")
    op.drop_index(
        "ix_account_enforcements_status",
        table_name="account_enforcements",
    )
    op.drop_table("account_enforcements")
    op.drop_index(
        "ix_moderation_checks_ad_id",
        table_name="moderation_checks",
    )
    op.drop_index(
        "ix_moderation_checks_user_fraud",
        table_name="moderation_checks",
    )
    op.drop_table("moderation_checks")
    op.drop_index(
        "ix_moderation_tasks_lease",
        table_name="moderation_tasks",
    )
    op.drop_index(
        "ix_moderation_tasks_ad_id",
        table_name="moderation_tasks",
    )
    op.drop_index(
        "ix_moderation_tasks_queue",
        table_name="moderation_tasks",
    )
    op.drop_table("moderation_tasks")
