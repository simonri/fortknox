"""Port of src/lib/extensions/__tests__/registry.test.ts (8 cases), plus the consumer shape and the lazy load.

At the pin get() and getAll() are async: they wait for lib/init, which fills the registry when the server boots. Here
the reads load the configured integrations synchronously (api.integrations.loader), so they stay synchronous and the
cases call them directly. The TS built the handler context on the service-role client rather than the request's cookie client; here
it is built on the emitter's session, which is never anonymous, so the two new cases pin that the factory gets that
session and that a factory that fails still lets the handler run.
"""

from typing import Any, cast

import pytest
from api.events import bus as bus_module
from api.events.bus import EventBus
from api.events.types import JournalEntryCommitted, JournalEntryDrafted, event
from api.integrations import loader
from api.integrations.registry import extension_event_consumer, extension_registry, set_context_factory
from api.integrations.types import Extension, ExtensionContext, ExtensionEventHandler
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


# B15: a credit note issued under a v1 API key or an MCP bearer token emitted credit_note.created inside a request
# with no session cookie: the cookie client was the anon role, the Stripe handler read no invoice row and the credited
# invoice kept its payment link.
async def test_builds_the_handler_context_on_the_service_role_client_never_the_request_cookie_client(bus: EventBus, session: AsyncSession) -> None:
  seen: list[tuple[Any, ...]] = []

  def factory(*args: Any) -> ExtensionContext:
    seen.append(args)
    db, _user_id, company_id, extension_id = args
    return cast(ExtensionContext, {"supabase": db, "company_id": company_id, "extension_id": extension_id})

  set_context_factory(factory)
  handler = Recorder()
  extension_registry.register(make_extension(id="svc-ext", event_handlers=[ExtensionEventHandler("journal_entry.committed", handler)]))

  await bus.emit(committed(), session=session)

  assert seen == [(session, "u1", "company-1", "svc-ext")]
  assert handler.calls[0][1] == {"supabase": session, "company_id": "company-1", "extension_id": "svc-ext"}


async def test_still_calls_the_handler_without_a_context_when_the_client_cannot_be_built(bus: EventBus, session: AsyncSession) -> None:
  def factory(*_args: Any) -> ExtensionContext:
    raise RuntimeError("supabaseUrl is required.")

  set_context_factory(factory)
  handler = Recorder()
  extension_registry.register(make_extension(id="noctx-ext", event_handlers=[ExtensionEventHandler("journal_entry.committed", handler)]))

  await bus.emit(committed(), session=session)

  assert len(handler.calls) == 1
  assert handler.calls[0][1] is None


# ── The extension as one event consumer (registry.ts extensionEventConsumer), not cases of the TS test ─────────────


class Failing:
  def __init__(self) -> None:
    self.calls = 0

  async def __call__(self, _payload: Any, _ctx: Any) -> None:
    self.calls += 1
    raise RuntimeError("first handler failed")


async def test_one_subscription_per_event_type_named_after_the_consumer(bus: EventBus) -> None:
  extension_registry.register(
    make_extension(
      id="multi-ext",
      event_handlers=[
        ExtensionEventHandler("journal_entry.committed", Recorder()),
        ExtensionEventHandler("journal_entry.committed", Recorder()),
        ExtensionEventHandler("journal_entry.drafted", Recorder()),
      ],
    )
  )

  [committed_delivery] = bus.handlers_for("journal_entry.committed")
  [drafted_delivery] = bus.handlers_for("journal_entry.drafted")
  assert committed_delivery.__name__ == drafted_delivery.__name__ == "ext:multi-ext"
  assert extension_event_consumer(make_extension()) == {}


async def test_every_handler_of_a_type_runs_and_the_first_failure_reaches_the_bus(
  bus: EventBus, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
  errors: list[tuple[Any, ...]] = []
  monkeypatch.setattr(bus_module.log, "error", lambda *args: errors.append(args))
  failing, after = Failing(), Recorder()
  extension_registry.register(
    make_extension(
      id="settle-ext",
      event_handlers=[ExtensionEventHandler("journal_entry.committed", failing), ExtensionEventHandler("journal_entry.committed", after)],
    )
  )

  await bus.emit(committed(), session=session)

  assert failing.calls == 1
  assert len(after.calls) == 1
  [(message, error, fields)] = errors
  assert message == "handler failed"
  assert str(error) == "first handler failed"
  assert fields["handler"] == "ext:settle-ext"


async def test_reads_load_the_configured_integrations_first(monkeypatch: pytest.MonkeyPatch) -> None:
  # whenInitialized(): a read in a process that has not loaded the integrations yet (the worker) loads them.
  loads: list[None] = []
  monkeypatch.setattr(loader, "load_extensions", lambda: loads.append(None))

  extension_registry.get("anything")
  extension_registry.get_all()

  assert len(loads) == 2
