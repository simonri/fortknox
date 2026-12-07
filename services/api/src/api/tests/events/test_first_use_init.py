"""Port of src/lib/events/__tests__/first-use-init.test.ts.

Accounted wired its handlers lazily: the first emit (or the first read of a registry lib/init fills) waited for the
registered loader of lib/init, once however many callers raced, retrying a failed load. Fortknox wires at import time
(api.events.registry, imported by the app and the worker; the integration loader with the app), so there is no loader
to race, fail or retry. What carries over: the wiring happens once, the very first event reaches every handler it
wires (integrations included), and emit() returns only after every handler finished. The four cases about a failed or
lazily filled loader have no counterpart (DECISIONS 2026-12-02, events.delta.01).
"""

import asyncio
from typing import Any

import pytest
from api.events import registry
from api.events.bus import EventBus, event_bus, handler_name
from api.events.types import PeriodLocked, event
from api.integrations.catalog import configured_extension_ids

LOCKED = event(PeriodLocked(period={"id": "period-1"}, user_id="user-1", company_id="company-1"))


class TestFirstUse:
  def test_wires_once_however_often_the_wiring_runs(self) -> None:
    import api.app  # noqa: F401 (the app's wiring)

    before = {t: [handler_name(h) for h in event_bus.handlers_for(t)] for t in ("period.locked", "document.uploaded", "supplier_invoice.registered")}
    registry.register_all()
    registry.register_all()
    after = {t: [handler_name(h) for h in event_bus.handlers_for(t)] for t in before}
    assert after == before
    assert before["period.locked"] == ["event-log", "webhooks"]

  def test_the_first_event_finds_the_handlers_the_wiring_registers_integrations_included(self) -> None:
    import api.app  # noqa: F401 (the app's wiring)

    # Nothing has been emitted on this process bus by this test: the subscriptions are there before the first event.
    # The core-only build (FORTKNOX_INTEGRATIONS_ENABLED empty) loads no integration handler.
    extraction = ["ext:document-extraction"] if "document-extraction" in configured_extension_ids() else []
    assert [handler_name(h) for h in event_bus.handlers_for("document.uploaded")] == ["event-log", "document-read", "webhooks", *extraction]

  @pytest.mark.asyncio
  async def test_resolves_only_after_every_handler_has_finished(self) -> None:
    bus = EventBus()
    release = asyncio.Event()
    started = asyncio.Event()
    done: list[bool] = []

    async def slow(payload: Any, session: Any) -> None:
      started.set()
      await release.wait()
      done.append(True)

    bus.on("period.locked", slow)
    emitting = asyncio.create_task(bus.emit(LOCKED, session=None))
    await started.wait()
    assert not emitting.done()

    release.set()
    await emitting
    assert done == [True]
