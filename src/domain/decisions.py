from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from typing import Mapping

from src.domain.moderation import ViolationCategory


class ModerationDecision(StrEnum):
    APPROVED = "approved"
    BLOCKED = "blocked"
    UNCERTAIN = "uncertain"


# Порядок из antifraud-status-rules.md, раздел 4.3. Он же используется для
# массива categories и для текста причины.
REASON_CATEGORY_ORDER: tuple[ViolationCategory, ...] = (
    ViolationCategory.THREATS,
    ViolationCategory.VIOLENCE,
    ViolationCategory.FRAUD,
    ViolationCategory.SPAM,
    ViolationCategory.UNWANTED_ADS,
)

CATEGORY_LABELS: dict[ViolationCategory, str] = {
    ViolationCategory.THREATS: "угрозы",
    ViolationCategory.VIOLENCE: "призывы к насилию",
    ViolationCategory.FRAUD: "мошенничество",
    ViolationCategory.SPAM: "спам",
    ViolationCategory.UNWANTED_ADS: "нежелательная реклама",
}


@dataclass(frozen=True)
class ModerationOutcome:
    decision: ModerationDecision
    categories: tuple[ViolationCategory, ...]
    is_fraud: bool
    reason: str | None


@dataclass(frozen=True)
class ModerationPolicy:
    """Трёхзонная политика из результатов экспериментов Jev v3."""

    block_threshold: float = 0.5
    approve_threshold: float = 0.2

    def __post_init__(self) -> None:
        if not isfinite(self.block_threshold) or not isfinite(self.approve_threshold):
            raise ValueError("thresholds must be finite")
        if not 0.0 <= self.approve_threshold < self.block_threshold <= 1.0:
            raise ValueError("expected 0 <= approve_threshold < block_threshold <= 1")

    def evaluate(self, scores: Mapping[ViolationCategory, float]) -> ModerationOutcome:
        missing = [
            category for category in REASON_CATEGORY_ORDER if category not in scores
        ]
        if missing:
            raise ValueError(
                "missing scores for categories: "
                + ", ".join(category.value for category in missing)
            )
        for category, value in scores.items():
            if not isfinite(value) or not 0.0 <= value <= 1.0:
                raise ValueError(f"score for {category.value} must be between 0 and 1")

        blocked = tuple(
            category
            for category in REASON_CATEGORY_ORDER
            if scores[category] >= self.block_threshold
        )
        if blocked:
            return ModerationOutcome(
                decision=ModerationDecision.BLOCKED,
                categories=blocked,
                is_fraud=ViolationCategory.FRAUD in blocked,
                reason=self.block_reason(blocked),
            )

        if all(
            scores[category] < self.approve_threshold
            for category in REASON_CATEGORY_ORDER
        ):
            return ModerationOutcome(
                decision=ModerationDecision.APPROVED,
                categories=(),
                is_fraud=False,
                reason=None,
            )

        return ModerationOutcome(
            decision=ModerationDecision.UNCERTAIN,
            categories=(),
            is_fraud=False,
            reason=None,
        )

    @staticmethod
    def block_reason(categories: tuple[ViolationCategory, ...]) -> str:
        labels = [
            CATEGORY_LABELS[category]
            for category in REASON_CATEGORY_ORDER
            if category in categories
        ]
        if not labels:
            raise ValueError("blocked decision requires at least one category")
        return "Объявление заблокировано: " + ", ".join(labels) + "."
