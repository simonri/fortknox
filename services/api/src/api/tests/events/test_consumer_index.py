"""Port of src/lib/events/__tests__/consumer-index.test.ts: the consumer index (api.events.consumer_index) is kept by
hand; these tests keep it fresh against what the app really subscribes, and keep the event bus's import graph down to it.

The TS's "declared consumers" were EVENT_CONSUMERS plus one consumer per loaded extension; Fortknox wires them in
api.events.registry and the integration loader, so the declared set is read from the app's bus subscriptions, less the
consumers whose owner chunk has not landed (PENDING_CONSUMERS of test_subscriptions.py). The import-graph cases read the
Python modules' imports with ast.
"""

import ast
import json
from pathlib import Path

import pytest
from api.common.async_event_consumers import ASYNC_EVENT_CONSUMERS
from api.events import consumer_index
from api.events.bus import event_bus, handler_name
from api.events.consumer_index import (
  ASYNC_CONSUMER_SWITCHES,
  EVENT_CONSUMER_INDEX,
  INLINE_ONLY_CONSUMERS,
  event_delivery,
  event_outbox_mode,
  is_indexed_consumer,
  outbox_consumer_ids,
  outbox_switched_consumer_ids,
)
from api.events.types import EVENT_PAYLOADS
from api.integrations.catalog import configured_extension_ids
from api.settings import settings
from api.tests.events.test_subscriptions import PENDING_CONSUMERS

FIXTURE: dict[str, list[str]] = json.loads((Path(__file__).parent / "subscriptions.fixture.json").read_text())
EVENTS_DIR = Path(consumer_index.__file__).parent


def sorted_table(table: dict[str, list[str]] | dict[str, tuple[str, ...]]) -> dict[str, list[str]]:
  return {event_type: list(table[event_type]) for event_type in sorted(table)}


def index_for_this_run() -> dict[str, list[str]]:
  """The index as this run should see it: an extension's consumer only when that extension is loaded."""
  loaded = {f"ext:{extension_id}" for extension_id in configured_extension_ids()}
  table: dict[str, list[str]] = {}
  for event_type, ids in EVENT_CONSUMER_INDEX.items():
    kept = [c for c in ids if not c.startswith("ext:") or c in loaded]
    if kept:
      table[event_type] = kept
  return sorted_table(table)


class TestEventConsumerIndex:
  def test_equals_the_characterised_subscriptions_consumers_in_dispatch_order(self) -> None:
    assert sorted_table(dict(EVENT_CONSUMER_INDEX)) == sorted_table(FIXTURE)

  def test_equals_the_declared_consumers_then_one_per_loaded_extension_with_event_handlers(self) -> None:
    import api.app  # noqa: F401 (the app's wiring: the event registry and the enabled integrations)

    declared: dict[str, list[str]] = {}
    for event_type in sorted(EVENT_PAYLOADS):
      names = [handler_name(handler) for handler in event_bus.handlers_for(event_type)]
      if names:
        declared[event_type] = names
    expected = {
      event_type: kept for event_type, ids in index_for_this_run().items() if (kept := [c for c in ids if c not in PENDING_CONSUMERS])
    }
    assert {t: sorted(c) for t, c in declared.items()} == {t: sorted(c) for t, c in expected.items()}

  def test_keeps_event_log_inline_it_is_never_an_outbox_consumer(self) -> None:
    assert sorted(INLINE_ONLY_CONSUMERS) == ["event-log"]
    for event_type in EVENT_CONSUMER_INDEX:
      assert "event-log" not in outbox_consumer_ids(event_type)

  def test_gives_each_event_type_its_outbox_consumers(self) -> None:
    enabled = set(configured_extension_ids())
    for event_type, ids in EVENT_CONSUMER_INDEX.items():
      assert list(outbox_consumer_ids(event_type)) == [c for c in ids if c != "event-log" and (not c.startswith("ext:") or c[4:] in enabled)], event_type
    assert outbox_consumer_ids("supplier_invoice.registered") == ("supplier-invoice-retro-match", "attest-notify", "webhooks", "suggestion-detectors")
    assert outbox_consumer_ids("transaction.synced") == ("inbox-bank-match", "forecast-realise")
    assert outbox_consumer_ids("bank_connection.revoked") == ()
    assert outbox_consumer_ids("journal_entry.drafted") == ()

  def test_answers_whether_a_consumer_is_indexed_for_a_type(self) -> None:
    assert is_indexed_consumer("supplier_invoice.registered", "attest-notify") is True
    assert is_indexed_consumer("supplier_invoice.registered", "event-log") is True
    assert is_indexed_consumer("invoice.created", "attest-notify") is False
    assert is_indexed_consumer("journal_entry.drafted", "event-log") is False


