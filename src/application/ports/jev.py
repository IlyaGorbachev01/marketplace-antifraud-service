from abc import ABC, abstractmethod
from dataclasses import dataclass

from src.domain.moderation import JevAssessment, JevUsage


class JevClient(ABC):
    @abstractmethod
    async def assess(self, text: str) -> JevAssessment: ...


@dataclass(frozen=True)
class BudgetSnapshot:
    total_requests: int | None
    remaining_requests: int | None
    spent_requests: int
    in_flight_questions: int
    reserve_requests: int


class BudgetGuard(ABC):
    @abstractmethod
    async def before_request(self, questions: int) -> None: ...

    @abstractmethod
    async def after_response(self, questions: int, usage: JevUsage) -> None: ...

    @abstractmethod
    async def after_failed_request(
        self,
        questions: int,
        *,
        possibly_charged: bool,
    ) -> None: ...

    @abstractmethod
    async def snapshot(self) -> BudgetSnapshot: ...
