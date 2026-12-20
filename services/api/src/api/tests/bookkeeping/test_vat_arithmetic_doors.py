"""Port of src/lib/bookkeeping/__tests__/vat-arithmetic-doors.test.ts (21 cases; an `it.each` is one case, as the
manifest counts it).

The rule behind each class has one definition. These are the disagreements a line-by-line audit proved (2026-11-01):
the same amount through two doors answered one öre apart, because the doors held their own arithmetic. Each door here
fails if it stops calling the definition.

The doors live in chunks that bring them to f55bc8614 one at a time: each case is a strict xfail behind its own door's
file, or needs_stub where the door's module has not been ported at all.
"""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping import engine, invoice_lines, supplier_invoice_registration_lines
from api.bookkeeping.invoice_lines import build_credit_note_lines, build_invoice_cash_lines, build_invoice_registration_lines
from api.bookkeeping.template_library import apply_template
from api.bookkeeping.vat_entries import generate_reverse_charge_purchase_lines
from api.common.api_schemas.purchasing import CreateSupplierInvoiceItemSchema
from api.invoices import line_amounts
from api.migration_providers import amounts, fortnox_mapper
from api.money import js_math_round
from api.supplier_invoices import total_first
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs
from api.tests.platform.api_schemas_helpers import ok
from api.tests.port_manifest import behind_pin

LINE_VAT_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-line-amounts.ts", "computeLineVat (invoicing.delta.07)")
VAT_ENTRIES_HEAD = behind_pin("files", "src/lib/bookkeeping/vat-entries.ts", "fiktiv moms rounds the exact half up, netVat (bookkeeping.delta.23)")
TEMPLATE_HEAD = behind_pin("files", "src/lib/bookkeeping/template-library.ts", "applyTemplate rounds the exact half up, netVat (bookkeeping.delta.22)")
INVOICE_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-lines.ts", "a header books the VAT it states, splitDeductionShare (bookkeeping.delta.21)")
ENGINE_HEAD = behind_pin("files", "src/lib/bookkeeping/engine.ts", "validateBalance sums the lines as stored (bookkeeping.delta.20)")


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)


def dec(value: Any) -> Decimal:
  return Decimal(str(value))


def of_account(lines: list[dict[str, Any]], account: str) -> dict[str, Any]:
  return next(line for line in lines if line["account_number"] == account)


def credit(lines: list[dict[str, Any]], account: str) -> Decimal:
  return sum((dec(line["credit_amount"]) for line in lines if line["account_number"] == account), Decimal(0))


def balances(lines: list[dict[str, Any]]) -> bool:
  return engine.validate_balance(lines)[0]


# 14,5 öre, 16,5 öre and 37,5 öre: exact halves the binary float puts below the half.
HALF_ORE = [(0.58, 0.25, 0.15), (2.75, 0.06, 0.17), (6.25, 0.06, 0.38), (1.14, 0.25, 0.29), (9.25, 0.06, 0.56)]


