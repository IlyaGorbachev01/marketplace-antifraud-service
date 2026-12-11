import asyncio
import logging
import signal

import httpx

from src.application.services.consumer import ModerationEventConsumer
from src.infrastructure.http.ad_client import HttpAdGateway
from src.infrastructure.jev.prompts import PROMPT_VERSION
from src.infrastructure.messaging.kafka_consumer import KafkaModerationConsumer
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
    ad = HttpAdGateway(
        http_client,
        settings.ad_service_url,
        timeout_seconds=settings.http_timeout_seconds,
    )
    handler = ModerationEventConsumer(store, ad, PROMPT_VERSION)
    consumer = KafkaModerationConsumer(
        handler,
        bootstrap_servers=settings.kafka_servers,
        topic=settings.kafka_topic_ads,
        group_id=settings.kafka_consumer_group,
        retry_base_seconds=settings.consumer_retry_base_seconds,
        retry_max_seconds=settings.consumer_retry_max_seconds,
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signame in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signame, stop.set)
        except (NotImplementedError, RuntimeError):
            pass

    try:
        await consumer.run(stop)
    finally:
        await http_client.aclose()
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
