"""lib/bookkeeping/__tests__/invoice-cash-lines-ore.test.ts: the kontantmetoden entry matched to a bank row books 1930
at what arrived and the sub-krona gap to the customer share on 3740; revenue and moms stay on the invoice amounts."""

from decimal import Decimal as D
from typing import Any, cast

import pytest
from api.bookkeeping.invoice_entries import create_invoice_cash_entry
from api.bookkeeping.invoice_lines import build_invoice_cash_lines, invoice_cash_bank_sek
from api.money import to_double
from api.tests.bookkeeping.invoice_fakes import Captured, fake_invoice_owner_stubs
from api.tests.port_manifest import behind_pin

# invoice-lines.ts and invoice-entries.ts at f55bc8614 (bookkeeping.delta.21) add the overpayment account (crm#253) and
# the payment fee account (crm#1364) to buildInvoiceCashLines / createInvoiceCashEntry, passed as the TS passes them.
INVOICE_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-lines.ts", "buildInvoiceCashLines takes overpaymentAccount and { feeAccount }")
INVOICE_ENTRIES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-entries.ts", "createInvoiceCashEntry passes { feeAccount }")
cash_lines = cast(Any, build_invoice_cash_lines)
cash_entry = cast(Any, create_invoice_cash_entry)


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)


def item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "description": "Konsulttjänst",
    "quantity": 1,
    "unit": "st",
    "unit_price": 987.65,
    "line_total": 987.65,
    "vat_rate": 25,
    "vat_amount": 246.91,
    "sort_order": 0,
    **overrides,
  }


def invoice(**overrides: Any) -> dict[str, Any]:
  """987,65 + 246,91 moms = 1 234,56."""
  return {
    "id": "inv-1",
    "invoice_number": "2026-042",
    "total": 1234.56,
    "total_sek": None,
    "subtotal": 987.65,
    "subtotal_sek": None,
    "vat_amount": 246.91,
    "vat_amount_sek": None,
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "items": [item()],
    **overrides,
  }


def rows(lines: list[dict[str, Any]]) -> list[list[Any]]:
  return [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in lines]


def balances(lines: list[dict[str, Any]]) -> bool:
  debit = credit = 0.0
  for line in lines:
    debit = debit + to_double(line["debit_amount"])
    credit = credit + to_double(line["credit_amount"])
  return round((debit - credit) * 100) == 0 and debit > 0


class TestBuildInvoiceCashLinesWithAKnownBankAmount:
  def test_paid_over_1930_takes_the_bank_3740_credits_the_044(self) -> None:
    lines = build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930", 1235)["lines"]
    assert rows(lines) == [["1930", 1235, 0], ["3001", 0, D("987.65")], ["2611", 0, D("246.91")], ["3740", 0, D("0.44")]]
    assert balances(lines)

  def test_paid_short_1930_takes_the_bank_3740_debits_the_056(self) -> None:
    lines = build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930", 1234)["lines"]
    assert rows(lines) == [["1930", 1234, 0], ["3001", 0, D("987.65")], ["2611", 0, D("246.91")], ["3740", D("0.56"), 0]]
    assert balances(lines)

  def test_exact_payment_is_the_entry_without_a_bank_amount(self) -> None:
    exact = build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930", 1234.56)
    assert exact["lines"] == build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930")["lines"]
    assert not any(line["account_number"] == "3740" for line in exact["lines"])

  def test_a_gap_of_a_krona_or_more_is_never_rounding(self) -> None:
    before = build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930")["lines"]
    assert build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930", 1233.56)["lines"] == before
    assert build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930", 1236)["lines"] == before

  def test_a_foreign_invoice_without_a_bank_amount_books_the_customer_share_at_the_invoice_rate(self) -> None:
    eur = invoice(currency="EUR", exchange_rate=11.5, total=125, subtotal=100, vat_amount=25, items=[item(unit_price=100, line_total=100, vat_amount=25)])
    assert rows(build_invoice_cash_lines(eur, "aktiebolag", None, "1930")["lines"]) == [["1930", D("1437.5"), 0], ["3001", 0, 1150], ["2611", 0, D("287.5")]]

  def test_rot_the_customer_share_is_what_is_owed(self) -> None:
    # Saved before the whole-krona rule: the stored öre amount is what books.
    rot = invoice(
      total=1252.5,
      subtotal=1002,
      vat_amount=250.5,
      deduction_total=375.75,
      items=[item(unit_price=1002, line_total=1002, vat_amount=250.5, deduction_type="rot", deduction_amount=375.75)],
    )
    before = build_invoice_cash_lines(rot, "aktiebolag", None, "1930")["lines"]
    assert before[0]["account_number"] == "1930" and before[0]["debit_amount"] == D("876.75")
    lines = build_invoice_cash_lines(rot, "aktiebolag", None, "1930", 877)["lines"]
    assert rows(lines) == [["1930", 877, 0], ["1513", D("375.75"), 0], ["3001", 0, 1002], ["2611", 0, D("250.5")], ["3740", 0, D("0.25")]]
    assert balances(lines)

  def test_the_3740_line_carries_the_invoice_bag(self) -> None:
    lines = build_invoice_cash_lines(invoice(default_dimensions={"6": "P1"}), "aktiebolag", None, "1930", 1235)["lines"]
    assert next(line for line in lines if line["account_number"] == "3740")["dimensions"] == {"6": "P1"}


