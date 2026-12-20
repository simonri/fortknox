"""lib/bookkeeping/__tests__/supplier-invoice-entries.test.ts: the supplier-invoice verifikat generators, registration,
payment (faktureringsmetoden), cash payment (kontantmetoden), credit note and the privately-paid (utlägg) kontering.

Accounted mocked the engine's findFiscalPeriod and createJournalEntry; `captured` replaces the same two functions and
records the inputs. Owner stubs are faked with their TS bodies while they are PortStubs. Accounted's test also replaced
generateReverseChargeBasisLines with a simplified builder whose only difference is the line_description; no case
asserts a basis line's description, so the real builder runs here (as the TS does at f55bc8614).

The cases marked HEAD hold supplier-invoice-entries.ts at f55bc8614 (bookkeeping.delta.22): strict xfails until it lands.
Names the port gains with it (the rows-mismatch error, assert_supplier_credit_note_rows_match_payable,
supplier_invoice_books_on_registration) are read off their modules inside those cases, so the file imports today.
"""

from typing import Any

import pytest
from api.bookkeeping import booking_mode, chart_vat_treatments, supplier_invoice_entries
from api.bookkeeping.supplier_invoice_entries import (
  SupplierInvoiceFxRateMissingError,
  build_supplier_invoice_privately_paid_lines,
  create_supplier_credit_note_entry,
  create_supplier_invoice_cash_entry,
  create_supplier_invoice_payment_entry,
  create_supplier_invoice_registration_entry,
  largest_expense_account,
)
from api.bookkeeping.supplier_payment_lines import build_supplier_payment_clearing_lines
from api.common.error_messages import get_error_message
from api.common.structured_errors import get_error_entry
from api.invoices.apply_supplier_payment import plan_supplier_bank_match
from api.money import js_math_round, to_double
from api.tests.bookkeeping.invoice_fakes import Captured
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.fixtures.accounted_rows import make_supplier_invoice
from api.tests.port_manifest import behind_pin

pytestmark = pytest.mark.asyncio

HEAD = behind_pin("files", "src/lib/bookkeeping/supplier-invoice-entries.ts", "the generators at f55bc8614")
BOOKING_MODE_HEAD = behind_pin("files", "src/lib/bookkeeping/booking-mode.ts", "supplierInvoiceBooksOnRegistration, supplierInvoiceRegistrationDate")

S = None  # the session the mocked engine never reads

type Momskoder = dict[str, dict[str, Any]]


def momskoder(codes: dict[str, str | tuple[str, float]]) -> Momskoder:
  """account -> momskod, or (momskod, momssats)."""
  return {
    account: {"default_vat_treatment": code[0], "default_vat_rate": code[1]}
    if isinstance(code, tuple)
    else {"default_vat_treatment": code, "default_vat_rate": None}
    for account, code in codes.items()
  }


class ChartReads:
  """The company's momskoder (fetchChartVatTreatments): none configured unless a case queues a chart for the next read."""

  def __init__(self) -> None:
    self.company_ids: list[Any] = []
    self.queue: list[Momskoder] = []


@pytest.fixture(autouse=True)
def chart(captured: Captured, monkeypatch: pytest.MonkeyPatch) -> ChartReads:
  fake_supplier_owner_stubs(monkeypatch)
  reads = ChartReads()

  async def fetch_chart_vat_treatments(_session: Any, company_id: Any) -> Momskoder:
    reads.company_ids.append(company_id)
    return reads.queue.pop(0) if reads.queue else {}

  monkeypatch.setattr(chart_vat_treatments, "fetch_chart_vat_treatments", fetch_chart_vat_treatments)
  return reads


def make_item(**overrides: Any) -> dict[str, Any]:
  """makeItem: vat_amount derives from line_total x vat_rate unless the case overrides it."""
  line_total = overrides.get("line_total", 8000)
  vat_rate = overrides.get("vat_rate", 0.25)
  vat_amount = overrides["vat_amount"] if "vat_amount" in overrides else js_math_round(line_total * vat_rate * 100) / 100
  return {
    "id": "si-item-1",
    "supplier_invoice_id": "si-1",
    "sort_order": 0,
    "description": "Consulting services",
    "quantity": 1,
    "unit": "st",
    "unit_price": line_total,
    "line_total": line_total,
    "account_number": "6200",
    "vat_code": None,
    "vat_rate": vat_rate,
    "vat_amount": vat_amount,
    "reverse_charge_rate": None,
    "created_at": "2024-06-01T00:00:00Z",
    **overrides,
  }


def inv(**overrides: Any) -> dict[str, Any]:
  return make_supplier_invoice(**overrides)


def find(lines: list[dict[str, Any]], account: str) -> list[dict[str, Any]]:
  return [line for line in lines if line["account_number"] == account]


def dr(lines: list[dict[str, Any]], account: str, index: int = 0) -> float:
  return to_double(find(lines, account)[index]["debit_amount"])


def cr(lines: list[dict[str, Any]], account: str, index: int = 0) -> float:
  return to_double(find(lines, account)[index]["credit_amount"])


def sides_of(lines: list[dict[str, Any]]) -> list[list[Any]]:
  return [[line["account_number"], to_double(line["debit_amount"]), to_double(line["credit_amount"])] for line in lines]


def by_desc(lines: list[dict[str, Any]], needle: str) -> dict[str, Any]:
  return next(line for line in lines if needle in (line.get("line_description") or ""))


def assert_balanced(input_: dict[str, Any]) -> None:
  total_debit = total_credit = 0.0
  for line in input_["lines"]:
    total_debit += to_double(line["debit_amount"])
    total_credit += to_double(line["credit_amount"])
  assert js_math_round(total_debit * 100) == js_math_round(total_credit * 100)
  assert total_debit > 0


async def register(items: list[dict[str, Any]], supplier_type: str = "swedish_business", supplier_name: str | None = None, **invoice: Any) -> Any:
  return await create_supplier_invoice_registration_entry(S, "company-1", "user-1", inv(**invoice), items, supplier_type, supplier_name)  # type: ignore[arg-type]


async def pay(
  invoice: dict[str, Any], amount: Any, date: str, difference: Any = None, supplier_name: str | None = None, payment_account: str = "1930", *args: Any
) -> Any:
  return await create_supplier_invoice_payment_entry(
    S,  # type: ignore[arg-type]
    "company-1",
    "user-1",
    invoice,
    amount,
    date,
    difference,
    supplier_name,
    payment_account,
    *args,
  )


async def cash(
  invoice: dict[str, Any],
  items: list[dict[str, Any]],
  date: str,
  supplier_type: str,
  supplier_name: str | None = None,
  payment_account: str = "1930",
  *args: Any,
) -> Any:
  return await create_supplier_invoice_cash_entry(
    S,  # type: ignore[arg-type]
    "company-1",
    "user-1",
    invoice,
    items,
    date,
    supplier_type,
    supplier_name,
    payment_account,
    *args,
  )


async def credit_rows(
  note: dict[str, Any], items: list[dict[str, Any]], supplier_type: str = "swedish_business", supplier_name: str | None = None, *payable_sek: Any
) -> Any:
  """createSupplierCreditNoteEntry; with `payable_sek`, held to the original's payable (invoicePayableSek)."""
  return await create_supplier_credit_note_entry(S, "company-1", "user-1", note, items, supplier_type, supplier_name, *payable_sek)  # type: ignore[arg-type]


async def credit(items: list[dict[str, Any]], supplier_type: str = "swedish_business", supplier_name: str | None = None, **note: Any) -> Any:
  return await credit_rows(inv(is_credit_note=True, **note), items, supplier_type, supplier_name)


# ============================================================
# createSupplierInvoiceRegistrationEntry
# ============================================================


async def test_registration_returns_null_when_no_fiscal_period_found(captured: Captured) -> None:
  captured.period = None
  assert await register([make_item()]) is None
  assert captured.inputs == []


async def test_registration_creates_domestic_entry_with_vat(captured: Captured) -> None:
  await register([make_item(line_total=8000, account_number="6200", vat_rate=0.25)], subtotal=8000, vat_amount=2000, total=10000)
  assert len(captured.inputs) == 1
  lines = captured.input["lines"]
  assert len(find(lines, "6200")) == 1
  assert dr(lines, "6200") == 8000
  assert len(find(lines, "2641")) == 1
  assert dr(lines, "2641") == 2000
  assert len(find(lines, "2440")) == 1
  assert cr(lines, "2440") == 10000
  assert_balanced(captured.input)


async def test_registration_books_manual_vat_override_instead_of_recomputing_from_rate(captured: Captured) -> None:
  await register([make_item(line_total=10000, account_number="5615", vat_rate=0.25, vat_amount=1250)], subtotal=10000, vat_amount=1250, total=11250)
  lines = captured.input["lines"]
  assert dr(lines, "5615") == 10000
  assert len(find(lines, "2641")) == 1
  assert dr(lines, "2641") == 1250
  assert cr(lines, "2440") == 11250
  assert_balanced(captured.input)


async def test_registration_recomputes_2641_when_stored_vat_amount_is_0(captured: Captured) -> None:
  await register([make_item(line_total=10000, account_number="5410", vat_rate=0.25, vat_amount=0)], subtotal=10000, vat_amount=2500, total=12500)
  lines = captured.input["lines"]
  assert len(find(lines, "2641")) == 1
  assert dr(lines, "2641") == 2500
  assert_balanced(captured.input)


async def test_registration_posts_2641_from_the_items_even_when_the_header_vat_is_stale(captured: Captured) -> None:
  await register([make_item(line_total=800.54, account_number="6540", vat_rate=0.25, vat_amount=200.14)], subtotal=800.54, vat_amount=0, total=1001)
  lines = captured.input["lines"]
  assert dr(lines, "6540") == 800.54
  assert len(find(lines, "2641")) == 1
  assert dr(lines, "2641") == 200.14
  assert cr(lines, "2440") == 1000.68
  assert_balanced(captured.input)


async def test_registration_aggregates_manual_vat_overrides_per_rate_group(captured: Captured) -> None:
  items = [
    make_item(id="item-1", line_total=400, account_number="6071", vat_rate=0.25, vat_amount=100),
    make_item(id="item-2", line_total=600, account_number="6071", vat_rate=0.12, vat_amount=50),
  ]
  await register(items, subtotal=1000, vat_amount=150, total=1150)
  vat2641 = find(captured.input["lines"], "2641")
  assert len(vat2641) == 2
  assert to_double(by_desc(vat2641, "25%")["debit_amount"]) == 100
  assert to_double(by_desc(vat2641, "12%")["debit_amount"]) == 50
  assert_balanced(captured.input)


async def test_registration_reverse_charge_ignores_manual_vat_amount(captured: Captured) -> None:
  items = [make_item(line_total=10000, account_number="6540", vat_rate=0.25, vat_amount=999)]
  await register(items, "eu_business", subtotal=10000, vat_amount=0, total=10000, reverse_charge=True)
  lines = captured.input["lines"]
  assert dr(lines, "2645") == 2500
  assert cr(lines, "2614") == 2500
  assert_balanced(captured.input)


async def test_registration_creates_domestic_entry_with_zero_vat(captured: Captured) -> None:
  await register([make_item(line_total=5000, account_number="5410", vat_rate=0)], subtotal=5000, vat_amount=0, total=5000)
  lines = captured.input["lines"]
  assert len(find(lines, "5410")) == 1
  assert dr(lines, "5410") == 5000
  assert cr(lines, "2440") == 5000
  assert find(lines, "2641") == []
  assert_balanced(captured.input)


async def test_registration_creates_eu_reverse_charge_entry_with_basbelopp_on_4535(captured: Captured) -> None:
  await register(
    [make_item(line_total=10000, account_number="6540", vat_rate=0.25)], "eu_business", subtotal=10000, vat_amount=0, total=10000, reverse_charge=True
  )
  lines = captured.input["lines"]
  assert dr(lines, "6540") == 10000
  assert len(find(lines, "2645")) == 1
  assert dr(lines, "2645") == 2500
  assert len(find(lines, "2614")) == 1
  assert cr(lines, "2614") == 2500
  assert len(find(lines, "4535")) == 1
  assert dr(lines, "4535") == 10000
  assert len(find(lines, "4598")) == 1
  assert cr(lines, "4598") == 10000
  assert cr(lines, "2440") == 10000
  assert_balanced(captured.input)


# crm#1096: an item on a cost account whose momskod in the kontoplan is a reverse-charge purchase already reports ruta
# 20-24 itself, so a 45xx/4598 pair on top of it counted the purchase twice.


@HEAD
async def test_registration_books_no_basis_pair_for_an_item_on_an_account_whose_momskod_reports_ruta_20_24(captured: Captured, chart: ChartReads) -> None:
  chart.queue = [momskoder({"4056": "reverse_charge_eu_goods"})]
  items = [make_item(line_total=10000, account_number="4056", vat_rate=0)]
  await register(items, "eu_business", subtotal=10000, vat_amount=0, total=10000, reverse_charge=True)
  assert chart.company_ids == ["company-1"]
  assert sides_of(captured.input["lines"]) == [["4056", 10000, 0], ["2645", 2500, 0], ["2614", 0, 2500], ["2440", 0, 10000]]
  assert_balanced(captured.input)


def rows_4056_6540() -> list[dict[str, Any]]:
  return [
    make_item(id="i1", line_total=6000, account_number="4056", vat_rate=0),
    make_item(id="i2", line_total=4000, account_number="6540", vat_rate=0),
  ]


def rows_4057_6540() -> list[dict[str, Any]]:
  """The form's reverse-charge rate defaults to 25 %; the account (4057) says 12 %."""
  return [
    make_item(id="i1", line_total=6000, account_number="4057", vat_rate=0, reverse_charge_rate=0.25),
    make_item(id="i2", line_total=4000, account_number="6540", vat_rate=0),
  ]


def periodiserad_6540() -> list[dict[str, Any]]:
  return [
    make_item(
      line_total=12000,
      account_number="6540",
      vat_rate=0,
      accrual_period_start="2024-07-01",
      accrual_period_end="2025-06-30",
      accrual_balance_account="1790",
    )
  ]


