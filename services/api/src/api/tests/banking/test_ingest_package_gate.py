"""Port of src/lib/transactions/__tests__/ingest-package-gate.test.ts (6)."""

from pathlib import Path
from typing import Any, cast

import pytest
from api.common.composition.ingest_matchers import INGEST_MATCHERS
from api.common.switches import _env
from api.companies.modules import packages_off
from api.settings import Settings, settings
from api.transactions.ingest_matcher import INGEST_POOL_OWNERS
from api.transactions.ingest_package_gate import RUN_EVERY_MATCHER, gate_ingest_matchers, ingest_package_gating_enabled, read_ingest_package_gate

SESSION = cast(Any, object())
COMPANY = "company-1"
CUSTOMER, SUPPLIER = "customer-invoices", "supplier-invoices-and-payments"


@pytest.fixture
def off(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Any], list[Any]]:
  """(the answers read_packages_off gives, its calls)."""
  answers: list[Any] = []
  calls: list[Any] = []

  async def read(*args: Any) -> Any:
    calls.append(args)
    return answers.pop(0)

  monkeypatch.setattr(packages_off, "read_packages_off", read)
  return answers, calls


def ids(matchers: Any) -> list[str]:
  return [m.id for m in matchers]


def test_gating_is_off_unless_the_variable_is_true_or_1(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "INGEST_PACKAGE_GATING", "")
  assert ingest_package_gating_enabled() is False
  for value in ("", "false", "0", "yes", "on"):
    monkeypatch.setattr(settings, "INGEST_PACKAGE_GATING", value)
    assert ingest_package_gating_enabled() is False, value
  for value in ("true", "TRUE", "1", " true "):
    monkeypatch.setattr(settings, "INGEST_PACKAGE_GATING", value)
    assert ingest_package_gating_enabled() is True, value


@pytest.mark.parametrize("source", ["env_file", "environment"])
def test_the_documented_variable_switches_gating_on(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str) -> None:
  monkeypatch.delenv("FORTKNOX_INGEST_PACKAGE_GATING", raising=False)
  env_file = tmp_path / ".env"
  env_file.write_text("FORTKNOX_INGEST_PACKAGE_GATING=true\n" if source == "env_file" else "")
  if source == "environment":
    monkeypatch.setenv("FORTKNOX_INGEST_PACKAGE_GATING", "true")
  monkeypatch.setattr(_env, "settings", Settings(_env_file=env_file))  # ty: ignore[unknown-argument]
  assert ingest_package_gating_enabled() is True


@pytest.mark.asyncio
class TestReadIngestPackageGate:
  async def test_asks_about_the_packages_that_own_a_matcher_once(self, off: Any) -> None:
    answers, calls = off
    answers.append(frozenset())
    await read_ingest_package_gate(SESSION, COMPANY, INGEST_MATCHERS)
    assert calls == [(SESSION, COMPANY, [CUSTOMER, SUPPLIER])]

  async def test_skips_nothing_when_every_package_is_on_or_the_switch_read_failed(self, off: Any) -> None:
    off[0].extend([frozenset(), None])
    assert await read_ingest_package_gate(SESSION, COMPANY, INGEST_MATCHERS) is RUN_EVERY_MATCHER
    assert await read_ingest_package_gate(SESSION, COMPANY, INGEST_MATCHERS) is RUN_EVERY_MATCHER

  async def test_skips_the_modules_of_a_package_that_is_fully_off_and_their_pools(self, off: Any) -> None:
    off[0].append(frozenset({CUSTOMER}))
    gate = await read_ingest_package_gate(SESSION, COMPANY, INGEST_MATCHERS)
    assert gate.off == {CUSTOMER}
    assert gate.skips("invoicing")
    assert gate.skips("collections")
    assert gate.skips(INGEST_POOL_OWNERS["customer_invoices"])
    assert not gate.skips(INGEST_POOL_OWNERS["supplier_invoices"])
    assert not gate.skips("payments")
    # Bokföring and the modules outside every package are never skipped.
    assert not gate.skips("transactions")
    assert not gate.skips("platform")

  async def test_drops_the_matchers_of_a_skipped_package_and_keeps_the_rest_in_their_order(self, off: Any) -> None:
    off[0].extend([frozenset({CUSTOMER}), frozenset({SUPPLIER})])
    customer_off = await read_ingest_package_gate(SESSION, COMPANY, INGEST_MATCHERS)
    assert ids(gate_ingest_matchers(INGEST_MATCHERS, customer_off)) == ["payment-order", "supplier-invoice"]
    supplier_off = await read_ingest_package_gate(SESSION, COMPANY, INGEST_MATCHERS)
    assert ids(gate_ingest_matchers(INGEST_MATCHERS, supplier_off)) == ["customer-invoice", "rot-rut-payout", "rot-rut-payout-set", "collections-sweep"]
    assert supplier_off.skips(INGEST_POOL_OWNERS["supplier_invoices"])


def test_keeps_the_list_itself_when_nothing_is_skipped() -> None:
  assert gate_ingest_matchers(INGEST_MATCHERS, RUN_EVERY_MATCHER) is INGEST_MATCHERS
