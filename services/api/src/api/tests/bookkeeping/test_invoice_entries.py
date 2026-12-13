"""lib/bookkeeping/__tests__/invoice-entries.test.ts: the customer-invoice verifikat (registration, credit note,
kontantmetoden payment, accrual payment) as createJournalEntry is called with it.

As in the TS, the engine's findFiscalPeriod / createJournalEntry are replaced (`captured`) and the input is read back;
the real generateSalesVatLines runs (its numbers are the TS mock's). The payment cases bookkeeping.api.01 ported early
against the real database stay in test_accruals_service.py; here they run as the TS ran them.
"""

import importlib
from decimal import Decimal as D
from typing import Any

import pytest
from api.bookkeeping.invoice_entries import (
  InvoiceFxRateMissingError,
  create_credit_note_journal_entry,
  create_invoice_cash_entry,
  create_invoice_journal_entry,
  create_invoice_payment_journal_entry,
  get_output_vat_account,
  get_revenue_account,
)
from api.bookkeeping.invoice_lines import generate_rot_rut_lines
from api.money import round_ore, to_double
from api.tests.bookkeeping.invoice_fakes import Captured, make_invoice, make_item
from api.tests.port_manifest import behind_pin

INVOICE_LINES_HEAD = behind_pin(
  "files", "src/lib/bookkeeping/invoice-lines.ts", "generateRotRutLines books the deduction the row stores, whole kronor when unsaved"
)
INVOICE_ENTRIES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-entries.ts", "buildInvoicePaymentLines clears what 1510 carries (carried_sek)")


def build_invoice_payment_lines(*args: Any) -> dict[str, Any]:
  """buildInvoicePaymentLines, new in invoice-entries.ts at f55bc8614: resolved when called, so the cases fail on its
  absence until bookkeeping.delta.21 ports it."""
  return importlib.import_module("api.bookkeeping.invoice_entries").build_invoice_payment_lines(*args)


def rows(lines: list[dict[str, Any]]) -> list[list[Any]]:
  return [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in lines]


def find(input_: dict[str, Any], account: str) -> dict[str, Any] | None:
  return next((line for line in input_["lines"] if line["account_number"] == account), None)


def lines_on(input_: dict[str, Any], account: str) -> list[dict[str, Any]]:
  return [line for line in input_["lines"] if line["account_number"] == account]


def dsum(lines: list[dict[str, Any]], side: str) -> float:
  """`lines.reduce((s, l) => s + l[side], 0)` in doubles."""
  total = 0.0
  for line in lines:
    total = total + to_double(line[side])
  return total


async def register(invoice: dict[str, Any], entity_type: str = "enskild_firma", customer_name: str | None = None) -> Any:
  return await create_invoice_journal_entry(None, "company-1", "user-1", invoice, entity_type, customer_name)  # type: ignore[arg-type]


async def credit(credit_note: dict[str, Any], entity_type: str = "enskild_firma", customer_name: str | None = None, ref: str | None = None) -> Any:
  return await create_credit_note_journal_entry(None, "company-1", "user-1", credit_note, entity_type, customer_name, ref)  # type: ignore[arg-type]


async def cash(invoice: dict[str, Any], date: str = "2024-07-01", entity_type: str = "enskild_firma", customer_name: str | None = None, **kw: Any) -> Any:
  """createInvoiceCashEntry; at f55bc8614 the settlement account is required, and the cases name 1930."""
  kw.setdefault("settlement_account_number", "1930")
  return await create_invoice_cash_entry(None, "company-1", "user-1", invoice, date, entity_type, customer_name, **kw)  # type: ignore[arg-type]


async def pay(invoice: dict[str, Any], date: str = "2024-07-01", *args: Any, **kw: Any) -> Any:
  """createInvoicePaymentJournalEntry; at f55bc8614 the settlement account is required, and the cases name 1930."""
  if len(args) < 4:
    kw.setdefault("settlement_account_number", "1930")
  return await create_invoice_payment_journal_entry(None, "company-1", "user-1", invoice, date, *args, **kw)  # type: ignore[arg-type]


def no_negative_sides(lines: list[dict[str, Any]]) -> None:
  for line in lines:
    assert line["debit_amount"] >= 0
    assert line["credit_amount"] >= 0


# ── getRevenueAccount / getOutputVatAccount ──────────────────────────────────────────────────────────────────────


class TestGetRevenueAccount:
  def test_standard_25_returns_3001(self) -> None:
    assert get_revenue_account("standard_25") == "3001"

  def test_reduced_12_returns_3002(self) -> None:
    assert get_revenue_account("reduced_12") == "3002"

  def test_reduced_6_returns_3003(self) -> None:
    assert get_revenue_account("reduced_6") == "3003"

  def test_reverse_charge_returns_3308(self) -> None:
    assert get_revenue_account("reverse_charge") == "3308"

  def test_export_returns_3305(self) -> None:
    assert get_revenue_account("export") == "3305"

  def test_exempt_defaults_to_3100_for_enskild_firma(self) -> None:
    assert get_revenue_account("exempt") == "3100"
    assert get_revenue_account("exempt", "enskild_firma") == "3100"

  def test_exempt_returns_3004_for_aktiebolag(self) -> None:
    assert get_revenue_account("exempt", "aktiebolag") == "3004"

  def test_entity_type_does_not_affect_non_exempt_treatments(self) -> None:
    assert get_revenue_account("standard_25", "aktiebolag") == "3001"
    assert get_revenue_account("reduced_12", "aktiebolag") == "3002"
    assert get_revenue_account("export", "aktiebolag") == "3305"


class TestGetOutputVatAccount:
  def test_standard_25_returns_2611(self) -> None:
    assert get_output_vat_account("standard_25") == "2611"

  def test_reduced_12_returns_2621(self) -> None:
    assert get_output_vat_account("reduced_12") == "2621"

  def test_reduced_6_returns_2631(self) -> None:
    assert get_output_vat_account("reduced_6") == "2631"


# ── Negative rows ────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_books_a_negative_0_percent_row_avrundning_on_3740_as_a_debit(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=999.5,
    vat_amount=250,
    total=1249.5,
    vat_treatment="standard_25",
    items=[
      make_item(line_total=1000, vat_rate=25, vat_amount=250),
      make_item(id="item-2", description="Öresavrundning", unit_price=-0.5, line_total=-0.5, vat_rate=0, vat_amount=0, revenue_account="3740"),
    ],
  )
  await register(invoice, "aktiebolag")
  input_ = captured.input
  rounding = find(input_, "3740")
  assert rounding is not None
  assert rounding["debit_amount"] == D("0.5")
  assert rounding["credit_amount"] == 0
  assert find(input_, "1510")["debit_amount"] == D("1249.5")  # type: ignore[index]
  no_negative_sides(input_["lines"])
  assert round_ore(dsum(input_["lines"], "debit_amount")) == round_ore(dsum(input_["lines"], "credit_amount"))


def _eur_invoice_with_rabatt() -> dict[str, Any]:
  return make_invoice(
    currency="EUR",
    exchange_rate=10,
    subtotal=990,
    vat_amount=250,
    total=1240,
    vat_treatment="standard_25",
    items=[
      make_item(line_total=1000, vat_rate=25, vat_amount=250),
      make_item(id="item-2", description="Rabatt", unit_price=-10, line_total=-10, vat_rate=0, vat_amount=0, revenue_account="3740"),
    ],
  )


def _expect_net_balanced(lines: list[dict[str, Any]], ar_account: str) -> None:
  rabatt = next(line for line in lines if line["account_number"] == "3740")
  assert rabatt["debit_amount"] == 100 and rabatt["credit_amount"] == 0
  assert next(line for line in lines if line["account_number"] == ar_account)["debit_amount"] == 12400
  assert round_ore(dsum(lines, "debit_amount")) == round_ore(dsum(lines, "credit_amount"))
  no_negative_sides(lines)


