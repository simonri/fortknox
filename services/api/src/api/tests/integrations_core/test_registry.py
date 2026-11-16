"""Port of src/lib/extensions/__tests__/registry.test.ts (7 cases)."""

from typing import Any

import pytest
from api.events.bus import EventBus
from api.events.types import JournalEntryCommitted, JournalEntryDrafted, event
from api.integrations.registry import extension_registry, set_context_factory
from api.integrations.types import Extension, ExtensionContext, ExtensionEventHandler, SettingsPanelDefinition
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def make_extension(**overrides: Any) -> Extension:
  return Extension(**{"id": "test-ext", "name": "Test Extension", "version": "1.0.0", **overrides})


class Recorder:
  def __init__(self) -> None:
    self.calls: list[tuple[Any, Any]] = []

  async def __call__(self, payload: Any, ctx: Any) -> None:
    self.calls.append((payload, ctx))


def committed() -> Any:
  return event(JournalEntryCommitted(entry={"id": "e1"}, user_id="u1", company_id="company-1"))


WIRE = {"entry": {"id": "e1"}, "userId": "u1", "companyId": "company-1"}


async def test_register_stores_extension_queryable_via_get_and_get_all() -> None:
  ext = make_extension()
  extension_registry.register(ext)

  assert extension_registry.get("test-ext") is ext
  assert extension_registry.get_all() == [ext]


async def test_register_wires_event_handlers_to_the_bus(bus: EventBus) -> None:
  handler = Recorder()
  extension_registry.register(make_extension(id="event-ext", event_handlers=[ExtensionEventHandler("journal_entry.committed", handler)]))

  await bus.emit(committed(), session=None)

  assert handler.calls
  assert handler.calls[0][0].to_wire() == WIRE


async def test_register_skips_duplicate_registration_same_id() -> None:
  extension_registry.register(make_extension())
  extension_registry.register(make_extension(name="Duplicate"))

  # Original is kept
  ext = extension_registry.get("test-ext")
  assert ext is not None and ext.name == "Test Extension"
  assert len(extension_registry.get_all()) == 1


async def test_unregister_removes_extension_and_unsubscribes_handlers(bus: EventBus) -> None:
  handler = Recorder()
  extension_registry.register(make_extension(id="removable", event_handlers=[ExtensionEventHandler("journal_entry.committed", handler)]))
  extension_registry.unregister("removable")

  assert extension_registry.get("removable") is None

  await bus.emit(committed(), session=None)

  assert handler.calls == []


async def test_get_by_capability_filters_correctly() -> None:
  extension_registry.register(make_extension(id="with-settings", settings_panel=SettingsPanelDefinition(label="Test", path="/test")))
  extension_registry.register(make_extension(id="without-settings"))

  with_settings = extension_registry.get_by_capability("settings_panel")
  assert len(with_settings) == 1
  assert with_settings[0].id == "with-settings"


async def test_clear_removes_all_extensions_and_unsubscribes_all_handlers(bus: EventBus) -> None:
  handler1, handler2 = Recorder(), Recorder()
  extension_registry.register(make_extension(id="ext1", event_handlers=[ExtensionEventHandler("journal_entry.committed", handler1)]))
  extension_registry.register(make_extension(id="ext2", event_handlers=[ExtensionEventHandler("journal_entry.drafted", handler2)]))

  extension_registry.clear()

  assert len(extension_registry.get_all()) == 0

  await bus.emit(committed(), session=None)
  await bus.emit(event(JournalEntryDrafted(entry={"id": "e1"}, user_id="u1", company_id="company-1")), session=None)

  assert handler1.calls == []
  assert handler2.calls == []


async def test_handler_receives_extension_context_when_context_factory_is_set(bus: EventBus, session: AsyncSession) -> None:
  handler = Recorder()
  mock_ctx: Any = object()
  seen: list[tuple[Any, ...]] = []

  def factory(*args: Any) -> ExtensionContext:
    seen.append(args)
    return mock_ctx

  set_context_factory(factory)
  extension_registry.register(make_extension(id="ctx-ext", event_handlers=[ExtensionEventHandler("journal_entry.committed", handler)]))

  # The emitter's session stands in for the Supabase client the TS created from the request cookies.
  await bus.emit(committed(), session=session)

  assert len(handler.calls) == 1
  payload, ctx = handler.calls[0]
  assert payload.to_wire() == WIRE
  assert ctx is mock_ctx
  assert seen == [(session, "u1", "company-1", "ctx-ext")]
