"""Port of lib/bookkeeping/accruals/__tests__/from-invoices.test.ts (4 cases) plus extras on the idempotency, the
failure count and the never-deferred reverse-charge line. createAccrualSchedule is replaced as the TS mocked it; the
existing-schedule lookup runs against the real database. Owner stubs (invoicing's toSingleLine and
getVatTreatmentForRate, ledger's mergeDimensionBags and resolveSekAmount) are faked with their TS bodies while they
are stubs."""

import re
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.accounts import service as currency
from api.bookkeeping import accruals_service
from api.bookkeeping.accruals_from_invoices import ScheduleCreationResult, create_schedules_for_customer_invoice, create_schedules_for_supplier_invoice
from api.dimensions import service as dimensions
from api.invoices import service as invoicing
from api.money import js_round2
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, normalize_line_dimensions
from api.tests.bookkeeping.journal_fixtures import Calls, replace
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.tenancy.conftest import fake_while_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def to_single_line(value: str | None) -> str:
  """display.ts toSingleLine."""
  return re.sub(r"\s+", " ", value or "").strip()


def get_vat_treatment_for_rate(rate: float) -> str:
  """vat-rules.ts getVatTreatmentForRate."""
  return {25: "standard_25", 12: "reduced_12", 6: "reduced_6", 0: "exempt"}.get(rate, "standard_25")  # type: ignore[call-overload]


def merge_dimension_bags(base: dict[str, str] | None = None, override: dict[str, str] | None = None) -> dict[str, str] | None:
  """dimension-resolver.ts mergeDimensionBags."""
  if not base and not override:
    return None
  merged = normalize_line_dimensions({"dimensions": {**(base or {}), **(override or {})}})
  return merged or None


def resolve_sek_amount(amount: Any, amount_sek: Any, currency_code: str | None, exchange_rate: Any) -> Any:
  """currency-utils.ts resolveSekAmount (resolveSekAmountOrNull ?? amount)."""
  if not currency_code or currency_code == "SEK":
    return amount
  if amount_sek is not None:
    return js_round2(amount_sek)
  if exchange_rate and exchange_rate > 0:
    return js_round2(Decimal(str(amount)) * Decimal(str(exchange_rate)))
  return amount


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)
  fake_while_stubbed(monkeypatch, invoicing, "to_single_line", to_single_line, "x")
  fake_while_stubbed(monkeypatch, invoicing, "get_vat_treatment_for_rate", get_vat_treatment_for_rate, 25)
  fake_while_stubbed(monkeypatch, dimensions, "merge_dimension_bags", merge_dimension_bags, None, None)
  fake_while_stubbed(monkeypatch, currency, "resolve_sek_amount", resolve_sek_amount, 1, None, "SEK", None)


@pytest.fixture
def schedules(monkeypatch: pytest.MonkeyPatch) -> Calls:
  return replace(monkeypatch, accruals_service, "create_accrual_schedule", returns={"id": "sched-1"})


def supplier_invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": str(uuid4()),
    "supplier_invoice_number": "F-100",
    "invoice_date": "2026-01-15",
    "currency": "SEK",
    "exchange_rate": None,
    "default_dimensions": None,
    **overrides,
  }


def supplier_item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": str(uuid4()),
    "description": "Försäkring 2026",
    "line_total": 12000,
    "account_number": "6310",
    "vat_rate": 0.25,
    "accrual_period_start": "2026-01-01",
    "accrual_period_end": "2026-12-31",
    "accrual_balance_account": "1730",
    **overrides,
  }


def customer_invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": str(uuid4()),
    "invoice_number": "1001",
    "invoice_date": "2026-01-15",
    "status": "sent",
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "default_dimensions": None,
    **overrides,
  }


def invoice_item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": str(uuid4()),
    "description": "Serviceavtal 2026",
    "line_total": 12000,
    "vat_rate": 25,
    "accrual_period_start": "2026-01-01",
    "accrual_period_end": "2026-12-31",
    "accrual_balance_account": "2970",
    **overrides,
  }


async def company(session: AsyncSession) -> Seeded:
  return await seed_company(session)