@pytest.mark.asyncio
async def test_foreign_negative_row_registration_1510_is_the_net_and_balances(captured: Captured) -> None:
  await register(_eur_invoice_with_rabatt(), "aktiebolag")
  _expect_net_balanced(captured.input["lines"], "1510")


@pytest.mark.asyncio
async def test_foreign_negative_row_cash_entry_1930_is_the_net_and_balances(captured: Captured) -> None:
  await cash(_eur_invoice_with_rabatt(), "2024-07-01", "aktiebolag")
  _expect_net_balanced(captured.input["lines"], "1930")


# ── Per-line VAT ─────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_single_rate_invoice_creates_one_revenue_and_one_vat_line(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=1000,
    vat_amount=250,
    total=1250,
    items=[
      make_item(description="A", quantity=2, unit_price=300, line_total=600, vat_rate=25, vat_amount=150),
      make_item(id="item-2", description="B", quantity=1, unit_price=400, line_total=400, vat_rate=25, vat_amount=100),
    ],
  )
  await register(invoice)
  assert len(captured.inputs) == 1
  input_ = captured.input
  assert len(input_["lines"]) == 3
  assert find(input_, "1510")["debit_amount"] == 1250  # type: ignore[index]
  assert find(input_, "1510")["credit_amount"] == 0  # type: ignore[index]
  assert find(input_, "3001")["debit_amount"] == 0  # type: ignore[index]
  assert find(input_, "3001")["credit_amount"] == 1000  # type: ignore[index]
  assert find(input_, "2611")["debit_amount"] == 0  # type: ignore[index]
  assert find(input_, "2611")["credit_amount"] == 250  # type: ignore[index]


@pytest.mark.asyncio
async def test_mixed_25_12_creates_two_revenue_and_two_vat_lines(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=1000,
    vat_amount=198,
    total=1198,
    vat_rate=None,
    items=[
      make_item(description="Consulting", quantity=1, unit_price=600, line_total=600, vat_rate=25, vat_amount=150),
      make_item(id="item-2", description="Food service", quantity=1, unit_price=400, line_total=400, vat_rate=12, vat_amount=48),
    ],
  )
  await register(invoice)
  input_ = captured.input
  assert len(input_["lines"]) == 5
  assert find(input_, "1510")["debit_amount"] == 1198  # type: ignore[index]
  assert find(input_, "3001")["credit_amount"] == 600  # type: ignore[index]
  assert find(input_, "2611")["credit_amount"] == 150  # type: ignore[index]
  assert find(input_, "3002")["credit_amount"] == 400  # type: ignore[index]
  assert find(input_, "2621")["credit_amount"] == 48  # type: ignore[index]


@pytest.mark.asyncio
async def test_reverse_charge_creates_single_3308_no_vat_lines(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=5000,
    vat_amount=0,
    total=5000,
    vat_treatment="reverse_charge",
    vat_rate=0,
    items=[make_item(quantity=1, unit_price=5000, line_total=5000, vat_rate=0, vat_amount=0)],
  )
  await register(invoice)
  input_ = captured.input
  assert len(input_["lines"]) == 2
  assert find(input_, "1510")["debit_amount"] == 5000  # type: ignore[index]
  assert find(input_, "3308")["credit_amount"] == 5000  # type: ignore[index]
  assert [line for line in input_["lines"] if line["account_number"].startswith("26")] == []


@pytest.mark.asyncio
async def test_balance_debit_1510_equals_sum_of_revenue_and_vat_credits(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=2000,
    vat_amount=378,
    total=2378,
    vat_rate=None,
    items=[
      make_item(description="A", quantity=1, unit_price=1200, line_total=1200, vat_rate=25, vat_amount=300),
      make_item(id="item-2", description="B", quantity=1, unit_price=500, line_total=500, vat_rate=12, vat_amount=60),
      make_item(id="item-3", description="C", quantity=1, unit_price=300, line_total=300, vat_rate=6, vat_amount=18),
    ],
  )
  await register(invoice)
  lines = captured.input["lines"]
  assert dsum(lines, "debit_amount") == dsum(lines, "credit_amount")
  assert dsum(lines, "debit_amount") == 2378


# ── Per-article revenue account override ─────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_without_an_override_two_25_lines_collapse_into_one_3001_line(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=1000,
    vat_amount=250,
    total=1250,
    vat_rate=None,
    items=[
      make_item(description="A", unit_price=600, line_total=600, vat_rate=25, vat_amount=150),
      make_item(id="item-2", description="B", unit_price=400, line_total=400, vat_rate=25, vat_amount=100),
    ],
  )
  await register(invoice)
  rev = lines_on(captured.input, "3001")
  assert len(rev) == 1 and rev[0]["credit_amount"] == 1000
  vat = lines_on(captured.input, "2611")
  assert len(vat) == 1 and vat[0]["credit_amount"] == 250


@pytest.mark.asyncio
async def test_splits_one_rate_into_two_revenue_accounts_with_a_single_vat_line(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=1000,
    vat_amount=250,
    total=1250,
    vat_rate=None,
    items=[
      make_item(description="Goods", unit_price=600, line_total=600, vat_rate=25, vat_amount=150),
      make_item(id="item-2", description="Consulting", unit_price=400, line_total=400, vat_rate=25, vat_amount=100, revenue_account="3041"),
    ],
  )
  await register(invoice)
  input_ = captured.input
  assert find(input_, "3001")["credit_amount"] == 600  # type: ignore[index]
  assert find(input_, "3041")["credit_amount"] == 400  # type: ignore[index]
  vat = lines_on(input_, "2611")
  assert len(vat) == 1 and vat[0]["credit_amount"] == 250
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount") == 1250


@pytest.mark.asyncio
async def test_credits_a_selected_liability_account_without_treating_the_principal_as_revenue(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=10000,
    vat_amount=0,
    total=10000,
    vat_treatment="exempt",
    vat_rate=0,
    items=[make_item(description="Återbetalningsbar deposition", unit_price=10000, line_total=10000, vat_rate=0, vat_amount=0, revenue_account="2897")],
  )
  await register(invoice)
  input_ = captured.input
  assert find(input_, "1510")["debit_amount"] == 10000  # type: ignore[index]
  assert find(input_, "2897")["credit_amount"] == 10000  # type: ignore[index]
  assert not any(line["account_number"].startswith("3") for line in input_["lines"])
  assert not any(line["account_number"].startswith("26") for line in input_["lines"])


@pytest.mark.asyncio
async def test_ignores_a_per_line_override_on_reverse_charge(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=5000,
    vat_amount=0,
    total=5000,
    vat_treatment="reverse_charge",
    vat_rate=0,
    items=[make_item(unit_price=5000, line_total=5000, vat_rate=0, vat_amount=0, revenue_account="3041")],
  )
  await register(invoice)
  assert find(captured.input, "3308")["credit_amount"] == 5000  # type: ignore[index]
  assert find(captured.input, "3041") is None


@pytest.mark.asyncio
async def test_absorbs_rounding_on_the_last_account_so_a_split_rate_still_balances(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=20.01,
    vat_amount=5.0,
    total=25.01,
    vat_rate=None,
    items=[
      make_item(description="A", unit_price=10.005, line_total=10.005, vat_rate=25, vat_amount=2.5),
      make_item(id="item-2", description="B", unit_price=10.005, line_total=10.005, vat_rate=25, vat_amount=2.5, revenue_account="3041"),
    ],
  )
  await register(invoice)
  lines = captured.input["lines"]
  rev = [line for line in lines if line["account_number"] in ("3001", "3041")]
  assert round_ore(dsum(rev, "credit_amount")) == D("20.01")
  debit, credit_ = round_ore(dsum(lines, "debit_amount")), round_ore(dsum(lines, "credit_amount"))
  assert debit == credit_ == D("25.01")