@HEAD
async def test_registration_books_the_basis_pair_only_for_items_on_accounts_that_report_nothing_themselves(captured: Captured, chart: ChartReads) -> None:
  chart.queue = [momskoder({"4056": "reverse_charge_eu_goods"})]
  await register(rows_4056_6540(), "eu_business", subtotal=10000, vat_amount=0, total=10000, reverse_charge=True)
  lines = captured.input["lines"]
  # Fiktiv moms on the whole purchase, basis pair on the 6540 part only: ruta 20 gets 6 000 from 4056, ruta 21 gets
  # 4 000 from 4535.
  assert dr(lines, "2645") == 2500
  assert cr(lines, "2614") == 2500
  assert dr(lines, "4535") == 4000
  assert cr(lines, "4598") == 4000
  assert cr(lines, "2440") == 10000
  assert_balanced(captured.input)


@HEAD
async def test_registration_self_assesses_an_item_on_an_account_at_12_at_that_sats(captured: Captured, chart: ChartReads) -> None:
  chart.queue = [momskoder({"4057": ("reverse_charge_eu_goods", 0.12)})]
  await register(rows_4057_6540(), "eu_business", subtotal=10000, vat_amount=0, total=10000, reverse_charge=True)
  assert sides_of(captured.input["lines"]) == [
    ["4057", 6000, 0],
    ["6540", 4000, 0],
    ["2645", 720, 0],
    ["2624", 0, 720],
    ["2645", 1000, 0],
    ["2614", 0, 1000],
    ["4535", 4000, 0],
    ["4598", 0, 4000],
    ["2440", 0, 10000],
  ]
  assert_balanced(captured.input)


async def test_registration_keeps_the_basis_pair_for_a_periodiserad_item(captured: Captured, chart: ChartReads) -> None:
  """Its net sits on the 17xx interim account, whatever momskod 6540 carries."""
  chart.queue = [momskoder({"6540": "reverse_charge_eu_services"})]
  await register(periodiserad_6540(), "eu_business", subtotal=12000, vat_amount=0, total=12000, reverse_charge=True)
  assert sides_of(captured.input["lines"]) == [
    ["1790", 12000, 0],
    ["2645", 3000, 0],
    ["2614", 0, 3000],
    ["4535", 12000, 0],
    ["4598", 0, 12000],
    ["2440", 0, 12000],
  ]
  assert_balanced(captured.input)


async def test_registration_reads_no_momskoder_for_an_invoice_without_reverse_charge(captured: Captured, chart: ChartReads) -> None:
  await register([make_item()])
  assert len(captured.inputs) == 1
  assert chart.company_ids == []


async def test_registration_books_reverse_charge_vat_for_a_0_rate_line_at_25(captured: Captured) -> None:
  items = [make_item(line_total=12000, account_number="5910", vat_rate=0, reverse_charge_rate=None)]
  await register(items, "eu_business", subtotal=12000, vat_amount=0, total=12000, reverse_charge=True)
  lines = captured.input["lines"]
  assert dr(lines, "5910") == 12000
  assert dr(lines, "2645") == 3000
  assert cr(lines, "2614") == 3000
  assert dr(lines, "4535") == 12000
  assert cr(lines, "4598") == 12000
  assert cr(lines, "2440") == 12000
  assert_balanced(captured.input)


async def test_registration_honours_an_explicit_reverse_charge_rate_12(captured: Captured) -> None:
  items = [make_item(line_total=10000, account_number="6540", vat_rate=0, reverse_charge_rate=0.12)]
  await register(items, "eu_business", subtotal=10000, vat_amount=0, total=10000, reverse_charge=True)
  lines = captured.input["lines"]
  assert dr(lines, "2645") == 1200
  assert cr(lines, "2624") == 1200
  assert dr(lines, "4536") == 10000
  assert find(lines, "2614") == []
  assert find(lines, "4535") == []
  assert_balanced(captured.input)


async def test_registration_honours_an_explicit_reverse_charge_rate_6(captured: Captured) -> None:
  items = [make_item(line_total=10000, account_number="6540", vat_rate=0, reverse_charge_rate=0.06)]
  await register(items, "eu_business", subtotal=10000, vat_amount=0, total=10000, reverse_charge=True)
  lines = captured.input["lines"]
  assert dr(lines, "2645") == 600
  assert cr(lines, "2634") == 600
  assert dr(lines, "4537") == 10000
  for absent in ("2614", "2624", "4535", "4536"):
    assert find(lines, absent) == []
  assert_balanced(captured.input)


async def test_registration_books_non_eu_services_to_4531(captured: Captured) -> None:
  await register(
    [make_item(line_total=8000, account_number="6540", vat_rate=0.25)], "non_eu_business", subtotal=8000, vat_amount=0, total=8000, reverse_charge=True
  )
  lines = captured.input["lines"]
  assert dr(lines, "4531") == 8000
  assert cr(lines, "4598") == 8000
  assert find(lines, "4535") == []
  assert_balanced(captured.input)


async def test_registration_books_domestic_rc_services_to_4425(captured: Captured) -> None:
  await register(
    [make_item(line_total=20000, account_number="4170", vat_rate=0.25)], "swedish_business", subtotal=20000, vat_amount=0, total=20000, reverse_charge=True
  )
  lines = captured.input["lines"]
  assert dr(lines, "4425") == 20000
  assert cr(lines, "4598") == 20000
  assert dr(lines, "2647") == 5000
  assert cr(lines, "2614") == 5000
  assert find(lines, "4535") == []
  assert_balanced(captured.input)


async def test_registration_creates_eu_reverse_charge_entry_at_12(captured: Captured) -> None:
  await register(
    [make_item(line_total=5000, account_number="6540", vat_rate=0.12)], "eu_business", subtotal=5000, vat_amount=0, total=5000, reverse_charge=True
  )
  lines = captured.input["lines"]
  assert dr(lines, "2645") == 600
  assert len(find(lines, "2624")) == 1
  assert cr(lines, "2624") == 600
  assert dr(lines, "4536") == 5000
  assert cr(lines, "4598") == 5000
  assert_balanced(captured.input)


async def test_registration_handles_multi_item_with_different_accounts(captured: Captured) -> None:
  items = [
    make_item(id="item-1", line_total=3000, account_number="5410", vat_rate=0.25),
    make_item(id="item-2", line_total=5000, account_number="6200", vat_rate=0.25),
  ]
  await register(items, subtotal=8000, vat_amount=2000, total=10000)
  lines = captured.input["lines"]
  assert dr(lines, "5410") == 3000
  assert dr(lines, "6200") == 5000
  assert dr(lines, "2641") == 2000
  assert_balanced(captured.input)


async def test_registration_aggregates_multi_item_with_same_account(captured: Captured) -> None:
  items = [
    make_item(id="item-1", line_total=3000, account_number="6200", vat_rate=0.25),
    make_item(id="item-2", line_total=2000, account_number="6200", vat_rate=0.25),
  ]
  await register(items, subtotal=5000, vat_amount=1250, total=6250)
  lines = captured.input["lines"]
  assert len(find(lines, "6200")) == 1
  assert dr(lines, "6200") == 5000
  assert_balanced(captured.input)


async def test_registration_creates_per_rate_2641_lines_for_mixed_rate_domestic_invoice(captured: Captured) -> None:
  items = [
    make_item(id="item-1", account_number="4010", line_total=10000, vat_rate=0.25),
    make_item(id="item-2", account_number="5410", line_total=5000, vat_rate=0.12),
    make_item(id="item-3", account_number="6200", line_total=3000, vat_rate=0.06),
  ]
  await register(items, subtotal=18000, vat_amount=3280, total=21280)
  vat2641 = find(captured.input["lines"], "2641")
  assert len(vat2641) == 3
  assert to_double(by_desc(vat2641, "25%")["debit_amount"]) == 2500
  assert to_double(by_desc(vat2641, "12%")["debit_amount"]) == 600
  assert to_double(by_desc(vat2641, "6%")["debit_amount"]) == 180
  assert_balanced(captured.input)


async def test_registration_adds_foreign_currency_metadata_on_2440(captured: Captured) -> None:
  await register([make_item(line_total=800, account_number="6200", vat_rate=0)], currency="EUR", exchange_rate=11.50, subtotal=800, vat_amount=0, total=800)
  credit2440 = find(captured.input["lines"], "2440")[0]
  assert credit2440["currency"] == "EUR"
  assert credit2440["amount_in_currency"] == 800
  assert credit2440["exchange_rate"] == 11.50


async def test_registration_sets_source_type(captured: Captured) -> None:
  await register([make_item()], id="si-xyz")
  assert captured.input["source_type"] == "supplier_invoice_registered"
  assert captured.input["source_id"] == "si-xyz"


async def test_registration_description_includes_invoice_and_arrival_number(captured: Captured) -> None:
  await register([make_item()], supplier_invoice_number="LF-999", arrival_number=42)
  assert "LF-999" in captured.input["description"]
  assert "42" in captured.input["description"]


async def test_registration_description_includes_supplier_name_when_provided(captured: Captured) -> None:
  await register([make_item()], "swedish_business", "Leverantör AB", supplier_invoice_number="LF-100", arrival_number=5)
  assert captured.input["description"] == "Leverantörsfaktura LF-100, Leverantör AB (ankomstnr 5)"


async def test_registration_description_falls_back_without_supplier_name(captured: Captured) -> None:
  await register([make_item()], supplier_invoice_number="LF-100", arrival_number=5)
  assert captured.input["description"] == "Leverantörsfaktura LF-100 (ankomstnr 5)"


@HEAD
async def test_registration_leaves_a_missing_supplier_number_out_of_the_verifikat_text(captured: Captured) -> None:
  """crm#1039."""
  await register([make_item()], "swedish_business", "Leverantör AB", supplier_invoice_number=None, arrival_number=5)
  assert captured.input["description"] == "Leverantörsfaktura, Leverantör AB (ankomstnr 5)"


async def test_registration_handles_non_eu_reverse_charge(captured: Captured) -> None:
  await register(
    [make_item(line_total=5000, vat_rate=0.25, account_number="6540")], "non_eu_business", subtotal=5000, vat_amount=0, total=5000, reverse_charge=True
  )
  lines = captured.input["lines"]
  assert len(find(lines, "2645")) == 1
  assert len(find(lines, "2614")) == 1
  assert find(lines, "2641") == []
  assert_balanced(captured.input)


async def test_registration_creates_domestic_reverse_charge_entry_using_2647(captured: Captured) -> None:
  await register(
    [make_item(line_total=20000, vat_rate=0.25, account_number="4425")], "swedish_business", subtotal=20000, vat_amount=0, total=20000, reverse_charge=True
  )
  lines = captured.input["lines"]
  assert len(find(lines, "2647")) == 1
  assert dr(lines, "2647") == 5000
  assert len(find(lines, "2614")) == 1
  assert cr(lines, "2614") == 5000
  assert find(lines, "2645") == []
  assert find(lines, "2641") == []
  # 4425 picked directly as the expense: no parallel basbeloppsrader.
  assert len(find(lines, "4425")) == 1
  assert dr(lines, "4425") == 20000
  assert find(lines, "4598") == []
  assert cr(lines, "2440") == 20000
  assert_balanced(captured.input)


async def test_registration_does_not_create_rc_entry_when_reverse_charge_is_false(captured: Captured) -> None:
  await register([make_item(line_total=8000, vat_rate=0.25, account_number="4010")], subtotal=8000, vat_amount=2000, total=10000, reverse_charge=False)
  lines = captured.input["lines"]
  assert len(find(lines, "2641")) == 1
  for absent in ("2647", "2645", "2614"):
    assert find(lines, absent) == []
  assert_balanced(captured.input)


async def test_registration_creates_per_rate_pairs_for_mixed_rate_reverse_charge(captured: Captured) -> None:
  items = [make_item(line_total=10000, vat_rate=0.25, account_number="6540"), make_item(id="item-2", line_total=5000, vat_rate=0.12, account_number="5410")]
  await register(items, "eu_business", subtotal=15000, vat_amount=0, total=15000, reverse_charge=True)
  lines = captured.input["lines"]
  assert len(find(lines, "2645")) == 2
  assert cr(lines, "2614") == 2500
  assert cr(lines, "2624") == 600
  assert_balanced(captured.input)


# ============================================================
# Foreign currency without an exchange rate: must fail loudly
# ============================================================

RC_EUR = {"subtotal": 1000, "vat_amount": 0, "total": 1000, "currency": "EUR", "reverse_charge": True}


async def test_fx_sek_reverse_charge_invoice_is_unaffected(captured: Captured) -> None:
  items = [make_item(line_total=10000, vat_rate=0.25, account_number="6540")]
  await register(items, "eu_business", subtotal=10000, vat_amount=0, total=10000, currency="SEK", exchange_rate=None, reverse_charge=True)
  lines = captured.input["lines"]
  assert dr(lines, "2645") == 2500
  assert cr(lines, "2614") == 2500
  assert_balanced(captured.input)


async def test_fx_eur_reverse_charge_invoice_with_a_rate_books_fiktiv_moms_in_sek(captured: Captured) -> None:
  await register([make_item(line_total=1000, vat_rate=0.25, account_number="6540")], "eu_business", **{**RC_EUR, "exchange_rate": 11.50})
  lines = captured.input["lines"]
  assert dr(lines, "6540") == 11500
  assert dr(lines, "2645") == 2875
  assert cr(lines, "2614") == 2875
  assert dr(lines, "4535") == 11500
  assert cr(lines, "2440") == 11500
  assert_balanced(captured.input)


async def test_fx_eur_reverse_charge_invoice_without_a_rate_throws(captured: Captured) -> None:
  with pytest.raises(SupplierInvoiceFxRateMissingError):
    await register([make_item(line_total=1000, vat_rate=0.25, account_number="6540")], "eu_business", **{**RC_EUR, "exchange_rate": None})
  assert captured.inputs == []


