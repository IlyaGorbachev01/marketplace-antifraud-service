from src.domain.moderation import CATEGORY_ORDER
from src.infrastructure.jev.prompts import PROMPT_VERSION, QUESTIONS


def test_prompt_version_is_final_v3() -> None:
    assert PROMPT_VERSION == "v3"


def test_all_categories_have_one_noul_question() -> None:
    assert set(QUESTIONS) == {category.value for category in CATEGORY_ORDER}

    for category in CATEGORY_ORDER:
        question = QUESTIONS[category.value]
        assert question["type"] == "noul"
        assert question["instructions"].strip()


def test_v3_keeps_non_refundable_prepayment_rule() -> None:
    instructions = QUESTIONS["fraud"]["instructions"]
    assert "невозвратную предоплату" in instructions
    assert "безопасной сделки" in instructions