# ── Credit note per-line VAT ─────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_credit_note_reverses_per_rate_lines_for_mixed_rates(captured: Captured) -> None:
  credit_note = make_invoice(
    invoice_number="KR-1001",
    subtotal=-1000,
    vat_amount=-198,
    total=-1198,
    items=[
      make_item(quantity=-1, unit_price=600, line_total=-600, vat_rate=25, vat_amount=-150),
      make_item(id="item-2", quantity=-1, unit_price=400, line_total=-400, vat_rate=12, vat_amount=-48),
    ],
  )
  await credit(credit_note)
  assert len(captured.inputs) == 1
  input_ = captured.input
  assert find(input_, "3001")["debit_amount"] == 600 and find(input_, "3001")["credit_amount"] == 0  # type: ignore[index]
  assert find(input_, "2611")["debit_amount"] == 150  # type: ignore[index]
  assert find(input_, "3002")["debit_amount"] == 400  # type: ignore[index]
  assert find(input_, "2621")["debit_amount"] == 48  # type: ignore[index]
  assert find(input_, "1510")["credit_amount"] == 1198 and find(input_, "1510")["debit_amount"] == 0  # type: ignore[index]
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount")


@pytest.mark.asyncio
@pytest.mark.parametrize(("deduction_type", "tax_credit", "customer_credit"), [("rot", 3750, 8750), ("rut", 6250, 6250)])
async def test_credit_note_reverses_the_receivable_split_across_1510_and_1513(
  captured: Captured, deduction_type: str, tax_credit: int, customer_credit: int
) -> None:
  credit_note = make_invoice(
    invoice_number="KR-1002",
    subtotal=-10000,
    vat_amount=-2500,
    total=-12500,
    items=[make_item(quantity=-1, unit_price=10000, line_total=-10000, vat_rate=25, vat_amount=-2500, deduction_type=deduction_type, dimensions={"6": "P001"})],
    default_dimensions={"1": "KS01"},
  )
  await credit(credit_note)
  input_ = captured.input
  assert find(input_, "1510")["credit_amount"] == customer_credit  # type: ignore[index]
  line1513 = find(input_, "1513")
  assert line1513 is not None
  assert line1513["credit_amount"] == tax_credit and line1513["debit_amount"] == 0
  assert line1513["dimensions"] == {"1": "KS01", "6": "P001"}
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount")


# ── Cash entry per-line VAT ──────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cash_method_with_mixed_rates_creates_per_rate_revenue_and_vat(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=1000,
    vat_amount=198,
    total=1198,
    items=[
      make_item(quantity=1, unit_price=600, line_total=600, vat_rate=25, vat_amount=150),
      make_item(id="item-2", quantity=1, unit_price=400, line_total=400, vat_rate=12, vat_amount=48),
    ],
  )
  await cash(invoice)
  assert len(captured.inputs) == 1
  input_ = captured.input
  assert find(input_, "1930")["debit_amount"] == 1198  # type: ignore[index]
  assert find(input_, "3001")["credit_amount"] == 600  # type: ignore[index]
  assert find(input_, "2611")["credit_amount"] == 150  # type: ignore[index]
  assert find(input_, "3002")["credit_amount"] == 400  # type: ignore[index]
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount")


@pytest.mark.asyncio
async def test_cash_method_credits_a_selected_liability_account_at_payment(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=10000,
    vat_amount=0,
    total=10000,
    vat_treatment="exempt",
    items=[make_item(description="Återbetalningsbar deposition", unit_price=10000, line_total=10000, vat_rate=0, vat_amount=0, revenue_account="2897")],
  )
  await cash(invoice)
  input_ = captured.input
  assert find(input_, "1930")["debit_amount"] == 10000  # type: ignore[index]
  assert find(input_, "2897")["credit_amount"] == 10000  # type: ignore[index]
  assert not any(line["account_number"].startswith("3") for line in input_["lines"])


# ── EUR ──────────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_eur_invoice_converts_amounts_to_sek_using_the_exchange_rate(captured: Captured) -> None:
  invoice = make_invoice(
    currency="EUR",
    exchange_rate=11.5,
    subtotal=1000,
    subtotal_sek=11500,
    vat_amount=250,
    vat_amount_sek=2875,
    total=1250,
    total_sek=14375,
    items=[make_item(line_total=1000, vat_rate=25, vat_amount=250)],
  )
  await register(invoice)
  input_ = captured.input
  debit1510 = find(input_, "1510")
  assert debit1510 is not None
  assert debit1510["debit_amount"] == 14375
  assert find(input_, "3001")["credit_amount"] == 11500  # type: ignore[index]
  assert find(input_, "2611")["credit_amount"] == 2875  # type: ignore[index]
  assert debit1510["currency"] == "EUR"
  assert debit1510["amount_in_currency"] == 1250
  assert debit1510["exchange_rate"] == 11.5
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount")


@pytest.mark.asyncio
async def test_eur_export_invoice_computes_revenue_via_the_rate(captured: Captured) -> None:
  invoice = make_invoice(
    currency="EUR",
    exchange_rate=11.5,
    subtotal=1000,
    vat_amount=0,
    total=1000,
    vat_treatment="export",
    items=[make_item(line_total=1000, vat_rate=0, vat_amount=0)],
  )
  await register(invoice)
  assert find(captured.input, "3305")["credit_amount"] == 11500  # type: ignore[index]
  assert find(captured.input, "1510")["debit_amount"] == 11500  # type: ignore[index]


@pytest.mark.asyncio
async def test_sek_invoice_still_works_unchanged(captured: Captured) -> None:
  invoice = make_invoice(subtotal=800, vat_amount=200, total=1000, items=[make_item(line_total=800, vat_rate=25, vat_amount=200)])
  await register(invoice)
  debit1510 = find(captured.input, "1510")
  assert debit1510 is not None
  assert debit1510["debit_amount"] == 1000
  assert "currency" not in debit1510
  assert "amount_in_currency" not in debit1510


# ── Foreign currency without a rate ──────────────────────────────────────────────────────────────────────────────


def _eur_without_rate(**overrides: Any) -> dict[str, Any]:
  return make_invoice(
    **{
      "currency": "EUR",
      "exchange_rate": None,
      "subtotal": 1000,
      "subtotal_sek": None,
      "vat_amount": 250,
      "vat_amount_sek": None,
      "total": 1250,
      "total_sek": None,
      "vat_treatment": "standard_25",
      "items": [make_item(line_total=1000, vat_rate=25, vat_amount=250)],
      **overrides,
    }
  )


@pytest.mark.asyncio
async def test_registration_refuses_invoice_fx_rate_missing_and_posts_nothing(captured: Captured) -> None:
  with pytest.raises(InvoiceFxRateMissingError) as raised:
    await register(_eur_without_rate())
  assert raised.value.code == "INVOICE_FX_RATE_MISSING" and raised.value.currency == "EUR"
  assert captured.inputs == []


@pytest.mark.asyncio
async def test_refuses_a_zero_exchange_rate_the_same_way(captured: Captured) -> None:
  with pytest.raises(InvoiceFxRateMissingError) as raised:
    await register(_eur_without_rate(exchange_rate=0))
  assert raised.value.code == "INVOICE_FX_RATE_MISSING"
  assert captured.inputs == []


@pytest.mark.asyncio
async def test_cash_entry_refuses_too(captured: Captured) -> None:
  with pytest.raises(InvoiceFxRateMissingError):
    await cash(_eur_without_rate(), "2024-06-20")
  assert captured.inputs == []


