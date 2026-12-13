"""lib/bookkeeping/__tests__/invoice-accrual-booking.test.ts: periodisering booking behaviour. Lines with an accrual
period book their net to the 17xx/29xx interim account instead of the P&L account, while VAT and AR/AP lines stay
untouched, on the supplier registration and credit note and on the customer invoice and credit note.

Accounted mocks the engine (`captured` here) and checkPeriodLock (`period_lock`, the month-end lock state the upplupen
kostnad / intäkt guards read); the real VAT line builder runs, as it does at f55bc8614.
"""

from typing import Any

import pytest
from api.bookkeeping.invoice_entries import create_credit_note_journal_entry, create_invoice_journal_entry
from api.bookkeeping.supplier_invoice_entries import create_supplier_credit_note_entry, create_supplier_invoice_registration_entry
from api.money import round_ore_double, to_double
from api.public_v1 import service as public_v1
from api.tests.bookkeeping.invoice_fakes import Captured
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.fixtures.accounted_rows import make_supplier_invoice
from api.tests.port_manifest import behind_pin

pytestmark = pytest.mark.asyncio

ACCRUAL = {"accrual_period_start": "2026-01-01", "accrual_period_end": "2026-12-31"}


# The upplupen kostnad (29xx) and upplupen intäkt (17xx) guards of f55bc8614 (accruals/accrued-cost-guard.ts) live in
# supplier-invoice-entries.ts (bookkeeping.delta.22) and invoice-entries.ts (bookkeeping.delta.21); their cases are
# behind the pin until those chunks port them. Cases the old-pin builders already pass run unmarked.
SUPPLIER_ENTRIES_HEAD = behind_pin("files", "src/lib/bookkeeping/supplier-invoice-entries.ts", "the upplupen kostnad month-end guard")
INVOICE_ENTRIES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-entries.ts", "the upplupen intäkt month-end guard")

UNLOCKED: dict[str, Any] = {"locked": False, "fiscal_period_id": "period-1"}


class PeriodLock:
  """The mocked checkPeriodLock: each month-end's lock state, the dates it was asked about in call order."""

  def __init__(self) -> None:
    self.dates: list[str] = []
    self.locked: dict[str, dict[str, Any]] = {}

  async def __call__(self, _session: Any, _company_id: Any, date: str) -> dict[str, Any]:
    self.dates.append(date)
    return self.locked.get(date, UNLOCKED)


@pytest.fixture
def period_lock(monkeypatch: pytest.MonkeyPatch) -> PeriodLock:
  lock = PeriodLock()
  monkeypatch.setattr(public_v1, "check_period_lock", lock)
  return lock


@pytest.fixture(autouse=True)
def _owners(captured: Captured, period_lock: PeriodLock, monkeypatch: pytest.MonkeyPatch) -> None:
  fake_supplier_owner_stubs(monkeypatch)


def make_supplier_item(**overrides: Any) -> dict[str, Any]:
  line_total = overrides.get("line_total", 12000)
  vat_rate = overrides.get("vat_rate", 0.25)
  return {
    "id": "si-item-1",
    "supplier_invoice_id": "si-1",
    "sort_order": 0,
    "description": "Företagsförsäkring 2026",
    "quantity": 1,
    "unit": "st",
    "unit_price": line_total,
    "line_total": line_total,
    "account_number": "6310",
    "vat_code": None,
    "vat_rate": vat_rate,
    "vat_amount": overrides["vat_amount"] if "vat_amount" in overrides else round_ore_double(line_total * vat_rate),
    "reverse_charge_rate": None,
    "created_at": "2026-01-15T00:00:00Z",
    **overrides,
  }


def make_customer_invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "user_id": "user-1",
    "customer_id": "cust-1",
    "invoice_number": "F-100",
    "invoice_date": "2026-01-15",
    "due_date": "2026-02-14",
    "currency": "SEK",
    "exchange_rate": None,
    "subtotal": 12000,
    "subtotal_sek": None,
    "vat_amount": 3000,
    "vat_amount_sek": None,
    "total": 15000,
    "total_sek": None,
    "vat_treatment": "standard_25",
    "vat_rate": 25,
    "moms_ruta": "05",
    "status": "sent",
    "paid_at": None,
    "credited_invoice_id": None,
    "document_type": "invoice",
    "created_at": "2026-01-15T00:00:00Z",
    "updated_at": "2026-01-15T00:00:00Z",
    "items": [],
    **overrides,
  }


def make_customer_item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "description": "Serviceavtal 2026",
    "quantity": 1,
    "unit": "st",
    "unit_price": 12000,
    "line_total": 12000,
    "vat_rate": 25,
    "vat_amount": 3000,
    "created_at": "2026-01-15T00:00:00Z",
    **overrides,
  }