class TestCreateSchedulesForSupplierInvoice:
  async def test_passes_the_invoice_default_merged_with_the_item_bag_as_the_spec_dimensions(self, session: AsyncSession, schedules: Calls) -> None:
    s = await company(session)
    invoice = supplier_invoice(default_dimensions={"1": "KS01", "6": "P000"})
    result = await create_schedules_for_supplier_invoice(session, s.company_id, s.user_id, invoice, [supplier_item(dimensions={"6": "P001"})], "je-origin")
    assert result == ScheduleCreationResult(created=1, failed=0)
    # Item bag wins per key over the invoice default: the registration entry's interim 17xx line merges the same way.
    args, kwargs = schedules.args[0], schedules.kwargs[0]
    assert args[1:3] == (s.company_id, s.user_id)
    assert args[3].dimensions == {"1": "KS01", "6": "P001"}
    assert kwargs == {"origin_journal_entry_id": "je-origin", "posting_floor_date": "2026-01-15"}

  async def test_passes_undefined_dimensions_when_neither_invoice_nor_item_is_tagged(self, session: AsyncSession, schedules: Calls) -> None:
    s = await company(session)
    await create_schedules_for_supplier_invoice(session, s.company_id, s.user_id, supplier_invoice(), [supplier_item()], "je-origin")
    spec = schedules.args[0][3]
    assert spec.dimensions is None
    # Extra: the rest of the spec.
    assert (spec.direction, spec.balance_account, spec.target_account, spec.total_amount_sek) == ("expense", "1730", "6310", 12000)
    assert spec.description == "Försäkring 2026 (leverantörsfaktura F-100)"

  async def test_skips_lines_already_scheduled_and_lines_without_a_period(self, session: AsyncSession, schedules: Calls) -> None:
    """Extra: idempotent per line (a retried call never double-schedules); a line without a period is not deferred."""
    s = await company(session)
    await session.execute(text("ALTER TABLE accrual_schedules DROP CONSTRAINT IF EXISTS accrual_schedules_supplier_invoice_id_fkey"))
    await session.execute(text("ALTER TABLE accrual_schedules DROP CONSTRAINT IF EXISTS accrual_schedules_supplier_invoice_item_id_fkey"))
    invoice = supplier_invoice()
    done = supplier_item()
    await session.execute(
      text("""
        INSERT INTO accrual_schedules (company_id, user_id, direction, supplier_invoice_id, supplier_invoice_item_id, balance_account, target_account,
                                       total_amount, period_start, period_end, months, status)
        VALUES (:c, :u, 'expense', :si, :item, '1730', '6310', 12000, '2026-01-01', '2026-12-31', 12, 'active')
      """),
      {"c": s.company_id, "u": s.user_id, "si": invoice["id"], "item": done["id"]},
    )
    fresh = supplier_item(account_number="5010", accrual_balance_account=None)
    result = await create_schedules_for_supplier_invoice(
      session, s.company_id, s.user_id, invoice, [done, fresh, supplier_item(accrual_period_start=None)], "je-origin"
    )
    assert result == ScheduleCreationResult(created=1, failed=0)
    assert [a[3].supplier_invoice_item_id for a in schedules.args] == [fresh["id"]]
    assert schedules.args[0][3].balance_account == "1710"  # suggestBalanceAccount: rent on 5010 → 1710

  async def test_counts_a_failed_line_and_goes_on(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Extra: failures are logged and counted, never raised (the origin entry is already committed)."""
    s = await company(session)
    replace(monkeypatch, accruals_service, "create_accrual_schedule", raises=RuntimeError("boom"))
    result = await create_schedules_for_supplier_invoice(session, s.company_id, s.user_id, supplier_invoice(), [supplier_item(), supplier_item()], "je")
    assert result == ScheduleCreationResult(created=0, failed=2)


class TestCreateSchedulesForCustomerInvoice:
  async def test_passes_the_invoice_default_merged_with_the_item_bag_as_the_spec_dimensions(self, session: AsyncSession, schedules: Calls) -> None:
    s = await company(session)
    invoice = customer_invoice(default_dimensions={"1": "KS01"})
    result = await create_schedules_for_customer_invoice(session, s.company_id, s.user_id, invoice, [invoice_item(dimensions={"6": "P001"})], "je-origin")
    assert result == ScheduleCreationResult(created=1, failed=0)
    spec = schedules.args[0][3]
    assert (spec.direction, spec.dimensions) == ("revenue", {"1": "KS01", "6": "P001"})
    # Extra: the 25 % line books on 3001 and keeps its explicit 29xx account.
    assert (spec.target_account, spec.balance_account) == ("3001", "2970")

  async def test_collapses_a_multi_line_description_to_one_line_of_voucher_text(self, session: AsyncSession, schedules: Calls) -> None:
    s = await company(session)
    invoice = customer_invoice(invoice_number="1042")
    await create_schedules_for_customer_invoice(session, s.company_id, s.user_id, invoice, [invoice_item(description="Konsultation\nSeptember 2026")], "je")
    assert schedules.args[0][3].description == "Konsultation September 2026 (faktura 1042)"

  async def test_never_defers_a_reverse_charge_line_text_lines_or_deductions(self, session: AsyncSession, schedules: Calls) -> None:
    """Extra: reverse_charge/export keep their statutory account (ruta 39/40); text and ROT/RUT lines are skipped."""
    s = await company(session)
    invoice = customer_invoice(vat_treatment="reverse_charge")
    items = [invoice_item(vat_rate=0), invoice_item(line_type="text"), invoice_item(deduction_type="rot")]
    result = await create_schedules_for_customer_invoice(session, s.company_id, s.user_id, invoice, items, "je")
    assert result == ScheduleCreationResult(created=0, failed=0)
    assert schedules.args == []
    # An item's own revenue account wins for an ordinary domestic rate.
    await create_schedules_for_customer_invoice(session, s.company_id, s.user_id, customer_invoice(), [invoice_item(revenue_account="3041")], "je")
    assert schedules.args[0][3].target_account == "3041"