@pytest.mark.asyncio
async def test_credit_note_refuses_too(captured: Captured) -> None:
  credit_note = _eur_without_rate(
    credited_invoice_id="inv-original",
    subtotal=-1000,
    vat_amount=-250,
    total=-1250,
    items=[make_item(line_total=-1000, quantity=-1, vat_rate=25, vat_amount=-250)],
  )
  with pytest.raises(InvoiceFxRateMissingError):
    await credit(credit_note)
  assert captured.inputs == []


@pytest.mark.asyncio
async def test_a_rot_invoice_in_eur_without_a_rate_is_refused(captured: Captured) -> None:
  invoice = _eur_without_rate(items=[make_item(line_total=1000, unit_price=1000, quantity=1, vat_rate=25, vat_amount=250, deduction_type="rot")])
  with pytest.raises(InvoiceFxRateMissingError):
    await register(invoice)
  assert captured.inputs == []


@pytest.mark.asyncio
async def test_the_rot_1513_leg_converts_at_the_rate_and_the_split_balances(captured: Captured) -> None:
  invoice = _eur_without_rate(
    exchange_rate=11.5, items=[make_item(line_total=1000, unit_price=1000, quantity=1, vat_rate=25, vat_amount=250, deduction_type="rot")]
  )
  await register(invoice)
  input_ = captured.input
  assert find(input_, "1513")["debit_amount"] == D("4312.5")  # type: ignore[index]
  assert find(input_, "1510")["debit_amount"] == D("10062.5")  # type: ignore[index]
  assert round(dsum(input_["lines"], "debit_amount") * 100) == round(dsum(input_["lines"], "credit_amount") * 100)


@pytest.mark.asyncio
async def test_a_sek_invoice_with_no_exchange_rate_is_unaffected(captured: Captured) -> None:
  invoice = make_invoice(
    currency="SEK", exchange_rate=None, subtotal=1000, vat_amount=250, total=1250, items=[make_item(line_total=1000, vat_rate=25, vat_amount=250)]
  )
  await register(invoice)
  lines = captured.input["lines"]
  assert dsum(lines, "debit_amount") == 1250
  assert dsum(lines, "debit_amount") == dsum(lines, "credit_amount")


@pytest.mark.asyncio
async def test_an_eur_invoice_with_a_rate_still_books_and_balances(captured: Captured) -> None:
  await register(_eur_without_rate(exchange_rate=11.5))
  input_ = captured.input
  assert find(input_, "3001")["credit_amount"] == 11500  # type: ignore[index]
  assert find(input_, "2611")["credit_amount"] == 2875  # type: ignore[index]
  assert dsum(input_["lines"], "debit_amount") == 14375
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount")


# ── Header fallback and payment path: strict FX conversion ───────────────────────────────────────────────────────


def _eur_header_only(**overrides: Any) -> dict[str, Any]:
  return _eur_without_rate(**{"items": [], **overrides})


@pytest.mark.asyncio
async def test_header_only_registration_without_rate_or_sek_refuses(captured: Captured) -> None:
  with pytest.raises(InvoiceFxRateMissingError) as raised:
    await register(_eur_header_only())
  assert raised.value.code == "INVOICE_FX_RATE_MISSING" and raised.value.currency == "EUR"
  assert captured.inputs == []


@pytest.mark.asyncio
async def test_header_only_registration_books_from_the_sek_columns_without_a_rate(captured: Captured) -> None:
  await register(_eur_header_only(subtotal_sek=11500, vat_amount_sek=2875, total_sek=14375))
  input_ = captured.input
  assert find(input_, "3001")["credit_amount"] == 11500  # type: ignore[index]
  assert find(input_, "2611")["credit_amount"] == 2875  # type: ignore[index]
  assert find(input_, "1510")["debit_amount"] == 14375  # type: ignore[index]
  assert round(dsum(input_["lines"], "debit_amount") * 100) == round(dsum(input_["lines"], "credit_amount") * 100)


@pytest.mark.asyncio
async def test_header_only_registration_with_a_rate_books_converted_lines(captured: Captured) -> None:
  await register(_eur_header_only(exchange_rate=11.5))
  input_ = captured.input
  assert find(input_, "3001")["credit_amount"] == 11500  # type: ignore[index]
  assert find(input_, "2611")["credit_amount"] == 2875  # type: ignore[index]
  assert find(input_, "1510")["debit_amount"] == 14375  # type: ignore[index]


@pytest.mark.asyncio
async def test_header_only_cash_entry_without_rate_refuses(captured: Captured) -> None:
  with pytest.raises(InvoiceFxRateMissingError):
    await cash(_eur_header_only(), "2024-07-01")
  assert captured.inputs == []


@pytest.mark.asyncio
async def test_header_only_credit_note_without_rate_refuses(captured: Captured) -> None:
  credit_note = _eur_header_only(invoice_number="KR-1001", credited_invoice_id="inv-original", subtotal=-1000, vat_amount=-250, total=-1250)
  with pytest.raises(InvoiceFxRateMissingError):
    await credit(credit_note)
  assert captured.inputs == []


@pytest.mark.asyncio
async def test_full_payment_without_rate_or_total_sek_refuses(captured: Captured) -> None:
  with pytest.raises(InvoiceFxRateMissingError) as raised:
    await pay(_eur_header_only(), "2024-07-15")
  assert raised.value.code == "INVOICE_FX_RATE_MISSING" and raised.value.currency == "EUR"
  assert captured.inputs == []


@pytest.mark.asyncio
async def test_partial_payment_without_rate_refuses(captured: Captured) -> None:
  with pytest.raises(InvoiceFxRateMissingError):
    await pay(_eur_header_only(), "2024-07-15", None, None, 400)
  assert captured.inputs == []


@pytest.mark.asyncio
async def test_partial_payment_with_rate_converts_the_partial_amount(captured: Captured) -> None:
  await pay(_eur_header_only(exchange_rate=11.5), "2024-07-15", None, None, 400)
  input_ = captured.input
  assert len(input_["lines"]) == 2
  assert find(input_, "1930")["debit_amount"] == 4600  # type: ignore[index]
  assert find(input_, "1510")["credit_amount"] == 4600  # type: ignore[index]


@INVOICE_ENTRIES_HEAD
def test_build_invoice_payment_lines_clears_what_1510_carries_not_total_sek() -> None:
  invoice = make_invoice(currency="EUR", exchange_rate=11.123, total=176.7, total_sek=1965.43, remaining_amount=176.7)
  built = build_invoice_payment_lines({**invoice, "carried_sek": 1965.44}, None, "1930")
  assert rows(built["lines"]) == [["1930", 1965.44, 0], ["1510", 0, 1965.44]]


@INVOICE_ENTRIES_HEAD
def test_sek_invoice_whose_issue_verifikat_booked_the_oresavrundning_settlement_clears_what_1510_carries() -> None:
  """crm#1553."""
  invoice = make_invoice(currency="SEK", total=17176.25, remaining_amount=17176.25, paid_amount=0)
  built = build_invoice_payment_lines({**invoice, "carried_sek": 17176}, None, "1930")
  assert rows(built["lines"]) == [["1930", 17176, 0], ["1510", 0, 17176]]
  # A kronor part payment clears its own kronor, never a share of the ledger figure.
  part = build_invoice_payment_lines({**invoice, "carried_sek": 17176}, None, "1930", None, 5000)
  assert rows(part["lines"]) == [["1930", 5000, 0], ["1510", 0, 5000]]