def contains(lines: list[dict[str, Any]], account: str, **amounts: float) -> bool:
  """`toContainEqual(expect.objectContaining({account_number, <side>: n}))`."""
  return any(line["account_number"] == account and all(to_double(line[side]) == n for side, n in amounts.items()) for line in lines)


def has_account(lines: list[dict[str, Any]], account: str) -> bool:
  return any(line["account_number"] == account for line in lines)


# supplier invoice registration with periodisering


async def test_supplier_registration_debits_the_17xx_interim_account_instead_of_the_cost_account(captured: Captured) -> None:
  invoice = make_supplier_invoice(id="si-1", subtotal=12000, vat_amount=3000, total=15000)
  items = [make_supplier_item(**ACCRUAL, accrual_balance_account="1730")]
  await create_supplier_invoice_registration_entry({}, "company-1", "user-1", invoice, items, "swedish_business", "Försäkrings AB")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "1730", debit_amount=12000)
  assert not has_account(lines, "6310")
  assert contains(lines, "2641", debit_amount=3000)
  assert contains(lines, "2440", credit_amount=15000)


async def test_supplier_registration_falls_back_to_the_bas_conventional_interim_account(captured: Captured) -> None:
  items = [make_supplier_item(**ACCRUAL, accrual_balance_account=None)]
  await create_supplier_invoice_registration_entry({}, "company-1", "user-1", make_supplier_invoice(id="si-1"), items, "swedish_business")  # type: ignore[arg-type]
  # 6310 försäkring -> 1730 Förutbetalda försäkringspremier
  assert contains(captured.input["lines"], "1730", debit_amount=12000)


async def test_supplier_registration_books_mixed_deferred_and_ordinary_lines_side_by_side(captured: Captured) -> None:
  items = [
    make_supplier_item(**ACCRUAL, accrual_balance_account="1730"),
    make_supplier_item(id="si-item-2", sort_order=1, description="Kontorsmaterial", line_total=500, account_number="6110"),
  ]
  await create_supplier_invoice_registration_entry({}, "company-1", "user-1", make_supplier_invoice(id="si-1"), items, "swedish_business")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "1730", debit_amount=12000)
  assert contains(lines, "6110", debit_amount=500)


# supplier invoice registration with an upplupen kostnad (29xx): July-September electricity on an invoice dated
# 2026-10-05. The registration clears 2990 with the net; moms stays on the invoice date (Dr 2641), and the months
# themselves book Dr 5020 / Cr 2990 on their last days afterwards (accruals service).


def accrued_cost_invoice(**overrides: Any) -> dict[str, Any]:
  return make_supplier_invoice(id="si-1", invoice_date="2026-10-05", subtotal=3000, vat_amount=750, total=3750, **overrides)


def accrued_cost_items() -> list[dict[str, Any]]:
  return [
    make_supplier_item(
      description="El juli-september",
      account_number="5020",
      line_total=3000,
      accrual_period_start="2026-07-01",
      accrual_period_end="2026-09-30",
      accrual_balance_account="2990",
    )
  ]


def matches_refusal(exc: BaseException, code: str, blocked: list[dict[str, Any]] | None = None) -> bool:
  """`rejects.toMatchObject({ code, blocked: [...] })`: the array matches element by element, each a subset."""
  if getattr(exc, "code", None) != code:
    return False
  if blocked is None:
    return True
  seen = getattr(exc, "blocked", None)
  return (
    isinstance(seen, list) and len(seen) == len(blocked) and all(all(row.get(k) == v for k, v in want.items()) for row, want in zip(seen, blocked, strict=True))
  )


@SUPPLIER_ENTRIES_HEAD
async def test_accrued_cost_debits_2990_with_the_net_and_keeps_the_moms_and_2440_on_the_invoice_date(captured: Captured, period_lock: PeriodLock) -> None:
  await create_supplier_invoice_registration_entry({}, "company-1", "user-1", accrued_cost_invoice(), accrued_cost_items(), "swedish_business", "Elbolaget")  # type: ignore[arg-type]
  input_ = captured.input
  lines = input_["lines"]
  assert input_["entry_date"] == "2026-10-05"
  assert contains(lines, "2990", debit_amount=3000)
  assert not has_account(lines, "5020")
  assert contains(lines, "2641", debit_amount=750)
  assert contains(lines, "2440", credit_amount=3750)
  # Every month-end was checked before anything was posted.
  assert period_lock.dates == ["2026-07-31", "2026-08-31", "2026-09-30"]


