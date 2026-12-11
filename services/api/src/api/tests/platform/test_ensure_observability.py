"""Port of src/lib/analytics/__tests__/ensure-observability.test.ts (ported early by platform.delta.07)."""

import sys
from types import ModuleType
from typing import Any

import pytest
from api.common.analytics import ensure_observability as module
from api.settings import settings


class Registrations:
  def __init__(self) -> None:
    self.sinks: list[Any] = []

  def __call__(self, sink: Any) -> None:
    self.sinks.append(sink)


@pytest.fixture
def registered(monkeypatch: pytest.MonkeyPatch) -> Registrations:
  spy = Registrations()
  monkeypatch.setattr(module, "register_observability_sink", spy)
  # A fresh module state per test: the once-per-process flag lives in module state.
  monkeypatch.setattr(module, "_ensured", False)
  return spy


def configure(monkeypatch: pytest.MonkeyPatch, *, self_hosted: str, token: str) -> None:
  monkeypatch.setattr(settings, "SELF_HOSTED", self_hosted)
  monkeypatch.setattr(settings, "POSTHOG_PROJECT_TOKEN", token)


class TestEnsureObservability:
  def test_registers_the_posthog_sink_when_analytics_is_enabled(self, monkeypatch: pytest.MonkeyPatch, registered: Registrations) -> None:
    configure(monkeypatch, self_hosted="false", token="phc_test")
    module.ensure_observability()
    assert len(registered.sinks) == 1
    assert registered.sinks[0].name == "posthog"

  def test_registers_once_however_often_it_is_called(self, monkeypatch: pytest.MonkeyPatch, registered: Registrations) -> None:
    configure(monkeypatch, self_hosted="false", token="phc_test")
    module.ensure_observability()
    module.ensure_observability()
    module.ensure_observability()
    assert len(registered.sinks) == 1

  def test_leaves_the_no_op_sink_in_place_without_a_posthog_token(self, monkeypatch: pytest.MonkeyPatch, registered: Registrations) -> None:
    configure(monkeypatch, self_hosted="false", token="")
    module.ensure_observability()
    assert registered.sinks == []

  def test_never_registers_on_a_self_hosted_instance_even_with_a_token(self, monkeypatch: pytest.MonkeyPatch, registered: Registrations) -> None:
    configure(monkeypatch, self_hosted="true", token="phc_test")
    module.ensure_observability()
    assert registered.sinks == []


class FakeAdapter:
  name = "posthog"

  def __init__(self) -> None:
    self.calls: list[tuple[str, tuple[Any, ...]]] = []

  def capture_exception(self, error: Any, context: Any) -> None:
    self.calls.append(("capture_exception", (error, context)))

  def capture_message(self, message: str, level: str, context: Any) -> None:
    self.calls.append(("capture_message", (message, level, context)))

  async def flush(self, timeout_ms: int | None = None) -> bool:
    self.calls.append(("flush", (timeout_ms,)))
    return True


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeAdapter, list[int]]:
  """The adapter module as the lazy sink imports it, counting its loads."""
  fake = FakeAdapter()
  loads: list[int] = []
  stand_in = ModuleType(module._ADAPTER_MODULE)

  def __getattr__(name: str) -> Any:
    if name != "posthog_sink":
      raise AttributeError(name)
    loads.append(1)
    return fake

  stand_in.__getattr__ = __getattr__  # type: ignore[method-assign]
  monkeypatch.setitem(sys.modules, module._ADAPTER_MODULE, stand_in)
  return fake, loads


class TestTheLazilyLoadedPostHogSink:
  @pytest.mark.asyncio
  async def test_loads_the_adapter_only_when_the_first_event_arrives(self, adapter: tuple[FakeAdapter, list[int]]) -> None:
    fake, loads = adapter
    sink = module.create_lazy_posthog_sink()
    assert await sink.flush() is True
    assert loads == []

    sink.capture_exception({"message": "boom"}, {"module": "test"})
    assert fake.calls == [("capture_exception", ({"message": "boom"}, {"module": "test"}))]
    assert len(loads) == 1

  @pytest.mark.asyncio
  async def test_flush_ships_what_was_captured_before_it_then_drains_the_adapter(self, adapter: tuple[FakeAdapter, list[int]]) -> None:
    fake, _ = adapter
    sink = module.create_lazy_posthog_sink()
    sink.capture_exception({"message": "first"}, {})
    sink.capture_message("second", "error", {"alert": True})

    assert await sink.flush(500) is True

    assert fake.calls == [
      ("capture_exception", ({"message": "first"}, {})),
      ("capture_message", ("second", "error", {"alert": True})),
      ("flush", (500,)),
    ]