@INVOICE_ENTRIES_HEAD
def test_whole_krona_remainder_while_1510_still_carries_the_issue_ore_bank_takes_the_kronor_left_3740_the_gap() -> None:
  # 999,75 issued at 1 000 (Cr 3740 0,25), 499,75 paid: 500 open, 1510 carries 500,25.
  up = make_invoice(currency="SEK", total=999.75, remaining_amount=500, paid_amount=499.75)
  assert rows(build_invoice_payment_lines({**up, "carried_sek": 500.25}, None, "1930")["lines"]) == [
    ["1930", 500, 0],
    ["1510", 0, 500.25],
    ["3740", 0.25, 0],
  ]
  # 12 500,25 issued at 12 500 (Dr 3740 0,25), 5 000,25 paid: 7 500 open, 1510 carries 7 499,75.
  down = make_invoice(currency="SEK", total=12500.25, remaining_amount=7500, paid_amount=5000.25)
  assert rows(build_invoice_payment_lines({**down, "carried_sek": 7499.75}, None, "1930")["lines"]) == [
    ["1930", 7500, 0],
    ["1510", 0, 7499.75],
    ["3740", 0, 0.25],
  ]
  # No ledger figure: the remainder, as before.
  assert rows(build_invoice_payment_lines(up, None, "1930")["lines"]) == [["1930", 500, 0], ["1510", 0, 500]]
  # A ledger figure a krona or more off is no rounding: the bank takes it, as before, and the lines balance.
  assert rows(build_invoice_payment_lines({**up, "carried_sek": 520}, None, "1930")["lines"]) == [["1930", 520, 0], ["1510", 0, 520]]


# A stated difference, measured from the rate, on a ledger that says otherwise.


@INVOICE_ENTRIES_HEAD
def test_stated_difference_keeps_the_bank_at_what_arrived_the_ore_the_ledger_adds_lands_on_3960() -> None:
  # 176.70 EUR at 11.123 is 1965.43 at the rate, registered 1965.44; 1979.04 kr arrived.
  invoice = make_invoice(currency="EUR", exchange_rate=11.123, total=176.7, total_sek=1965.43, remaining_amount=176.7)
  built = build_invoice_payment_lines({**invoice, "carried_sek": 1965.44}, None, "1930", 13.61)
  assert rows(built["lines"]) == [["1930", 1979.04, 0], ["1510", 0, 1965.44], ["3960", 0, 13.6]]


@INVOICE_ENTRIES_HEAD
def test_stated_difference_keeps_the_bank_at_what_arrived_after_a_rattelse() -> None:
  # 1000 EUR at 11, ledger corrected to 10 500; 11 200 kr arrived.
  invoice = make_invoice(currency="EUR", exchange_rate=11, total=1000, total_sek=11000, remaining_amount=1000)
  built = build_invoice_payment_lines({**invoice, "carried_sek": 10500}, None, "1930", 200)
  assert rows(built["lines"]) == [["1930", 11200, 0], ["1510", 0, 10500], ["3960", 0, 700]]


@INVOICE_ENTRIES_HEAD
def test_stated_difference_books_a_loss_on_7960_when_less_arrived_than_the_ledger_carries() -> None:
  invoice = make_invoice(currency="EUR", exchange_rate=11, total=1000, total_sek=11000, remaining_amount=1000)
  built = build_invoice_payment_lines({**invoice, "carried_sek": 11500}, None, "1930", -100)
  assert rows(built["lines"]) == [["1930", 10900, 0], ["1510", 0, 11500], ["7960", 600, 0]]


@INVOICE_ENTRIES_HEAD
def test_stated_difference_adds_no_zero_line_when_the_difference_closes_the_gap() -> None:
  invoice = make_invoice(currency="EUR", exchange_rate=11.123, total=176.7, total_sek=1965.43, remaining_amount=176.7)
  built = build_invoice_payment_lines({**invoice, "carried_sek": 1965.44}, None, "1930", 0.01)
  assert rows(built["lines"]) == [["1930", 1965.44, 0], ["1510", 0, 1965.44]]


@INVOICE_ENTRIES_HEAD
def test_stated_difference_with_no_ledger_figure_books_the_difference_as_stated() -> None:
  invoice = make_invoice(currency="EUR", exchange_rate=11, total=1000, total_sek=11000, remaining_amount=1000)
  built = build_invoice_payment_lines(invoice, None, "1930", 200)
  assert rows(built["lines"]) == [["1930", 11200, 0], ["1510", 0, 11000], ["3960", 0, 200]]


@pytest.mark.asyncio
async def test_payment_keeps_identical_numbers_when_total_sek_is_present_without_a_rate(captured: Captured) -> None:
  await pay(_eur_header_only(total_sek=11500), "2024-07-15")
  assert find(captured.input, "1930")["debit_amount"] == 11500  # type: ignore[index]
  assert find(captured.input, "1510")["credit_amount"] == 11500  # type: ignore[index]


@pytest.mark.asyncio
async def test_a_sek_invoice_without_items_or_rate_is_unaffected(captured: Captured) -> None:
  await register(make_invoice(currency="SEK", exchange_rate=None, subtotal=1000, vat_amount=250, total=1250, items=[]))
  lines = captured.input["lines"]
  assert dsum(lines, "debit_amount") == 1250
  assert dsum(lines, "debit_amount") == dsum(lines, "credit_amount")


# ── Descriptions with counterparty names ─────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_registration_description_includes_the_customer_name(captured: Captured) -> None:
  await register(make_invoice(items=[make_item()]), "enskild_firma", "Foretag AB")
  assert captured.input["description"] == "Kundfaktura 1001, Foretag AB"


@pytest.mark.asyncio
async def test_registration_description_without_customer_name(captured: Captured) -> None:
  await register(make_invoice(items=[make_item()]), "enskild_firma")
  assert captured.input["description"] == "Kundfaktura 1001"


@pytest.mark.asyncio
async def test_payment_description_includes_the_customer_name(captured: Captured) -> None:
  await pay(make_invoice(total=1250), "2024-07-15", None, "Foretag AB")
  assert captured.input["description"] == "Inbetalning kundfaktura 1001, Foretag AB"


@pytest.mark.asyncio
async def test_payment_description_without_customer_name(captured: Captured) -> None:
  await pay(make_invoice(total=1250), "2024-07-15")
  assert captured.input["description"] == "Inbetalning kundfaktura 1001"


@pytest.mark.asyncio
async def test_credit_note_description_includes_the_customer_name(captured: Captured) -> None:
  credit_note = make_invoice(
    invoice_number="KR-1001", subtotal=-1000, vat_amount=-250, total=-1250, items=[make_item(quantity=-1, line_total=-1000, vat_amount=-250)]
  )
  await credit(credit_note, "enskild_firma", "Foretag AB")
  assert captured.input["description"] == "Kreditfaktura KR-1001, Foretag AB"


@pytest.mark.asyncio
async def test_cash_entry_description_includes_the_customer_name(captured: Captured) -> None:
  await cash(make_invoice(items=[make_item()]), "2024-07-01", "enskild_firma", "Foretag AB")
  assert captured.input["description"] == "Kontantbetalning kundfaktura 1001, Foretag AB"


@pytest.mark.asyncio
async def test_cash_entry_description_without_customer_name(captured: Captured) -> None:
  await cash(make_invoice(items=[make_item()]), "2024-07-01", "enskild_firma")
  assert captured.input["description"] == "Kontantbetalning kundfaktura 1001"


# ── Payment: exchange rate difference ────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sek_payment_creates_a_simple_2_line_entry(captured: Captured) -> None:
  await pay(make_invoice(total=1250), "2024-07-15")
  input_ = captured.input
  assert len(input_["lines"]) == 2
  assert find(input_, "1930")["debit_amount"] == 1250  # type: ignore[index]
  assert find(input_, "1510")["credit_amount"] == 1250  # type: ignore[index]


