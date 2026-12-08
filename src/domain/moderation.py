from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class ViolationCategory(StrEnum):
    FRAUD = "fraud"
    SPAM = "spam"
    UNWANTED_ADS = "unwanted_ads"
    THREATS = "threats"
    VIOLENCE = "violence"


CATEGORY_ORDER: tuple[ViolationCategory, ...] = (
    ViolationCategory.FRAUD,
    ViolationCategory.SPAM,
    ViolationCategory.UNWANTED_ADS,
    ViolationCategory.THREATS,
    ViolationCategory.VIOLENCE,
)


@dataclass(frozen=True)
class JevUsage:
    input_tokens: int
    output_tokens: int
    requests_charged: int
    remaining_requests: int | None


@dataclass(frozen=True)
class JevAssessment:
    model: str | None
    scores: dict[ViolationCategory, float]
    usage: JevUsage
    attempt_id: str
    raw_answers: dict[str, Any]