async def test_fx_the_thrown_error_carries_the_structured_code_and_the_currency(captured: Captured) -> None:
  with pytest.raises(SupplierInvoiceFxRateMissingError) as caught:
    await register([make_item(line_total=1000, vat_rate=0.25, account_number="6540")], "eu_business", **{**RC_EUR, "exchange_rate": None})
  err = caught.value
  assert err.code == "SI_FX_RATE_MISSING"
  assert err.currency == "EUR"
  entry = get_error_entry("SI_FX_RATE_MISSING")
  assert entry is not None
  assert entry.http_status == 400
  message = get_error_message(err)
  assert isinstance(message, str)
  assert "saknar växelkurs" in message.lower()


async def test_fx_eur_domestic_vat_invoice_without_a_rate_throws(captured: Captured) -> None:
  with pytest.raises(SupplierInvoiceFxRateMissingError):
    await register(
      [make_item(line_total=1000, vat_rate=0.25, account_number="6200")], subtotal=1000, vat_amount=250, total=1250, currency="EUR", exchange_rate=None
    )
  assert captured.inputs == []


async def test_fx_kontantmetoden_without_a_rate_throws_but_a_settlement_rate_books(captured: Captured) -> None:
  invoice = inv(**{**RC_EUR, "exchange_rate": None})
  items = [make_item(line_total=1000, vat_rate=0.25, account_number="6540")]
  with pytest.raises(SupplierInvoiceFxRateMissingError):
    await cash(invoice, items, "2024-07-01", "eu_business")
  assert captured.inputs == []
  await cash(invoice, items, "2024-07-01", "eu_business", None, "1930", 11500)
  assert cr(captured.input["lines"], "2614") == 2875
  assert_balanced(captured.input)


async def test_fx_credit_note_in_eur_without_a_rate_throws(captured: Captured) -> None:
  with pytest.raises(SupplierInvoiceFxRateMissingError):
    await credit([make_item(line_total=1000, vat_rate=0.25, account_number="6540")], "eu_business", **{**RC_EUR, "exchange_rate": None})
  assert captured.inputs == []


# ============================================================
# createSupplierInvoicePaymentEntry
# ============================================================


async def test_payment_returns_null_when_no_fiscal_period_found(captured: Captured) -> None:
  captured.period = None
  assert await pay(inv(), 10000, "2024-07-01") is None
  assert captured.inputs == []


async def test_payment_creates_standard_sek_payment(captured: Captured) -> None:
  await pay(inv(total=10000), 10000, "2024-07-01")
  lines = captured.input["lines"]
  assert len(lines) == 2
  assert dr(lines, "2440") == 10000
  assert cr(lines, "1930") == 10000
  assert_balanced(captured.input)


async def test_payment_creates_entry_with_fx_gain(captured: Captured) -> None:
  await pay(inv(total=11500, currency="EUR"), 11500, "2024-07-15", 500)
  lines = captured.input["lines"]
  assert len(lines) == 3
  assert dr(lines, "2440") == 11500
  assert cr(lines, "1930") == 11000
  assert cr(lines, "3960") == 500
  assert_balanced(captured.input)


async def test_payment_creates_entry_with_fx_loss(captured: Captured) -> None:
  await pay(inv(total=11500, currency="EUR"), 11500, "2024-07-15", -300)
  lines = captured.input["lines"]
  assert len(lines) == 3
  assert dr(lines, "2440") == 11500
  assert cr(lines, "1930") == 11800
  assert dr(lines, "7960") == 300
  assert_balanced(captured.input)


async def test_payment_exchange_rate_difference_0_creates_standard_entry(captured: Captured) -> None:
  await pay(inv(), 10000, "2024-07-01", 0)
  lines = captured.input["lines"]
  assert len(lines) == 2
  assert find(lines, "3960") == []
  assert find(lines, "7960") == []
  assert_balanced(captured.input)


async def test_payment_rounds_amounts_to_2_decimal_places(captured: Captured) -> None:
  await pay(inv(), 10000.555, "2024-07-01")
  expected = js_math_round(10000.555 * 100) / 100
  for line in captured.input["lines"]:
    if line["debit_amount"] > 0:
      assert to_double(line["debit_amount"]) == expected
    if line["credit_amount"] > 0:
      assert to_double(line["credit_amount"]) == expected


async def test_payment_sets_source_type(captured: Captured) -> None:
  await pay(inv(id="si-pay-1"), 10000, "2024-07-01")
  assert captured.input["source_type"] == "supplier_invoice_paid"
  assert captured.input["source_id"] == "si-pay-1"


async def test_payment_description_includes_supplier_name_when_provided(captured: Captured) -> None:
  await pay(inv(supplier_invoice_number="LF-200", arrival_number=10), 10000, "2024-07-01", None, "Leverantör AB")
  assert captured.input["description"] == "Utbetalning leverantörsfaktura LF-200, Leverantör AB (ankomstnr 10)"


async def test_payment_credits_the_provided_payment_account_instead_of_1930(captured: Captured) -> None:
  await pay(inv(), 10000, "2024-07-01", None, None, "1940")
  lines = captured.input["lines"]
  assert find(lines, "1930") == []
  assert cr(lines, "1940") == 10000


async def test_payment_falls_back_to_1930_when_payment_account_is_undefined(captured: Captured) -> None:
  await pay(inv(), 10000, "2024-07-01")
  assert cr(captured.input["lines"], "1930") == 10000


async def test_payment_uses_payment_account_on_the_fx_difference_branch_too(captured: Captured) -> None:
  await pay(inv(total=11500, currency="EUR"), 11500, "2024-07-15", 500, None, "2018")
  lines = captured.input["lines"]
  assert find(lines, "1930") == []
  assert cr(lines, "2018") == 11000


async def test_payment_uses_payment_date_not_invoice_date(captured: Captured) -> None:
  await pay(inv(invoice_date="2024-06-01"), 10000, "2024-08-15")
  assert captured.input["entry_date"] == "2024-08-15"


BAG = {"6": "P1", "1": "KS1"}


async def test_sek_clearing_books_the_match_preview_builder_lines(captured: Captured) -> None:
  await pay(inv(total=11231.25, default_dimensions=BAG), 11231, "2024-07-01", None, None, "1930", None, None, 11231.25)
  lines = captured.input["lines"]
  preview = build_supplier_payment_clearing_lines(ap_sek=11231.25, bank_sek=11231, payment_account="1930")["lines"]
  assert lines == [{**line, "dimensions": BAG} for line in preview]
  assert cr(lines, "3740") == 0.25
  assert_balanced(captured.input)
  assert len({id(line["dimensions"]) for line in lines}) == len(lines)


async def test_sek_clearing_books_a_bank_fee_exactly_once_tagged_like_the_rest(captured: Captured) -> None:
  await pay(inv(total=1000, default_dimensions=BAG), 1000, "2024-07-01", None, None, "1930", None, 50, 1000)
  lines = captured.input["lines"]
  assert [[line["account_number"], line["debit_amount"], line["credit_amount"], line["dimensions"]] for line in lines] == [
    ["2440", 1000, 0, BAG],
    ["1930", 0, 1050, BAG],
    ["6570", 50, 0, BAG],
  ]
  assert_balanced(captured.input)


async def test_sek_clearing_leaves_the_lines_untagged_for_an_untagged_invoice(captured: Captured) -> None:
  await pay(inv(total=1000), 400, "2024-07-01", None, None, "1930", None, None, 1000)
  lines = captured.input["lines"]
  assert [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in lines] == [["2440", 400, 0], ["1930", 0, 400]]
  for line in lines:
    assert line.get("dimensions") is None


async def test_sek_clearing_refuses_an_exchange_rate_difference(captured: Captured) -> None:
  with pytest.raises(ValueError, match="a SEK clearing has no exchange rate difference"):
    await pay(inv(), 1000, "2024-07-01", 20, None, "1930", None, None, 1000)
  assert captured.inputs == []


# ============================================================
# createSupplierInvoiceCashEntry
# ============================================================


async def test_cash_returns_null_when_no_fiscal_period_found(captured: Captured) -> None:
  captured.period = None
  assert await cash(inv(), [make_item()], "2024-07-01", "swedish_business") is None
  assert captured.inputs == []


async def test_cash_domestic_with_vat_credits_1930_not_2440(captured: Captured) -> None:
  await cash(
    inv(subtotal=8000, vat_amount=2000, total=10000), [make_item(line_total=8000, account_number="6200", vat_rate=0.25)], "2024-07-01", "swedish_business"
  )
  lines = captured.input["lines"]
  assert dr(lines, "6200") == 8000
  assert dr(lines, "2641") == 2000
  assert len(find(lines, "1930")) == 1
  assert cr(lines, "1930") == 10000
  assert_balanced(captured.input)


async def test_cash_credits_the_provided_payment_account_instead_of_1930(captured: Captured) -> None:
  invoice = inv(subtotal=8000, vat_amount=2000, total=10000)
  await cash(invoice, [make_item(line_total=8000, account_number="6200", vat_rate=0.25)], "2024-07-01", "swedish_business", None, "2018")
  lines = captured.input["lines"]
  assert find(lines, "1930") == []
  assert cr(lines, "2018") == 10000
  assert_balanced(captured.input)


async def test_cash_domestic_zero_vat(captured: Captured) -> None:
  await cash(inv(subtotal=5000, vat_amount=0, total=5000), [make_item(line_total=5000, account_number="5410", vat_rate=0)], "2024-07-01", "swedish_business")
  lines = captured.input["lines"]
  assert dr(lines, "5410") == 5000
  assert cr(lines, "1930") == 5000
  assert find(lines, "2641") == []
  assert_balanced(captured.input)


@HEAD
async def test_cash_eu_goods_land_on_4515_and_4598_ruta_20(captured: Captured) -> None:
  """crm#1323."""
  invoice = inv(subtotal=1000, vat_amount=0, total=1000, reverse_charge=True, reverse_charge_kind="eu_goods")
  await cash(invoice, [make_item(line_total=1000, account_number="4010", vat_rate=0)], "2024-07-01", "eu_business")
  lines = captured.input["lines"]
  assert dr(lines, "4515") == 1000
  assert cr(lines, "4598") == 1000
  assert find(lines, "4535") == []
  assert_balanced(captured.input)


async def test_cash_eu_reverse_charge_credits_1930(captured: Captured) -> None:
  invoice = inv(subtotal=10000, vat_amount=0, total=10000, reverse_charge=True)
  await cash(invoice, [make_item(line_total=10000, account_number="6540", vat_rate=0.25)], "2024-07-01", "eu_business")
  lines = captured.input["lines"]
  assert dr(lines, "2645") == 2500
  assert cr(lines, "2614") == 2500
  assert len(find(lines, "1930")) == 1
  assert cr(lines, "1930") == 10000
  assert_balanced(captured.input)


@HEAD
async def test_cash_books_no_basis_pair_for_an_item_whose_account_reports_ruta_20_24_itself(captured: Captured, chart: ChartReads) -> None:
  """crm#1096."""
  chart.queue = [momskoder({"6540": "reverse_charge_eu_services"})]
  invoice = inv(subtotal=10000, vat_amount=0, total=10000, reverse_charge=True)
  await cash(invoice, [make_item(line_total=10000, account_number="6540", vat_rate=0)], "2024-07-01", "eu_business")
  lines = captured.input["lines"]
  assert dr(lines, "2645") == 2500
  assert find(lines, "4535") == []
  assert find(lines, "4598") == []
  assert cr(lines, "1930") == 10000
  assert_balanced(captured.input)


@HEAD
async def test_cash_self_assesses_an_item_on_an_account_at_12_at_that_sats_on_2624(captured: Captured, chart: ChartReads) -> None:
  """crm#1096: without a basis pair, at payment."""
  chart.queue = [momskoder({"4057": ("reverse_charge_eu_goods", 0.12)})]
  await cash(inv(subtotal=10000, vat_amount=0, total=10000, reverse_charge=True), rows_4057_6540(), "2024-07-01", "eu_business")
  assert sides_of(captured.input["lines"]) == [
    ["4057", 6000, 0],
    ["6540", 4000, 0],
    ["2645", 720, 0],
    ["2624", 0, 720],
    ["2645", 1000, 0],
    ["2614", 0, 1000],
    ["4535", 4000, 0],
    ["4598", 0, 4000],
    ["1930", 0, 10000],
  ]
  assert_balanced(captured.input)


async def test_cash_eu_reverse_charge_with_a_0_rate_line_self_assesses_at_25(captured: Captured) -> None:
  invoice = inv(subtotal=12000, vat_amount=0, total=12000, reverse_charge=True)
  await cash(invoice, [make_item(line_total=12000, account_number="5910", vat_rate=0, reverse_charge_rate=None)], "2024-07-01", "eu_business")
  lines = captured.input["lines"]
  assert dr(lines, "2645") == 3000
  assert cr(lines, "2614") == 3000
  assert dr(lines, "4535") == 12000
  assert cr(lines, "1930") == 12000
  assert_balanced(captured.input)


async def test_cash_has_no_2440_line(captured: Captured) -> None:
  await cash(inv(), [make_item()], "2024-07-01", "swedish_business")
  assert find(captured.input["lines"], "2440") == []


async def test_cash_creates_per_rate_2641_lines_for_mixed_rate_domestic_cash_entry(captured: Captured) -> None:
  items = [make_item(line_total=10000, vat_rate=0.25), make_item(id="item-2", line_total=3000, vat_rate=0.06, account_number="5410")]
  await cash(inv(vat_amount=2680, total=15680), items, "2024-06-01", "swedish_business")
  vat2641 = find(captured.input["lines"], "2641")
  assert len(vat2641) == 2
  assert to_double(by_desc(vat2641, "25%")["debit_amount"]) == 2500
  assert to_double(by_desc(vat2641, "6%")["debit_amount"]) == 180
  assert_balanced(captured.input)


async def test_cash_sets_source_type(captured: Captured) -> None:
  await cash(inv(id="si-cash-1"), [make_item()], "2024-07-01", "swedish_business")
  assert captured.input["source_type"] == "supplier_invoice_cash_payment"
  assert captured.input["source_id"] == "si-cash-1"


async def test_cash_description_includes_supplier_name_when_provided(captured: Captured) -> None:
  await cash(inv(supplier_invoice_number="LF-300"), [make_item()], "2024-07-01", "swedish_business", "Leverantör AB")
  assert captured.input["description"] == "Kontantbetalning leverantörsfaktura LF-300, Leverantör AB"