@pytest.mark.asyncio
async def test_eur_payment_with_a_gain_creates_3_lines(captured: Captured) -> None:
  await pay(make_invoice(currency="EUR", exchange_rate=11.5, total=1000, total_sek=11500), "2024-07-15", 200)
  input_ = captured.input
  assert len(input_["lines"]) == 3
  assert find(input_, "1930")["debit_amount"] == 11700  # type: ignore[index]
  assert find(input_, "1510")["credit_amount"] == 11500  # type: ignore[index]
  assert find(input_, "3960")["credit_amount"] == 200  # type: ignore[index]
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount")


@pytest.mark.asyncio
async def test_eur_payment_with_a_loss_creates_3_lines(captured: Captured) -> None:
  await pay(make_invoice(currency="EUR", exchange_rate=11.5, total=1000, total_sek=11500), "2024-07-15", -300)
  input_ = captured.input
  assert len(input_["lines"]) == 3
  assert find(input_, "1930")["debit_amount"] == 11200  # type: ignore[index]
  assert find(input_, "1510")["credit_amount"] == 11500  # type: ignore[index]
  assert find(input_, "7960")["debit_amount"] == 300  # type: ignore[index]
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount")


# ── paymentAccount (settlement-account resolution) ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_payment_defaults_the_bank_leg_to_1930(captured: Captured) -> None:
  await pay(make_invoice(total=1250), "2024-07-15")
  assert find(captured.input, "1930")["debit_amount"] == 1250  # type: ignore[index]


@pytest.mark.asyncio
async def test_payment_books_the_bank_leg_to_the_resolved_account(captured: Captured) -> None:
  await pay(make_invoice(total=1250), "2024-07-15", None, None, None, "1940")
  input_ = captured.input
  assert find(input_, "1940")["debit_amount"] == 1250  # type: ignore[index]
  assert find(input_, "1930") is None
  assert find(input_, "1510")["credit_amount"] == 1250  # type: ignore[index]


@pytest.mark.asyncio
async def test_payment_books_the_fx_branch_bank_leg_to_the_resolved_account(captured: Captured) -> None:
  await pay(make_invoice(currency="EUR", exchange_rate=11.5, total=1000, total_sek=11500), "2024-07-15", 200, None, None, "1940")
  input_ = captured.input
  assert find(input_, "1940")["debit_amount"] == 11700  # type: ignore[index]
  assert find(input_, "1930") is None
  assert find(input_, "1510")["credit_amount"] == 11500  # type: ignore[index]
  assert find(input_, "3960")["credit_amount"] == 200  # type: ignore[index]


@pytest.mark.asyncio
async def test_cash_entry_defaults_the_bank_leg_to_1930(captured: Captured) -> None:
  await cash(make_invoice(total=1198), "2024-07-01")
  assert find(captured.input, "1930")["debit_amount"] == 1198  # type: ignore[index]


@pytest.mark.asyncio
async def test_cash_entry_books_the_bank_leg_to_the_resolved_account(captured: Captured) -> None:
  await cash(make_invoice(subtotal=1000, vat_amount=250, total=1250), "2024-07-01", "enskild_firma", None, settlement_account_number="1940")
  input_ = captured.input
  assert find(input_, "1940")["debit_amount"] == 1250  # type: ignore[index]
  assert find(input_, "1930") is None
  assert find(input_, "3001")["credit_amount"] == 1000  # type: ignore[index]
  assert find(input_, "2611")["credit_amount"] == 250  # type: ignore[index]


# ── ROT/RUT-avdrag ───────────────────────────────────────────────────────────────────────────────────────────────


def defined(line: dict[str, Any] | None) -> dict[str, Any]:
  """The line as vitest's toEqual sees it: undefined-valued keys ignored."""
  return {k: v for k, v in (line or {}).items() if v is not None}


@pytest.mark.asyncio
async def test_single_rot_line_books_1513_3750_and_1510_8750(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=10000,
    vat_amount=2500,
    total=12500,
    items=[make_item(quantity=1, unit_price=10000, line_total=10000, vat_rate=25, vat_amount=2500, deduction_type="rot", deduction_amount=3750)],
  )
  await register(invoice)
  assert len(captured.inputs) == 1
  input_ = captured.input
  assert len(input_["lines"]) == 4
  assert find(input_, "1510")["debit_amount"] == 8750  # type: ignore[index]
  assert find(input_, "1513")["debit_amount"] == 3750 and find(input_, "1513")["credit_amount"] == 0  # type: ignore[index]
  assert find(input_, "3001")["credit_amount"] == 10000  # type: ignore[index]
  assert find(input_, "2611")["credit_amount"] == 2500  # type: ignore[index]
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount") == 12500


@pytest.mark.asyncio
async def test_discounted_rot_line_books_the_net_based_deduction(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=8000,
    vat_amount=2000,
    total=10000,
    deduction_total=3000,
    items=[
      make_item(quantity=1, unit_price=10000, discount_percent=20, line_total=8000, vat_rate=25, vat_amount=2000, deduction_type="rot", deduction_amount=3000)
    ],
  )
  await register(invoice)
  input_ = captured.input
  assert find(input_, "1513")["debit_amount"] == 3000  # type: ignore[index]
  assert find(input_, "1510")["debit_amount"] == 7000  # type: ignore[index]
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount")


@INVOICE_LINES_HEAD
@pytest.mark.asyncio
async def test_books_the_deduction_the_invoice_stores_a_whole_krona_rut_claim_leaves_419_50_on_1510(captured: Captured) -> None:
  # 670 + 25 % moms = 837,50; RUT 50 % = 418,75, saved as the 418 kr Skatteverket pays. The customer owes 419,50 and
  # pays "Att betala" 420.
  invoice = make_invoice(
    subtotal=670,
    vat_amount=167.5,
    total=837.5,
    vat_treatment="standard_25",
    deduction_total=418,
    items=[make_item(unit_price=670, line_total=670, vat_amount=167.5, deduction_type="rut", deduction_amount=418)],
  )
  await register(invoice)
  input_ = captured.input
  assert find(input_, "1513")["debit_amount"] == 418  # type: ignore[index]
  assert find(input_, "1510")["debit_amount"] == 419.5  # type: ignore[index]
  assert round_ore(dsum(input_["lines"], "debit_amount")) == round_ore(dsum(input_["lines"], "credit_amount"))


@pytest.mark.asyncio
async def test_an_invoice_saved_with_an_ore_deduction_keeps_booking_the_ore_it_was_issued_with(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=670,
    vat_amount=167.5,
    total=837.5,
    vat_treatment="standard_25",
    deduction_total=418.75,
    items=[make_item(unit_price=670, line_total=670, vat_amount=167.5, deduction_type="rut", deduction_amount=418.75)],
  )
  await register(invoice)
  input_ = captured.input
  assert find(input_, "1513")["debit_amount"] == 418.75  # type: ignore[index]
  assert find(input_, "1510")["debit_amount"] == 418.75  # type: ignore[index]


@INVOICE_LINES_HEAD
def test_rows_never_saved_carry_no_amount_and_book_what_saving_would_store() -> None:
  draft_row = make_item(unit_price=670, line_total=670, vat_amount=167.5, deduction_type="rut")
  draft_row.pop("deduction_amount", None)
  lines, total_sek = generate_rot_rut_lines([draft_row], "F-1", "SEK")
  assert total_sek == 418
  assert [[line["account_number"], line["debit_amount"]] for line in lines] == [["1513", 418]]