@SUPPLIER_ENTRIES_HEAD
async def test_accrued_cost_refuses_the_whole_registration_posting_nothing_when_one_of_the_months_is_locked(
  captured: Captured, period_lock: PeriodLock
) -> None:
  period_lock.locked["2026-09-30"] = {"locked": True, "reason": "company_lock_date_covers"}
  with pytest.raises(Exception) as refused:
    await create_supplier_invoice_registration_entry({}, "company-1", "user-1", accrued_cost_invoice(), accrued_cost_items(), "swedish_business")  # type: ignore[arg-type]
  assert matches_refusal(refused.value, "SI_ACCRUED_COST_PERIOD_LOCKED", [{"date": "2026-09-30", "reason": "company_lock_date_covers"}])
  assert captured.inputs == []


@SUPPLIER_ENTRIES_HEAD
async def test_accrued_cost_refuses_a_29xx_period_reaching_the_invoice_month_even_when_the_stored_row_skipped_validation(
  captured: Captured,
) -> None:
  # The invoice date moved back into the period after registration (a deferred invoice edited before Bokför).
  moved_back = {**accrued_cost_invoice(), "invoice_date": "2026-09-15"}
  with pytest.raises(Exception) as refused:
    await create_supplier_invoice_registration_entry({}, "company-1", "user-1", moved_back, accrued_cost_items(), "swedish_business")  # type: ignore[arg-type]
  assert matches_refusal(refused.value, "SI_ACCRUED_COST_PERIOD_INVALID")
  assert captured.inputs == []


async def test_accrued_cost_credit_note_credits_2990_back_with_the_original_rows(captured: Captured) -> None:
  credit_note = make_supplier_invoice(id="si-credit-1", is_credit_note=True, invoice_date="2026-11-02")
  await create_supplier_credit_note_entry({}, "company-1", "user-1", credit_note, accrued_cost_items(), "swedish_business")  # type: ignore[arg-type]
  assert contains(captured.input["lines"], "2990", credit_amount=3000)


# supplier credit note with periodisering


async def test_supplier_credit_note_credits_the_interim_account_given_the_original_deferred_items(captured: Captured) -> None:
  credit_note = make_supplier_invoice(id="si-credit-1", is_credit_note=True)
  original_items = [make_supplier_item(**ACCRUAL, accrual_balance_account="1730")]
  await create_supplier_credit_note_entry({}, "company-1", "user-1", credit_note, original_items, "swedish_business")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "1730", credit_amount=12000)
  assert not has_account(lines, "6310")
  assert contains(lines, "2440", debit_amount=15000)


# customer invoice with periodisering


async def test_customer_invoice_credits_29xx_instead_of_revenue_output_vat_untouched(captured: Captured) -> None:
  invoice = make_customer_invoice(items=[make_customer_item(**ACCRUAL, accrual_balance_account="2970")])
  await create_invoice_journal_entry({}, "company-1", "user-1", invoice, "aktiebolag")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "1510", debit_amount=15000)
  assert contains(lines, "2970", credit_amount=12000)
  assert not has_account(lines, "3001")
  assert contains(lines, "2611", credit_amount=3000)


async def test_customer_invoice_keeps_ordinary_lines_on_revenue_accounts_next_to_deferred_lines(captured: Captured) -> None:
  invoice = make_customer_invoice(
    subtotal=13000,
    vat_amount=3250,
    total=16250,
    items=[
      make_customer_item(**ACCRUAL, accrual_balance_account="2970"),
      make_customer_item(id="item-2", sort_order=1, description="Konsulttimmar", unit_price=1000, line_total=1000, vat_amount=250),
    ],
  )
  await create_invoice_journal_entry({}, "company-1", "user-1", invoice, "aktiebolag")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "2970", credit_amount=12000)
  assert contains(lines, "3001", credit_amount=1000)


async def test_customer_invoice_never_defers_reverse_charge_lines(captured: Captured) -> None:
  invoice = make_customer_invoice(
    vat_treatment="reverse_charge",
    vat_amount=0,
    total=12000,
    items=[make_customer_item(vat_rate=0, vat_amount=0, **ACCRUAL, accrual_balance_account="2970")],
  )
  await create_invoice_journal_entry({}, "company-1", "user-1", invoice, "aktiebolag")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "3308", credit_amount=12000)
  assert not has_account(lines, "2970")


# customer invoice with an upplupen intäkt (17xx, #62): August-September consulting invoiced in October. The invoice
# credits 1790 instead of revenue (the months book Dr 1790 / Cr 3001 on their own last days); moms stays on the
# invoice date.


def accrued_income_invoice(**overrides: Any) -> dict[str, Any]:
  return make_customer_invoice(
    **{
      "invoice_date": "2026-10-15",
      "subtotal": 20000,
      "vat_amount": 5000,
      "total": 25000,
      "items": [
        make_customer_item(
          description="Konsultation augusti-september",
          unit_price=20000,
          line_total=20000,
          vat_amount=5000,
          accrual_period_start="2026-08-01",
          accrual_period_end="2026-09-30",
          accrual_balance_account="1790",
        )
      ],
      **overrides,
    }
  )


