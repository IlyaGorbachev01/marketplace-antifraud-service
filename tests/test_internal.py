from fastapi.testclient import TestClient

from src.application.exceptions import AdUnavailable
from src.fastapi import create_app
from src.settings import Settings
from tests.conftest import (
    FakeAdGateway,
    FakeAuthGateway,
    FakeModerationStore,
    check_for,
    make_snapshot,
)


def build_app(ad: FakeAdGateway, store: FakeModerationStore | None = None):
    app = create_app(
        Settings(lms_llm_api_key="test-key"),
        store=store or FakeModerationStore(),
        ad_gateway=ad,
        auth_gateway=FakeAuthGateway(),
    )
    return app


def test_enqueue_pending_ad() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    app = build_app(ad, store)

    with TestClient(app) as client:
        response = client.post("/internal/checks", json={"ad_id": 1})

    assert response.status_code == 202
    payload = response.json()
    assert payload["ad_id"] == 1
    assert payload["created"] is True
    assert payload["status"] == "pending"
    assert len(store.tasks) == 1


def test_enqueue_is_idempotent() -> None:
    store = FakeModerationStore()
    ad = FakeAdGateway({1: make_snapshot()})
    app = build_app(ad, store)

    with TestClient(app) as client:
        first = client.post("/internal/checks", json={"ad_id": 1})
        second = client.post("/internal/checks", json={"ad_id": 1})

    assert first.status_code == 202
    assert first.json()["created"] is True
    assert second.status_code == 202
    assert second.json()["created"] is False
    assert len(store.tasks) == 1


def test_enqueue_rejects_active_ad_without_force() -> None:
    ad = FakeAdGateway({1: make_snapshot(status="active")})  # type: ignore[arg-type]
    app = build_app(ad)

    with TestClient(app) as client:
        response = client.post("/internal/checks", json={"ad_id": 1})

    assert response.status_code == 409
    assert response.json()["detail"] == "ad_not_pending"


def test_force_allows_active_recheck() -> None:
    ad = FakeAdGateway({1: make_snapshot(status="active")})  # type: ignore[arg-type]
    app = build_app(ad)

    with TestClient(app) as client:
        response = client.post(
            "/internal/checks",
            json={"ad_id": 1, "force": True},
        )

    assert response.status_code == 202


def test_enqueue_rejects_archived_ad() -> None:
    ad = FakeAdGateway({1: make_snapshot(status="archived")})  # type: ignore[arg-type]
    app = build_app(ad)

    with TestClient(app) as client:
        response = client.post("/internal/checks", json={"ad_id": 1})

    assert response.status_code == 409
    assert response.json()["detail"] == "ad_archived"


def test_enqueue_missing_ad_returns_404() -> None:
    app = build_app(FakeAdGateway({}))

    with TestClient(app) as client:
        response = client.post("/internal/checks", json={"ad_id": 9})

    assert response.status_code == 404


def test_enqueue_returns_503_when_ad_is_unavailable() -> None:
    ad = FakeAdGateway({1: make_snapshot()})
    ad.get_error = AdUnavailable("down")
    app = build_app(ad)

    with TestClient(app) as client:
        response = client.post("/internal/checks", json={"ad_id": 1})

    assert response.status_code == 503


def test_checks_history_hides_raw_answers() -> None:
    store = FakeModerationStore()
    check = check_for()
    store.checks[(1, 1, "hash-1", "v3")] = check
    app = build_app(FakeAdGateway({1: make_snapshot()}), store)

    with TestClient(app) as client:
        response = client.get("/internal/checks/1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["ad_id"] == 1
    item = payload["items"][0]
    assert item["check_id"] == str(check.id)
    assert item["decision"] == "blocked"
    assert item["is_fraud"] is True
    assert "raw_answers" not in item
    assert "usage" not in item
