import asyncio

from src.application.exceptions import JevBudgetExhausted
from src.application.ports.jev import BudgetGuard, BudgetSnapshot
from src.domain.moderation import JevUsage


class InMemoryBudgetGuard(BudgetGuard):
    """Локальный guard на один процесс.

    Глобальный бюджет шлюза учитывается по `remaining_requests` из ответа Jev.
    При нескольких worker-процессах нужен общий счётчик в БД; это будет добавлено
    вместе с очередью задач.
    """

    def __init__(
        self,
        total_requests: int | None = None,
        reserve_requests: int = 20,
    ) -> None:
        if total_requests is not None and total_requests < 0:
            raise ValueError("total_requests must be non-negative")
        if reserve_requests < 0:
            raise ValueError("reserve_requests must be non-negative")
        self._total = total_requests
        self._remaining = total_requests
        self._reserve = reserve_requests
        self._spent = 0
        self._in_flight_questions = 0
        self._lock = asyncio.Lock()

    async def before_request(self, questions: int) -> None:
        if questions <= 0:
            raise ValueError("questions must be positive")
        async with self._lock:
            if self._remaining is not None:
                available = self._remaining - self._in_flight_questions
                if available - questions < self._reserve:
                    raise JevBudgetExhausted(
                        "Jev budget is exhausted; leaving reserve untouched"
                    )
            self._in_flight_questions += questions

    async def after_response(self, questions: int, usage: JevUsage) -> None:
        async with self._lock:
            self._in_flight_questions = max(0, self._in_flight_questions - questions)
            self._spent += usage.requests_charged
            if usage.remaining_requests is not None:
                self._remaining = usage.remaining_requests
            elif self._remaining is not None:
                self._remaining = max(0, self._remaining - usage.requests_charged)

    async def after_failed_request(
        self,
        questions: int,
        *,
        possibly_charged: bool,
    ) -> None:
        async with self._lock:
            self._in_flight_questions = max(0, self._in_flight_questions - questions)
            if not possibly_charged:
                return
            self._spent += questions
            if self._remaining is not None:
                self._remaining = max(0, self._remaining - questions)

    async def snapshot(self) -> BudgetSnapshot:
        async with self._lock:
            return BudgetSnapshot(
                total_requests=self._total,
                remaining_requests=self._remaining,
                spent_requests=self._spent,
                in_flight_questions=self._in_flight_questions,
                reserve_requests=self._reserve,
            )