async def test_cash_description_falls_back_without_supplier_name(captured: Captured) -> None:
  await cash(inv(supplier_invoice_number="LF-300"), [make_item()], "2024-07-01", "swedish_business")
  assert captured.input["description"] == "Kontantbetalning leverantörsfaktura LF-300"


@HEAD
async def test_cash_names_a_number_less_invoice_by_its_ankomstnummer(captured: Captured) -> None:
  """crm#1039."""
  await cash(inv(supplier_invoice_number=None, arrival_number=12), [make_item()], "2024-07-01", "swedish_business", "Leverantör AB")
  assert captured.input["description"] == "Kontantbetalning leverantörsfaktura ankomstnr 12, Leverantör AB"


async def test_cash_carries_the_invoice_dimensions_onto_every_leg(captured: Captured) -> None:
  invoice = inv(subtotal=8009.92, vat_amount=2002.48, total=10012.4, default_dimensions=BAG)
  items = [make_item(line_total=8009.92, account_number="6200", vat_rate=0.25)]
  await cash(invoice, items, "2024-07-01", "swedish_business", None, "1930", 10012, None, 25)
  lines = captured.input["lines"]
  assert [line["account_number"] for line in lines] == ["6200", "2641", "1930", "3740", "6570"]
  for line in lines:
    assert line["dimensions"] == BAG
  assert cr(lines, "1930") == 10037
  assert_balanced(captured.input)


# createSupplierInvoiceCashEntry: foreign-currency settlement


async def test_cash_fx_books_a_no_vat_foreign_invoice_at_the_payment_date_rate(captured: Captured) -> None:
  invoice = inv(currency="USD", exchange_rate=9.20, subtotal=19, vat_amount=0, total=19)
  items = [make_item(line_total=19, account_number="4000", vat_rate=0, vat_amount=0)]
  await cash(invoice, items, "2026-01-19", "non_eu_business", None, "1930", 175.28)
  lines = captured.input["lines"]
  assert dr(lines, "4000") == 175.28
  assert cr(lines, "1930") == 175.28
  for absent in ("7960", "3960", "2641"):
    assert find(lines, absent) == []
  assert_balanced(captured.input)


async def test_cash_fx_translates_a_foreign_reverse_charge_invoice_at_the_payment_rate(captured: Captured) -> None:
  invoice = inv(currency="USD", exchange_rate=9.20, subtotal=100, vat_amount=0, total=100, reverse_charge=True)
  items = [make_item(line_total=100, account_number="6540", vat_rate=0.25, vat_amount=0)]
  await cash(invoice, items, "2026-01-19", "eu_business", None, "1930", 922.50)
  lines = captured.input["lines"]
  assert dr(lines, "6540") == 922.50
  assert abs(dr(lines, "2645") - 230.63) < 0.005
  assert abs(cr(lines, "2614") - 230.63) < 0.005
  assert cr(lines, "1930") == 922.50
  assert_balanced(captured.input)


async def test_cash_fx_folds_a_sub_ore_residual_into_the_largest_expense_line(captured: Captured) -> None:
  invoice = inv(currency="USD", exchange_rate=1.75, subtotal=100, vat_amount=0, total=100)
  items = [
    make_item(id="a", line_total=33.33, account_number="4000", vat_rate=0, vat_amount=0),
    make_item(id="b", line_total=66.67, account_number="5000", vat_rate=0, vat_amount=0),
  ]
  await cash(invoice, items, "2026-01-19", "swedish_business", None, "1930", 175.28)
  lines = captured.input["lines"]
  debit_sum = 0.0
  for line in lines:
    if line["debit_amount"] > 0:
      debit_sum += to_double(line["debit_amount"])
  assert js_math_round(debit_sum * 100) / 100 == 175.28
  assert cr(lines, "1930") == 175.28
  assert_balanced(captured.input)


async def test_cash_fx_ignores_settled_bank_sek_for_a_sek_invoice(captured: Captured) -> None:
  invoice = inv(currency="SEK", subtotal=8000, vat_amount=2000, total=10000)
  await cash(invoice, [make_item(line_total=8000, account_number="6200", vat_rate=0.25)], "2024-07-01", "swedish_business", None, "1930", 9999)
  lines = captured.input["lines"]
  assert dr(lines, "6200") == 8000
  assert dr(lines, "2641") == 2000
  assert cr(lines, "1930") == 10000
  assert_balanced(captured.input)


# ============================================================
# createSupplierCreditNoteEntry
# ============================================================


async def test_credit_note_returns_null_when_no_fiscal_period_found(captured: Captured) -> None:
  captured.period = None
  assert await credit([make_item()]) is None
  assert captured.inputs == []


async def test_credit_note_domestic(captured: Captured) -> None:
  await credit([make_item(line_total=8000, account_number="6200", vat_rate=0.25)], subtotal=8000, vat_amount=2000, total=10000)
  lines = captured.input["lines"]
  assert dr(lines, "2440") == 10000
  assert cr(lines, "2440") == 0
  assert cr(lines, "6200") == 8000
  assert dr(lines, "6200") == 0
  assert cr(lines, "2641") == 2000
  assert dr(lines, "2641") == 0
  assert_balanced(captured.input)


async def test_credit_note_domestic_zero_vat(captured: Captured) -> None:
  await credit([make_item(line_total=5000, account_number="6200", vat_rate=0)], subtotal=5000, vat_amount=0, total=5000)
  lines = captured.input["lines"]
  assert dr(lines, "2440") == 5000
  assert cr(lines, "6200") == 5000
  assert find(lines, "2641") == []
  assert_balanced(captured.input)


@HEAD
async def test_credit_note_reverses_no_basis_pair_for_an_item_whose_account_reports_ruta_20_24_itself(captured: Captured, chart: ChartReads) -> None:
  """crm#1096: as registration booked none."""
  chart.queue = [momskoder({"4056": "reverse_charge_eu_goods"})]
  await credit(rows_4056_6540(), "eu_business", subtotal=-10000, vat_amount=0, total=-10000, reverse_charge=True)
  lines = captured.input["lines"]
  assert cr(lines, "2645") == 2500
  assert dr(lines, "2614") == 2500
  # Only the 6540 part had a basis pair at registration.
  assert cr(lines, "4535") == 4000
  assert dr(lines, "4598") == 4000
  assert_balanced(captured.input)


@HEAD
async def test_credit_note_reverses_an_eu_goods_purchase_on_4515_and_4598(captured: Captured) -> None:
  """crm#1323: the box its registration booked."""
  items = [make_item(line_total=1000, account_number="4010", vat_rate=0)]
  await credit(items, "eu_business", subtotal=-1000, vat_amount=0, total=-1000, reverse_charge=True, reverse_charge_kind="eu_goods")
  lines = captured.input["lines"]
  assert cr(lines, "4515") == 1000
  assert dr(lines, "4598") == 1000
  assert find(lines, "4535") == []
  assert cr(lines, "2645") == 250
  assert_balanced(captured.input)


async def test_credit_note_reverses_the_basis_pair_of_a_periodiserad_item(captured: Captured, chart: ChartReads) -> None:
  """crm#1096: as registration booked it on the interim account."""
  chart.queue = [momskoder({"6540": "reverse_charge_eu_services"})]
  await credit(periodiserad_6540(), "eu_business", subtotal=-12000, vat_amount=0, total=-12000, reverse_charge=True)
  lines = captured.input["lines"]
  assert cr(lines, "1790") == 12000
  assert cr(lines, "4535") == 12000
  assert dr(lines, "4598") == 12000
  assert_balanced(captured.input)


async def test_credit_note_eu_reverse_charge_reversal(captured: Captured) -> None:
  await credit(
    [make_item(line_total=10000, account_number="6540", vat_rate=0.25)], "eu_business", subtotal=10000, vat_amount=0, total=10000, reverse_charge=True
  )
  lines = captured.input["lines"]
  assert cr(lines, "2645") == 2500
  assert dr(lines, "2645") == 0
  assert dr(lines, "2614") == 2500
  assert cr(lines, "2614") == 0
  assert cr(lines, "6540") == 10000
  assert cr(lines, "4535") == 10000
  assert dr(lines, "4535") == 0
  assert dr(lines, "4598") == 10000
  assert cr(lines, "4598") == 0
  assert dr(lines, "2440") == 10000
  assert_balanced(captured.input)


async def test_credit_note_reverses_a_0_rate_reverse_charge_credit_note_at_25(captured: Captured) -> None:
  items = [make_item(line_total=12000, account_number="5910", vat_rate=0, reverse_charge_rate=None)]
  await credit(items, "eu_business", subtotal=12000, vat_amount=0, total=12000, reverse_charge=True)
  lines = captured.input["lines"]
  assert cr(lines, "2645") == 3000
  assert dr(lines, "2614") == 3000
  assert cr(lines, "4535") == 12000
  assert dr(lines, "4598") == 12000
  assert dr(lines, "2440") == 12000
  assert_balanced(captured.input)


@HEAD
async def test_credit_note_debits_a_row_the_original_credits(captured: Captured) -> None:
  """Öresavrundning downwards, and 2440 by what the original credited. Registration: 6110 D 799.60, 3740 K 0.50,
  2641 D 199.90, 2440 K 999.00."""
  items = [
    make_item(id="i1", line_total=799.6, account_number="6110", vat_rate=0.25),
    make_item(id="i2", line_total=-0.5, account_number="3740", vat_rate=0, vat_amount=0),
  ]
  await credit(items, subtotal=799.1, vat_amount=199.9, total=999)
  assert sides_of(captured.input["lines"]) == [["2440", 999, 0], ["6110", 0, 799.6], ["3740", 0.5, 0], ["2641", 0, 199.9]]
  assert_balanced(captured.input)


@HEAD
async def test_credit_note_reverses_a_rabatt_row_and_its_moms_netted_on_their_account_and_rate(captured: Captured) -> None:
  items = [
    make_item(id="i1", line_total=500, account_number="6212", vat_rate=0.25),
    make_item(id="i2", line_total=-50, account_number="6212", vat_rate=0.25),
  ]
  await credit(items, subtotal=450, vat_amount=112.5, total=562.5)
  assert sides_of(captured.input["lines"]) == [["2440", 562.5, 0], ["6212", 0, 450], ["2641", 0, 112.5]]


@HEAD
async def test_credit_note_reverses_a_reverse_charge_stored_as_the_verifikats_own_rows_row_by_row(captured: Captured, chart: ChartReads) -> None:
  # The provider migration (and the register-booked tool) store the verifikat's rows with reverse_charge off: 2614 and
  # 4598 net to a credit, so rutor 21, 30 and 48 fall back only if each row returns on its own other side.
  items = [
    make_item(id="i1", line_total=4000, account_number="6540", vat_rate=0, vat_amount=0),
    make_item(id="i2", line_total=1000, account_number="2645", vat_rate=0, vat_amount=0),
    make_item(id="i3", line_total=-1000, account_number="2614", vat_rate=0, vat_amount=0),
    make_item(id="i4", line_total=4000, account_number="4535", vat_rate=0, vat_amount=0),
    make_item(id="i5", line_total=-4000, account_number="4598", vat_rate=0, vat_amount=0),
  ]
  await credit(items, "eu_business", subtotal=4000, vat_amount=0, total=4000)
  assert sides_of(captured.input["lines"]) == [
    ["2440", 4000, 0],
    ["6540", 0, 4000],
    ["2645", 0, 1000],
    ["2614", 1000, 0],
    ["4535", 0, 4000],
    ["4598", 4000, 0],
  ]
  assert chart.company_ids == []


@HEAD
async def test_credit_note_self_assesses_a_reverse_charge_rabatt_row_on_the_net_base(captured: Captured) -> None:
  items = [
    make_item(id="i1", line_total=10000, account_number="6540", vat_rate=0),
    make_item(id="i2", line_total=-1000, account_number="6540", vat_rate=0),
  ]
  await credit(items, "eu_business", subtotal=9000, vat_amount=0, total=9000, reverse_charge=True, vat_treatment="reverse_charge")
  assert sides_of(captured.input["lines"]) == [
    ["2440", 9000, 0],
    ["6540", 0, 9000],
    ["2645", 0, 2250],
    ["2614", 2250, 0],
    ["4535", 0, 9000],
    ["4598", 9000, 0],
  ]


@HEAD
async def test_credit_note_credits_2440_for_an_original_whose_rows_net_below_zero(captured: Captured) -> None:
  await credit([make_item(line_total=-800, account_number="4010", vat_rate=0, vat_amount=0)], subtotal=-800, vat_amount=0, total=-800)
  assert sides_of(captured.input["lines"]) == [["2440", 0, 800], ["4010", 800, 0]]


# rows that do not add up to the invoice payable are refused before anything is posted (crm#1094)


def assert_mismatch(error: Exception, rows_payable_sek: float, invoice_payable_sek: float) -> None:
  assert isinstance(error, supplier_invoice_entries.SupplierCreditNoteRowsMismatchError)  # type: ignore[attr-defined]
  assert (to_double(error.rows_payable_sek), to_double(error.invoice_payable_sek)) == (rows_payable_sek, invoice_payable_sek)


async def assert_rows_match_payable(original: dict[str, Any], items: list[dict[str, Any]], supplier_type: str, payable_sek: Any) -> None:
  ask = supplier_invoice_entries.assert_supplier_credit_note_rows_match_payable  # type: ignore[attr-defined]
  await ask(S, "company-1", original, items, supplier_type, payable_sek)


