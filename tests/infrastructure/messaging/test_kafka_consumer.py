import asyncio
from typing import Any

import pytest

from src.application.services.consumer import ConsumerOutcome, ConsumerResult
from src.infrastructure.messaging import kafka_consumer as consumer_module
from src.infrastructure.messaging.kafka_consumer import KafkaModerationConsumer

TOPIC = "ads.events"


class FakePartition:
    def __init__(self, topic: str, partition: int) -> None:
        self.topic = topic
        self.partition = partition

    def __hash__(self) -> int:
        return hash((self.topic, self.partition))

    def __eq__(self, other: object) -> bool:
        return isinstance(other, FakePartition) and (self.topic, self.partition) == (
            other.topic,
            other.partition,
        )

    def __repr__(self) -> str:
        return f"FakePartition({self.topic!r}, {self.partition})"


class FakeMessage:
    def __init__(self, value: bytes, offset: int, key: bytes | None = None) -> None:
        self.value = value
        self.offset = offset
        self.key = key


class FakeConsumer:
    """Отдаёт батчи по одному и запоминает закоммиченные offset'ы."""

    instances: list["FakeConsumer"] = []

    def __init__(self, *_: Any, **__: Any) -> None:
        self.batches = list(FakeConsumer.batches)
        self.commits: list[dict[Any, int]] = []
        self.started = False
        self.stopped = False
        FakeConsumer.instances.append(self)

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def getmany(self, timeout_ms: int = 0) -> dict[Any, list[Any]]:
        await asyncio.sleep(0)
        return self.batches.pop(0) if self.batches else {}

    async def commit(self, offsets: dict[Any, int]) -> None:
        self.commits.append(dict(offsets))


class FakeHandler:
    def __init__(
        self,
        *,
        failures: int = 0,
        on_call: Any = None,
        stop: asyncio.Event | None = None,
    ) -> None:
        self._failures = failures
        self._on_call = on_call
        self._stop = stop
        self.calls = 0

    async def handle_message(self, raw: bytes) -> ConsumerResult:
        self.calls += 1
        if self._stop is not None:
            self._stop.set()
        if self._on_call is not None:
            self._on_call()
        if self.calls <= self._failures:
            raise RuntimeError("handler failed")
        return ConsumerResult(ConsumerOutcome.QUEUED, ad_id=1, event="ad.updated")


@pytest.fixture(autouse=True)
def patch_aiokafka(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeConsumer.instances.clear()
    FakeConsumer.batches = [{FakePartition(TOPIC, 0): [FakeMessage(b"{}", 41, b"1")]}]
    monkeypatch.setattr(consumer_module, "AIOKafkaConsumer", FakeConsumer)
    monkeypatch.setattr(consumer_module, "TopicPartition", FakePartition)


def make_consumer(handler: Any, **overrides: Any) -> KafkaModerationConsumer:
    kwargs = {
        "bootstrap_servers": "kafka:9092",
        "topic": TOPIC,
        "group_id": "antifraud",
        "retry_base_seconds": 30.0,
        "retry_max_seconds": 30.0,
    }
    kwargs.update(overrides)
    return KafkaModerationConsumer(handler, **kwargs)


async def test_commit_after_successful_handling() -> None:
    handler = FakeHandler()
    consumer = make_consumer(handler, retry_base_seconds=0.01, retry_max_seconds=0.01)
    stop = asyncio.Event()

    task = asyncio.create_task(consumer.run(stop))
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, timeout=5)

    assert handler.calls == 1
    assert len(FakeConsumer.instances) == 1
    fake = FakeConsumer.instances[0]
    assert fake.commits == [{FakePartition(TOPIC, 0): 42}]
    assert fake.stopped is True


async def test_retry_then_commit() -> None:
    handler = FakeHandler(failures=2)
    consumer = make_consumer(handler, retry_base_seconds=0.01, retry_max_seconds=0.01)
    stop = asyncio.Event()

    task = asyncio.create_task(consumer.run(stop))
    await asyncio.sleep(0.2)
    stop.set()
    await asyncio.wait_for(task, timeout=5)

    assert handler.calls == 3
    fake = FakeConsumer.instances[0]
    assert fake.commits == [{FakePartition(TOPIC, 0): 42}]


async def test_no_commit_when_stop_arrives_during_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGTERM во время ретрай-паузы не должен коммитить offset."""
    stop = asyncio.Event()
    in_backoff = asyncio.Event()

    async def fake_sleep(_stop: asyncio.Event, _delay: float) -> None:
        in_backoff.set()
        await _stop.wait()

    monkeypatch.setattr(KafkaModerationConsumer, "_sleep", staticmethod(fake_sleep))
    handler = FakeHandler(failures=1)
    consumer = make_consumer(handler)

    task = asyncio.create_task(consumer.run(stop))
    await asyncio.wait_for(in_backoff.wait(), timeout=5)
    stop.set()
    await asyncio.wait_for(task, timeout=5)

    assert handler.calls == 1
    fake = FakeConsumer.instances[0]
    assert fake.commits == []
    assert fake.stopped is True


async def test_no_commit_when_stop_arrives_during_handling() -> None:
    """Остановка внутри обработчика не должна приводить к коммиту offset."""
    stop = asyncio.Event()
    handler = FakeHandler(failures=1, stop=stop)
    consumer = make_consumer(handler)

    await asyncio.wait_for(consumer.run(stop), timeout=5)

    assert handler.calls == 1
    fake = FakeConsumer.instances[0]
    assert fake.commits == []
