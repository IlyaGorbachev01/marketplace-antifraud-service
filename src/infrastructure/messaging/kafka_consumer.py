import asyncio
import logging

from aiokafka import AIOKafkaConsumer, TopicPartition

from src.application.services.consumer import ModerationEventConsumer
from src.observability.metrics import AntifraudMetrics
from src.observability.metrics import metrics as default_metrics

logger = logging.getLogger(__name__)


class KafkaModerationConsumer:
    def __init__(
        self,
        handler: ModerationEventConsumer,
        *,
        bootstrap_servers: str,
        topic: str,
        group_id: str,
        retry_base_seconds: float = 1.0,
        retry_max_seconds: float = 30.0,
        metrics: AntifraudMetrics | None = None,
    ) -> None:
        self._handler = handler
        self._bootstrap_servers = bootstrap_servers
        self._topic = topic
        self._group_id = group_id
        self._retry_base_seconds = retry_base_seconds
        self._retry_max_seconds = retry_max_seconds
        self._metrics = metrics or default_metrics

    async def run(self, stop: asyncio.Event) -> None:
        consumer = AIOKafkaConsumer(
            self._topic,
            bootstrap_servers=self._bootstrap_servers,
            group_id=self._group_id,
            enable_auto_commit=False,
            auto_offset_reset="earliest",
        )
        await consumer.start()
        logger.info(
            "antifraud consumer started topic=%s group=%s",
            self._topic,
            self._group_id,
        )
        try:
            while not stop.is_set():
                try:
                    batches = await consumer.getmany(timeout_ms=1000)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - брокер может перезапускаться
                    self._metrics.kafka_errors.inc(stage="poll")
                    logger.warning("kafka consumer poll failed: %s", exc)
                    await self._sleep(stop, self._retry_base_seconds)
                    continue
                for partition, messages in batches.items():
                    for message in messages:
                        if stop.is_set():
                            break
                        handled = await self._process_with_retry(
                            message.value,
                            stop,
                            ad_id=message.key,
                        )
                        # Коммитим только реально обработанное событие. Если
                        # остановка пришла во время ретраев или уже после них,
                        # offset не двигаем: сообщение перечитается при старте.
                        if not handled or stop.is_set():
                            break
                        try:
                            await consumer.commit(
                                {
                                    TopicPartition(
                                        partition.topic, partition.partition
                                    ): message.offset + 1
                                }
                            )
                        except Exception as exc:  # noqa: BLE001
                            self._metrics.kafka_errors.inc(stage="commit")
                            logger.warning(
                                "kafka offset commit failed; event will be "
                                "redelivered later: %s",
                                exc,
                            )
        finally:
            await consumer.stop()
            logger.info("antifraud consumer stopped")

    async def _process_with_retry(
        self,
        raw: bytes,
        stop: asyncio.Event,
        *,
        ad_id: bytes | None,
    ) -> bool:
        """Обрабатывает событие с ретраями.

        Возвращает ``True``, только если событие действительно обработано.
        ``False`` означает, что пришла остановка и offset коммитить нельзя.
        """
        delay = self._retry_base_seconds
        while not stop.is_set():
            try:
                result = await self._handler.handle_message(raw)
            except Exception as exc:  # noqa: BLE001 - событие нельзя терять
                self._metrics.kafka_errors.inc(stage="handle")
                self._metrics.kafka_retries.inc()
                logger.warning(
                    "kafka moderation event failed; will retry key=%s delay=%s: %s",
                    ad_id.decode("utf-8", "replace") if ad_id else None,
                    delay,
                    exc,
                )
                await self._sleep(stop, delay)
                delay = min(delay * 2, self._retry_max_seconds)
                continue
            self._metrics.kafka_events.inc(
                event=result.event or "unknown",
                outcome=result.outcome.value,
            )
            logger.info(
                "kafka moderation event handled outcome=%s ad_id=%s reason=%s",
                result.outcome.value,
                result.ad_id,
                result.reason,
            )
            return True
        return False

    @staticmethod
    async def _sleep(stop: asyncio.Event, delay: float) -> None:
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except TimeoutError:
            pass
