import pytest

from src.domain.decisions import ModerationDecision, ModerationPolicy
from src.domain.moderation import ViolationCategory

POLICY = ModerationPolicy()


def scores(**overrides: float) -> dict[ViolationCategory, float]:
    values = {category: 0.01 for category in ViolationCategory}
    values.update({ViolationCategory(key): value for key, value in overrides.items()})
    return values


def test_all_low_scores_are_approved() -> None:
    outcome = POLICY.evaluate(scores(fraud=0.19, spam=0.1))

    assert outcome.decision == ModerationDecision.APPROVED
    assert outcome.categories == ()
    assert outcome.reason is None
    assert outcome.is_fraud is False


def test_any_score_at_threshold_blocks() -> None:
    outcome = POLICY.evaluate(scores(fraud=0.5))

    assert outcome.decision == ModerationDecision.BLOCKED
    assert outcome.categories == (ViolationCategory.FRAUD,)
    assert outcome.is_fraud is True
    assert outcome.reason == "Объявление заблокировано: мошенничество."


def test_uncertain_zone_does_not_approve_or_block() -> None:
    outcome = POLICY.evaluate(scores(fraud=0.2, spam=0.49))

    assert outcome.decision == ModerationDecision.UNCERTAIN
    assert outcome.categories == ()
    assert outcome.reason is None


def test_categories_and_reason_use_fixed_order() -> None:
    outcome = POLICY.evaluate(
        scores(
            unwanted_ads=0.9,
            spam=0.8,
            fraud=0.7,
            violence=0.6,
            threats=0.55,
        )
    )

    assert [category.value for category in outcome.categories] == [
        "threats",
        "violence",
        "fraud",
        "spam",
        "unwanted_ads",
    ]
    assert outcome.reason == (
        "Объявление заблокировано: угрозы, призывы к насилию, "
        "мошенничество, спам, нежелательная реклама."
    )


def test_non_fraud_block_does_not_set_fraud_flag() -> None:
    outcome = POLICY.evaluate(scores(spam=0.9))

    assert outcome.decision == ModerationDecision.BLOCKED
    assert outcome.is_fraud is False


def test_missing_category_is_rejected() -> None:
    values = scores()
    del values[ViolationCategory.VIOLENCE]

    with pytest.raises(ValueError, match="missing scores"):
        POLICY.evaluate(values)


def test_out_of_range_score_is_rejected() -> None:
    with pytest.raises(ValueError, match="between 0 and 1"):
        POLICY.evaluate(scores(fraud=1.1))


def test_invalid_thresholds_are_rejected() -> None:
    with pytest.raises(ValueError):
        ModerationPolicy(block_threshold=0.2, approve_threshold=0.5)
    with pytest.raises(ValueError):
        ModerationPolicy(block_threshold=1.5)
