import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from src.application.exceptions import AdServiceError, AuthServiceError
from src.application.ports.moderation import AdGateway, AuthGateway, ModerationStore
from src.domain.entities import (
    AccountEnforcement,
    EnforcementStatus,
    ModerationCheck,
)
from src.observability.metrics import AntifraudMetrics
from src.observability.metrics import metrics as default_metrics

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EnforcementConfig:
    fraud_sanction_threshold: int = 3
    fraud_sanction_window_days: int = 7
    fraud_sanction_rule: str = "fraud_ads_7d_3"
    max_attempts: int = 10

    def __post_init__(self) -> None:
        if self.fraud_sanction_threshold < 1:
            raise ValueError("fraud_sanction_threshold must be positive")
        if self.fraud_sanction_window_days < 1:
            raise ValueError("fraud_sanction_window_days must be positive")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be positive")


class EnforcementService:
    """Учёт повторных fraud-нарушений и идемпотентная санкция аккаунта."""

    def __init__(
        self,
        store: ModerationStore,
        auth: AuthGateway,
        ad: AdGateway,
        config: EnforcementConfig | None = None,
        metrics: AntifraudMetrics | None = None,
    ) -> None:
        self._store = store
        self._auth = auth
        self._ad = ad
        self._config = config or EnforcementConfig()
        self._metrics = metrics or default_metrics

    async def after_blocked_fraud(self, check: ModerationCheck) -> None:
        if not check.is_fraud:
            return
        since = datetime.now(UTC) - timedelta(
            days=self._config.fraud_sanction_window_days
        )
        count = await self._store.count_fraud_ads(
            check.user_id,
            ad_created_since=since,
        )
        logger.info(
            "fraud counter user_id=%s ad_id=%s count=%s threshold=%s",
            check.user_id,
            check.ad_id,
            count,
            self._config.fraud_sanction_threshold,
        )
        if count < self._config.fraud_sanction_threshold:
            return
        enforcement = await self._store.ensure_enforcement(
            check.user_id,
            self._config.fraud_sanction_rule,
        )
        await self.process(enforcement)

    async def process_pending_once(self, *, limit: int = 10) -> int:
        enforcements = await self._store.list_pending_enforcements(limit=limit)
        processed = 0
        for enforcement in enforcements:
            if await self.process(enforcement):
                processed += 1
        return processed

    async def process(self, enforcement: AccountEnforcement) -> bool:
        if enforcement.status == EnforcementStatus.DONE:
            # Санкция уже применена (например, повторная fraud-проверка того же
            # пользователя): Auth и Ad повторно не вызываются.
            return True
        # Auth и Ad должны поддерживать идемпотентный повтор: если предыдущая
        # попытка остановилась между шагами, оба вызова безопасны.
        try:
            await self._auth.delete_account(enforcement.user_id)
            await self._ad.archive_user_ads(enforcement.user_id)
        except (AuthServiceError, AdServiceError) as exc:
            failed = enforcement.attempts + 1 >= self._config.max_attempts
            logger.warning(
                "enforcement failed user_id=%s rule=%s attempts=%s failed=%s: %s",
                enforcement.user_id,
                enforcement.rule,
                enforcement.attempts + 1,
                failed,
                exc,
            )
            await self._store.mark_enforcement_failed(
                enforcement.id,
                error=f"{type(exc).__name__}: {exc}",
                failed=failed,
            )
            self._metrics.enforcements.inc(outcome="failed")
            return False
        except Exception as exc:  # noqa: BLE001 - санкция не должна теряться
            failed = enforcement.attempts + 1 >= self._config.max_attempts
            logger.exception(
                "unexpected enforcement failure user_id=%s rule=%s",
                enforcement.user_id,
                enforcement.rule,
            )
            await self._store.mark_enforcement_failed(
                enforcement.id,
                error=f"{type(exc).__name__}: {exc}",
                failed=failed,
            )
            self._metrics.enforcements.inc(outcome="failed")
            return False

        await self._store.mark_enforcement_done(enforcement.id)
        self._metrics.enforcements.inc(outcome="done")
        logger.warning(
            "account enforced user_id=%s rule=%s",
            enforcement.user_id,
            enforcement.rule,
        )
        return True
