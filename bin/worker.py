import asyncio
import logging
import os
import signal
import socket

import httpx

from src.application.services.budget import StoreBudgetGuard
from src.application.services.enforcement import EnforcementConfig, EnforcementService
from src.application.services.worker import ModerationWorker, WorkerConfig
from src.domain.decisions import ModerationPolicy
from src.infrastructure.http.ad_client import HttpAdGateway
from src.infrastructure.http.auth_client import HttpAuthGateway
from src.infrastructure.jev.client import HttpJevClient, JevHttpConfig
from src.infrastructure.jev.prompts import PROMPT_VERSION
from src.infrastructure.persistence.database import (
    create_engine,
    create_session_factory,
)
from src.infrastructure.persistence.store import SQLAlchemyModerationStore
from src.observability.metrics import metrics
from src.observability.server import start_metrics_server
from src.settings import Settings


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


async def main() -> None:
    configure_logging()
    settings = Settings()
    start_metrics_server(
        metrics,
        settings.metrics_port,
        enabled=settings.metrics_enabled,
    )
    engine = create_engine(settings)
    http_client = httpx.AsyncClient()
    store = SQLAlchemyModerationStore(create_session_factory(engine))
    budget = StoreBudgetGuard(
        store,
        reserve_requests=settings.llm_budget_reserve_requests,
    )
    jev = HttpJevClient(
        http_client,
        JevHttpConfig(
            endpoint=settings.lms_llm_endpoint,
            api_key=settings.lms_llm_api_key,
            timeout_seconds=settings.llm_timeout_seconds,
            max_attempts=settings.llm_max_attempts,
            backoff_base_seconds=settings.llm_backoff_base_seconds,
            backoff_max_seconds=settings.llm_backoff_max_seconds,
            max_retry_after_inline_seconds=(
                settings.llm_max_retry_after_inline_seconds
            ),
        ),
        budget,
    )
    ad = HttpAdGateway(
        http_client,
        settings.ad_service_url,
        timeout_seconds=settings.http_timeout_seconds,
    )
    auth = HttpAuthGateway(
        http_client,
        settings.auth_service_url,
        timeout_seconds=settings.http_timeout_seconds,
    )
    enforcement = EnforcementService(
        store,
        auth,
        ad,
        EnforcementConfig(
            fraud_sanction_threshold=settings.fraud_sanction_threshold,
            fraud_sanction_window_days=settings.fraud_sanction_window_days,
            fraud_sanction_rule=settings.fraud_sanction_rule,
            max_attempts=settings.enforcement_max_attempts,
        ),
    )
    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    worker = ModerationWorker(
        store,
        jev,
        ad,
        enforcement,
        ModerationPolicy(
            block_threshold=settings.moderation_block_threshold,
            approve_threshold=settings.moderation_approve_threshold,
        ),
        WorkerConfig(
            worker_id=worker_id,
            lease_seconds=settings.worker_lease_seconds,
            max_attempts=settings.worker_max_attempts,
            retry_base_seconds=settings.worker_retry_base_seconds,
            retry_max_seconds=settings.worker_retry_max_seconds,
            poll_seconds=settings.worker_poll_seconds,
            sweeper_interval_seconds=settings.worker_sweeper_interval_seconds,
            enforcement_interval_seconds=(settings.worker_enforcement_interval_seconds),
            global_block_retry_seconds=settings.worker_global_block_retry_seconds,
        ),
    )
    logging.getLogger(__name__).info(
        "antifraud worker started prompt_version=%s worker_id=%s",
        PROMPT_VERSION,
        worker_id,
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signame in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signame, stop.set)
        except (NotImplementedError, RuntimeError):
            pass

    try:
        await worker.run(stop)
    finally:
        await http_client.aclose()
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
