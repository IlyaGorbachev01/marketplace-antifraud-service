from src.application.exceptions import JevBudgetExhausted
from src.application.ports.jev import BudgetGuard, BudgetSnapshot
from src.application.ports.moderation import ModerationStore
from src.domain.moderation import JevUsage


class StoreBudgetGuard(BudgetGuard):
    """Budget guard с общим состоянием в БД.

    Перед запросом вопросы резервируются в `jev_budget`. Если процесс упадёт,
    резерв не вернётся сам, поэтому расход не будет занижен. Это осознанно
    консервативное поведение.
    """

    def __init__(
        self,
        store: ModerationStore,
        *,
        reserve_requests: int = 20,
    ) -> None:
        if reserve_requests < 0:
            raise ValueError("reserve_requests must be non-negative")
        self._store = store
        self._reserve = reserve_requests

    async def before_request(self, questions: int) -> None:
        if questions <= 0:
            raise ValueError("questions must be positive")
        allowed = await self._store.budget_reserve(questions, self._reserve)
        if not allowed:
            raise JevBudgetExhausted(
                "Jev budget is exhausted; leaving reserve untouched"
            )

    async def after_response(self, questions: int, usage: JevUsage) -> None:
        await self._store.budget_settle(questions, usage)

    async def after_failed_request(
        self,
        questions: int,
        *,
        possibly_charged: bool,
    ) -> None:
        if possibly_charged:
            await self._store.budget_charge_possibly_charged(questions)
        else:
            await self._store.budget_refund(questions)

    async def snapshot(self) -> BudgetSnapshot:
        snapshot = await self._store.budget_snapshot()
        return BudgetSnapshot(
            total_requests=snapshot.total_requests,
            remaining_requests=snapshot.remaining_requests,
            spent_requests=snapshot.spent_requests,
            in_flight_questions=snapshot.in_flight_questions,
            reserve_requests=self._reserve,
        )
