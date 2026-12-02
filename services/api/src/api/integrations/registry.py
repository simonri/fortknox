"""Extension registry: the singleton that holds the enabled integrations (port of src/lib/extensions/registry.ts).

- register() stores an extension and wires its event handlers to the event bus
- unregister() unhooks the handlers and removes it
- get_all(), get(), get_by_capability() query it

Each handler is wrapped so it receives `(payload, ctx)`. The context is built when the event fires, from the
payload's user and company and the emitter's database session (the bus hands every in-process handler that session;
the TS created a Supabase client from the request cookies). Without a factory, a session or a user id, or when the
factory fails, the handler still runs, with ctx None.
"""

import inspect
from collections.abc import Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.events.bus import event_bus
from api.integrations.types import Extension, ExtensionContext, ExtensionEventCallback

type ContextFactory = Callable[[AsyncSession, str, str, str], ExtensionContext]
"""Factory function type for creating extension contexts: (session, user_id, company_id, extension_id)."""

_context_factory: ContextFactory | None = None


def set_context_factory(factory: ContextFactory | None) -> None:
  """Set the context factory used to build ExtensionContext for event handlers (once, at initialization)."""
  global _context_factory
  _context_factory = factory


def _wrap(extension_id: str, handler: ExtensionEventCallback) -> Callable[[Any, AsyncSession | None], Any]:
  async def wrapped_handler(payload: Any, session: AsyncSession | None) -> None:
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

  wrapped_handler.__name__ = getattr(handler, "__name__", "wrappedHandler")
  wrapped_handler.__qualname__ = f"{extension_id}:{getattr(handler, '__qualname__', wrapped_handler.__name__)}"
  return wrapped_handler


class ExtensionRegistry:
  def __init__(self) -> None:
    self._extensions: dict[str, Extension] = {}
    self._unsubscribers: dict[str, list[Callable[[], None]]] = {}

  def register(self, extension: Extension) -> None:
    """Store the extension and wire its event handlers to the bus. A second registration of the same id is skipped
    silently (expected during hot reloads)."""
    if extension.id in self._extensions:
      return

    self._extensions[extension.id] = extension

    unsubs: list[Callable[[], None]] = []
    for registration in extension.event_handlers or ():
      unsubs.append(event_bus.on(registration.event_type, _wrap(extension.id, registration.handler), consumer_id=f"ext:{extension.id}"))
    self._unsubscribers[extension.id] = unsubs

  def unregister(self, extension_id: str) -> None:
    """Unhook all event handlers and remove the extension."""
    unsubs = self._unsubscribers.pop(extension_id, None)
    if unsubs:
      for unsub in unsubs:
        unsub()
    self._extensions.pop(extension_id, None)

  def get_all(self) -> list[Extension]:
    return list(self._extensions.values())

  def get(self, extension_id: str) -> Extension | None:
    return self._extensions.get(extension_id)

  def get_by_capability(self, key: str) -> list[Extension]:
    """All extensions that declare `key` (an Extension field, e.g. 'settings_panel')."""
    return [ext for ext in self._extensions.values() if getattr(ext, key, None) is not None]

  def clear(self) -> None:
    """Remove all extensions (useful for testing)."""
    for extension_id in list(self._extensions):
      self.unregister(extension_id)


extension_registry = ExtensionRegistry()
"""Module-level singleton."""
