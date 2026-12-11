import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import AsyncIterator

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from src.application.exceptions import AdContractError, AdUnavailable
from src.application.ports.jev import JevClient
from src.application.ports.moderation import AdGateway, AuthGateway, ModerationStore
from src.application.services.budget import StoreBudgetGuard
from src.application.services.enforcement import EnforcementConfig, EnforcementService
from src.domain.decisions import ModerationPolicy
from src.domain.entities import AdContentStatus, ModerationCheck
from src.infrastructure.http.ad_client import HttpAdGateway
from src.infrastructure.http.auth_client import HttpAuthGateway
from src.infrastructure.jev.client import HttpJevClient, JevHttpConfig
from src.infrastructure.jev.prompts import PROMPT_VERSION
from src.infrastructure.persistence.database import (
    create_engine,
    create_session_factory,
)
from src.infrastructure.persistence.store import SQLAlchemyModerationStore
from src.observability.metrics import AntifraudMetrics
from src.observability.metrics import metrics as default_metrics
from src.settings import Settings

logger = logging.getLogger(__name__)


class CheckRequest(BaseModel):
    ad_id: int = Field(gt=0)
    force: bool = False


def create_app(
    settings: Settings | None = None,
    *,
    store: ModerationStore | None = None,
    ad_gateway: AdGateway | None = None,
    auth_gateway: AuthGateway | None = None,
    jev_client: JevClient | None = None,
    metrics: AntifraudMetrics | None = None,
) -> FastAPI:
    app_settings = settings or Settings()
    app_metrics = metrics or default_metrics
    engine = None
    if store is None:
        engine = create_engine(app_settings)
        store = SQLAlchemyModerationStore(create_session_factory(engine))

    policy = ModerationPolicy(
        block_threshold=app_settings.moderation_block_threshold,
        approve_threshold=app_settings.moderation_approve_threshold,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        http_client = httpx.AsyncClient()
        budget = StoreBudgetGuard(
            store,
            reserve_requests=app_settings.llm_budget_reserve_requests,
        )
        app.state.store = store
        app.state.budget = budget
        app.state.policy = policy
        app.state.metrics = app_metrics
        app.state.prompt_version = PROMPT_VERSION
        app.state.jev_client = jev_client or HttpJevClient(
            http_client,
            JevHttpConfig(
                endpoint=app_settings.lms_llm_endpoint,
                api_key=app_settings.lms_llm_api_key,
                timeout_seconds=app_settings.llm_timeout_seconds,
                max_attempts=app_settings.llm_max_attempts,
                backoff_base_seconds=app_settings.llm_backoff_base_seconds,
                backoff_max_seconds=app_settings.llm_backoff_max_seconds,
                max_retry_after_inline_seconds=(
                    app_settings.llm_max_retry_after_inline_seconds
                ),
            ),
            budget,
        )
        app.state.ad_gateway = ad_gateway or HttpAdGateway(
            http_client,
            app_settings.ad_service_url,
            timeout_seconds=app_settings.http_timeout_seconds,
        )
        app.state.auth_gateway = auth_gateway or HttpAuthGateway(
            http_client,
            app_settings.auth_service_url,
            timeout_seconds=app_settings.http_timeout_seconds,
        )
        app.state.enforcement = EnforcementService(
            store,
            app.state.auth_gateway,
            app.state.ad_gateway,
            EnforcementConfig(
                fraud_sanction_threshold=app_settings.fraud_sanction_threshold,
                fraud_sanction_window_days=app_settings.fraud_sanction_window_days,
                fraud_sanction_rule=app_settings.fraud_sanction_rule,
                max_attempts=app_settings.enforcement_max_attempts,
            ),
        )
        yield
        await http_client.aclose()
        if engine is not None:
            await engine.dispose()

    app = FastAPI(title="Antifraud Service", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "antifraud"}

    @app.get("/metrics", include_in_schema=False)
    async def prometheus_metrics() -> Response:
        try:
            stats = await store.queue_stats()
            oldest = None
            if stats.oldest_pending_at is not None:
                oldest = (datetime.now(UTC) - stats.oldest_pending_at).total_seconds()
            app_metrics.update_queue(
                stats.counts,
                oldest_pending_seconds=oldest,
            )
            budget = await store.budget_snapshot()
            app_metrics.update_budget(
                remaining=budget.remaining_requests,
                spent=budget.spent_requests,
            )
        except Exception:  # noqa: BLE001 - scrape не должен падать
            logger.exception("failed to collect database metrics")
        return Response(
            content=app_metrics.registry.render(),
            media_type="text/plain; version=0.0.4",
        )

    @app.get("/ready")
    async def ready() -> JSONResponse:
        if not app_settings.lms_llm_api_key:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "not_ready",
                    "reason": "LMS_LLM_API_KEY is not configured",
                },
            )
        try:
            await store.ping()
        except Exception:  # noqa: BLE001 - readiness не должен падать
            logger.exception("readiness database check failed")
            return JSONResponse(
                status_code=503,
                content={
                    "status": "not_ready",
                    "reason": "database is unavailable",
                },
            )
        budget = await store.budget_snapshot()
        return JSONResponse(
            content={
                "status": "ready",
                "jev_configured": True,
                "database": "ok",
                "budget": {
                    "total_requests": budget.total_requests,
                    "remaining_requests": budget.remaining_requests,
                    "spent_requests": budget.spent_requests,
                    "reserve_requests": app_settings.llm_budget_reserve_requests,
                },
            }
        )

    @app.post("/internal/checks", status_code=202)
    async def enqueue_check(payload: CheckRequest) -> JSONResponse:
        try:
            snapshot = await app.state.ad_gateway.get_snapshot(payload.ad_id)
        except AdUnavailable as exc:
            raise HTTPException(status_code=503, detail="ad_unavailable") from exc
        except AdContractError as exc:
            raise HTTPException(status_code=502, detail="ad_contract_error") from exc

        if snapshot is None:
            raise HTTPException(status_code=404, detail="ad_not_found")
        if snapshot.status == AdContentStatus.ARCHIVED:
            raise HTTPException(status_code=409, detail="ad_archived")
        if snapshot.status != AdContentStatus.PENDING and not payload.force:
            raise HTTPException(status_code=409, detail="ad_not_pending")

        result = await app.state.store.enqueue_task(
            snapshot,
            app.state.prompt_version,
            force=payload.force,
        )
        if result.created:
            app_metrics.tasks_enqueued.inc()
        return JSONResponse(
            status_code=202,
            content={
                "ad_id": snapshot.ad_id,
                "task_id": str(result.task.id),
                "status": result.task.status.value,
                "created": result.created,
            },
        )

    @app.get("/internal/checks/{ad_id}")
    async def get_checks(ad_id: int) -> dict[str, object]:
        checks = await app.state.store.list_checks(ad_id)
        return {
            "ad_id": ad_id,
            "items": [_serialize_check(check) for check in checks],
        }

    return app


def _serialize_check(check: ModerationCheck) -> dict[str, object]:
    # raw_answers и usage намеренно не отдаются по HTTP: доступ к ним ограничен.
    return {
        "check_id": str(check.id),
        "ad_id": check.ad_id,
        "user_id": check.user_id,
        "content_version": check.content_version,
        "content_hash": check.content_hash,
        "prompt_version": check.prompt_version,
        "decision": check.decision.value if check.decision else None,
        "categories": [category.value for category in check.categories],
        "is_fraud": check.is_fraud,
        "reason": check.reason,
        "model": check.model,
        "attempt_id": check.attempt_id,
        "application_status": (
            check.application_status.value if check.application_status else None
        ),
        "applied_at": (
            check.applied_at.isoformat() if check.applied_at is not None else None
        ),
        "error": check.error,
        "created_at": check.created_at.isoformat(),
    }
