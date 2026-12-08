from fastapi.testclient import TestClient

from src.fastapi import create_app
from src.settings import Settings


def test_health_is_always_ok() -> None:
    app = create_app(Settings(lms_llm_api_key=""))

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "antifraud"}


def test_ready_requires_jev_key() -> None:
    app = create_app(Settings(lms_llm_api_key=""))

    with TestClient(app) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"


def test_ready_reports_budget_when_configured() -> None:
    app = create_app(
        Settings(
            lms_llm_api_key="test-key",
            llm_budget_total_requests=100,
            llm_budget_reserve_requests=5,
        )
    )

    with TestClient(app) as client:
        response = client.get("/ready")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ready"
    assert payload["jev_configured"] is True
    assert payload["budget"]["total_requests"] == 100
    assert payload["budget"]["remaining_requests"] == 100
    assert payload["budget"]["reserve_requests"] == 5
