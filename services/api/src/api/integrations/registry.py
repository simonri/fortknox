"""Extension registry: the singleton that holds the enabled integrations (port of src/lib/extensions/registry.ts).

- register() stores an extension and wires its event handlers to the event bus, as the extension's event consumer
  (`extension_event_consumer` below)
- unregister() unhooks the handlers and removes it
- get_all(), get() query it; they load the configured integrations first (api.integrations.loader), as the TS awaited
  lib/init (whenInitialized), so a read can never see the registry before it is filled, in the worker as in the API

The TS kept the registry and the context factory on globalThis (globalSingleton) because Next.js holds several copies
of a module; a Python process holds one, so module-level singletons are the same thing. The reads stay synchronous:
the TS made them async only to await the init promise, and loading here is synchronous.
"""

import inspect
from collections.abc import Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.events.bus import event_bus
from api.integrations.types import Extension, ExtensionContext, ExtensionEventCallback

type ContextFactory = Callable[[AsyncSession, str, str, str], ExtensionContext]
"""Factory function type for creating extension contexts: (session, user_id, company_id, extension_id)."""

type EventDelivery = Callable[[Any, AsyncSession | None], Any]

_context_factory: ContextFactory | None = None


def set_context_factory(factory: ContextFactory | None) -> None:
  """Set the context factory used to build ExtensionContext for event handlers (once, at initialization)."""
  global _context_factory
  _context_factory = factory


def _when_initialized() -> None:
  # Imported here: the loader imports this module and every enabled integration, which import it too.
  from api.integrations.loader import load_extensions

  load_extensions()


class ExtensionRegistry:
  def __init__(self) -> None:
    self._extensions: dict[str, Extension] = {}
    self._unsubscribers: dict[str, list[Callable[[], None]]] = {}

  def register(self, extension: Extension) -> None:
    """Store the extension and wire its event handlers to the bus, as the extension's event consumer. A second
    registration of the same id is skipped silently (expected during hot reloads)."""
    if extension.id in self._extensions:
      return

    self._extensions[extension.id] = extension

    consumer = extension_event_consumer(extension)
    consumer_id = f"ext:{extension.id}"
    self._unsubscribers[extension.id] = [
      event_bus.on(event_type, deliver, consumer_id=consumer_id) for event_type, deliver in consumer.items()
    ]

  def unregister(self, extension_id: str) -> None:
    """Unhook all event handlers and remove the extension."""
    unsubs = self._unsubscribers.pop(extension_id, None)
    if unsubs:
      for unsub in unsubs:
        unsub()
    self._extensions.pop(extension_id, None)

  def get_all(self) -> list[Extension]:
    """All registered extensions."""
    _when_initialized()
    return list(self._extensions.values())

  def get(self, extension_id: str) -> Extension | None:
    """A specific extension by id."""
    _when_initialized()
    return self._extensions.get(extension_id)

  def clear(self) -> None:
    """Remove all extensions (useful for testing)."""
    for extension_id in list(self._extensions):
      self.unregister(extension_id)


extension_registry = ExtensionRegistry()
"""Process-wide singleton."""


def extension_event_consumer(extension: Extension) -> dict[str, EventDelivery]:
  """An extension's event handlers as one event consumer, `ext:<extension id>`: one bus subscription per event type
  it handles, named after the consumer (what the bus logs when it fails); empty when it handles none.

  Each handler receives `(payload, ctx)`. The context is built when the event fires, from the payload's user and
  company (_run_extension_handler below). Several handlers of one extension for the same event type all run before
  the delivery settles, and the first failure is the one raised to the bus. The TS ran them concurrently
  (Promise.allSettled); here they run one after another, each in a savepoint of the emitter's session, because a
  session is not concurrency-safe and one handler's failed statement must not abort the others'."""
  handlers_by_type: dict[str, list[ExtensionEventCallback]] = {}
  for registration in extension.event_handlers or ():
    handlers_by_type.setdefault(registration.event_type, []).append(registration.handler)

  consumer_id = f"ext:{extension.id}"
  deliveries: dict[str, EventDelivery] = {}
  for event_type, handlers in handlers_by_type.items():
    deliveries[event_type] = _delivery(consumer_id, extension.id, handlers)
  return deliveries


def _delivery(consumer_id: str, extension_id: str, handlers: list[ExtensionEventCallback]) -> EventDelivery:
  async def deliver(payload: Any, session: AsyncSession | None) -> None:
    if len(handlers) == 1:
      await _run_extension_handler(extension_id, handlers[0], payload, session)
      return
    await _settle_all(extension_id, handlers, payload, session)

  deliver.__name__ = consumer_id
  deliver.__qualname__ = consumer_id
  return deliver


async def _run_extension_handler(extension_id: str, handler: ExtensionEventCallback, payload: Any, session: AsyncSession | None) -> None:
  """Run one extension handler with its context.

  The TS built `ctx.supabase` on the service-role client, never the request's cookie client: an event fires from
  whatever emitted it, and only a dashboard request carried a session cookie. Here the context gets the emitter's
  session, which is never an anonymous role, so a handler filters every query by `ctx.company_id`, which server code
  set after authorising the write that emitted the event. Without a factory, a session or a user id, or when the
  factory fails, the handler still runs, with ctx None."""
  ctx: ExtensionContext | None = None
  user_id = getattr(payload, "user_id", None)
  if _context_factory is not None and user_id and session is not None:
    try:
      company_id = getattr(payload, "company_id", None) or user_id  # fallback for legacy events
      ctx = _context_factory(session, user_id, company_id, extension_id)
    except Exception:
      # Context creation failed: the handler is still called, with ctx None.
      pass
  result = handler(payload, ctx)
  if inspect.isawaitable(result):
    await result


async def _settle_all(extension_id: str, handlers: list[ExtensionEventCallback], payload: Any, session: AsyncSession | None) -> None:
  failure: BaseException | None = None
  for handler in handlers:
    try:
      if session is not None:
        async with session.begin_nested():
          await _run_extension_handler(extension_id, handler, payload, session)
      else:
        await _run_extension_handler(extension_id, handler, payload, session)
    except Exception as e:
      if failure is None:
        failure = e
  if failure is not None:
    raise failure
