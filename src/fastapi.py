from contextlib import asynccontextmanager
from typing import AsyncIterator

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from src.application.ports.jev import BudgetGuard
from src.infrastructure.jev.budget import InMemoryBudgetGuard
from src.infrastructure.jev.client import HttpJevClient, JevHttpConfig
from src.settings import Settings


def create_app(settings: Settings | None = None) -> FastAPI:
    app_settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        http_client = httpx.AsyncClient()
        budget: BudgetGuard = InMemoryBudgetGuard(
            total_requests=app_settings.llm_budget_total_requests,
            reserve_requests=app_settings.llm_budget_reserve_requests,
        )
        app.state.jev_client = HttpJevClient(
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
        app.state.budget = budget
        yield
        await http_client.aclose()

    app = FastAPI(title="Antifraud Service", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "antifraud"}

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
        budget = await app.state.budget.snapshot()
        return JSONResponse(
            content={
                "status": "ready",
                "jev_configured": True,
                "budget": {
                    "total_requests": budget.total_requests,
                    "remaining_requests": budget.remaining_requests,
                    "spent_requests": budget.spent_requests,
                    "reserve_requests": budget.reserve_requests,
                },
            }
        )

    return app