@HEAD
@pytest.mark.parametrize(
  ("rows", "invoice_payable_sek", "rows_payable_sek"),
  [
    pytest.param([(-500, "4000")], 125, -500, id="a row signed against its invoice"),
    pytest.param([(800.4, "4000"), (800.4, "4000"), (-0.4, "3740")], 800, 1600.4, id="duplicated rows"),
    # A header without rows, as a migration leaves some: nothing to reverse.
    pytest.param([], 1250, 0, id="no rows at all"),
  ],
)
async def test_credit_note_refuses_rows_that_do_not_add_up_to_the_payable(
  captured: Captured, rows: list[tuple[float, str]], invoice_payable_sek: float, rows_payable_sek: float
) -> None:
  items = [make_item(id=f"i{i}", line_total=total, account_number=account, vat_rate=0, vat_amount=0) for i, (total, account) in enumerate(rows, 1)]
  mismatch = supplier_invoice_entries.SupplierCreditNoteRowsMismatchError  # type: ignore[attr-defined]
  note = inv(is_credit_note=True, vat_treatment="exempt", total=invoice_payable_sek)
  with pytest.raises(mismatch) as posted:
    await credit_rows(note, items, "swedish_business", None, invoice_payable_sek)
  assert_mismatch(posted.value, rows_payable_sek, invoice_payable_sek)
  assert captured.inputs == []

  # The service asks the same rule of the ORIGINAL before it draws an ankomstnummer: the same refusal, the same
  # figures, nothing looked up or posted.
  captured.period_lookups.clear()
  with pytest.raises(mismatch) as asked:
    await assert_rows_match_payable(inv(vat_treatment="exempt", total=invoice_payable_sek), items, "swedish_business", invoice_payable_sek)
  assert_mismatch(asked.value, rows_payable_sek, invoice_payable_sek)
  assert captured.period_lookups == []
  assert captured.inputs == []


@HEAD
async def test_credit_note_payable_check_answers_the_service_and_reads_the_momskoder_of_a_reverse_charge(captured: Captured, chart: ChartReads) -> None:
  items = [make_item(line_total=4000, account_number="6540", vat_rate=0)]
  original = inv(subtotal=4000, vat_amount=0, total=4000, reverse_charge=True, vat_treatment="reverse_charge")
  await assert_rows_match_payable(original, items, "eu_business", 4000)
  # The fiktiv moms and the basis pair net to zero: 244x moves by the net.
  with pytest.raises(supplier_invoice_entries.SupplierCreditNoteRowsMismatchError) as caught:  # type: ignore[attr-defined]
    await assert_rows_match_payable(original, items, "eu_business", 5000)
  assert_mismatch(caught.value, 4000, 5000)
  assert len(chart.company_ids) == 2
  assert captured.period_lookups == []
  assert captured.inputs == []


EUR_AT_11_50 = {"currency": "EUR", "exchange_rate": 11.5}


@HEAD
@pytest.mark.parametrize(
  ("header", "count", "invoice_payable_sek", "taken"),
  [
    # The tolerance is the registration's own (supplierInvoiceTotalsTolerance: 0.50 plus half an öre per line, capped at
    # 2.00, in the invoice's currency), at the invoice's rate and never under 1 kr.
    pytest.param({}, 1, 11, True, id="one SEK row 1.00 kr off: the floor"),
    pytest.param({}, 1, 11.01, False, id="one SEK row 1.01 kr off"),
    pytest.param({}, 200, 2001.5, True, id="200 SEK rows 1.50 kr off: 0.50 plus half an öre per row"),
    pytest.param({}, 200, 2001.51, False, id="200 SEK rows 1.51 kr off"),
    pytest.param({}, 400, 4002.01, False, id="400 SEK rows 2.01 kr off: the cap"),
    # 0.30 EUR between the document total and its lines: 3.45 kr at 11.50.
    pytest.param(EUR_AT_11_50, 1, 118.45, True, id="a euro row 0.30 EUR off at 11.50"),
    # The rule gives one row 0.505 EUR, 5.81 kr at 11.50; 0.60 EUR is 6.90 kr.
    pytest.param(EUR_AT_11_50, 1, 121.9, False, id="a euro row 0.60 EUR off at 11.50"),
  ],
)
async def test_credit_note_tolerates_what_the_registration_accepts_as_rounding(
  captured: Captured, header: dict[str, Any], count: int, invoice_payable_sek: float, taken: bool
) -> None:
  items = [make_item(id=f"i{i}", line_total=10, account_number="4010", vat_rate=0, vat_amount=0) for i in range(count)]
  note = inv(is_credit_note=True, vat_treatment="exempt", **header)
  if taken:
    assert await credit_rows(note, items, "swedish_business", None, invoice_payable_sek)
    assert len(captured.inputs) == 1
  else:
    with pytest.raises(supplier_invoice_entries.SupplierCreditNoteRowsMismatchError):  # type: ignore[attr-defined]
      await credit_rows(note, items, "swedish_business", None, invoice_payable_sek)
    assert captured.inputs == []


@HEAD
async def test_credit_note_posts_rows_within_1_kr_of_the_payable(captured: Captured) -> None:
  """A display-only öresavrundning."""
  note = inv(is_credit_note=True, subtotal=425, vat_amount=106.25, total=531)
  await credit_rows(note, [make_item(line_total=425, account_number="4010", vat_rate=0.25)], "swedish_business", None, 531)
  assert sides_of(captured.input["lines"]) == [["2440", 531.25, 0], ["4010", 0, 425], ["2641", 0, 106.25]]


@HEAD
async def test_credit_note_counts_a_244x_row_toward_the_payable_and_books_no_skuld_line_of_0(captured: Captured) -> None:
  # A migrated shape: the skuld stored as a row, so the rows net to zero.
  items = [
    make_item(id="i1", line_total=-1250, account_number="2440", vat_rate=0),
    make_item(id="i2", line_total=250, account_number="2641", vat_rate=0),
    make_item(id="i3", line_total=1000, account_number="6110", vat_rate=0),
  ]
  await credit_rows(inv(is_credit_note=True, subtotal=1000, vat_amount=250, total=1250), items, "swedish_business", None, 1250)
  assert sides_of(captured.input["lines"]) == [["2440", 1250, 0], ["2641", 0, 250], ["6110", 0, 1000]]
  assert_balanced(captured.input)


@HEAD
async def test_credit_note_reverses_an_item_on_an_account_at_12_on_2624_without_a_basis_pair(captured: Captured, chart: ChartReads) -> None:
  """crm#1096: the registration case, every line on its other side: ruta 31 and 48 fall back by 720, ruta 20 (4057's
  momskod) by 6 000, and only the 6540 part had a 4535/4598 pair to reverse."""
  chart.queue = [momskoder({"4057": ("reverse_charge_eu_goods", 0.12)})]
  await credit(rows_4057_6540(), "eu_business", subtotal=10000, vat_amount=0, total=10000, reverse_charge=True)
  assert sides_of(captured.input["lines"]) == [
    ["2440", 10000, 0],
    ["4057", 0, 6000],
    ["6540", 0, 4000],
    ["2645", 0, 720],
    ["2624", 720, 0],
    ["2645", 0, 1000],
    ["2614", 1000, 0],
    ["4535", 0, 4000],
    ["4598", 4000, 0],
  ]
  assert_balanced(captured.input)


# an invoice and its full credit note net to zero on every account and dimension cell


def net_by_cell(lines: list[dict[str, Any]]) -> dict[str, float]:
  """Net debit per account and dimensions bag, to the öre."""
  cells: dict[str, float] = {}
  for line in lines:
    key = f"{line['account_number']} {sorted((line.get('dimensions') or {}).items())}"
    cells[key] = js_math_round(((cells.get(key) or 0.0) + to_double(line["debit_amount"]) - to_double(line["credit_amount"])) * 100) / 100
  return cells


RC_HEADER = {"reverse_charge": True, "vat_treatment": "reverse_charge", "vat_amount": 0}


@pytest.mark.parametrize(
  ("header", "rows", "supplier_type", "codes"),
  [
    pytest.param(
      {"default_dimensions": {"1": "KS01"}},
      [
        {"line_total": 1000, "account_number": "4010", "vat_rate": 0.25, "dimensions": {"6": "P001"}},
        {"line_total": 500, "account_number": "4010", "vat_rate": 0.12},
        {"line_total": -100, "account_number": "4730", "vat_rate": 0.25},
        {"line_total": -0.4, "account_number": "3740", "vat_rate": 0, "vat_amount": 0},
      ],
      "swedish_business",
      None,
      marks=HEAD,
      id="tagged rows at two rates, a rabatt on an account of its own and an öresavrundning downwards",
    ),
    pytest.param(
      RC_HEADER,
      [
        {"line_total": 6000, "account_number": "4057", "vat_rate": 0},
        {"line_total": 4000, "account_number": "6540", "vat_rate": 0},
        {"line_total": -500, "account_number": "6540", "vat_rate": 0},
      ],
      "eu_business",
      {"4057": ("reverse_charge_eu_goods", 0.12)},
      marks=HEAD,
      id="a reverse charge with a rabatt row beside an account at 12 %",
    ),
    pytest.param(
      RC_HEADER,
      [{"line_total": 8000, "account_number": "4600", "vat_rate": 0}, {"line_total": -800, "account_number": "4600", "vat_rate": 0}],
      "swedish_business",
      None,
      marks=HEAD,
      id="a byggtjänst under omvänd betalningsskyldighet with a credit row",
    ),
    pytest.param(
      {"currency": "EUR", "exchange_rate": 11.5, "vat_amount": 0},
      [
        {"line_total": 200, "account_number": "4056", "vat_rate": 0, "vat_amount": 0},
        {"line_total": 50, "account_number": "2645", "vat_rate": 0, "vat_amount": 0},
        {"line_total": -50, "account_number": "2614", "vat_rate": 0, "vat_amount": 0},
      ],
      "eu_business",
      None,
      marks=HEAD,
      id="a reverse charge stored as the verifikat's rows, in euro",
    ),
    pytest.param(
      {"vat_amount": 0},
      [
        {"line_total": 10000, "account_number": "7412", "vat_rate": 0, "apply_slp": True},
        {"line_total": -2000, "account_number": "7412", "vat_rate": 0, "apply_slp": True},
      ],
      "swedish_business",
      None,
      marks=HEAD,
      id="an SLP premium with a rebate",
    ),
    pytest.param(
      {},
      [
        {
          "line_total": 600,
          "account_number": "5420",
          "vat_rate": 0.25,
          "accrual_period_start": "2024-07-01",
          "accrual_period_end": "2025-06-30",
          "accrual_balance_account": "1790",
        },
        {"line_total": -0.25, "account_number": "3740", "vat_rate": 0, "vat_amount": 0},
      ],
      "swedish_business",
      None,
      marks=HEAD,
      id="a periodiserad row beside an öresavrundning downwards",
    ),
  ],
)
async def test_an_invoice_and_its_full_credit_note_net_to_zero_on_every_cell(
  captured: Captured,
  chart: ChartReads,
  header: dict[str, Any],
  rows: list[dict[str, Any]],
  supplier_type: str,
  codes: dict[str, str | tuple[str, float]] | None,
) -> None:
  if codes:
    # The registration and the credit note each read the momskoder once.
    chart.queue = [momskoder(codes), momskoder(codes)]
  invoice = inv(**header)
  items = [make_item(id=f"i{i}", **row) for i, row in enumerate(rows, 1)]
  await create_supplier_invoice_registration_entry(S, "company-1", "user-1", invoice, items, supplier_type)  # type: ignore[arg-type]
  # What creditSupplierInvoice books: a credit note row with the original's header (buildSupplierCreditNoteRow) and the
  # original's rows.
  await credit_rows(
    {**invoice, "id": "si-cn-1", "is_credit_note": True, "credited_invoice_id": invoice["id"], "invoice_date": "2024-07-15"}, items, supplier_type
  )
  registration, note = captured.inputs
  assert_balanced(note)
  for line in note["lines"]:
    assert line["debit_amount"] >= 0
    assert line["credit_amount"] >= 0
    assert not (line["debit_amount"] > 0 and line["credit_amount"] > 0)
  assert sorted(net_by_cell(note["lines"])) == sorted(net_by_cell(registration["lines"]))
  assert {cell: net for cell, net in net_by_cell([*registration["lines"], *note["lines"]]).items() if net != 0} == {}


async def test_credit_note_2440_line_is_first(captured: Captured) -> None:
  await credit([make_item(line_total=8000, account_number="6200", vat_rate=0.25)], total=10000, vat_amount=2000)
  assert captured.input["lines"][0]["account_number"] == "2440"


async def test_credit_note_description_includes_supplier_name_when_provided(captured: Captured) -> None:
  items = [make_item(line_total=8000, account_number="6200", vat_rate=0.25)]
  await credit(items, "swedish_business", "Leverantör AB", supplier_invoice_number="LF-400", arrival_number=7, total=10000, vat_amount=2000)
  assert captured.input["description"] == "Kreditfaktura leverantör LF-400, Leverantör AB (ankomstnr 7)"


@HEAD
async def test_credit_note_leaves_a_missing_number_out_of_the_verifikat_text(captured: Captured) -> None:
  """crm#1039."""
  items = [make_item(line_total=8000, account_number="6200", vat_rate=0.25)]
  await credit(items, "swedish_business", "Leverantör AB", supplier_invoice_number=None, arrival_number=7, total=10000, vat_amount=2000)
  assert captured.input["description"] == "Kreditfaktura leverantör, Leverantör AB (ankomstnr 7)"


async def test_credit_note_sets_source_type(captured: Captured) -> None:
  await credit([make_item()], id="si-cn-1")
  assert captured.input["source_type"] == "supplier_credit_note"
  assert captured.input["source_id"] == "si-cn-1"


async def test_credit_note_reverses_mixed_rate_reverse_charge_with_correct_per_rate_accounts(captured: Captured) -> None:
  items = [make_item(line_total=10000, vat_rate=0.25, account_number="6540"), make_item(id="item-2", line_total=5000, vat_rate=0.12, account_number="5410")]
  await credit(items, "eu_business", vat_amount=0, total=15000, reverse_charge=True)
  lines = captured.input["lines"]
  assert len(find(lines, "2645")) == 2
  assert dr(lines, "2614") == 2500
  assert dr(lines, "2624") == 600
  assert_balanced(captured.input)


# ============================================================
# buildSupplierInvoicePrivatelyPaidLines: utlägg (a person paid)
# ============================================================

DESC = "Faktura LF-001, Pressbyrån (ankomstnr 1)"


