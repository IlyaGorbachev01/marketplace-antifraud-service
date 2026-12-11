"""Prometheus-совместимое экспонирование метрик antifraud-сервиса.

Модуль намеренно не зависит от сторонних библиотек: он форматирует
text exposition format 0.0.4, который читает Prometheus и совместимые агенты.
"""

from collections import defaultdict
from dataclasses import dataclass
from threading import Lock
from typing import Iterable, Sequence

MetricLabels = Sequence[tuple[str, str]]


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_labels(labels: MetricLabels) -> str:
    if not labels:
        return ""
    parts = [f'{name}="{_escape_label_value(str(value))}"' for name, value in labels]
    return "{" + ",".join(parts) + "}"


def _format_value(value: float) -> str:
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return repr(number)


class Counter:
    """Монотонный счётчик с необязательными метками."""

    kind = "counter"

    def __init__(
        self,
        name: str,
        help_text: str,
        labelnames: Sequence[str] = (),
    ) -> None:
        self.name = name
        self.help = help_text
        self.labelnames = tuple(labelnames)
        self._values: dict[tuple[str, ...], float] = defaultdict(float)
        self._lock = Lock()

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        key = self._label_key(labels)
        with self._lock:
            self._values[key] += amount

    def value(self, **labels: str) -> float:
        return self._values.get(self._label_key(labels), 0.0)

    def render(self) -> list[str]:
        header = [
            f"# HELP {self.name} {self.help}",
            f"# TYPE {self.name} {self.kind}",
        ]
        with self._lock:
            items = sorted(self._values.items())
        lines = [
            f"{self.name}{self._labels(key)} {_format_value(value)}"
            for key, value in items
        ]
        return header + lines

    def _label_key(self, labels: dict[str, str]) -> tuple[str, ...]:
        unknown = set(labels) - set(self.labelnames)
        missing = set(self.labelnames) - set(labels)
        if unknown or missing:
            raise ValueError(
                f"{self.name}: unexpected={sorted(unknown)} missing={sorted(missing)}"
            )
        return tuple(str(labels[name]) for name in self.labelnames)

    def _labels(self, key: tuple[str, ...]) -> str:
        return _format_labels(list(zip(self.labelnames, key, strict=True)))


class Gauge(Counter):
    """Значение, которое может расти и уменьшаться."""

    kind = "gauge"

    def set(self, value: float, **labels: str) -> None:
        key = self._label_key(labels)
        with self._lock:
            self._values[key] = value

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        super().inc(amount, **labels)

    def dec(self, amount: float = 1.0, **labels: str) -> None:
        super().inc(-amount, **labels)


class Histogram:
    """Гистограмма наблюдений с фиксированными buckets."""

    kind = "histogram"

    def __init__(
        self,
        name: str,
        help_text: str,
        buckets: Sequence[float] = (
            0.1,
            0.25,
            0.5,
            1.0,
            2.5,
            5.0,
            10.0,
            30.0,
            60.0,
            120.0,
        ),
    ) -> None:
        self.name = name
        self.help = help_text
        self.buckets = tuple(sorted(buckets))
        self._counts: dict[tuple[float, ...], list[int]] = defaultdict(
            lambda: [0] * (len(self.buckets) + 1)
        )
        self._sums: dict[tuple[float, ...], float] = defaultdict(float)
        self._totals: dict[tuple[float, ...], int] = defaultdict(int)
        self._lock = Lock()

    def observe(self, value: float) -> None:
        key: tuple[float, ...] = ()
        with self._lock:
            counts = self._counts[key]
            for index, boundary in enumerate(self.buckets):
                if value <= boundary:
                    counts[index] += 1
            counts[-1] += 1
            self._sums[key] += value
            self._totals[key] += 1

    def render(self) -> list[str]:
        header = [
            f"# HELP {self.name} {self.help}",
            f"# TYPE {self.name} {self.kind}",
        ]
        lines: list[str] = []
        with self._lock:
            keys = sorted(self._counts)
            snapshots = {
                key: (list(self._counts[key]), self._sums[key], self._totals[key])
                for key in keys
            }
        for key in keys:
            counts, total_sum, total = snapshots[key]
            for boundary, count in zip(self.buckets, counts, strict=False):
                labels = _format_labels([("le", _format_value(boundary))])
                lines.append(f"{self.name}_bucket{labels} {count}")
            lines.append(f'{self.name}_bucket{{le="+Inf"}} {counts[-1]}')
            lines.append(f"{self.name}_sum {_format_value(total_sum)}")
            lines.append(f"{self.name}_count {total}")
        return header + lines


