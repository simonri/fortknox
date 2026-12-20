"""lib/bookkeeping/__tests__/supplier-invoice-cash-ore-rounding.test.ts (#2852): the kontantmetoden supplier payment
and öresavrundning. The payment account carries what actually left the bank and the sub-krona residual goes to 3740.
Runs the real builder; only the engine's two DB-touching functions are replaced (`captured`), and owner stubs are faked
while they are PortStubs. The refusal of a reverse-charge invoice without the company's momskoder is the f55bc8614
builder (bookkeeping.delta.22): a strict xfail until it lands."""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.supplier_invoice_entries import build_supplier_invoice_cash_lines, create_supplier_credit_note_entry, create_supplier_invoice_cash_entry
from api.money import round_ore, sum_ore, to_double
from api.tests.bookkeeping.invoice_fakes import Captured
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.fixtures.accounted_rows import make_supplier_invoice
from api.tests.port_manifest import behind_pin

pytestmark = pytest.mark.asyncio

SUPPLIER_ENTRIES_HEAD = behind_pin("files", "src/lib/bookkeeping/supplier-invoice-entries.ts", "a reverse-charge invoice needs the company momskoder")


@pytest.fixture(autouse=True)
def _owners(captured: Captured, monkeypatch: pytest.MonkeyPatch) -> None:
  fake_supplier_owner_stubs(monkeypatch)


def item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "supplier_invoice_id": "si-1",
    "sort_order": 0,
    "description": "Kontorsmaterial",
    "quantity": 1,
    "unit": "st",
    "unit_price": 0,
    "line_total": 0,
    "account_number": "6110",
    "vat_code": None,
    "vat_rate": 0.25,
    "vat_amount": 0,
    "reverse_charge_rate": None,
    "created_at": "2026-09-01T00:00:00Z",
    **overrides,
  }


def items_up() -> list[dict[str, Any]]:
  """987,65 + 246,91 moms = 1 234,56: rounds UP to 1 235."""
  return [item(line_total=987.65, unit_price=987.65, vat_amount=246.91)]


def invoice_up(**overrides: Any) -> dict[str, Any]:
  return make_supplier_invoice(**{"subtotal": 987.65, "vat_amount": 246.91, "total": 1234.56, "remaining_amount": 1234.56, "ore_rounding": True, **overrides})


def items_down() -> list[dict[str, Any]]:
  """987,55 + 246,89 moms = 1 234,44: rounds DOWN to 1 234."""
  return [item(line_total=987.55, unit_price=987.55, vat_amount=246.89)]


def invoice_down(**overrides: Any) -> dict[str, Any]:
  return make_supplier_invoice(**{"subtotal": 987.55, "vat_amount": 246.89, "total": 1234.44, "remaining_amount": 1234.44, "ore_rounding": True, **overrides})


def find(lines: list[dict[str, Any]], account: str) -> list[dict[str, Any]]:
  return [line for line in lines if line["account_number"] == account]


def balance(lines: list[dict[str, Any]]) -> Decimal:
  return round_ore(sum_ore(line["debit_amount"] for line in lines) - sum_ore(line["credit_amount"] for line in lines))


def amount(lines: list[dict[str, Any]], account: str, side: str) -> float:
  return to_double(find(lines, account)[0][side])


def build(invoice: dict[str, Any], items: list[dict[str, Any]], supplier_type: str = "swedish_business", options: Any = None) -> dict[str, Any]:
  """As the head doors call it: the payment account always named (required at f55bc8614)."""
  return build_supplier_invoice_cash_lines(invoice, items, supplier_type, {"paymentAccount": "1930", **(options or {})})


# buildSupplierInvoiceCashLines: öresavrundning without a bank row (mark-paid doors)


async def test_rounded_up_credits_the_whole_kronor_and_debits_3740() -> None:
  built = build(invoice_up(), items_up())
  lines = built["lines"]
  assert amount(lines, "6110", "debit_amount") == 987.65
  assert amount(lines, "2641", "debit_amount") == 246.91
  assert amount(lines, "1930", "credit_amount") == 1235
  rounding = find(lines, "3740")
  assert len(rounding) == 1
  assert (to_double(rounding[0]["debit_amount"]), to_double(rounding[0]["credit_amount"]), rounding[0]["line_description"]) == (0.44, 0, "Öresavrundning")
  assert built["bankSek"] == 1235
  assert built["oreDiffSek"] == Decimal("-0.44")
  assert balance(lines) == 0


async def test_rounded_down_credits_the_whole_kronor_and_credits_3740() -> None:
  built = build(invoice_down(), items_down())
  lines = built["lines"]
  assert amount(lines, "1930", "credit_amount") == 1234
  rounding = find(lines, "3740")
  assert len(rounding) == 1
  assert (to_double(rounding[0]["debit_amount"]), to_double(rounding[0]["credit_amount"])) == (0, 0.44)
  assert built["oreDiffSek"] == Decimal("0.44")
  assert balance(lines) == 0


async def test_3740_carries_no_vat() -> None:
  rounded = build(invoice_up(), items_up())
  exact = build(invoice_up(ore_rounding=False), items_up())
  for account in ("6110", "2641"):
    assert find(rounded["lines"], account) == find(exact["lines"], account)


@pytest.mark.parametrize("overrides", [{"ore_rounding": False}, {"ore_rounding": None}], ids=["flag off", "flag null"])
async def test_flag_off_or_null_is_byte_identical_to_before(overrides: dict[str, Any]) -> None:
  built = build(invoice_up(**overrides), items_up())
  lines = built["lines"]
  assert amount(lines, "1930", "credit_amount") == 1234.56
  assert find(lines, "3740") == []
  assert built["oreDiffSek"] == 0
  assert len(lines) == 3