def assert_claim_lines_balanced(lines: list[dict[str, Any]]) -> None:
  debits = credits_ = 0.0
  for line in lines:
    debits += to_double(line["debit_amount"])
    credits_ += to_double(line["credit_amount"])
  assert js_math_round(debits * 100) == js_math_round(credits_ * 100)
  for line in lines:
    assert line["debit_amount"] >= 0 and line["credit_amount"] >= 0
    assert (line["debit_amount"] > 0) != (line["credit_amount"] > 0)


def privately(items: list[dict[str, Any]], liability: str = "2893", description: str = DESC, **invoice: Any) -> list[dict[str, Any]]:
  return build_supplier_invoice_privately_paid_lines(inv(**invoice), items, liability, description)


async def test_privately_ab_owner_books_expense_vat_and_2893(captured: Captured) -> None:
  lines = privately([make_item(line_total=400, account_number="6110", vat_rate=0.25)], subtotal=400, vat_amount=100, total=500)
  assert len(find(lines, "6110")) == 1
  assert dr(lines, "6110") == 400
  assert find(lines, "6110")[0]["line_description"] == DESC
  assert len(find(lines, "2641")) == 1
  assert dr(lines, "2641") == 100
  assert "Ingående moms 25%" in find(lines, "2641")[0]["line_description"]
  assert len(find(lines, "2893")) == 1
  assert cr(lines, "2893") == 500
  for absent in ("2440", "1930", "2018"):
    assert find(lines, absent) == []
  assert_claim_lines_balanced(lines)


async def test_privately_credits_whatever_liability_the_caller_resolved(captured: Captured) -> None:
  items = [make_item(line_total=400, account_number="6110", vat_rate=0.25)]
  ef = privately(items, "2018", subtotal=400, vat_amount=100, total=500)
  assert cr(ef, "2018") == 500
  assert find(ef, "2893") == []
  employee = privately(items, "2820", subtotal=400, vat_amount=100, total=500)
  assert cr(employee, "2820") == 500
  assert find(employee, "2893") == []
  assert_claim_lines_balanced(employee)


async def test_privately_skips_the_2641_line_when_the_invoice_has_zero_vat(captured: Captured) -> None:
  lines = privately([make_item(line_total=500, account_number="5460", vat_rate=0)], subtotal=500, vat_amount=0, total=500)
  assert dr(lines, "5460") == 500
  assert find(lines, "2641") == []
  assert cr(lines, "2893") == 500
  assert_claim_lines_balanced(lines)


async def test_privately_mixed_rate_kvitto_one_2641_line_per_rate(captured: Captured) -> None:
  items = [make_item(line_total=100, account_number="5810", vat_rate=0.12), make_item(line_total=100, account_number="5611", vat_rate=0.25)]
  lines = privately(items, subtotal=200, vat_amount=37, total=237)
  assert len(find(lines, "2641")) == 2
  assert cr(lines, "2893") == 237
  assert_claim_lines_balanced(lines)


async def test_privately_a_stored_vat_override_wins_over_line_total_x_rate(captured: Captured) -> None:
  lines = privately([make_item(line_total=10000, account_number="5611", vat_rate=0.25, vat_amount=1250)], subtotal=10000, vat_amount=1250, total=11250)
  assert dr(lines, "2641") == 1250
  assert cr(lines, "2893") == 11250


async def test_privately_aggregates_items_on_the_same_account_into_one_line(captured: Captured) -> None:
  items = [make_item(line_total=300, account_number="6110", vat_rate=0.25), make_item(line_total=300, account_number="6110", vat_rate=0.25)]
  lines = privately(items, subtotal=600, vat_amount=150, total=750)
  assert len(find(lines, "6110")) == 1
  assert dr(lines, "6110") == 600


async def test_privately_keeps_invoice_currency_amounts(captured: Captured) -> None:
  items = [make_item(line_total=1000, account_number="6200", vat_rate=0.25)]
  lines = privately(items, subtotal=1000, vat_amount=250, total=1250, currency="EUR", exchange_rate=11.5)
  assert dr(lines, "6200") == 1000
  assert dr(lines, "2641") == 250
  assert cr(lines, "2893") == 1250


async def test_privately_a_discount_row_netting_below_zero_becomes_a_credit(captured: Captured) -> None:
  items = [make_item(line_total=1000, account_number="4010", vat_rate=0), make_item(line_total=-100, account_number="3730", vat_rate=0)]
  lines = privately(items, subtotal=900, vat_amount=0, total=900)
  assert cr(lines, "3730") == 100
  assert dr(lines, "3730") == 0
  assert cr(lines, "2893") == 900
  assert_claim_lines_balanced(lines)


async def test_privately_drops_a_bucket_that_nets_to_zero(captured: Captured) -> None:
  items = [
    make_item(line_total=500, account_number="6110", vat_rate=0),
    make_item(line_total=200, account_number="6250", vat_rate=0),
    make_item(line_total=-200, account_number="6250", vat_rate=0),
  ]
  lines = privately(items, subtotal=500, vat_amount=0, total=500)
  assert find(lines, "6250") == []
  assert cr(lines, "2893") == 500
  assert_claim_lines_balanced(lines)


# ============================================================
# negative item rows (öresavrundning, rabatt) keep one non-negative side
# ============================================================


def rounding_items() -> list[dict[str, Any]]:
  return [
    make_item(id="i1", line_total=16000, account_number="6110", vat_rate=0.25, vat_amount=4000),
    make_item(id="i2", line_total=45, account_number="3540", vat_rate=0.25, vat_amount=11.25),
    make_item(id="i3", line_total=-0.25, account_number="3740", vat_rate=0, vat_amount=0),
  ]


async def test_negative_rows_registration_books_the_rounding_row_as_a_credit(captured: Captured) -> None:
  await register(rounding_items(), subtotal=16044.75, vat_amount=4011.25, total=20056)
  lines = captured.input["lines"]
  rounding = find(lines, "3740")
  assert len(rounding) == 1
  assert rounding[0]["debit_amount"] == 0
  assert to_double(rounding[0]["credit_amount"]) == 0.25
  assert dr(lines, "2641") == 4011.25
  assert cr(lines, "2440") == 20056
  for line in lines:
    assert line["debit_amount"] >= 0
    assert line["credit_amount"] >= 0
  assert_balanced(captured.input)


async def test_negative_rows_cash_method_books_the_rounding_row_as_a_credit(captured: Captured) -> None:
  await cash(inv(subtotal=16044.75, vat_amount=4011.25, total=20056), rounding_items(), "2026-06-10", "swedish_business")
  lines = captured.input["lines"]
  assert dr(lines, "3740") == 0
  assert cr(lines, "3740") == 0.25
  assert cr(lines, "1930") == 20056
  for line in lines:
    assert line["debit_amount"] >= 0
    assert line["credit_amount"] >= 0
  assert_balanced(captured.input)


# a supplier invoice that nets below zero books its anchor on the debit side


def netting_items() -> list[dict[str, Any]]:
  return [
    make_item(id="i1", line_total=100, account_number="6110", vat_rate=0, vat_amount=0),
    make_item(id="i2", line_total=-400, account_number="6110", vat_rate=0, vat_amount=0),
  ]


async def test_nets_below_zero_registration(captured: Captured) -> None:
  await register(netting_items(), subtotal=-300, vat_amount=0, total=-300)
  lines = captured.input["lines"]
  assert (dr(lines, "6110"), cr(lines, "6110")) == (0, 300)
  assert (dr(lines, "2440"), cr(lines, "2440")) == (300, 0)
  assert_balanced(captured.input)


async def test_nets_below_zero_cash_method(captured: Captured) -> None:
  await cash(inv(subtotal=-300, vat_amount=0, total=-300), netting_items(), "2026-06-10", "swedish_business")
  lines = captured.input["lines"]
  assert (dr(lines, "1930"), cr(lines, "1930")) == (300, 0)
  assert_balanced(captured.input)


async def test_nets_below_zero_privately_paid(captured: Captured) -> None:
  lines = privately(netting_items(), "2893", "Utlägg", subtotal=-300, vat_amount=0, total=-300)
  assert (dr(lines, "2893"), cr(lines, "2893")) == (300, 0)
  total_debit = sum(to_double(line["debit_amount"]) for line in lines)
  total_credit = sum(to_double(line["credit_amount"]) for line in lines)
  assert js_math_round(total_debit * 100) == js_math_round(total_credit * 100)


# crm#1190: the moms of rows below zero. A rate whose rows net to less moms than nothing used to be skipped by every
# builder, so 2641 kept the moms the rabatter cancel and the 2440 balance line absorbed it. Each rate now books one 2641
# line on its own side.


def mixed_rows() -> list[dict[str, Any]]:
  """25 %: 800 - 200 nets +150 moms; 12 %: 300 - 500 nets -24 moms."""
  return [
    make_item(id="i1", line_total=800, account_number="6110", vat_rate=0.25),
    make_item(id="i2", line_total=-200, account_number="6110", vat_rate=0.25),
    make_item(id="i3", line_total=300, account_number="4010", vat_rate=0.12),
    make_item(id="i4", line_total=-500, account_number="4010", vat_rate=0.12),
  ]


def negative_only_rows() -> list[dict[str, Any]]:
  """Only negative rows (a leverantörskreditfaktura keyed in as an invoice)."""
  return [
    make_item(id="i1", line_total=-800, account_number="5410", vat_rate=0.25),
    make_item(id="i2", line_total=-100, account_number="6212", vat_rate=0.25),
  ]


MIXED = {"subtotal": 400, "vat_amount": 126, "total": 526}
NEGATIVE = {"subtotal": -900, "vat_amount": -225, "total": -1125}


@HEAD
async def test_negative_moms_registration_a_rate_that_nets_below_zero_credits_2641(captured: Captured) -> None:
  await register(mixed_rows(), **MIXED)
  lines = captured.input["lines"]
  assert sides_of(find(lines, "2641")) == [["2641", 150, 0], ["2641", 0, 24]]
  assert (dr(lines, "2440"), cr(lines, "2440")) == (0, 526)
  assert_balanced(captured.input)


@HEAD
async def test_negative_moms_registration_an_invoice_of_only_negative_rows_credits_2641(captured: Captured) -> None:
  await register(negative_only_rows(), **NEGATIVE)
  lines = captured.input["lines"]
  assert sides_of(find(lines, "2641")) == [["2641", 0, 225]]
  assert (dr(lines, "2440"), cr(lines, "2440")) == (1125, 0)
  assert_balanced(captured.input)


@HEAD
async def test_negative_moms_registration_a_stored_moms_override_on_a_rabatt_row_wins(captured: Captured) -> None:
  # A rabatt on a 50 % deductible cost: -100 at 25 %, of which -12,50 is the deductible moms.
  items = [
    make_item(id="i1", line_total=1000, account_number="5611", vat_rate=0.25, vat_amount=125),
    make_item(id="i2", line_total=-100, account_number="5611", vat_rate=0.25, vat_amount=-12.5),
  ]
  await register(items, subtotal=900, vat_amount=112.5, total=1012.5)
  lines = captured.input["lines"]
  assert (dr(lines, "2641"), cr(lines, "2641")) == (112.5, 0)
  assert cr(lines, "2440") == 1012.5
  assert_balanced(captured.input)


@HEAD
async def test_negative_moms_cash_method_books_the_same_2641_lines(captured: Captured) -> None:
  await cash(inv(**MIXED), mixed_rows(), "2026-06-10", "swedish_business")
  lines = captured.input["lines"]
  assert sides_of(find(lines, "2641")) == [["2641", 150, 0], ["2641", 0, 24]]
  assert (dr(lines, "1930"), cr(lines, "1930")) == (0, 526)
  assert_balanced(captured.input)


@HEAD
async def test_negative_moms_privately_paid_books_the_same_2641_lines(captured: Captured) -> None:
  lines = privately(negative_only_rows(), "2893", "Utlägg", **NEGATIVE)
  assert sides_of(find(lines, "2641")) == [["2641", 0, 225]]
  assert (dr(lines, "2893"), cr(lines, "2893")) == (1125, 0)
  assert_claim_lines_balanced(lines)


@HEAD
async def test_negative_moms_a_full_credit_note_nets_2641_and_2440_to_zero(captured: Captured) -> None:
  invoice = inv(**MIXED)
  await create_supplier_invoice_registration_entry(S, "company-1", "user-1", invoice, mixed_rows(), "swedish_business")  # type: ignore[arg-type]
  note = {**invoice, "id": "si-cn-1", "is_credit_note": True, "credited_invoice_id": invoice["id"]}
  await credit_rows(note, mixed_rows(), "swedish_business", None, 526)
  registration, credited = captured.inputs
  assert sides_of(find(credited["lines"], "2641")) == [["2641", 0, 150], ["2641", 24, 0]]
  for account in ("2641", "2440"):
    net = 0.0
    for line in find([*registration["lines"], *credited["lines"]], account):
      net += to_double(line["debit_amount"]) - to_double(line["credit_amount"])
    assert js_math_round(net * 100) / 100 == 0
  assert_balanced(credited)


# largestExpenseAccount


async def test_largest_expense_account_picks_the_largest_line_by_magnitude(captured: Captured) -> None:
  items = [
    make_item(line_total=300, account_number="6110"),
    make_item(line_total=1200, account_number="5410"),
    make_item(line_total=1200, account_number="6250"),
  ]
  assert largest_expense_account(items) == "5410"
  assert largest_expense_account([make_item(line_total=-50, account_number="3730"), make_item(line_total=20, account_number="6110")]) == "3730"


async def test_largest_expense_account_returns_an_empty_string_for_no_items(captured: Captured) -> None:
  assert largest_expense_account([]) == ""


# ============================================================
# dimensions propagation (PR7)
# ============================================================


