from fastapi.testclient import TestClient

from src.fastapi import create_app
from src.settings import Settings
from tests.conftest import FakeAdGateway, FakeAuthGateway, FakeModerationStore


def build_app(settings: Settings, store: FakeModerationStore | None = None):
    return create_app(
        settings,
        store=store or FakeModerationStore(),
        ad_gateway=FakeAdGateway(),
        auth_gateway=FakeAuthGateway(),
    )


def test_health_is_always_ok() -> None:
    app = build_app(Settings(lms_llm_api_key=""))

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "antifraud"}


def test_ready_requires_jev_key() -> None:
    app = build_app(Settings(lms_llm_api_key=""))

    with TestClient(app) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"


def test_ready_reports_database_and_budget() -> None:
    store = FakeModerationStore()
    store.budget_total = 100
    store.budget_remaining = 100
    app = build_app(
        Settings(
            lms_llm_api_key="test-key",
            llm_budget_reserve_requests=5,
        ),
        store,
    )

    with TestClient(app) as client:
        response = client.get("/ready")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ready"
    assert payload["jev_configured"] is True
    assert payload["database"] == "ok"
    assert payload["budget"]["total_requests"] == 100
    assert payload["budget"]["remaining_requests"] == 100
    assert payload["budget"]["reserve_requests"] == 5


def test_ready_fails_when_database_is_unavailable() -> None:
    store = FakeModerationStore()
    store.ping_error = RuntimeError("db down")
    app = build_app(Settings(lms_llm_api_key="test-key"), store)

    with TestClient(app) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["reason"] == "database is unavailable"
