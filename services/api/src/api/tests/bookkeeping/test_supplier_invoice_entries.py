"""lib/bookkeeping/__tests__/supplier-invoice-entries.test.ts: the supplier-invoice verifikat generators, registration,
payment (faktureringsmetoden), cash payment (kontantmetoden), credit note and the privately-paid (utlägg) kontering.

Accounted mocked the engine's findFiscalPeriod and createJournalEntry; `captured` replaces the same two functions and
records the inputs. Owner stubs are faked with their TS bodies while they are PortStubs. Accounted's test also replaced
generateReverseChargeBasisLines with a simplified builder whose only difference is the line_description; no case
asserts a basis line's description, so the real builder runs here.
"""

from typing import Any

import pytest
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
from api.money import js_math_round, to_double
from api.tests.bookkeeping.invoice_fakes import Captured
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.fixtures.accounted_rows import make_supplier_invoice

pytestmark = pytest.mark.asyncio

S = None  # the session the mocked engine never reads


@pytest.fixture(autouse=True)
def _owners(captured: Captured, monkeypatch: pytest.MonkeyPatch) -> None:
  fake_supplier_owner_stubs(monkeypatch)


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


async def pay(invoice: dict[str, Any], amount: Any, date: str, *args: Any) -> Any:
  return await create_supplier_invoice_payment_entry(S, "company-1", "user-1", invoice, amount, date, *args)  # type: ignore[arg-type]


async def cash(invoice: dict[str, Any], items: list[dict[str, Any]], date: str, supplier_type: str, *args: Any) -> Any:
  return await create_supplier_invoice_cash_entry(S, "company-1", "user-1", invoice, items, date, supplier_type, *args)  # type: ignore[arg-type]


async def credit(items: list[dict[str, Any]], supplier_type: str = "swedish_business", supplier_name: str | None = None, **note: Any) -> Any:
  return await create_supplier_credit_note_entry(S, "company-1", "user-1", inv(is_credit_note=True, **note), items, supplier_type, supplier_name)  # type: ignore[arg-type]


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
  await cash(invoice, items, "2024-07-01", "eu_business", None, None, 11500)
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


async def test_cash_eu_reverse_charge_credits_1930(captured: Captured) -> None:
  invoice = inv(subtotal=10000, vat_amount=0, total=10000, reverse_charge=True)
  await cash(invoice, [make_item(line_total=10000, account_number="6540", vat_rate=0.25)], "2024-07-01", "eu_business")
  lines = captured.input["lines"]
  assert dr(lines, "2645") == 2500
  assert cr(lines, "2614") == 2500
  assert len(find(lines, "1930")) == 1
  assert cr(lines, "1930") == 10000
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
  await cash(invoice, items, "2026-01-19", "non_eu_business", None, None, 175.28)
  lines = captured.input["lines"]
  assert dr(lines, "4000") == 175.28
  assert cr(lines, "1930") == 175.28
  for absent in ("7960", "3960", "2641"):
    assert find(lines, absent) == []
  assert_balanced(captured.input)


async def test_cash_fx_translates_a_foreign_reverse_charge_invoice_at_the_payment_rate(captured: Captured) -> None:
  invoice = inv(currency="USD", exchange_rate=9.20, subtotal=100, vat_amount=0, total=100, reverse_charge=True)
  items = [make_item(line_total=100, account_number="6540", vat_rate=0.25, vat_amount=0)]
  await cash(invoice, items, "2026-01-19", "eu_business", None, None, 922.50)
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
  await cash(invoice, items, "2026-01-19", "swedish_business", None, None, 175.28)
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
  await cash(invoice, [make_item(line_total=8000, account_number="6200", vat_rate=0.25)], "2024-07-01", "swedish_business", None, None, 9999)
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
  await credit([make_item(line_total=-8000, account_number="6200", vat_rate=0.25)], subtotal=-8000, vat_amount=-2000, total=-10000)
  lines = captured.input["lines"]
  assert dr(lines, "2440") == 10000
  assert cr(lines, "2440") == 0
  assert cr(lines, "6200") == 8000
  assert dr(lines, "6200") == 0
  assert cr(lines, "2641") == 2000
  assert dr(lines, "2641") == 0
  assert_balanced(captured.input)


async def test_credit_note_domestic_zero_vat(captured: Captured) -> None:
  await credit([make_item(line_total=-5000, account_number="6200", vat_rate=0)], subtotal=-5000, vat_amount=0, total=-5000)
  lines = captured.input["lines"]
  assert dr(lines, "2440") == 5000
  assert cr(lines, "6200") == 5000
  assert find(lines, "2641") == []
  assert_balanced(captured.input)


async def test_credit_note_eu_reverse_charge_reversal(captured: Captured) -> None:
  await credit(
    [make_item(line_total=-10000, account_number="6540", vat_rate=0.25)], "eu_business", subtotal=-10000, vat_amount=0, total=-10000, reverse_charge=True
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
  items = [make_item(line_total=-12000, account_number="5910", vat_rate=0, reverse_charge_rate=None)]
  await credit(items, "eu_business", subtotal=-12000, vat_amount=0, total=-12000, reverse_charge=True)
  lines = captured.input["lines"]
  assert cr(lines, "2645") == 3000
  assert dr(lines, "2614") == 3000
  assert cr(lines, "4535") == 12000
  assert dr(lines, "4598") == 12000
  assert dr(lines, "2440") == 12000
  assert_balanced(captured.input)


async def test_credit_note_uses_abs_for_all_amounts(captured: Captured) -> None:
  await credit([make_item(line_total=-7500, account_number="6200", vat_rate=0)], total=-7500, vat_amount=0)
  for line in captured.input["lines"]:
    assert line["debit_amount"] >= 0
    assert line["credit_amount"] >= 0


async def test_credit_note_2440_line_is_first(captured: Captured) -> None:
  await credit([make_item(line_total=-8000, account_number="6200", vat_rate=0.25)], total=-10000, vat_amount=-2000)
  assert captured.input["lines"][0]["account_number"] == "2440"


async def test_credit_note_description_includes_supplier_name_when_provided(captured: Captured) -> None:
  items = [make_item(line_total=-8000, account_number="6200", vat_rate=0.25)]
  await credit(items, "swedish_business", "Leverantör AB", supplier_invoice_number="LF-400", arrival_number=7, total=-10000, vat_amount=-2000)
  assert captured.input["description"] == "Kreditfaktura leverantör LF-400, Leverantör AB (ankomstnr 7)"


async def test_credit_note_sets_source_type(captured: Captured) -> None:
  await credit([make_item()], id="si-cn-1")
  assert captured.input["source_type"] == "supplier_credit_note"
  assert captured.input["source_id"] == "si-cn-1"


async def test_credit_note_reverses_mixed_rate_reverse_charge_with_correct_per_rate_accounts(captured: Captured) -> None:
  items = [make_item(line_total=-10000, vat_rate=0.25, account_number="6540"), make_item(id="item-2", line_total=-5000, vat_rate=0.12, account_number="5410")]
  await credit(items, "eu_business", vat_amount=0, total=-15000, reverse_charge=True)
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
    make_item(id="si-item-1", line_total=-5000, account_number="6200", vat_rate=0.25, dimensions={"6": "P001"}),
    make_item(id="si-item-2", line_total=-3000, account_number="6200", vat_rate=0.25, dimensions={"6": "P002"}),
  ]
  await credit(items, subtotal=-8000, vat_amount=-2000, total=-10000, default_dimensions={"1": "KS01"})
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
