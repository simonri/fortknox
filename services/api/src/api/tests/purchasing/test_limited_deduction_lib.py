"""Port of the cases of src/lib/supplier-invoices/__tests__/limited-deduction.test.ts that the API's half carries
(bookLimitedDeduction, invoicedRowVat, deductStagedLines). All 24 run in vitest, on the editor's payload:
apps/web/src/lib/supplier-invoices/limited-deduction.test.ts.

crm#1617: a leasing invoice for a personbil, 4 000 kr + 1 000 kr moms. Only half the moms is ingående moms (ML 2023:200 13
kap.); the other half is a cost on 5615.
"""

from decimal import Decimal
from typing import Any

from api.bookkeeping.supplier_invoice_registration_lines import decimal_amounts, supplier_invoice_registration_lines
from api.money import round_ore
from api.supplier_invoices.limited_deduction import book_limited_deduction, deduct_staged_lines, deductible_row_vat, invoiced_row_vat
from api.vat.document_vat import allocate_document_vat

D = Decimal


def row(**overrides: Any) -> dict[str, Any]:
  return {"description": "Leasing personbil november", "amount": D(4000), "account_number": "5615", "vat_rate": D("0.25"), **overrides}


def registration_of(items: list[dict[str, Any]]) -> list[tuple[str, Decimal, Decimal]]:
  """The registration verifikat of the booked rows, their moms stored as the create path stores it."""
  booked = book_limited_deduction(items, True).items
  allocated = allocate_document_vat([{"lineTotal": item["amount"], "rate": item["vat_rate"], "overrideVat": item.get("vat_amount")} for item in booked])
  assert allocated.ok
  assert allocated.line_vat is not None
  stored = [
    {"account_number": item["account_number"], "line_total": item["amount"], "vat_rate": item["vat_rate"], "vat_amount": vat, "dimensions": {}}
    for item, vat in zip(booked, allocated.line_vat, strict=True)
  ]
  header = {"currency": "SEK", "exchange_rate": None, "reverse_charge": False, "vat_treatment": "standard_25", "default_dimensions": {}, "total": 0}
  lines = [decimal_amounts(line) for line in supplier_invoice_registration_lines(header, stored, "swedish_business", "L-1617", None)]
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines]


class TestBookLimitedDeduction:
  def test_books_half_the_moms_of_a_leased_personbil_as_cost_and_keeps_the_invoice_total_payable(self) -> None:
    assert registration_of([row(vat_deduction_share=D("0.5"))]) == [("5615", 4500, 0), ("2641", 500, 0), ("2440", 0, 5000)]

  def test_a_row_without_a_deduction_set_books_all_its_moms(self) -> None:
    assert registration_of([row()]) == [("5615", 4000, 0), ("2641", 1000, 0), ("2440", 0, 5000)]

  def test_no_deductible_moms_at_all_books_the_whole_moms_as_cost_with_no_2641_line(self) -> None:
    assert registration_of([row(vat_deduction_share=0)]) == [("5615", 5000, 0), ("2440", 0, 5000)]

  def test_a_limited_row_beside_an_ordinary_one_only_moves_its_own_moms(self) -> None:
    items = [row(vat_deduction_share=D("0.5")), row(description="Service", account_number="5613", amount=D(800))]
    assert registration_of(items) == [("5615", 4500, 0), ("5613", 800, 0), ("2641", 700, 0), ("2440", 0, 6000)]

  def test_holds_the_deduction_between_0_and_the_row_moms(self) -> None:
    booked = book_limited_deduction([row(vat_deduction_share=D("1.5")), row(vat_deduction_share=D("-0.1"))], True)
    assert booked.items == [row(), row(amount=D(5000), vat_rate=0)]
    assert booked.non_deductible_vat == [0, 1000]

  def test_reports_per_row_the_moms_moved_to_cost_and_strips_the_share(self) -> None:
    booked = book_limited_deduction([row(amount=D("1234.57"), vat_deduction_share=D("0.5"))], True)
    assert booked.non_deductible_vat == [D("154.32")]
    assert booked.items == [row(amount=D("1388.89"), vat_amount=D("154.32"))]

  def test_a_corrected_amount_keeps_the_deduction_in_proportion(self) -> None:
    assert registration_of([row(amount=D(8000), vat_deduction_share=D("0.5"))]) == [("5615", 9000, 0), ("2641", 1000, 0), ("2440", 0, 10000)]

  def test_does_nothing_where_no_limited_deduction_applies(self) -> None:
    booked = book_limited_deduction([row(vat_deduction_share=D("0.5"))], False)
    assert booked.items == [row()]
    assert booked.non_deductible_vat == [0]