def test_invoice_cash_bank_sek_is_the_sek_row_amount() -> None:
  assert invoice_cash_bank_sek({"amount": 1235, "currency": "SEK"}) == 1235
  assert invoice_cash_bank_sek({"amount": 107.39, "currency": "EUR"}) is None
  assert invoice_cash_bank_sek(None) is None


_TX = {"id": "tx-1", "cash_account_id": None, "date": "2026-09-15", "amount": 1235, "currency": "SEK"}


@pytest.mark.asyncio
async def test_a_sek_bank_row_1930_is_the_row_amount_3740_the_gap(captured: Captured) -> None:
  await create_invoice_cash_entry(None, "company-1", "user-1", invoice(), "2026-09-15", "aktiebolag", None, "1930", _TX)  # type: ignore[arg-type]
  input_ = captured.input
  assert input_["source_type"] == "invoice_cash_payment"
  assert rows(input_["lines"]) == [["1930", 1235, 0], ["3001", 0, D("987.65")], ["2611", 0, D("246.91")], ["3740", 0, D("0.44")]]


@pytest.mark.asyncio
async def test_no_bank_row_books_the_customer_share_no_3740(captured: Captured) -> None:
  await create_invoice_cash_entry(None, "company-1", "user-1", invoice(), "2026-09-15", "aktiebolag", None, "1930")  # type: ignore[arg-type]
  input_ = captured.input
  assert input_["lines"][0]["account_number"] == "1930" and input_["lines"][0]["debit_amount"] == D("1234.56")
  assert not any(line["account_number"] == "3740" for line in input_["lines"])


@INVOICE_LINES_HEAD
class TestBuildInvoiceCashLinesWithAnOverpaymentAccount:
  """crm#253."""

  def test_3740_1930_takes_the_bank_row_revenue_and_moms_stay_on_the_invoice_3740_credits_the_excess(self) -> None:
    lines = cash_lines(invoice(), "aktiebolag", None, "1930", 1240, "3740")["lines"]
    assert rows(lines) == [["1930", 1240, 0], ["3001", 0, D("987.65")], ["2611", 0, D("246.91")], ["3740", 0, D("5.44")]]
    assert balances(lines)

  def test_2420_any_excess_as_an_advance_from_the_customer(self) -> None:
    lines = cash_lines(invoice(), "aktiebolag", None, "1930", 2000, "2420")["lines"]
    assert ["1930", 2000, 0] in rows(lines)
    assert ["2420", 0, D("765.44")] in rows(lines)
    assert balances(lines)

  def test_without_an_account_or_3740_at_the_cap_books_the_customer_share_as_before(self) -> None:
    for account in [None, "3740"]:
      lines = cash_lines(invoice(), "aktiebolag", None, "1930", 1244.56, account)["lines"]
      assert rows(lines)[0] == ["1930", D("1234.56"), 0]
      assert "2420" not in [line["account_number"] for line in lines]
      assert balances(lines)


