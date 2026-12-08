"""Port of src/lib/events/__tests__/bus-outbox.test.ts: the event bus and the event outbox.

FORTKNOX_EVENT_OUTBOX_MODE off (the default): emit() makes no call beyond the handlers: no writer, not even a look at
the consumer index. shadow: after every handler finished, the event is handed to the outbox writer once, for its
consumers other than event-log, each with what it did inline; a failing or missing writer never reaches the emitter.
FORTKNOX_EVENT_DELIVERY_WEBHOOKS=outbox with the mode shadow and a writer installed defers the webhooks consumer.

The TS spied on the consumer index through vi.mock; here the bus module's imported functions are wrapped.
"""

from collections.abc import Callable
from typing import Any

import pytest
from api.events import bus as bus_module
from api.events import consumer_index
from api.events.bus import EventBus, ShadowDelivery
from api.events.types import AgentFeedback, BankConnectionRevoked, CoreEvent, InvoiceSent, JournalEntryCommitted, SupplierInvoiceRegistered, event
from api.settings import settings
from api.tests.events.conftest import LogCapture, capture_log

COMPANY = "00000000-0000-4000-8000-000000000001"
REGISTERED = event(SupplierInvoiceRegistered(supplier_invoice={"id": "si-1"}, user_id="u1", company_id=COMPANY))
INVOICE_SENT = event(InvoiceSent(invoice={"id": "inv-1"}, user_id="u1", company_id=COMPANY))


class Writer:
  def __init__(self) -> None:
    self.calls: list[tuple[CoreEvent, list[tuple[str, str]]]] = []
    self.effect: Callable[[], Any] | None = None

  async def __call__(self, ev: CoreEvent, deliveries: Any, session: Any) -> None:
    self.calls.append((ev, [(d.consumer_id, d.inline) for d in deliveries]))
    assert all(isinstance(d, ShadowDelivery) for d in deliveries)
    if self.effect is not None:
      result = self.effect()
      if hasattr(result, "__await__"):
        await result


class Consumer:
  """A subscription named after a consumer, as the registry names it."""

  def __init__(self, consumer_id: str, run: Callable[[], Any] | None = None) -> None:
    self.consumer_id = consumer_id
    self.__name__ = consumer_id
    self.calls: list[Any] = []
    self.run = run

  async def __call__(self, payload: Any, session: Any) -> None:
    self.calls.append(payload)
    if self.run is not None:
      result = self.run()
      if hasattr(result, "__await__"):
        await result


class IndexSpies:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.outbox_consumer_ids: list[str] = []
    self.is_indexed_consumer: list[tuple[str, str]] = []

    def outbox_ids(event_type: str) -> tuple[str, ...]:
      self.outbox_consumer_ids.append(event_type)
      return consumer_index.outbox_consumer_ids(event_type)

    def indexed(event_type: str, consumer_id: str) -> bool:
      self.is_indexed_consumer.append((event_type, consumer_id))
      return consumer_index.is_indexed_consumer(event_type, consumer_id)

    monkeypatch.setattr(bus_module, "outbox_consumer_ids", outbox_ids)
    monkeypatch.setattr(bus_module, "is_indexed_consumer", indexed)


class World:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.monkeypatch = monkeypatch
    self.bus = EventBus()
    self.writer = Writer()
    self.bus.set_outbox_writer(self.writer)
    self.index = IndexSpies(monkeypatch)
    self.logs: LogCapture = capture_log(monkeypatch, bus_module)

  def mode(self, value: str | None) -> None:
    self.monkeypatch.setattr(settings, "EVENT_OUTBOX_MODE", value or "")

  def webhooks(self, value: str | None) -> None:
    self.monkeypatch.setattr(settings, "EVENT_DELIVERY_WEBHOOKS", value or "")

  def warns(self) -> list[tuple[str, dict[str, Any]]]:
    return [(r["msg"], {k: v for k, v in r.items() if k not in ("level", "msg", "module", "ts")}) for r in self.logs.at("warn")]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
  w = World(monkeypatch)
  w.mode(None)
  w.webhooks(None)
  return w