async def test_dimensions_registration_expense_lines_carry_merged_bags(captured: Captured) -> None:
  items = [
    make_item(id="si-item-1", line_total=5000, account_number="6200", vat_rate=0.25, dimensions={"6": "P001"}),
    make_item(id="si-item-2", line_total=3000, account_number="6200", vat_rate=0.25, dimensions={"1": "KS02"}),
  ]
  await register(items, subtotal=8000, vat_amount=2000, total=10000, default_dimensions={"1": "KS01"})
  lines = captured.input["lines"]
  debit6200 = find(lines, "6200")
  assert len(debit6200) == 2
  assert debit6200[0]["debit_amount"] == 5000
  assert debit6200[0]["dimensions"] == {"1": "KS01", "6": "P001"}
  assert debit6200[1]["debit_amount"] == 3000
  assert debit6200[1]["dimensions"] == {"1": "KS02"}
  assert find(lines, "2641")[0]["dimensions"] == {"1": "KS01"}
  assert find(lines, "2440")[0]["dimensions"] == {"1": "KS01"}
  assert_balanced(captured.input)


async def test_dimensions_registration_items_with_the_identical_merged_bag_aggregate(captured: Captured) -> None:
  items = [
    make_item(id="si-item-1", line_total=5000, account_number="6200", vat_rate=0.25, dimensions={"6": "P001"}),
    make_item(id="si-item-2", line_total=3000, account_number="6200", vat_rate=0.25, dimensions={"6": "P001"}),
  ]
  await register(items, subtotal=8000, vat_amount=2000, total=10000, default_dimensions={"1": "KS01"})
  debit6200 = find(captured.input["lines"], "6200")
  assert len(debit6200) == 1
  assert debit6200[0]["debit_amount"] == 8000
  assert debit6200[0]["dimensions"] == {"1": "KS01", "6": "P001"}


async def test_dimensions_registration_reverse_charge_lines_carry_the_default(captured: Captured) -> None:
  items = [make_item(line_total=10000, account_number="6540", vat_rate=0.25, dimensions={"6": "P001"})]
  await register(items, "eu_business", subtotal=10000, vat_amount=0, total=10000, reverse_charge=True, default_dimensions={"1": "KS01"})
  lines = captured.input["lines"]
  assert find(lines, "6540")[0]["dimensions"] == {"1": "KS01", "6": "P001"}
  for account in ("2645", "2614", "4535", "4598", "2440"):
    assert find(lines, account)[0]["dimensions"] == {"1": "KS01"}
  assert_balanced(captured.input)


async def test_dimensions_registration_no_default_and_no_item_bags_stays_undefined(captured: Captured) -> None:
  await register([make_item(line_total=8000, account_number="6200", vat_rate=0.25)], subtotal=8000, vat_amount=2000, total=10000)
  lines = captured.input["lines"]
  debit6200 = find(lines, "6200")[0]
  # toEqual ignores undefined-valued keys.
  assert {k: v for k, v in debit6200.items() if v is not None} == {
    "account_number": "6200",
    "debit_amount": 8000,
    "credit_amount": 0,
    "line_description": "Leverantörsfaktura LF-001 (ankomstnr 1)",
  }
  assert debit6200.get("dimensions") is None
  assert find(lines, "2641")[0].get("dimensions") is None
  assert find(lines, "2440")[0].get("dimensions") is None


async def test_dimensions_payment_standard_payment_lines_carry_the_default(captured: Captured) -> None:
  await pay(inv(default_dimensions={"1": "KS01", "6": "P001"}), 10000, "2024-07-01")
  lines = captured.input["lines"]
  assert len(lines) == 2
  for line in lines:
    assert line["dimensions"] == {"1": "KS01", "6": "P001"}


async def test_dimensions_payment_fx_result_lines_carry_the_default_too(captured: Captured) -> None:
  invoice = inv(default_dimensions={"6": "P001"})
  await pay(invoice, 10000, "2024-07-01", 200)
  lines = captured.inputs[0]["lines"]
  for account in ("3960", "2440", "1930"):
    assert find(lines, account)[0]["dimensions"] == {"6": "P001"}
  await pay(invoice, 10000, "2024-07-01", -300)
  assert find(captured.inputs[1]["lines"], "7960")[0]["dimensions"] == {"6": "P001"}


async def test_dimensions_payment_no_default_bag_carries_no_dimensions(captured: Captured) -> None:
  await pay(inv(), 10000, "2024-07-01")
  for line in captured.input["lines"]:
    assert line.get("dimensions") is None


async def test_dimensions_cash_expense_lines_carry_merged_bags(captured: Captured) -> None:
  invoice = inv(subtotal=8000, vat_amount=2000, total=10000, default_dimensions={"1": "KS01"})
  await cash(invoice, [make_item(line_total=8000, account_number="6200", vat_rate=0.25, dimensions={"6": "P001"})], "2024-07-01", "swedish_business")
  lines = captured.input["lines"]
  assert find(lines, "6200")[0]["dimensions"] == {"1": "KS01", "6": "P001"}
  assert find(lines, "2641")[0]["dimensions"] == {"1": "KS01"}
  assert find(lines, "1930")[0]["dimensions"] == {"1": "KS01"}
  assert find(lines, "2440") == []
  assert_balanced(captured.input)


# buildSupplierInvoicePrivatelyPaidLines, reverse charge (crm#1377): an invoice someone paid privately (an EU SaaS on the
# owner's card). The company still reports the moms, so the utlägg books the reverse-charge sets of the registration
# verifikat instead of 2641, and the person is owed the net.


def rc_item(**overrides: Any) -> dict[str, Any]:
  return make_item(**{"line_total": 100, "account_number": "6540", "vat_rate": 0, "vat_amount": 0, "reverse_charge_rate": 0.25, **overrides})


def rc_privately(items: list[dict[str, Any]], options: dict[str, Any], **invoice: Any) -> list[dict[str, Any]]:
  header = {
    "subtotal": 100,
    "vat_amount": 0,
    "total": 100,
    "currency": "EUR",
    "exchange_rate": 11.123,
    "reverse_charge": True,
    "vat_treatment": "reverse_charge",
  }
  return build_supplier_invoice_privately_paid_lines(inv(**{**header, **invoice}), items, "2893", DESC, options)  # type: ignore[call-arg]


EU_NO_MOMSKODER: dict[str, Any] = {"supplierType": "eu_business", "chartVatTreatments": {}}


@HEAD
async def test_privately_rc_eu_service_books_fiktiv_moms_and_the_ruta_21_pair_in_the_invoice_currency(captured: Captured) -> None:
  lines = rc_privately([rc_item()], EU_NO_MOMSKODER)
  assert dr(lines, "6540") == 100
  assert dr(lines, "2645") == 25
  assert cr(lines, "2614") == 25
  assert dr(lines, "4535") == 100
  assert cr(lines, "4598") == 100
  assert find(lines, "2641") == []
  # The seller charged no moms: the liability is what the person paid.
  assert cr(lines, "2893") == 100
  assert_claim_lines_balanced(lines)


@HEAD
async def test_privately_rc_a_cost_on_4535_reports_ruta_21_itself(captured: Captured) -> None:
  """Fiktiv moms only, no basis pair."""
  lines = rc_privately([rc_item(line_total=180, account_number="4535")], EU_NO_MOMSKODER, subtotal=180, total=180)
  assert sorted(line["account_number"] for line in lines) == ["2614", "2645", "2893", "4535"]
  assert dr(lines, "2645") == 45
  assert cr(lines, "2614") == 45
  assert cr(lines, "2893") == 180
  assert_claim_lines_balanced(lines)


@HEAD
async def test_privately_rc_books_what_the_registration_books(captured: Captured) -> None:
  """Non-EU (ruta 22), EU goods (ruta 20) and one 26x4 per self-assessed rate."""
  non_eu = rc_privately([rc_item()], {"supplierType": "non_eu_business", "chartVatTreatments": {}})
  assert dr(non_eu, "4531") == 100
  assert find(non_eu, "4535") == []

  goods = rc_privately([rc_item(account_number="4010")], EU_NO_MOMSKODER, reverse_charge_kind="eu_goods")
  assert dr(goods, "4515") == 100

  items = [rc_item(line_total=200), rc_item(line_total=100, account_number="6250", reverse_charge_rate=0.12)]
  mixed = rc_privately(items, EU_NO_MOMSKODER, subtotal=300, total=300)
  assert cr(mixed, "2614") == 50
  assert cr(mixed, "2624") == 12
  assert cr(mixed, "2893") == 300
  assert_claim_lines_balanced(mixed)


@HEAD
async def test_privately_rc_refuses_to_guess_the_momskoder(captured: Captured) -> None:
  with pytest.raises(ValueError, match="momskoder"):
    rc_privately([rc_item()], {"supplierType": "eu_business"})


async def test_dimensions_privately_expense_lines_carry_merged_bags(captured: Captured) -> None:
  items = [make_item(line_total=400, account_number="6110", vat_rate=0.25, dimensions={"6": "P001"})]
  lines = privately(items, subtotal=400, vat_amount=100, total=500, default_dimensions={"1": "KS01"})
  assert find(lines, "6110")[0]["dimensions"] == {"1": "KS01", "6": "P001"}
  assert find(lines, "2641")[0]["dimensions"] == {"1": "KS01"}
  assert find(lines, "2893")[0]["dimensions"] == {"1": "KS01"}
  assert_claim_lines_balanced(lines)


async def test_dimensions_privately_different_bags_stay_on_separate_lines(captured: Captured) -> None:
  items = [
    make_item(line_total=300, account_number="6110", vat_rate=0, dimensions={"6": "P001"}),
    make_item(line_total=300, account_number="6110", vat_rate=0, dimensions={"6": "P002"}),
  ]
  lines = privately(items, subtotal=600, vat_amount=0, total=600)
  assert len(find(lines, "6110")) == 2
  assert cr(lines, "2893") == 600


async def test_dimensions_credit_note_expense_credits_keep_the_item_bags(captured: Captured) -> None:
  items = [
    make_item(id="si-item-1", line_total=5000, account_number="6200", vat_rate=0.25, dimensions={"6": "P001"}),
    make_item(id="si-item-2", line_total=3000, account_number="6200", vat_rate=0.25, dimensions={"6": "P002"}),
  ]
  await credit(items, subtotal=8000, vat_amount=2000, total=10000, default_dimensions={"1": "KS01"})
  lines = captured.input["lines"]
  credit6200 = find(lines, "6200")
  assert len(credit6200) == 2
  assert credit6200[0]["credit_amount"] == 5000
  assert credit6200[0]["dimensions"] == {"1": "KS01", "6": "P001"}
  assert credit6200[1]["credit_amount"] == 3000
  assert credit6200[1]["dimensions"] == {"1": "KS01", "6": "P002"}
  assert find(lines, "2641")[0]["dimensions"] == {"1": "KS01"}
  assert find(lines, "2440")[0]["dimensions"] == {"1": "KS01"}
  assert_balanced(captured.input)


# ============================================================
# Särskild löneskatt på pensionskostnader (SLP) pair injection
# ============================================================


def slp_item(**overrides: Any) -> dict[str, Any]:
  return make_item(**{"line_total": 10000, "account_number": "7412", "vat_rate": 0, "apply_slp": True, **overrides})


async def test_slp_registration_books_the_4_line_avanza_case(captured: Captured) -> None:
  await register([slp_item()], subtotal=10000, vat_amount=0, total=10000)
  lines = captured.input["lines"]
  assert len(lines) == 4
  assert dr(lines, "7412") == 10000
  assert dr(lines, "7533") == 2426
  assert cr(lines, "2514") == 2426
  assert cr(lines, "2440") == 10000
  assert_balanced(captured.input)


async def test_slp_multiple_flagged_rows_aggregate_into_one_pair(captured: Captured) -> None:
  await register([slp_item(id="i1"), slp_item(id="i2", line_total=5000, account_number="7410")], subtotal=15000, vat_amount=0, total=15000)
  lines = captured.input["lines"]
  assert len(find(lines, "7533")) == 1
  assert dr(lines, "7533") == 3639
  assert cr(lines, "2514") == 3639
  assert cr(lines, "2440") == 15000
  assert_balanced(captured.input)


async def test_slp_rounds_the_pair_to_ore(captured: Captured) -> None:
  await register([slp_item(line_total=1000.01)], subtotal=1000.01, vat_amount=0, total=1000.01)
  lines = captured.input["lines"]
  assert dr(lines, "7533") == 242.6
  assert cr(lines, "2514") == 242.6
  assert cr(lines, "2440") == 1000.01
  assert_balanced(captured.input)


async def test_slp_ignores_apply_slp_on_a_non_741x_account(captured: Captured) -> None:
  await register([make_item(line_total=8000, account_number="6200", vat_rate=0.25, apply_slp=True)], subtotal=8000, vat_amount=2000, total=10000)
  lines = captured.input["lines"]
  assert find(lines, "7533") == []
  assert find(lines, "2514") == []
  assert_balanced(captured.input)


async def test_slp_unflagged_741x_rows_book_without_the_pair(captured: Captured) -> None:
  await register([make_item(line_total=10000, account_number="7412", vat_rate=0)], subtotal=10000, vat_amount=0, total=10000)
  lines = captured.input["lines"]
  assert find(lines, "7533") == []
  assert find(lines, "2514") == []
  assert cr(lines, "2440") == 10000
  assert_balanced(captured.input)


async def test_slp_lines_carry_the_invoice_default_dimensions(captured: Captured) -> None:
  await register([slp_item()], subtotal=10000, vat_amount=0, total=10000, default_dimensions={"1": "KS01"})
  lines = captured.input["lines"]
  assert find(lines, "7533")[0]["dimensions"] == {"1": "KS01"}
  assert find(lines, "2514")[0]["dimensions"] == {"1": "KS01"}


async def test_slp_kontantmetoden_pair_injected_and_the_bank_credit_stays_at_the_total(captured: Captured) -> None:
  await cash(inv(subtotal=10000, vat_amount=0, total=10000), [slp_item()], "2024-07-01", "swedish_business")
  lines = captured.input["lines"]
  assert dr(lines, "7533") == 2426
  assert cr(lines, "2514") == 2426
  assert cr(lines, "1930") == 10000
  assert_balanced(captured.input)


async def test_slp_privately_paid_pair_injected_and_the_liability_stays_at_the_total(captured: Captured) -> None:
  lines = privately([slp_item()], subtotal=10000, vat_amount=0, total=10000)
  assert dr(lines, "7533") == 2426
  assert cr(lines, "2514") == 2426
  assert cr(lines, "2893") == 10000
  assert_claim_lines_balanced(lines)