async def test_an_invoice_whose_rounding_is_already_an_item_on_3740_is_not_rounded_twice() -> None:
  items = [*items_up(), item(id="item-2", description="Öresavrundning", account_number="3740", vat_rate=0, line_total=0.44, unit_price=0.44)]
  built = build(invoice_up(subtotal=988.09, total=1235, remaining_amount=1235), items)
  lines = built["lines"]
  assert amount(lines, "1930", "credit_amount") == 1235
  rounding = find(lines, "3740")
  assert len(rounding) == 1
  assert (to_double(rounding[0]["debit_amount"]), to_double(rounding[0]["credit_amount"])) == (0.44, 0)
  assert built["oreDiffSek"] == 0
  assert balance(lines) == 0


async def test_reverse_charge_fiktiv_pair_nets_out_and_the_residual_lands_on_3740() -> None:
  items = [item(line_total=1000.4, unit_price=1000.4, vat_rate=0, reverse_charge_rate=0.25)]
  invoice = make_supplier_invoice(
    subtotal=1000.4, vat_amount=0, total=1000.4, remaining_amount=1000.4, reverse_charge=True, vat_treatment="reverse_charge", ore_rounding=True
  )
  # No momskoder configured: the reverse-charge lines need them (crm#1096).
  lines = build(invoice, items, options={"chartVatTreatments": {}})["lines"]
  assert amount(lines, "1930", "credit_amount") == 1000
  assert amount(lines, "3740", "credit_amount") == 0.4
  assert balance(lines) == 0


@SUPPLIER_ENTRIES_HEAD
async def test_refuses_a_reverse_charge_invoice_without_the_company_momskoder_instead_of_guessing() -> None:
  """crm#1096."""
  items = [item(line_total=1000, unit_price=1000, vat_rate=0, reverse_charge_rate=0.25)]
  invoice = make_supplier_invoice(subtotal=1000, vat_amount=0, total=1000, remaining_amount=1000, reverse_charge=True, vat_treatment="reverse_charge")
  with pytest.raises(ValueError, match="momskoder"):
    build(invoice, items, "eu_business")


async def test_stamps_the_invoice_default_dimensions_on_the_3740_leg() -> None:
  lines = build(invoice_up(default_dimensions={"1": "KS1"}), items_up())["lines"]
  assert find(lines, "3740")[0]["dimensions"] == {"1": "KS1"}


# buildSupplierInvoiceCashLines: öresavrundning with a known bank row (match doors)


async def test_the_bank_row_decides_a_whole_krona_row_books_3740_even_with_the_flag_off() -> None:
  lines = build(invoice_up(ore_rounding=False), items_up(), options={"settledBankSek": 1235, "paymentAccount": "1940"})["lines"]
  assert amount(lines, "1940", "credit_amount") == 1235
  assert amount(lines, "3740", "debit_amount") == 0.44
  assert balance(lines) == 0


async def test_an_exact_ore_bank_row_books_no_3740_even_with_the_flag_on() -> None:
  lines = build(invoice_up(), items_up(), options={"settledBankSek": 1234.56})["lines"]
  assert amount(lines, "1930", "credit_amount") == 1234.56
  assert find(lines, "3740") == []


async def test_a_row_a_krona_or_more_off_is_never_rounding() -> None:
  lines = build(invoice_up(), items_up(), options={"settledBankSek": 1300})["lines"]
  assert amount(lines, "1930", "credit_amount") == 1234.56
  assert find(lines, "3740") == []


async def test_foreign_invoices_are_pinned_to_the_payment_date_rate_without_3740() -> None:
  items = [item(line_total=100.5, unit_price=100.5, vat_rate=0)]
  invoice = make_supplier_invoice(
    currency="EUR", exchange_rate=11, subtotal=100.5, vat_amount=0, total=100.5, remaining_amount=100.5, vat_treatment="export", ore_rounding=True
  )
  built = build(invoice, items, "non_eu_business", {"settledBankSek": 1120})
  lines = built["lines"]
  assert amount(lines, "1930", "credit_amount") == 1120
  assert find(lines, "3740") == []
  assert built["oreDiffSek"] == 0
  assert balance(lines) == 0


# createSupplierInvoiceCashEntry


async def test_cash_entry_posts_exactly_the_lines_the_pure_builder_returns(captured: Captured) -> None:
  built = build(invoice_up(), items_up(), options={"supplierName": "Leverantören AB", "paymentAccount": "1940"})
  await create_supplier_invoice_cash_entry(
    None,  # type: ignore[arg-type]
    "company-1",
    "user-1",
    invoice_up(),
    items_up(),
    "2026-09-21",
    "swedish_business",
    "Leverantören AB",
    "1940",
  )
  input_ = captured.input
  assert input_["lines"] == built["lines"]
  assert input_["description"] == built["description"]
  assert input_["source_type"] == "supplier_invoice_cash_payment"
  assert amount(input_["lines"], "1940", "credit_amount") == 1235
  assert amount(input_["lines"], "3740", "debit_amount") == 0.44


# credit notes are deliberately unchanged


async def test_a_credit_note_of_a_display_rounded_invoice_reverses_the_exact_invoice(captured: Captured) -> None:
  await create_supplier_credit_note_entry(None, "company-1", "user-1", invoice_up(is_credit_note=True, status="credited"), items_up(), "swedish_business")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert find(lines, "3740") == []
  assert amount(lines, "2440", "debit_amount") == 1234.56
  assert balance(lines) == 0