class TestOutboxModeOff:
  @pytest.mark.asyncio
  @pytest.mark.parametrize("mode", [None, "", "off", "async", "on"])
  async def test_makes_no_call_beyond_the_handlers(self, world: World, mode: str | None) -> None:
    world.mode(mode)
    handler = Consumer("attest-notify")
    world.bus.on("supplier_invoice.registered", handler)

    await world.bus.emit(REGISTERED, session=None)

    assert handler.calls == [REGISTERED.payload]
    assert world.writer.calls == []
    assert world.index.outbox_consumer_ids == [] and world.index.is_indexed_consumer == []
    assert world.logs.at("warn") == []

  @pytest.mark.asyncio
  async def test_makes_no_call_at_all_for_an_event_without_handlers(self, world: World) -> None:
    await world.bus.emit(REGISTERED, session=None)
    assert world.writer.calls == [] and world.index.outbox_consumer_ids == []


class TestOutboxModeShadow:
  @pytest.fixture(autouse=True)
  def _shadow(self, world: World) -> None:
    world.mode("shadow")

  @pytest.mark.asyncio
  async def test_enqueues_once_after_every_handler_for_the_consumers_other_than_event_log(self, world: World) -> None:
    settled: list[str] = []

    def attest() -> None:
      settled.append("attest-notify")
      raise RuntimeError("mail down")

    world.bus.on("supplier_invoice.registered", Consumer("attest-notify", attest))
    world.bus.on("supplier_invoice.registered", Consumer("event-log", lambda: settled.append("event-log")))
    world.bus.on("supplier_invoice.registered", Consumer("webhooks", lambda: settled.append("webhooks")))

    def check() -> None:
      assert sorted(settled) == ["attest-notify", "event-log", "webhooks"]

    world.writer.effect = check

    await world.bus.emit(REGISTERED, session=None)

    assert world.writer.calls == [
      (
        REGISTERED,
        [
          # In the index, but nothing on the bus ran it.
          ("supplier-invoice-retro-match", "not_subscribed"),
          ("attest-notify", "failed"),
          ("webhooks", "ok"),
          ("suggestion-detectors", "not_subscribed"),
        ],
      )
    ]
    # The handler failure is still logged as before.
    [failure] = world.logs.at("error")
    assert (failure["msg"], failure["handler"]) == ("handler failed", "attest-notify")

  @pytest.mark.asyncio
  async def test_enqueues_with_every_consumer_not_subscribed_when_nothing_handles_the_event(self, world: World) -> None:
    await world.bus.emit(REGISTERED, session=None)
    assert world.writer.calls == [
      (
        REGISTERED,
        [
          ("supplier-invoice-retro-match", "not_subscribed"),
          ("attest-notify", "not_subscribed"),
          ("webhooks", "not_subscribed"),
          ("suggestion-detectors", "not_subscribed"),
        ],
      )
    ]

  @pytest.mark.asyncio
  async def test_enqueues_nothing_for_an_event_whose_only_consumer_is_event_log(self, world: World) -> None:
    handler = Consumer("event-log")
    world.bus.on("bank_connection.revoked", handler)
    await world.bus.emit(event(BankConnectionRevoked(connection_id="bc1", bank_name=None, user_id="u1", company_id="c1")), session=None)
    assert len(handler.calls) == 1
    assert world.writer.calls == []

  @pytest.mark.asyncio
  async def test_logs_and_swallows_a_writer_failure(self, world: World) -> None:
    def fail() -> None:
      raise RuntimeError("event outbox enqueue failed: relation does not exist (42P01)")

    world.writer.effect = fail
    world.bus.on("supplier_invoice.registered", Consumer("webhooks"))

    assert await world.bus.emit(REGISTERED, session=None) is None

    assert world.warns() == [
      (
        "event outbox shadow enqueue failed",
        {
          "eventType": "supplier_invoice.registered",
          "consumers": ["supplier-invoice-retro-match", "attest-notify", "webhooks", "suggestion-detectors"],
          "error": "event outbox enqueue failed: relation does not exist (42P01)",
        },
      )
    ]

  @pytest.mark.asyncio
  async def test_does_nothing_more_without_an_installed_writer(self, world: World) -> None:
    world.bus.set_outbox_writer(None)
    handler = Consumer("webhooks")
    world.bus.on("supplier_invoice.registered", handler)
    assert await world.bus.emit(REGISTERED, session=None) is None
    assert len(handler.calls) == 1

  @pytest.mark.asyncio
  async def test_logs_a_consumer_that_ran_inline_outside_the_consumer_index(self, world: World) -> None:
    world.bus.on("journal_entry.committed", Consumer("attest-notify"))
    committed = event(JournalEntryCommitted(entry={"id": "e1"}, user_id="u1", company_id="c1"))
    await world.bus.emit(committed, session=None)
    assert world.warns() == [("event consumer ran inline outside the consumer index", {"eventType": "journal_entry.committed", "consumerId": "attest-notify"})]
    assert world.writer.calls == [(committed, [("webhooks", "not_subscribed")])]