class TestVatOnANetAmountExactHalfOreUpAtEveryDoor:
  @LINE_VAT_HEAD
  def test_the_invoice_line_rule(self) -> None:
    compute_line_vat: Any = getattr(line_amounts, "compute_line_vat")  # noqa: B009
    assert [compute_line_vat(net, rate * 100) for net, rate, _ in HALF_ORE] == [vat for *_, vat in HALF_ORE]

  @VAT_ENTRIES_HEAD
  def test_the_fiktiv_moms_of_a_reverse_charge_purchase_on_both_legs(self) -> None:
    for base, rate, vat in HALF_ORE:
      lines = generate_reverse_charge_purchase_lines(base=base, rate=rate, kind="eu_services")
      output = "2614" if rate == 0.25 else "2634"
      assert dec(of_account(lines, "2645")["debit_amount"]) == dec(vat)
      assert dec(of_account(lines, output)["credit_amount"]) == dec(vat)

  @TEMPLATE_HEAD
  def test_a_template_line_on_a_fiktiv_moms_account(self) -> None:
    for total, rate, vat in HALF_ORE:
      account = "2614" if rate == 0.25 else "2634"
      form = apply_template([{"account": account, "label": "Fiktiv moms", "side": "credit", "type": "vat", "vat_rate": rate}], total)
      assert Decimal(form[0]["credit_amount"]) == dec(vat)

  @pytest.mark.needs_stub("api.migration_providers.amounts.line_vat_from_percent")
  def test_a_provider_import_line_whichever_unit_the_provider_states(self) -> None:
    for net, rate, vat in HALF_ORE:
      assert amounts.line_vat_from_percent(net, rate) == vat
      assert amounts.line_vat_from_percent(net, rate * 100) == vat

  @pytest.mark.needs_stub("api.bookkeeping.supplier_invoice_registration_lines.group_vat_by_rate")
  def test_a_supplier_invoice_row_with_no_stored_vat(self) -> None:
    for net, rate, vat in HALF_ORE:
      rows = [{"line_total": net, "vat_rate": rate, "vat_amount": 0}]
      assert supplier_invoice_registration_lines.group_vat_by_rate(rows, lambda amount: amount, "standard_25")[rate] == vat

  @pytest.mark.parametrize(("amount", "rate", "vat"), HALF_ORE)
  def test_the_vat_ceiling_of_a_supplier_invoice_row_allows_it_and_one_ore_of_pos_rounding(self, amount: float, rate: float, vat: float) -> None:
    item = {"description": "Inköp", "amount": amount, "account_number": "6110", "vat_rate": rate}
    assert ok(CreateSupplierInvoiceItemSchema, {**item, "vat_amount": vat + 0.01})
    assert not ok(CreateSupplierInvoiceItemSchema, {**item, "vat_amount": vat + 0.02})


class TestTheVatInsideAGrossAmountVatFirstNetAsWhatIsLeft:
  @pytest.mark.needs_stub("api.migration_providers.fortnox_mapper.map_fortnox_to_sales_invoice")
  def test_a_fortnox_row_stated_including_vat(self) -> None:
    dto = fortnox_mapper.map_fortnox_to_sales_invoice(
      {
        "DocumentNumber": 4,
        "InvoiceDate": "2025-11-01",
        "DueDate": "2025-12-01",
        "CustomerName": "Kund AB",
        "Currency": "SEK",
        "Total": 1.26,
        "Balance": 1.26,
        "Sent": True,
        "VATIncluded": True,
        "Net": 1.12,
        "TotalVAT": 0.14,
        "InvoiceRows": [{"RowId": 1, "Description": "Rad", "DeliveredQuantity": 1, "Price": 1.26, "Total": 1.26, "VAT": 12}],
      }
    )
    assert dto["lines"][0]["lineExtensionAmount"]["value"] == 1.12

  @pytest.mark.needs_stub("api.supplier_invoices.total_first.row_net_from_invoice_totals")
  def test_the_total_first_row_of_a_supplier_invoice(self) -> None:
    assert total_first.row_net_from_invoice_totals(total=1.26, vat=None, rate=0.12, reverse_charge=False) == 1.12
    assert total_first.row_net_from_invoice_totals(total=0.14, vat=None, rate=0.12, reverse_charge=False) == 0.12

  @INVOICE_LINES_HEAD
  def test_skatteverkets_share_of_a_rot_line_at_12_percent(self) -> None:
    item = {
      "id": "item-1",
      "line_type": "product",
      "description": "Arbete",
      "quantity": 1,
      "unit": "st",
      "unit_price": 1.25,
      "discount_percent": 0,
      "line_total": 1.25,
      "vat_rate": 12,
      "vat_amount": 0.15,
      "deduction_type": "rot",
      "deduction_amount": 0.7,
    }
    split_deduction_share: Any = getattr(invoice_lines, "split_deduction_share")  # noqa: B009
    split = split_deduction_share([item], "SEK")

    def amounts_of(row: dict[str, Any]) -> tuple[Decimal, Decimal]:
      return dec(row["line_total"]), dec(row["vat_amount"])

    assert amounts_of(split["deductionItems"][0]) == (Decimal("0.62"), Decimal("0.08"))
    assert amounts_of(split["customerItems"][0]) == (Decimal("0.63"), Decimal("0.07"))