class Registry:
    """Набор метрик и его сериализация в Prometheus text format."""

    def __init__(self) -> None:
        self._metrics: list[Counter | Gauge | Histogram] = []

    def register(self, metric: Counter | Gauge | Histogram) -> None:
        self._metrics.append(metric)

    def render(self) -> str:
        lines: list[str] = []
        for metric in self._metrics:
            lines.extend(metric.render())
        return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class AntifraudMetrics:
    registry: Registry
    tasks_enqueued: Counter
    queue_tasks: Gauge
    oldest_pending_seconds: Gauge
    moderation_duration: Histogram
    jev_errors: Counter
    jev_budget_remaining: Gauge
    jev_budget_spent: Gauge
    task_retries: Counter
    decisions: Counter
    blocked_ads: Counter
    stale_results: Counter
    expired_leases: Counter
    enforcements: Counter
    kafka_events: Counter
    kafka_errors: Counter
    kafka_retries: Counter

    def update_queue(
        self,
        counts: dict[str, int],
        *,
        oldest_pending_seconds: float | None,
    ) -> None:
        for status, count in counts.items():
            self.queue_tasks.set(count, status=status)
        if oldest_pending_seconds is None:
            self.oldest_pending_seconds.set(0)
        else:
            self.oldest_pending_seconds.set(max(0.0, oldest_pending_seconds))

    def update_budget(self, *, remaining: int | None, spent: int) -> None:
        if remaining is not None:
            self.jev_budget_remaining.set(remaining)
        self.jev_budget_spent.set(spent)


def build_metrics() -> AntifraudMetrics:
    registry = Registry()
    metrics = AntifraudMetrics(
        registry=registry,
        tasks_enqueued=Counter(
            "antifraud_tasks_enqueued_total",
            "Количество поставленных в очередь задач модерации.",
        ),
        queue_tasks=Gauge(
            "antifraud_queue_tasks",
            "Количество задач модерации по статусам.",
            labelnames=("status",),
        ),
        oldest_pending_seconds=Gauge(
            "antifraud_queue_oldest_pending_seconds",
            "Возраст самой старой задачи, ожидающей обработки, в секундах.",
        ),
        moderation_duration=Histogram(
            "antifraud_moderation_duration_seconds",
            "Время обработки одной задачи модерации.",
        ),
        jev_errors=Counter(
            "antifraud_jev_errors_total",
            "Ошибки и повторные попытки Jev по видам.",
            labelnames=("kind",),
        ),
        jev_budget_remaining=Gauge(
            "antifraud_jev_budget_remaining_requests",
            "Остаток бюджета запросов Jev.",
        ),
        jev_budget_spent=Gauge(
            "antifraud_jev_budget_spent_requests",
            "Израсходовано запросов Jev.",
        ),
        task_retries=Counter(
            "antifraud_task_retries_total",
            "Повторные попытки обработки задач по причине.",
            labelnames=("kind", "failed"),
        ),
        decisions=Counter(
            "antifraud_moderation_decisions_total",
            "Решения модерации по видам.",
            labelnames=("decision",),
        ),
        blocked_ads=Counter(
            "antifraud_blocked_ads_total",
            "Заблокированные объявления по категориям нарушений.",
            labelnames=("category",),
        ),
        stale_results=Counter(
            "antifraud_stale_results_total",
            "Устаревшие результаты модерации по месту обнаружения.",
            labelnames=("stage",),
        ),
        expired_leases=Counter(
            "antifraud_expired_leases_total",
            "Возвращённые в очередь задачи с истёкшим lease.",
        ),
        enforcements=Counter(
            "antifraud_enforcements_total",
            "Санкции аккаунтов по результатам.",
            labelnames=("outcome",),
        ),
        kafka_events=Counter(
            "antifraud_kafka_events_total",
            "Обработанные Kafka-события Ad.",
            labelnames=("event", "outcome"),
        ),
        kafka_errors=Counter(
            "antifraud_kafka_errors_total",
            "Ошибки Kafka consumer-а по местам возникновения.",
            labelnames=("stage",),
        ),
        kafka_retries=Counter(
            "antifraud_kafka_retries_total",
            "Повторные попытки обработки Kafka-события.",
        ),
    )
    for metric in (
        metrics.tasks_enqueued,
        metrics.queue_tasks,
        metrics.oldest_pending_seconds,
        metrics.moderation_duration,
        metrics.jev_errors,
        metrics.jev_budget_remaining,
        metrics.jev_budget_spent,
        metrics.task_retries,
        metrics.decisions,
        metrics.blocked_ads,
        metrics.stale_results,
        metrics.expired_leases,
        metrics.enforcements,
        metrics.kafka_events,
        metrics.kafka_errors,
        metrics.kafka_retries,
    ):
        registry.register(metric)
    return metrics


metrics = build_metrics()


def classify_error(error: str) -> str:
    """Сводит текст ошибки к ограниченному набору меток."""
    prefix = error.split(":", 1)[0].strip()
    return prefix or "unknown"


def decision_metrics(
    target: AntifraudMetrics,
    *,
    decision: str,
    categories: Iterable[str],
) -> None:
    target.decisions.inc(decision=decision)
    if decision == "blocked":
        for category in categories:
            target.blocked_ads.inc(category=category)