class TestDeliverySwitchWebhooks:
  def subscribe_invoice_sent(self, world: World) -> tuple[Consumer, Consumer]:
    event_log, webhooks = Consumer("event-log"), Consumer("webhooks")
    world.bus.on("invoice.sent", event_log)
    world.bus.on("invoice.sent", webhooks)
    return event_log, webhooks

  @pytest.mark.asyncio
  async def test_outbox_with_the_mode_shadow_defers_webhooks(self, world: World) -> None:
    world.mode("shadow")
    world.webhooks("outbox")
    event_log, webhooks = self.subscribe_invoice_sent(world)

    await world.bus.emit(INVOICE_SENT, session=None)

    assert len(event_log.calls) == 1
    assert webhooks.calls == []
    assert world.writer.calls == [(INVOICE_SENT, [("webhooks", "deferred")])]
    assert world.logs.at("warn") == []

  @pytest.mark.asyncio
  async def test_defers_only_the_switched_consumer(self, world: World) -> None:
    world.mode("shadow")
    world.webhooks(" Outbox ")
    attest, webhooks = Consumer("attest-notify"), Consumer("webhooks")
    world.bus.on("supplier_invoice.registered", attest)
    world.bus.on("supplier_invoice.registered", webhooks)

    await world.bus.emit(REGISTERED, session=None)

    assert len(attest.calls) == 1 and webhooks.calls == []
    inline = {"attest-notify": "ok", "webhooks": "deferred"}
    expected = [(c, inline.get(c, "not_subscribed")) for c in consumer_index.outbox_consumer_ids(REGISTERED.type)]
    assert world.writer.calls == [(REGISTERED, expected)]
    assert ("attest-notify", "ok") in expected and ("webhooks", "deferred") in expected

  @pytest.mark.asyncio
  @pytest.mark.parametrize("value", [None, "", "inline", "async", "true"])
  async def test_runs_webhooks_inline_when_the_switch_is_not_outbox(self, world: World, value: str | None) -> None:
    world.mode("shadow")
    world.webhooks(value)
    _, webhooks = self.subscribe_invoice_sent(world)

    await world.bus.emit(INVOICE_SENT, session=None)

    assert len(webhooks.calls) == 1
    assert world.writer.calls == [(INVOICE_SENT, [("webhooks", "ok")])]

  @pytest.mark.asyncio
  async def test_decides_per_emit(self, world: World) -> None:
    world.mode("shadow")
    world.webhooks("outbox")
    _, webhooks = self.subscribe_invoice_sent(world)

    await world.bus.emit(INVOICE_SENT, session=None)
    world.webhooks("inline")
    await world.bus.emit(INVOICE_SENT, session=None)

    assert len(webhooks.calls) == 1
    assert [deliveries for _, deliveries in world.writer.calls] == [[("webhooks", "deferred")], [("webhooks", "ok")]]

  @pytest.mark.asyncio
  async def test_outbox_with_the_mode_off_stays_inline_and_is_logged_once(self, world: World) -> None:
    world.mode("off")
    world.webhooks("outbox")
    _, webhooks = self.subscribe_invoice_sent(world)

    await world.bus.emit(INVOICE_SENT, session=None)
    await world.bus.emit(INVOICE_SENT, session=None)

    assert len(webhooks.calls) == 2
    assert world.writer.calls == [] and world.index.outbox_consumer_ids == []
    assert world.warns() == [("event delivery switch ignored: EVENT_OUTBOX_MODE is off, the consumers stay inline", {"consumers": ["webhooks"]})]

  @pytest.mark.asyncio
  async def test_runs_the_deferred_consumer_inline_after_all_when_the_enqueue_fails(self, world: World) -> None:
    world.mode("shadow")
    world.webhooks("outbox")
    order: list[str] = []
    world.bus.on("invoice.sent", Consumer("event-log", lambda: order.append("event-log")))
    webhooks = Consumer("webhooks", lambda: order.append("webhooks"))
    world.bus.on("invoice.sent", webhooks)

    def fail() -> None:
      order.append("enqueue")
      raise RuntimeError("event outbox enqueue failed: canceling statement due to statement timeout (57014)")

    world.writer.effect = fail

    assert await world.bus.emit(INVOICE_SENT, session=None) is None

    assert webhooks.calls == [INVOICE_SENT.payload]
    assert order == ["event-log", "enqueue", "webhooks"]
    assert ("event outbox enqueue failed: deferred consumers ran inline", {"eventType": "invoice.sent", "consumers": ["webhooks"]}) in world.warns()

  @pytest.mark.asyncio
  async def test_logs_a_failing_fallback_run_like_any_handler_failure(self, world: World) -> None:
    world.mode("shadow")
    world.webhooks("outbox")

    def down() -> None:
      raise RuntimeError("down")

    def fan_out() -> None:
      raise RuntimeError("fan-out failed")

    world.writer.effect = down
    world.bus.on("invoice.sent", Consumer("webhooks", fan_out))

    assert await world.bus.emit(INVOICE_SENT, session=None) is None
    assert [(r["msg"], r["handler"]) for r in world.logs.at("error")] == [("handler failed", "webhooks")]

  @pytest.mark.asyncio
  async def test_defers_nothing_without_an_installed_writer(self, world: World) -> None:
    world.mode("shadow")
    world.webhooks("outbox")
    world.bus.set_outbox_writer(None)
    _, webhooks = self.subscribe_invoice_sent(world)

    await world.bus.emit(INVOICE_SENT, session=None)

    assert len(webhooks.calls) == 1

  @pytest.mark.asyncio
  async def test_defers_nothing_for_an_event_type_webhooks_do_not_consume(self, world: World) -> None:
    world.mode("shadow")
    world.webhooks("outbox")
    relay = Consumer("agent-feedback-relay")
    world.bus.on("agent.feedback", relay)
    feedback = event(AgentFeedback.model_construct(user_id="u1", company_id="c1"))

    await world.bus.emit(feedback, session=None)

    assert len(relay.calls) == 1
    assert world.writer.calls == [(feedback, [("agent-feedback-relay", "ok")])]

  @pytest.mark.asyncio
  async def test_enqueues_the_deferred_delivery_even_when_nothing_subscribes_webhooks(self, world: World) -> None:
    world.mode("shadow")
    world.webhooks("outbox")

    await world.bus.emit(INVOICE_SENT, session=None)

    assert world.writer.calls == [(INVOICE_SENT, [("webhooks", "deferred")])]