@INVOICE_ENTRIES_HEAD
async def test_accrued_income_credits_1790_with_the_net_and_keeps_1510_and_the_moms_on_the_invoice_date(captured: Captured, period_lock: PeriodLock) -> None:
  await create_invoice_journal_entry({}, "company-1", "user-1", accrued_income_invoice(), "aktiebolag")  # type: ignore[arg-type]
  input_ = captured.input
  lines = input_["lines"]
  assert input_["entry_date"] == "2026-10-15"
  assert contains(lines, "1510", debit_amount=25000)
  assert contains(lines, "1790", credit_amount=20000)
  assert not has_account(lines, "3001")
  assert contains(lines, "2611", credit_amount=5000)
  # Every month-end was checked before anything was posted.
  assert period_lock.dates == ["2026-08-31", "2026-09-30"]


@INVOICE_ENTRIES_HEAD
async def test_accrued_income_refuses_the_whole_booking_posting_nothing_when_one_of_the_months_is_locked(captured: Captured, period_lock: PeriodLock) -> None:
  period_lock.locked["2026-08-31"] = {"locked": True, "reason": "period_locked_at_set", "fiscal_period_id": "period-1"}
  with pytest.raises(Exception) as refused:
    await create_invoice_journal_entry({}, "company-1", "user-1", accrued_income_invoice(), "aktiebolag")  # type: ignore[arg-type]
  assert matches_refusal(refused.value, "INVOICE_ACCRUED_INCOME_PERIOD_LOCKED", [{"date": "2026-08-31", "reason": "period_locked_at_set"}])
  assert captured.inputs == []


@INVOICE_ENTRIES_HEAD
async def test_accrued_income_refuses_a_17xx_period_reaching_the_invoice_month(captured: Captured) -> None:
  # The invoice date moved back after the draft.
  with pytest.raises(Exception) as refused:
    await create_invoice_journal_entry({}, "company-1", "user-1", accrued_income_invoice(invoice_date="2026-09-20"), "aktiebolag")  # type: ignore[arg-type]
  assert matches_refusal(refused.value, "INVOICE_ACCRUED_INCOME_PERIOD_INVALID")
  assert captured.inputs == []


async def test_accrued_income_books_user_edited_lines_as_reviewed_without_the_month_check(captured: Captured, period_lock: PeriodLock) -> None:
  custom_lines = [
    {"account_number": "1510", "debit_amount": 25000, "credit_amount": 0},
    {"account_number": "3001", "debit_amount": 0, "credit_amount": 20000},
    {"account_number": "2611", "debit_amount": 0, "credit_amount": 5000},
  ]
  await create_invoice_journal_entry({}, "company-1", "user-1", accrued_income_invoice(), "aktiebolag", None, {"customLines": custom_lines})  # type: ignore[arg-type]
  assert period_lock.dates == []
  assert len(captured.inputs) == 1


async def test_accrued_income_credit_note_debits_1790_back_with_the_original_rows(captured: Captured) -> None:
  credit_note = make_customer_invoice(
    id="kr-2",
    invoice_number="KR-F-101",
    invoice_date="2026-11-02",
    subtotal=-20000,
    vat_amount=-5000,
    total=-25000,
    credited_invoice_id="inv-1",
    items=[
      make_customer_item(
        id="kr-item-2",
        invoice_id="kr-2",
        quantity=-1,
        unit_price=20000,
        line_total=-20000,
        vat_amount=-5000,
        accrual_period_start="2026-08-01",
        accrual_period_end="2026-09-30",
        accrual_balance_account="1790",
      )
    ],
  )
  await create_credit_note_journal_entry({}, "company-1", "user-1", credit_note, "aktiebolag", "Kund AB", "A-43")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "1790", debit_amount=20000)
  assert contains(lines, "1510", credit_amount=25000)


# customer credit note with periodisering


async def test_customer_credit_note_debits_the_interim_account_via_the_copied_accrual_fields(captured: Captured) -> None:
  credit_note = make_customer_invoice(
    id="kr-1",
    invoice_number="KR-F-100",
    subtotal=-12000,
    vat_amount=-3000,
    total=-15000,
    credited_invoice_id="inv-1",
    items=[make_customer_item(id="kr-item-1", invoice_id="kr-1", quantity=-1, line_total=-12000, vat_amount=-3000, **ACCRUAL, accrual_balance_account="2970")],
  )
  await create_credit_note_journal_entry({}, "company-1", "user-1", credit_note, "aktiebolag", "Kund AB", "A-42")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "2970", debit_amount=12000)
  assert not has_account(lines, "3001")
  assert contains(lines, "1510", credit_amount=15000)