class TestAVerifikatBalancesOnTheAmountsItStores:
  @ENGINE_HEAD
  def test_three_decimals_that_only_balance_before_each_line_is_rounded_are_refused(self) -> None:
    lines = [
      {"account_number": "6110", "debit_amount": 100.004, "credit_amount": 0},
      {"account_number": "6230", "debit_amount": 100.004, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 200.01},
    ]
    assert balances(lines) is False

  @ENGINE_HEAD
  def test_a_half_ore_rounds_as_round_ore_rounds_it_on_every_line(self) -> None:
    # 1,005 stores as 1,01 (storedLineValues) and the check has to see that, not 1,00.
    lines = [
      {"account_number": "6110", "debit_amount": 1.005, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 1.01},
    ]
    assert balances(lines) is True


HEADER: dict[str, Any] = {"id": "inv-1", "invoice_number": "F-1", "currency": "SEK", "vat_treatment": "standard_25", "items": []}
# Three lines of 0,33 kr: 0,08 kr each per line, 0,24 kr stored, 0,25 kr on the subtotal.
LINE_VAT: dict[str, Any] = {**HEADER, "subtotal": 0.99, "vat_amount": 0.24, "total": 1.23}


def registration(invoice: dict[str, Any]) -> list[dict[str, Any]]:
  return build_invoice_registration_lines(invoice, "aktiebolag")


def cash(invoice: dict[str, Any]) -> list[dict[str, Any]]:
  return build_invoice_cash_lines(invoice, "aktiebolag", None, "1930")["lines"]


def legacy_row(index: int, line_total: float, vat_amount: float) -> dict[str, Any]:
  return {"id": f"item-{index}", "line_type": "product", "line_total": line_total, "vat_amount": vat_amount, "vat_rate": None}