# crm#1364: the customer paid 1 234,56 by card, the payment provider paid out 1 210,87 and kept 23,69. Revenue and moms
# are booked on what the customer paid; the payout on 1930 and the fee on 6570, with no VAT.
class TestBuildInvoiceCashLinesWithAPaymentFeeAccount:
  @INVOICE_LINES_HEAD
  def test_6570_1930_takes_the_payout_revenue_and_moms_stay_on_the_invoice_6570_debits_the_fee(self) -> None:
    lines = cash_lines(invoice(), "aktiebolag", None, "1930", 1210.87, None, {"feeAccount": "6570"})["lines"]
    assert rows(lines) == [["1930", D("1210.87"), 0], ["3001", 0, D("987.65")], ["2611", 0, D("246.91")], ["6570", D("23.69"), 0]]
    assert not any(line["account_number"].startswith("264") for line in lines)
    assert balances(lines)

  @INVOICE_LINES_HEAD
  def test_without_the_account_or_with_a_gap_of_a_tenth_or_more_books_the_customer_share_as_before(self) -> None:
    for bank, account in [(1210.87, None), (1100, "6570")]:
      lines = cash_lines(invoice(), "aktiebolag", None, "1930", bank, None, {"feeAccount": account})["lines"]
      assert rows(lines)[0] == ["1930", D("1234.56"), 0]
      assert "6570" not in [line["account_number"] for line in lines]
      assert balances(lines)

  @INVOICE_ENTRIES_HEAD
  @pytest.mark.asyncio
  async def test_create_invoice_cash_entry_books_the_fee_with_the_matched_row(self, captured: Captured) -> None:
    tx = {"id": "tx-1", "cash_account_id": None, "date": "2026-09-15", "amount": 1210.87, "currency": "SEK"}
    await cash_entry(None, "company-1", "user-1", invoice(), "2026-09-15", "aktiebolag", None, "1930", tx, None, None, {"feeAccount": "6570"})
    lines = captured.input["lines"]
    assert ["1930", D("1210.87"), 0] in rows(lines)
    assert ["6570", D("23.69"), 0] in rows(lines)
    assert balances(lines)


def rot_invoice() -> dict[str, Any]:
  """crm#1364 with #73: a kontantmetod ROT invoice of 10 000 (8 000 + 2 000 moms) with a 3 000 deduction. The customer
  owes 7 000 and paid it by card; the provider paid out 6 800 and kept 200. The fee is a shortfall of the customer's
  payment only: it is measured against the customer share, and Skatteverket's 3 000 (1513 in one step, the payout's
  second step in two) is untouched."""
  return invoice(
    total=10000,
    subtotal=8000,
    vat_amount=2000,
    deduction_total=3000,
    items=[item(unit_price=8000, line_total=8000, vat_amount=2000, deduction_type="rot", deduction_amount=3000)],
  )


@INVOICE_LINES_HEAD
class TestBuildInvoiceCashLinesARotInvoicePaidOutNetOfAPaymentFee:
  def test_two_steps_the_customer_share_books_net_of_the_fee_skatteverkets_share_waits_for_the_payout(self) -> None:
    lines = cash_lines(rot_invoice(), "aktiebolag", None, "1930", 6800, None, {"deferDeductionShare": True, "feeAccount": "6570"})["lines"]
    assert rows(lines) == [["1930", 6800, 0], ["3001", 0, 5600], ["2611", 0, 1400], ["6570", 200, 0]]
    assert balances(lines)

  def test_one_step_1513_keeps_the_whole_deduction_and_the_fee_comes_off_the_bank_leg_only(self) -> None:
    lines = cash_lines(rot_invoice(), "aktiebolag", None, "1930", 6800, None, {"feeAccount": "6570"})["lines"]
    assert rows(lines) == [["1930", 6800, 0], ["1513", 3000, 0], ["3001", 0, 8000], ["2611", 0, 2000], ["6570", 200, 0]]
    assert balances(lines)

  def test_the_fee_cap_is_a_tenth_of_the_customer_share_not_of_the_gross_invoice(self) -> None:
    # 700 short of 7 000 is a tenth: a partial payment, never a fee.
    lines = cash_lines(rot_invoice(), "aktiebolag", None, "1930", 6300, None, {"deferDeductionShare": True, "feeAccount": "6570"})["lines"]
    assert rows(lines)[0] == ["1930", 7000, 0]
    assert "6570" not in [line["account_number"] for line in lines]
    assert balances(lines)
