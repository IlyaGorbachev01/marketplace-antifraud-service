from fastapi.testclient import TestClient

from src.fastapi import create_app
from src.observability.metrics import (
    Counter,
    Gauge,
    Histogram,
    build_metrics,
    classify_error,
)
from src.settings import Settings
from tests.conftest import (
    FakeAdGateway,
    FakeAuthGateway,
    FakeModerationStore,
    make_snapshot,
)


def test_counter_renders_prometheus_text_format() -> None:
    counter = Counter(
        "test_events_total",
        "Test events.",
        labelnames=("kind",),
    )
    counter.inc(kind="ok")
    counter.inc(2, kind="ok")

    assert counter.render() == [
        "# HELP test_events_total Test events.",
        "# TYPE test_events_total counter",
        'test_events_total{kind="ok"} 3',
    ]


def test_counter_rejects_unknown_labels() -> None:
    counter = Counter("test_total", "Test.", labelnames=("kind",))

    try:
        counter.inc(other="value")
    except ValueError as exc:
        assert "test_total" in str(exc)
    else:  # pragma: no cover - защита от регрессии
        raise AssertionError("unknown label must raise")


def test_gauge_and_histogram_render() -> None:
    gauge = Gauge("test_size", "Size.")
    gauge.set(5)
    gauge.dec()
    histogram = Histogram("test_duration_seconds", "Duration.", buckets=(1, 2))
    histogram.observe(0.5)
    histogram.observe(3)

    gauge_lines = gauge.render()
    histogram_lines = histogram.render()

    assert "test_size 4" in gauge_lines
    assert 'test_duration_seconds_bucket{le="1"} 1' in histogram_lines
    assert 'test_duration_seconds_bucket{le="2"} 1' in histogram_lines
    assert 'test_duration_seconds_bucket{le="+Inf"} 2' in histogram_lines
    assert "test_duration_seconds_count 2" in histogram_lines


def test_classify_error_keeps_label_set_small() -> None:
    assert classify_error("jev_rate_limited: too many") == "jev_rate_limited"
    assert classify_error("ad_unavailable") == "ad_unavailable"
    assert classify_error("") == "unknown"


def test_metrics_endpoint_exposes_queue_and_budget() -> None:
    metrics = build_metrics()
    store = FakeModerationStore()
    store.budget_total = 100
    store.budget_remaining = 42
    store.budget_spent = 58
    app = create_app(
        Settings(lms_llm_api_key="test-key"),
        store=store,
        ad_gateway=FakeAdGateway({1: make_snapshot()}),
        auth_gateway=FakeAuthGateway(),
        metrics=metrics,
    )

    with TestClient(app) as client:
        response = client.post("/internal/checks", json={"ad_id": 1})
        assert response.status_code == 202
        scrape = client.get("/metrics")

    assert scrape.status_code == 200
    assert scrape.headers["content-type"].startswith("text/plain")
    body = scrape.text
    assert "antifraud_tasks_enqueued_total 1" in body
    assert 'antifraud_queue_tasks{status="pending"} 1' in body
    assert "antifraud_queue_oldest_pending_seconds" in body
    assert "antifraud_jev_budget_remaining_requests 42" in body
    assert "antifraud_jev_budget_spent_requests 58" in body
    assert "# TYPE antifraud_moderation_duration_seconds histogram" in body