async def test_slp_credit_note_reverses_the_pair(captured: Captured) -> None:
  await credit([slp_item()], subtotal=-10000, vat_amount=0, total=-10000)
  lines = captured.input["lines"]
  assert cr(lines, "7533") == 2426
  assert dr(lines, "7533") == 0
  assert dr(lines, "2514") == 2426
  assert cr(lines, "2514") == 0
  assert dr(lines, "2440") == 10000
  assert_balanced(captured.input)


async def test_slp_mixed_sign_credit_note_reverses_slp_on_the_signed_sum(captured: Captured) -> None:
  await credit([slp_item(id="i1"), slp_item(id="i2", line_total=-2000)], subtotal=-8000, vat_amount=0, total=-8000)
  lines = captured.input["lines"]
  assert cr(lines, "7533") == 1940.8
  assert dr(lines, "2514") == 1940.8
  assert_balanced(captured.input)


@HEAD
async def test_slp_mixed_sign_credit_note_nets_the_premium_with_its_rebate(captured: Captured) -> None:
  """The same TS case's 7412 and 2440 legs: 8 000 as registered, not 12 000."""
  await credit([slp_item(id="i1"), slp_item(id="i2", line_total=-2000)], subtotal=-8000, vat_amount=0, total=-8000)
  lines = captured.input["lines"]
  assert cr(lines, "7412") == 8000
  assert dr(lines, "2440") == 8000
  assert_balanced(captured.input)


async def test_slp_foreign_currency_invoice_books_the_pair_in_sek(captured: Captured) -> None:
  await register([slp_item(line_total=1000)], subtotal=1000, vat_amount=0, total=1000, currency="EUR", exchange_rate=11.50)
  lines = captured.input["lines"]
  assert dr(lines, "7533") == 2789.9
  assert cr(lines, "2514") == 2789.9
  assert cr(lines, "2440") == 11500
  assert_balanced(captured.input)


# ============================================================
# vat_treatment as a booking contract (#2553)
# ============================================================


def stale_vat_item(line_total: float = 8000, vat_amount: float = 2000) -> dict[str, Any]:
  return make_item(line_total=line_total, account_number="6310", vat_rate=0.25, vat_amount=vat_amount)


@pytest.mark.parametrize("treatment", ["exempt", "export"])
async def test_vat_treatment_registration_books_no_2641(captured: Captured, treatment: str) -> None:
  await register([stale_vat_item()], vat_treatment=treatment, subtotal=8000, vat_amount=0, total=8000)
  lines = captured.input["lines"]
  assert find(lines, "2641") == []
  assert dr(lines, "6310") == 8000
  assert cr(lines, "2440") == 8000
  assert_balanced(captured.input)


@pytest.mark.parametrize("treatment", ["exempt", "export"])
async def test_vat_treatment_kontantmetod_books_no_2641(captured: Captured, treatment: str) -> None:
  await cash(inv(vat_treatment=treatment, subtotal=8000, vat_amount=0, total=8000), [stale_vat_item()], "2024-07-01", "swedish_business")
  lines = captured.input["lines"]
  assert find(lines, "2641") == []
  assert dr(lines, "6310") == 8000
  assert_balanced(captured.input)


@pytest.mark.parametrize("treatment", ["exempt", "export"])
async def test_vat_treatment_credit_note_reverses_no_2641(captured: Captured, treatment: str) -> None:
  await credit([stale_vat_item()], vat_treatment=treatment, subtotal=8000, vat_amount=0, total=8000)
  lines = captured.input["lines"]
  assert find(lines, "2641") == []
  assert cr(lines, "6310") == 8000
  assert dr(lines, "2440") == 8000
  assert_balanced(captured.input)


@pytest.mark.parametrize("treatment", ["exempt", "export"])
async def test_vat_treatment_utlagg_books_no_2641_and_the_person_is_owed_the_gross(captured: Captured, treatment: str) -> None:
  lines = privately([stale_vat_item(400, 100)], vat_treatment=treatment, subtotal=400, vat_amount=0, total=400)
  assert find(lines, "2641") == []
  assert dr(lines, "6310") == 400
  assert cr(lines, "2893") == 400


async def test_vat_treatment_standard_25_is_untouched(captured: Captured) -> None:
  await register([make_item(line_total=8000, account_number="6310", vat_rate=0.25)], vat_treatment="standard_25", subtotal=8000, vat_amount=2000, total=10000)
  lines = captured.input["lines"]
  assert dr(lines, "2641") == 2000
  assert cr(lines, "2440") == 10000
  assert_balanced(captured.input)


async def test_vat_treatment_reverse_charge_is_untouched(captured: Captured) -> None:
  items = [make_item(line_total=8000, account_number="6540", vat_rate=0, vat_amount=0)]
  await register(items, "eu_business", vat_treatment="reverse_charge", reverse_charge=True, subtotal=8000, vat_amount=0, total=8000)
  lines = captured.input["lines"]
  assert dr(lines, "2645") == 2000
  assert cr(lines, "2614") == 2000
  assert find(lines, "2641") == []
  assert_balanced(captured.input)


# supplier payment bank origins


@pytest.mark.parametrize("kind", ["cash", "accrual"])
async def test_preserves_the_bank_source_for_payments(captured: Captured, kind: str) -> None:
  invoice = inv()
  tx = {"id": "tx-source", "cash_account_id": "cash-source", "date": "2024-06-15", "amount": -10000, "currency": "SEK"}
  if kind == "cash":
    await cash(invoice, [make_item()], tx["date"], "swedish_business", None, "1940", None, tx)
  else:
    await pay(invoice, 10000, tx["date"], None, None, "1940", tx)
  input_ = captured.input
  assert input_["source_id"] == invoice["id"]
  assert len(input_["bank_booking_context"]) == 1
  assert {k: input_["bank_booking_context"][0][k] for k in ("transaction_id", "cash_account_id", "settlement_account", "date", "amount", "currency")} == {
    "transaction_id": tx["id"],
    "cash_account_id": tx["cash_account_id"],
    "settlement_account": "1940",
    "date": tx["date"],
    "amount": tx["amount"],
    "currency": tx["currency"],
  }


# ============================================================
# #73: an EU goods acquisition under kontantmetoden reports its moms in the
# invoice's period (ML 2023:200 7 kap. 26 and 40 §§), not at payment
# ============================================================

KONTANT = {"accounting_method": "cash"}
ACCRUAL = {"accounting_method": "accrual"}


def books_on_registration(settings: dict[str, Any], invoice: dict[str, Any], supplier_type: str) -> bool:
  return booking_mode.supplier_invoice_books_on_registration(settings, invoice, supplier_type)  # type: ignore[attr-defined]


def vat_accounts(lines: list[dict[str, Any]]) -> list[str]:
  return sorted(line["account_number"] for line in lines if line["account_number"].startswith(("26", "45")))


@HEAD
@BOOKING_MODE_HEAD
async def test_kontantmetoden_eu_goods_book_the_moms_on_the_invoice_date_and_the_payment_only_clears_2440(captured: Captured) -> None:
  invoice = inv(
    invoice_date="2026-03-10",
    due_date="2026-05-20",
    subtotal=1000,
    vat_amount=0,
    total=1000,
    remaining_amount=1000,
    reverse_charge=True,
    reverse_charge_kind="eu_goods",
  )
  items = [make_item(line_total=1000, account_number="4010", vat_rate=0)]
  # Registering it posts now, under kontantmetoden too.
  assert books_on_registration(KONTANT, invoice, "eu_business") is True
  registration = await create_supplier_invoice_registration_entry(S, "company-1", "user-1", invoice, items, "eu_business")  # type: ignore[arg-type]
  assert registration is not None
  reg = captured.inputs[0]
  assert reg["entry_date"] == "2026-03-10"
  assert ("company-1", "2026-03-10") in captured.period_lookups
  # Ruta 20 (4515), ruta 30 (2614) and ruta 48 (2645), all in March.
  assert vat_accounts(reg["lines"]) == ["2614", "2645", "4515", "4598"]
  assert cr(reg["lines"], "2614") == 250
  assert dr(reg["lines"], "2645") == 250
  assert cr(reg["lines"], "2440") == 1000
  assert_balanced(reg)

  # Every payment door routes on the registration link: a clearing, not the kontantmetoden cash entry that would book the
  # moms again in May.
  planned = plan_supplier_bank_match(
    {
      "invoice": {**invoice, "registration_journal_entry_id": registration["id"]},
      "transaction": {"amount": -1000, "currency": "SEK"},
      "accountingMethod": "cash",
    }
  )
  assert planned["ok"]
  assert planned["plan"]["booking"]["kind"] == "clearing"

  await pay(invoice, 1000, "2026-05-20")
  paid = captured.inputs[1]
  assert paid["entry_date"] == "2026-05-20"
  assert vat_accounts(paid["lines"]) == []
  assert dr(paid["lines"], "2440") == 1000
  assert cr(paid["lines"], "1930") == 1000
  assert_balanced(paid)


@BOOKING_MODE_HEAD
async def test_kontantmetoden_an_eu_service_stays_at_payment(captured: Captured) -> None:
  """7 kap. 16 § andra stycket, 34 §."""
  invoice = inv(invoice_date="2026-03-10", subtotal=1000, vat_amount=0, total=1000, reverse_charge=True, reverse_charge_kind="eu_services")
  assert books_on_registration(KONTANT, invoice, "eu_business") is False
  await cash(invoice, [make_item(line_total=1000, account_number="6540", vat_rate=0)], "2026-05-20", "eu_business")
  assert captured.input["entry_date"] == "2026-05-20"
  assert vat_accounts(captured.input["lines"]) == ["2614", "2645", "4535", "4598"]
  assert_balanced(captured.input)


@BOOKING_MODE_HEAD
async def test_kontantmetoden_a_domestic_invoice_stays_at_payment_with_its_2641(captured: Captured) -> None:
  invoice = inv(invoice_date="2026-03-10", subtotal=1000, vat_amount=250, total=1250)
  assert books_on_registration(KONTANT, invoice, "swedish_business") is False
  await cash(invoice, [make_item(line_total=1000, account_number="4010", vat_rate=0.25)], "2026-05-20", "swedish_business")
  assert captured.input["entry_date"] == "2026-05-20"
  assert dr(captured.input["lines"], "2641") == 250
  assert cr(captured.input["lines"], "1930") == 1250
  assert_balanced(captured.input)


@BOOKING_MODE_HEAD
async def test_faktureringsmetoden_registers_every_supplier_invoice(captured: Captured) -> None:
  assert books_on_registration(ACCRUAL, {"reverse_charge": True, "reverse_charge_kind": "eu_goods"}, "eu_business") is True
  assert books_on_registration(ACCRUAL, {"reverse_charge": True, "reverse_charge_kind": "eu_services"}, "eu_business") is True
  assert books_on_registration(ACCRUAL, {"reverse_charge": False}, "swedish_business") is True


# ============================================================
# #93: ML 2023:200 7 kap. 26 and 40 §§ report an EU goods acquisition's moms at
# the latest for the period holding the 15th of the month after the delivery
# month, so a late invoice's registration is dated on that 15th
# ============================================================


def goods_rows() -> list[dict[str, Any]]:
  return [make_item(line_total=1000, account_number="4010", vat_rate=0)]


def eu_goods(**overrides: Any) -> dict[str, Any]:
  return {
    "subtotal": 1000,
    "vat_amount": 0,
    "total": 1000,
    "remaining_amount": 1000,
    "reverse_charge": True,
    "reverse_charge_kind": "eu_goods",
    **overrides,
  }


@HEAD
@BOOKING_MODE_HEAD
@pytest.mark.parametrize("settings", [pytest.param(KONTANT, id="kontantmetoden"), pytest.param(ACCRUAL, id="faktureringsmetoden")])
async def test_eu_goods_a_january_delivery_invoiced_in_march_is_dated_15_february(captured: Captured, settings: dict[str, Any]) -> None:
  invoice = eu_goods(invoice_date="2026-03-05", delivery_date="2026-01-10")
  assert books_on_registration(settings, inv(**invoice), "eu_business") is True
  await register(goods_rows(), "eu_business", **invoice)
  reg = captured.input
  assert reg["entry_date"] == "2026-02-15"
  assert ("company-1", "2026-02-15") in captured.period_lookups
  # The same verifikat, only its date moves: ruta 20, 30 and 48 in February.
  assert dr(reg["lines"], "4515") == 1000
  assert cr(reg["lines"], "2614") == 250
  assert dr(reg["lines"], "2645") == 250
  assert cr(reg["lines"], "2440") == 1000
  assert_balanced(reg)


async def test_eu_goods_keep_the_invoice_date_when_issued_by_the_15th_and_without_a_delivery_date(captured: Captured) -> None:
  await register(goods_rows(), "eu_business", **eu_goods(invoice_date="2026-02-10", delivery_date="2026-01-10"))
  await register(goods_rows(), "eu_business", **eu_goods(invoice_date="2026-03-05", delivery_date=None))
  assert [input_["entry_date"] for input_ in captured.inputs] == ["2026-02-10", "2026-03-05"]


async def test_an_eu_service_keeps_the_invoice_date_whatever_its_delivery_date(captured: Captured) -> None:
  invoice = eu_goods(invoice_date="2026-03-05", delivery_date="2026-01-10", reverse_charge_kind="eu_services")
  await register([make_item(line_total=1000, account_number="6540", vat_rate=0)], "eu_business", **invoice)
  assert captured.input["entry_date"] == "2026-03-05"


@HEAD
async def test_eu_goods_answer_none_when_no_year_covers_the_registration_date(captured: Captured) -> None:
  captured.period = None
  invoice = inv(**eu_goods(invoice_date="2026-01-20", delivery_date="2025-11-20"))
  input_ = await supplier_invoice_entries.build_supplier_invoice_registration_entry_input(S, "company-1", invoice, goods_rows(), "eu_business")  # type: ignore[arg-type]
  assert input_ is None
  assert captured.period_lookups == [("company-1", "2025-12-15")]