class TestAnInvoiceBookedFromItsHeaderBooksTheVatItStates:
  @INVOICE_LINES_HEAD
  def test_the_registration_entry_credits_the_stored_vat_and_balances(self) -> None:
    lines = registration(LINE_VAT)
    assert credit(lines, "2611") == Decimal("0.24")
    assert balances(lines)

  def test_the_kontantmetod_entry_books_the_same(self) -> None:
    lines = cash(LINE_VAT)
    assert credit(lines, "2611") == Decimal("0.24")
    assert balances(lines)

  def test_and_so_does_the_credit_note(self) -> None:
    lines = build_credit_note_lines({**LINE_VAT, "subtotal": -0.99, "vat_amount": -0.24, "total": -1.23}, "aktiebolag")
    assert dec(of_account(lines, "2611")["debit_amount"]) == Decimal("0.24")
    assert balances(lines)

  @INVOICE_LINES_HEAD
  def test_the_legacy_rows_without_a_per_line_rate_book_the_vat_they_state_too(self) -> None:
    lines = registration({**LINE_VAT, "items": [legacy_row(index, 0.33, 0.08) for index in range(3)]})
    assert credit(lines, "2611") == Decimal("0.24")
    assert balances(lines)

  # The stored header adds up on every invoice in production (0 of 205 411 differ, 2026-11-01), so a door that books
  # the stated figures balances by construction. The VAT here sits up to 3 öre from subtotal x rate: per-line
  # rounding, or several rates on one invoice, puts it there.
  @INVOICE_LINES_HEAD
  @pytest.mark.parametrize(("vat_treatment", "rate"), [("standard_25", 0.25), ("reduced_12", 0.12), ("reduced_6", 0.06)])
  def test_every_door_balances_on_every_header_that_adds_up(self, vat_treatment: str, rate: float) -> None:
    for subtotal_ore in range(100, 30001, 37):
      for drift in range(-3, 4):
        vat_ore = int(js_math_round(subtotal_ore * rate)) + drift
        invoice = {
          **HEADER,
          "vat_treatment": vat_treatment,
          "subtotal": subtotal_ore / 100,
          "vat_amount": vat_ore / 100,
          "total": (subtotal_ore + vat_ore) / 100,
        }
        note = {**invoice, "subtotal": -invoice["subtotal"], "vat_amount": -invoice["vat_amount"], "total": -invoice["total"]}
        assert balances(registration(invoice)), invoice
        assert balances(cash(invoice)), invoice
        assert balances(build_credit_note_lines(note, "aktiebolag")), note

  def test_a_foreign_header_balances_on_its_converted_amounts_its_1510_taken_from_them(self) -> None:
    foreign = {"currency": "EUR", "exchange_rate": 11.37, "subtotal_sek": 11.26, "vat_amount_sek": 2.73, "total_sek": 13.99}
    lines = registration({**LINE_VAT, **foreign})
    assert credit(lines, "2611") == Decimal("2.73")
    assert balances(lines)

  # A header that does not add up is not bookable: the entry stays unbalanced and the engine refuses it, as the
  # trigger would.
  @INVOICE_LINES_HEAD
  def test_a_header_that_does_not_add_up_does_not_balance(self) -> None:
    assert not balances(registration({**HEADER, "subtotal": 100, "vat_amount": 24.99, "total": 125}))

  # A treatment without Swedish VAT, or none, has no output account: the debit stays above the credits and the engine
  # refuses it, as this door always has.
  @INVOICE_LINES_HEAD
  @pytest.mark.parametrize("vat_treatment", ["reverse_charge", "export", "exempt", None])
  def test_a_sek_header_stating_vat_under_a_treatment_without_it_stays_refused(self, vat_treatment: str | None) -> None:
    stated = {**HEADER, "vat_treatment": vat_treatment, "subtotal": 100, "vat_amount": 25, "total": 125}
    lines = registration(stated)
    assert not any(line["account_number"].startswith("26") for line in lines)
    assert not balances(lines)
    assert not balances(cash(stated))

  # One treatment has one account. VAT further from its rate than rounding explains is several rates or a momsfri
  # part, and the items that could split it are not loaded: booking it on one account puts moms in the wrong ruta, so
  # the entry stays refused.
  @INVOICE_LINES_HEAD
  @pytest.mark.parametrize(
    ("vat_treatment", "subtotal", "vat_amount"),
    [
      pytest.param("standard_25", 200, 37, id="100 at 25 % + 100 at 12 %"),
      pytest.param("reduced_6", 200, 31, id="100 at 25 % + 100 at 6 %"),
      pytest.param("standard_25", 200, 25, id="half of it momsfri"),
      pytest.param("standard_25", 100, 80, id="VAT above any rate"),
    ],
  )
  def test_a_sek_header_with_vat_that_does_not_fit_its_rate_stays_refused(self, vat_treatment: str, subtotal: int, vat_amount: int) -> None:
    stated = {**HEADER, "vat_treatment": vat_treatment, "subtotal": subtotal, "vat_amount": vat_amount, "total": subtotal + vat_amount}
    assert not balances(registration(stated))
    assert not balances(cash(stated))

  def test_the_legacy_rows_without_a_per_line_rate_are_held_to_the_same_fit(self) -> None:
    rows = [legacy_row(1, 100, 25), legacy_row(2, 100, 12)]
    assert not balances(registration({**HEADER, "subtotal": 200, "vat_amount": 37, "total": 237, "items": rows}))