@pytest.mark.asyncio
async def test_mixed_invoice_rot_line_and_non_deduction_line(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=14000,
    vat_amount=3500,
    total=17500,
    items=[
      make_item(quantity=1, unit_price=10000, line_total=10000, vat_rate=25, vat_amount=2500, deduction_type="rot", deduction_amount=3750),
      make_item(id="item-2", quantity=1, unit_price=4000, line_total=4000, vat_rate=25, vat_amount=1000),
    ],
  )
  await register(invoice)
  input_ = captured.input
  assert len(input_["lines"]) == 4
  assert find(input_, "1510")["debit_amount"] == 13750  # type: ignore[index]
  assert find(input_, "1513")["debit_amount"] == 3750  # type: ignore[index]
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount") == 17500


@pytest.mark.asyncio
async def test_rut_line_at_50_percent_books_1513_3125(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=5000,
    vat_amount=1250,
    total=6250,
    items=[make_item(quantity=1, unit_price=5000, line_total=5000, vat_rate=25, vat_amount=1250, deduction_type="rut", deduction_amount=3125)],
  )
  await register(invoice)
  input_ = captured.input
  debit1513 = find(input_, "1513")
  assert debit1513 is not None
  assert debit1513["debit_amount"] == 3125
  assert "RUT" in debit1513["line_description"]
  assert find(input_, "1510")["debit_amount"] == 3125  # type: ignore[index]
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount")


@pytest.mark.asyncio
async def test_no_deduction_type_no_1513_line(captured: Captured) -> None:
  await register(
    make_invoice(subtotal=1000, vat_amount=250, total=1250, items=[make_item(quantity=1, unit_price=1000, line_total=1000, vat_rate=25, vat_amount=250)])
  )
  assert find(captured.input, "1513") is None
  assert find(captured.input, "1510")["debit_amount"] == 1250  # type: ignore[index]


@pytest.mark.asyncio
async def test_two_rot_lines_per_line_1513_debits_sum_to_the_deduction_total(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=10000,
    vat_amount=2500,
    total=12500,
    items=[
      make_item(quantity=1, unit_price=6000, line_total=6000, vat_rate=25, vat_amount=1500, deduction_type="rot", deduction_amount=2250),
      make_item(id="item-2", quantity=1, unit_price=4000, line_total=4000, vat_rate=25, vat_amount=1000, deduction_type="rot", deduction_amount=1500),
    ],
  )
  await register(invoice)
  input_ = captured.input
  rot = lines_on(input_, "1513")
  assert len(rot) == 2
  assert dsum(rot, "debit_amount") == 3750
  assert find(input_, "1510")["debit_amount"] == 8750  # type: ignore[index]
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount")


# ── Dimensions propagation (PR7): registration ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_1510_and_vat_carry_the_default_revenue_the_merged_item_bag(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=1000,
    vat_amount=250,
    total=1250,
    default_dimensions={"1": "KS01"},
    items=[
      make_item(description="A", unit_price=600, line_total=600, vat_rate=25, vat_amount=150, dimensions={"6": "P001"}),
      make_item(id="item-2", description="B", unit_price=400, line_total=400, vat_rate=25, vat_amount=100, dimensions={"1": "KS02"}),
    ],
  )
  await register(invoice)
  input_ = captured.input
  assert find(input_, "1510")["dimensions"] == {"1": "KS01"}  # type: ignore[index]
  vat = lines_on(input_, "2611")
  assert len(vat) == 1 and vat[0]["dimensions"] == {"1": "KS01"}
  rev = lines_on(input_, "3001")
  assert len(rev) == 2
  assert rev[0]["credit_amount"] == 600 and rev[0]["dimensions"] == {"1": "KS01", "6": "P001"}
  assert rev[1]["credit_amount"] == 400 and rev[1]["dimensions"] == {"1": "KS02"}


@pytest.mark.asyncio
async def test_items_with_the_identical_merged_bag_aggregate_into_one_revenue_line(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=1000,
    vat_amount=250,
    total=1250,
    default_dimensions={"1": "KS01"},
    items=[
      make_item(description="A", unit_price=600, line_total=600, vat_rate=25, vat_amount=150, dimensions={"6": "P001"}),
      make_item(id="item-2", description="B", unit_price=400, line_total=400, vat_rate=25, vat_amount=100, dimensions={"6": "P001"}),
    ],
  )
  await register(invoice)
  rev = lines_on(captured.input, "3001")
  assert len(rev) == 1
  assert rev[0]["credit_amount"] == 1000 and rev[0]["dimensions"] == {"1": "KS01", "6": "P001"}


@pytest.mark.asyncio
async def test_per_rate_rounding_remainder_is_absorbed_by_the_last_dimension_bucket(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=20.01,
    vat_amount=5.0,
    total=25.01,
    vat_rate=None,
    items=[
      make_item(description="A", unit_price=10.005, line_total=10.005, vat_rate=25, vat_amount=2.5),
      make_item(id="item-2", description="B", unit_price=10.005, line_total=10.005, vat_rate=25, vat_amount=2.5, dimensions={"6": "P001"}),
    ],
  )
  await register(invoice)
  input_ = captured.input
  rev = lines_on(input_, "3001")
  assert len(rev) == 2
  assert rev[0]["dimensions"] is None
  assert rev[1]["dimensions"] == {"6": "P001"}
  assert round_ore(dsum(rev, "credit_amount")) == D("20.01")
  debit, credit_ = round_ore(dsum(input_["lines"], "debit_amount")), round_ore(dsum(input_["lines"], "credit_amount"))
  assert debit == credit_ == D("25.01")


@pytest.mark.asyncio
async def test_rot_1513_line_carries_the_item_merged_bag(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=10000,
    vat_amount=2500,
    total=12500,
    default_dimensions={"1": "KS01"},
    items=[
      make_item(
        quantity=1, unit_price=10000, line_total=10000, vat_rate=25, vat_amount=2500, deduction_type="rot", deduction_amount=3750, dimensions={"6": "P001"}
      )
    ],
  )
  await register(invoice)
  input_ = captured.input
  assert find(input_, "1513")["debit_amount"] == 3750  # type: ignore[index]
  assert find(input_, "1513")["dimensions"] == {"1": "KS01", "6": "P001"}  # type: ignore[index]
  assert find(input_, "1510")["dimensions"] == {"1": "KS01"}  # type: ignore[index]


@pytest.mark.asyncio
async def test_fallback_path_carries_the_invoice_default_on_revenue_and_vat(captured: Captured) -> None:
  await register(make_invoice(subtotal=1000, vat_amount=250, total=1250, default_dimensions={"1": "KS01", "6": "P001"}, items=[]))
  input_ = captured.input
  bag = {"1": "KS01", "6": "P001"}
  assert find(input_, "3001")["dimensions"] == bag  # type: ignore[index]
  assert find(input_, "2611")["dimensions"] == bag  # type: ignore[index]
  assert find(input_, "1510")["dimensions"] == bag  # type: ignore[index]


@pytest.mark.asyncio
async def test_no_default_and_no_item_bags_leaves_dimensions_undefined(captured: Captured) -> None:
  await register(make_invoice(subtotal=1000, vat_amount=250, total=1250, items=[make_item(unit_price=1000, line_total=1000, vat_rate=25, vat_amount=250)]))
  input_ = captured.input
  debit1510 = find(input_, "1510")
  assert defined(debit1510) == {"account_number": "1510", "debit_amount": 1250, "credit_amount": 0, "line_description": "Faktura 1001"}
  assert debit1510["dimensions"] is None  # type: ignore[index]
  assert find(input_, "3001")["dimensions"] is None  # type: ignore[index]
  assert find(input_, "2611")["dimensions"] is None  # type: ignore[index]


# ── Dimensions propagation (PR7): payment, cash entry, credit note ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sek_payment_both_legs_carry_the_invoice_default(captured: Captured) -> None:
  await pay(make_invoice(total=1250, default_dimensions={"1": "KS01", "6": "P001"}), "2024-07-15")
  input_ = captured.input
  assert len(input_["lines"]) == 2
  for line in input_["lines"]:
    assert line["dimensions"] == {"1": "KS01", "6": "P001"}


