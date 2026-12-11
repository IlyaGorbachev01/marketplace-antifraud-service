import json
import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from src.application.ports.moderation import AdGateway, ModerationStore
from src.domain.entities import AdContentStatus
from src.observability.metrics import AntifraudMetrics
from src.observability.metrics import metrics as default_metrics

logger = logging.getLogger(__name__)

MODERATION_EVENTS = frozenset({"ad.created", "ad.updated"})


class ConsumerOutcome(StrEnum):
    QUEUED = "queued"
    EXISTING = "existing"
    IGNORED = "ignored"


@dataclass(frozen=True)
class ConsumerResult:
    outcome: ConsumerOutcome
    ad_id: int | None = None
    reason: str | None = None
    event: str | None = None


class ModerationEventConsumer:
    """Создаёт задачи модерации по событиям Ad."""

    def __init__(
        self,
        store: ModerationStore,
        ad: AdGateway,
        prompt_version: str,
        metrics: AntifraudMetrics | None = None,
    ) -> None:
        self._store = store
        self._ad = ad
        self._prompt_version = prompt_version
        self._metrics = metrics or default_metrics

    async def handle_message(self, raw: bytes) -> ConsumerResult:
        envelope = self._parse(raw)
        if envelope is None:
            return ConsumerResult(ConsumerOutcome.IGNORED, reason="invalid_message")

        event, payload = envelope
        if event not in MODERATION_EVENTS:
            return ConsumerResult(
                ConsumerOutcome.IGNORED,
                reason=f"event_not_consumed:{event}",
                event=event,
            )

        ad_id = payload.get("ad_id")
        if isinstance(ad_id, bool) or not isinstance(ad_id, int):
            return ConsumerResult(
                ConsumerOutcome.IGNORED,
                reason="invalid_ad_id",
                event=event,
            )

        snapshot = await self._ad.get_snapshot(ad_id)
        if snapshot is None:
            return ConsumerResult(
                ConsumerOutcome.IGNORED,
                ad_id=ad_id,
                reason="ad_not_found",
                event=event,
            )
        if snapshot.status not in (
            AdContentStatus.PENDING,
            AdContentStatus.ACTIVE,
        ):
            return ConsumerResult(
                ConsumerOutcome.IGNORED,
                ad_id=ad_id,
                reason=f"unsupported_status:{snapshot.status.value}",
                event=event,
            )

        event_version = payload.get("content_version")
        event_hash = payload.get("content_hash")
        if (
            isinstance(event_version, int)
            and not isinstance(event_version, bool)
            and event_version != snapshot.content_version
        ) or (isinstance(event_hash, str) and event_hash != snapshot.content_hash):
            logger.info(
                "event content differs from snapshot; queuing current version "
                "ad_id=%s event_version=%s snapshot_version=%s",
                ad_id,
                event_version,
                snapshot.content_version,
            )

        result = await self._store.enqueue_task(
            snapshot,
            self._prompt_version,
        )
        if result.created:
            self._metrics.tasks_enqueued.inc()
        logger.info(
            "moderation task %s ad_id=%s version=%s",
            "created" if result.created else "exists",
            snapshot.ad_id,
            snapshot.content_version,
        )
        return ConsumerResult(
            ConsumerOutcome.QUEUED if result.created else ConsumerOutcome.EXISTING,
            ad_id=snapshot.ad_id,
            event=event,
        )

    @staticmethod
    def _parse(raw: bytes) -> tuple[str, dict[str, Any]] | None:
        try:
            data = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        event = data.get("event")
        payload = data.get("payload")
        if not isinstance(event, str) or not isinstance(payload, dict):
            return None
        return event, payload
