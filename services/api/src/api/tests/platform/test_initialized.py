"""Port of src/lib/__tests__/initialized.test.ts against api.common.init.ensure_initialized, which replaces
lib/initialized.ts (DECISIONS 2026-12-08, platform.api.10).

Accounted's loader contract has two halves. One load, retried after a failure, holds here: those cases are below.
The registered loader, the warning without one, the background start and one loader across module copies have no
counterpart: the API app and the worker call ensure_initialized() at their start, synchronously, and a module is
imported once per process.
"""

import pytest
from api.common import init


@pytest.fixture
def fresh(monkeypatch: pytest.MonkeyPatch) -> list[int]:
  """A process that has not initialised yet; the returned list counts the loads (the observability step)."""
  loads: list[int] = []
  monkeypatch.setattr(init, "_initialized", False)
  monkeypatch.setattr(init, "ensure_observability", lambda: loads.append(1))
  monkeypatch.setattr(init, "configure_email_service", lambda: None)
  return loads


class TestEnsureInitialized:
  def test_runs_the_load_once_however_many_callers_ask_and_not_again_after_it_finished(self, fresh: list[int]) -> None:
    init.ensure_initialized()
    init.ensure_initialized()
    init.ensure_initialized()
    assert len(fresh) == 1

  def test_raises_for_a_caller_whose_load_failed_and_runs_the_load_again_for_the_next_caller(self, fresh: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[int] = []

    def fail_once() -> None:
      attempts.append(1)
      if len(attempts) == 1:
        raise RuntimeError("missing env")

    monkeypatch.setattr(init, "configure_email_service", fail_once)
    with pytest.raises(RuntimeError, match="missing env"):
      init.ensure_initialized()
    init.ensure_initialized()
    init.ensure_initialized()
    assert len(attempts) == 2

  def test_a_load_that_raises_is_a_failed_load(self, fresh: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> None:
      raise RuntimeError("boom")

    monkeypatch.setattr(init, "ensure_observability", boom)
    with pytest.raises(RuntimeError, match="boom"):
      init.ensure_initialized()
    assert init._initialized is False