class TestInvoicedRowVat:
  def test_is_amount_times_moms_sats_on_a_row_that_states_no_moms_of_its_own(self) -> None:
    assert invoiced_row_vat({"amount": 4000, "vat_rate": D("0.25")}) == 1000

  def test_is_the_rows_invoiced_vat_when_the_door_has_the_figure_even_an_ore_off(self) -> None:
    item = {"amount": D("100.03"), "vat_rate": D("0.25"), "invoiced_vat": 25}
    assert invoiced_row_vat(item) == 25
    assert deductible_row_vat(item, D("0.5")) == D("12.5")
    (booked,) = book_limited_deduction([{**item, "vat_deduction_share": D("0.5")}], True).items
    assert (booked["amount"], booked["vat_amount"]) == (D("112.53"), D("12.5"))
    assert booked["amount"] + booked["vat_amount"] == D("125.03")


class TestDeductStagedLines:
  """The MCP inbox door's lines for the leasing invoice of the report: the personbil leasing deducts half its moms, the fee
  all, the insurance has none."""

  LINES: tuple[dict[str, Any], ...] = (
    {"line_number": 1, "line_total": D(14055), "vat_rate": D("0.25"), "vat_amount": D("3513.75"), "account_number": "5615"},
    {"line_number": 2, "line_total": D(495), "vat_rate": D("0.25"), "vat_amount": D("123.75"), "account_number": "5690"},
    {"line_number": 3, "line_total": D(800), "vat_rate": D(0), "vat_amount": D(0), "account_number": "5612"},
  )

  def test_books_a_line_at_its_share_as_the_editor_books_the_same_row_and_leaves_the_others(self) -> None:
    result = deduct_staged_lines(self.LINES, {1: D("0.5")})
    (editor,) = book_limited_deduction([{"amount": 14055, "vat_rate": D("0.25"), "vat_deduction_share": D("0.5")}], True).items
    assert result.invalid_lines == []
    assert result.lines[0] == {**self.LINES[0], "line_total": editor["amount"], "vat_amount": editor["vat_amount"], "vat_deduction_share": D("0.5")}
    assert (result.lines[0]["line_total"], result.lines[0]["vat_amount"]) == (D("15811.87"), D("1756.88"))
    assert result.lines[1:] == list(self.LINES[1:])
    assert result.deducted == [{"line_number": 1, "invoiced_vat": D("3513.75"), "deductible_vat": D("1756.88"), "vat_as_cost": D("1756.87")}]
    assert round_ore(sum(line["line_total"] + line["vat_amount"] for line in result.lines)) == D("18987.50")
    assert round_ore(sum(line["line_total"] + line["vat_amount"] for line in self.LINES)) == D("18987.50")

  def test_names_the_lines_given_a_share_that_the_invoice_lacks_or_that_carry_no_moms(self) -> None:
    assert deduct_staged_lines(self.LINES, {3: D("0.5"), 4: D("0.5")}).invalid_lines == [3, 4]

  def test_a_share_of_1_changes_nothing(self) -> None:
    result = deduct_staged_lines(self.LINES, {1: 1})
    assert result.lines == list(self.LINES)
    assert result.deducted == []