class TestOutboxConsumersOfAnExtensionThatIsNotEnabled:
  def test_leaves_the_extension_consumer_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(consumer_index, "configured_extension_ids", lambda: ())
    assert outbox_consumer_ids("credit_note.created") == ("webhooks",)
    assert outbox_consumer_ids("document.classified") == ()


class TestEventOutboxMode:
  def test_is_off_unless_event_outbox_mode_says_shadow(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "EVENT_OUTBOX_MODE", None, raising=False)
    assert event_outbox_mode() == "off"
    for value in ["", "off", "on", "async", "true", "shadowing"]:
      monkeypatch.setattr(settings, "EVENT_OUTBOX_MODE", value)
      assert event_outbox_mode() == "off", value
    for value in ["shadow", " Shadow ", "SHADOW"]:
      monkeypatch.setattr(settings, "EVENT_OUTBOX_MODE", value)
      assert event_outbox_mode() == "shadow", value


class TestPerConsumerDeliverySwitches:
  def test_switches_webhooks_only_by_event_delivery_webhooks(self) -> None:
    assert dict(ASYNC_CONSUMER_SWITCHES) == {"webhooks": "EVENT_DELIVERY_WEBHOOKS"}

  def test_is_inline_unless_the_switch_says_outbox(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "EVENT_DELIVERY_WEBHOOKS", None, raising=False)
    assert event_delivery("webhooks") == "inline"
    assert outbox_switched_consumer_ids() == []
    for value in ["", "inline", "off", "on", "async", "true", "outboxes"]:
      monkeypatch.setattr(settings, "EVENT_DELIVERY_WEBHOOKS", value)
      assert event_delivery("webhooks") == "inline", value
    for value in ["outbox", " Outbox ", "OUTBOX"]:
      monkeypatch.setattr(settings, "EVENT_DELIVERY_WEBHOOKS", value)
      assert event_delivery("webhooks") == "outbox", value
    assert outbox_switched_consumer_ids() == ["webhooks"]
    for consumer_id in ["event-log", "attest-notify", "ext:stripe", "toString", "__proto__"]:
      assert event_delivery(consumer_id) == "inline", consumer_id

  def test_switches_exactly_the_consumers_the_dispatcher_can_run_each_an_outbox_consumer(self) -> None:
    assert sorted(c.id for c in ASYNC_EVENT_CONSUMERS) == sorted(ASYNC_CONSUMER_SWITCHES)
    for consumer in ASYNC_EVENT_CONSUMERS:
      assert consumer.id not in INLINE_ONLY_CONSUMERS
      for event_type in consumer.event_types:
        assert consumer.id in outbox_consumer_ids(event_type), event_type

  def test_declares_each_async_consumer_once_the_inline_subscription_runs_the_same_fan_out(self) -> None:
    # EVENT_CONSUMERS listed the same object; Fortknox's inline webhooks subscription is register_webhook_handler's,
    # named after the same consumer id, over the same event types.
    import api.app  # noqa: F401

    for consumer in ASYNC_EVENT_CONSUMERS:
      for event_type in consumer.event_types:
        assert [handler_name(h) for h in event_bus.handlers_for(event_type)].count(consumer.id) == 1, event_type


def imports_of(module_file: Path) -> list[str]:
  """The module names a source file imports at its top level (a function-level import is a lazy edge, not one the
  module loads with)."""
  tree = ast.parse(module_file.read_text())
  names: list[str] = []
  for node in tree.body:
    if isinstance(node, ast.ImportFrom) and node.module:
      names.append(node.module)
    elif isinstance(node, ast.Import):
      names.extend(alias.name for alias in node.names)
  return sorted(set(names))


class TestTheEventBusImportGraph:
  def test_bus_imports_the_consumer_index_and_its_old_leaves_only(self) -> None:
    api_imports = [name for name in imports_of(EVENTS_DIR / "bus.py") if name.startswith("api.")]
    assert api_imports == ["api.common.logger", "api.events.consumer_index", "api.events.types"]

  def test_the_consumer_index_imports_only_types_and_the_enabled_extension_ids(self) -> None:
    api_imports = [name for name in imports_of(EVENTS_DIR / "consumer_index.py") if name.startswith("api.")]
    assert api_imports == ["api.integrations.catalog", "api.settings"]

  def test_the_outbox_dispatcher_reaches_the_async_consumers_only(self) -> None:
    api_imports = [name for name in imports_of(EVENTS_DIR / "outbox_dispatcher.py") if name.startswith("api.")]
    assert "api.common.async_event_consumers" in api_imports
    assert not any(name in {"api.events.registry", "api.events.bus", "api.common.init"} or ".handlers" in name for name in api_imports)