@pytest.mark.asyncio
async def test_fx_payment_the_3960_line_carries_the_default_too(captured: Captured) -> None:
  await pay(make_invoice(currency="EUR", exchange_rate=11.5, total=1000, total_sek=11500, default_dimensions={"6": "P001"}), "2024-07-15", 200)
  input_ = captured.input
  assert len(input_["lines"]) == 3
  for account in ("1930", "1510", "3960"):
    assert find(input_, account)["dimensions"] == {"6": "P001"}  # type: ignore[index]


@pytest.mark.asyncio
async def test_fx_loss_payment_the_7960_line_carries_the_default_too(captured: Captured) -> None:
  await pay(make_invoice(currency="EUR", exchange_rate=11.5, total=1000, total_sek=11500, default_dimensions={"6": "P001"}), "2024-07-15", -300)
  assert find(captured.input, "7960")["dimensions"] == {"6": "P001"}  # type: ignore[index]


@pytest.mark.asyncio
async def test_no_default_bag_payment_lines_carry_no_dimensions(captured: Captured) -> None:
  await pay(make_invoice(total=1250), "2024-07-15")
  for line in captured.input["lines"]:
    assert line.get("dimensions") is None


@pytest.mark.asyncio
async def test_cash_entry_1930_default_revenue_merged_bag_vat_default(captured: Captured) -> None:
  invoice = make_invoice(
    subtotal=1000,
    vat_amount=250,
    total=1250,
    default_dimensions={"1": "KS01"},
    items=[make_item(unit_price=1000, line_total=1000, vat_rate=25, vat_amount=250, dimensions={"6": "P001"})],
  )
  await cash(invoice)
  input_ = captured.input
  assert find(input_, "1930")["dimensions"] == {"1": "KS01"}  # type: ignore[index]
  assert find(input_, "3001")["dimensions"] == {"1": "KS01", "6": "P001"}  # type: ignore[index]
  assert find(input_, "2611")["dimensions"] == {"1": "KS01"}  # type: ignore[index]


@pytest.mark.asyncio
async def test_credit_note_swapped_lines_keep_the_item_bags_1510_the_default(captured: Captured) -> None:
  credit_note = make_invoice(
    invoice_number="KR-1001",
    subtotal=-1000,
    vat_amount=-198,
    total=-1198,
    default_dimensions={"1": "KS01"},
    items=[
      make_item(quantity=-1, unit_price=600, line_total=-600, vat_rate=25, vat_amount=-150, dimensions={"6": "P001"}),
      make_item(id="item-2", quantity=-1, unit_price=400, line_total=-400, vat_rate=12, vat_amount=-48),
    ],
  )
  await credit(credit_note)
  input_ = captured.input
  assert find(input_, "3001")["debit_amount"] == 600  # type: ignore[index]
  assert find(input_, "3001")["dimensions"] == {"1": "KS01", "6": "P001"}  # type: ignore[index]
  assert find(input_, "3002")["dimensions"] == {"1": "KS01"}  # type: ignore[index]
  assert find(input_, "2611")["dimensions"] == {"1": "KS01"}  # type: ignore[index]
  assert find(input_, "2621")["dimensions"] == {"1": "KS01"}  # type: ignore[index]
  assert find(input_, "1510")["credit_amount"] == 1198  # type: ignore[index]
  assert find(input_, "1510")["dimensions"] == {"1": "KS01"}  # type: ignore[index]


# ── Cash entry ROT/RUT ───────────────────────────────────────────────────────────────────────────────────────────


def _rot_invoice() -> dict[str, Any]:
  return make_invoice(
    subtotal=10000,
    vat_amount=2500,
    total=12500,
    items=[make_item(quantity=1, unit_price=10000, line_total=10000, vat_rate=25, vat_amount=2500, deduction_type="rot", deduction_amount=3750)],
  )


@pytest.mark.asyncio
async def test_cash_method_rot_1930_reduced_by_the_deduction(captured: Captured) -> None:
  await cash(_rot_invoice())
  input_ = captured.input
  assert find(input_, "1930")["debit_amount"] == 8750  # type: ignore[index]
  assert find(input_, "1513")["debit_amount"] == 3750  # type: ignore[index]
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount")


@pytest.mark.asyncio
async def test_cash_method_rot_with_a_non_default_payment_account(captured: Captured) -> None:
  await cash(_rot_invoice(), "2024-07-01", "enskild_firma", None, settlement_account_number="1940")
  input_ = captured.input
  assert find(input_, "1940")["debit_amount"] == 8750  # type: ignore[index]
  assert find(input_, "1930") is None
  assert find(input_, "1513")["debit_amount"] == 3750  # type: ignore[index]
  assert dsum(input_["lines"], "debit_amount") == dsum(input_["lines"], "credit_amount")


# ── Payment settles the outstanding amount, not the total ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_rot_invoice_payment_clears_1510_by_total_minus_the_deduction(captured: Captured) -> None:
  await pay(make_invoice(subtotal=10000, vat_amount=2500, total=12500, deduction_total=3750, paid_amount=0, remaining_amount=8750), "2024-07-15")
  input_ = captured.input
  assert find(input_, "1930")["debit_amount"] == 8750  # type: ignore[index]
  assert find(input_, "1510")["credit_amount"] == 8750  # type: ignore[index]
  assert input_["description"].startswith("Inbetalning kundfaktura")


@pytest.mark.asyncio
async def test_part_paid_invoice_payment_clears_only_the_remainder(captured: Captured) -> None:
  await pay(make_invoice(total=1250, paid_amount=500, remaining_amount=750), "2024-07-15")
  assert find(captured.input, "1930")["debit_amount"] == 750  # type: ignore[index]
  assert find(captured.input, "1510")["credit_amount"] == 750  # type: ignore[index]


@pytest.mark.asyncio
async def test_remaining_amount_at_the_default_0_is_treated_as_unmaintained(captured: Captured) -> None:
  await pay(make_invoice(total=12500, deduction_total=3750, paid_amount=None, remaining_amount=0), "2024-07-15")
  assert find(captured.input, "1510")["credit_amount"] == 8750  # type: ignore[index]


@pytest.mark.asyncio
async def test_legacy_row_without_remaining_amount_derives_it_from_total_minus_paid(captured: Captured) -> None:
  await pay(make_invoice(total=1250, paid_amount=250), "2024-07-15")
  assert find(captured.input, "1510")["credit_amount"] == 1000  # type: ignore[index]


@pytest.mark.asyncio
async def test_fully_outstanding_invoice_books_the_full_total(captured: Captured) -> None:
  await pay(make_invoice(total=1250, paid_amount=0, remaining_amount=1250), "2024-07-15")
  assert find(captured.input, "1510")["credit_amount"] == 1250  # type: ignore[index]


# ── Bank origins ─────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cash", "accrual"])
async def test_preserves_the_bank_source(captured: Captured, kind: str) -> None:
  invoice = make_invoice()
  tx = {"id": "tx-source", "cash_account_id": "cash-source", "date": "2024-06-15", "amount": 1250, "currency": "SEK"}
  if kind == "cash":
    await cash(invoice, tx["date"], "enskild_firma", None, settlement_account_number="1940", bank_transaction=tx)  # type: ignore[arg-type]
  else:
    await pay(invoice, tx["date"], None, None, None, "1940", tx)  # type: ignore[arg-type]
  input_ = captured.input
  assert input_["source_id"] == invoice["id"]
  assert input_["bank_booking_context"] == [
    {"transaction_id": "tx-source", "cash_account_id": "cash-source", "settlement_account": "1940", "date": "2024-06-15", "amount": 1250, "currency": "SEK"}
  ]
