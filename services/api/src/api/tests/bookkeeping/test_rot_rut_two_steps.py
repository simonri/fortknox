"""Port of src/lib/bookkeeping/__tests__/rot-rut-two-steps.test.ts (13 cases).

Bokslutsmetoden reports a ROT/RUT invoice's moms in two steps (ML 2023:200 7 kap. 16 §; Skatteverket, "Så fungerar
rotavdraget", Momsmetoder): moms on what the customer pays when the customer pays, and "momsen på rotavdraget" when
Skatteverket's payout arrives.

Skatteverket's worked example: arbete 10 000, material 8 000, resa 400, moms 25 % 4 600, rotavdrag 30 % of the labour
incl. moms 3 750, the customer pays 19 250. Step 1: 19 250 * 0,20 = 3 850 kr moms. Step 2: 3 750 * 0,20 = 750 kr moms.

The split, its recognition and carry, and the deferDeductionShare / deductionBookedSek options are invoice-lines.ts at
f55bc8614 (bookkeeping.delta.21): those cases read them from the module by name and are strict xfails until it lands.
"""

from decimal import Decimal as D
from typing import Any

import pytest
from api.bookkeeping import invoice_lines
from api.money import round_ore, sum_ore
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs
from api.tests.port_manifest import behind_pin

INVOICE_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-lines.ts", "the two-step ROT/RUT split (splitDeductionShare and what builds on it)")


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)


def lines_module(name: str) -> Any:
  """An invoice-lines.ts builder by name: some exist only at f55bc8614, others take more arguments there."""
  return getattr(invoice_lines, name)


def item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-labour",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Arbete",
    "quantity": 1,
    "unit": "st",
    "unit_price": 10000,
    "line_total": 10000,
    "vat_rate": 25,
    "vat_amount": 2500,
    "deduction_type": "rot",
    "deduction_amount": 3750,
    "created_at": "2026-09-01T00:00:00Z",
    **overrides,
  }


def skv_items() -> list[dict[str, Any]]:
  plain = {"deduction_type": None, "deduction_amount": 0}
  return [
    item(),
    item(id="item-material", sort_order=1, description="Material", unit_price=8000, line_total=8000, vat_amount=2000, **plain),
    item(id="item-travel", sort_order=2, description="Resa", unit_price=400, line_total=400, vat_amount=100, **plain),
  ]


def invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "invoice_number": "1042",
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "subtotal": 18400,
    "subtotal_sek": 18400,
    "vat_amount": 4600,
    "vat_amount_sek": 4600,
    "total": 23000,
    "total_sek": 23000,
    "deduction_total": 3750,
    "items": skv_items(),
    **overrides,
  }


def _dec(value: Any) -> D:
  return value if isinstance(value, D) else D(str(value))


def net_by_account(lines: list[dict[str, Any]]) -> dict[str, D]:
  """Net credit per account (credit minus debit), öre-exact."""
  net: dict[str, D] = {}
  for line in lines:
    net[line["account_number"]] = round_ore(net.get(line["account_number"], D(0)) + _dec(line["credit_amount"]) - _dec(line["debit_amount"]))
  return net


def balanced(lines: list[dict[str, Any]]) -> bool:
  debit = round_ore(sum_ore(_dec(line["debit_amount"]) for line in lines))
  credit = round_ore(sum_ore(_dec(line["credit_amount"]) for line in lines))
  return debit == credit and debit > 0


def cash(inv: dict[str, Any]) -> list[dict[str, Any]]:
  return lines_module("build_invoice_cash_lines")(inv, "aktiebolag", None, "1930", None, None, {"deferDeductionShare": True})["lines"]


def recognition_of(inv: dict[str, Any], *paid: Any) -> dict[str, Any]:
  return lines_module("build_deduction_recognition_lines")(inv, "aktiebolag", *paid)


def has(row: dict[str, Any], **expected: Any) -> None:
  """toMatchObject on one row."""
  assert {k: row.get(k) for k in expected} == expected


@INVOICE_LINES_HEAD
class TestSplitDeductionShareSkatteverketsWorkedExample:
  def test_takes_3_000_revenue_and_750_moms_off_the_labour_line(self) -> None:
    split = lines_module("split_deduction_share")(skv_items(), "SEK")
    assert split["deductionSek"] == 3750
    assert len(split["deductionItems"]) == 1
    has(split["deductionItems"][0], line_total=3000, vat_amount=750, vat_rate=25)
    has(split["customerItems"][0], line_total=7000, vat_amount=1750, deduction_type=None)
    # Unflagged rows are untouched.
    assert split["customerItems"][1:] == skv_items()[1:]

  def test_books_in_one_step_without_a_deduction_in_a_foreign_currency_or_without_a_per_line_momssats(self) -> None:
    split_deduction_share = lines_module("split_deduction_share")
    assert split_deduction_share([item(deduction_type=None, deduction_amount=0)], "SEK") is None
    assert split_deduction_share(skv_items(), "EUR") is None
    assert split_deduction_share([item(vat_rate=None)], "SEK") is None
    assert split_deduction_share(None, "SEK") is None


@INVOICE_LINES_HEAD
class TestKontantmetodenCustomerPaymentThenPayout:
  def test_the_payment_books_the_customer_share_19_250_to_the_bank_3_850_moms_no_1513(self) -> None:
    lines = cash(invoice())
    assert balanced(lines)
    assert next(line for line in lines if line["account_number"] == "1930")["debit_amount"] == 19250
    net = net_by_account(lines)
    assert "1513" not in net
    assert net["2611"] == 3850
    assert net["3001"] == 15400

  def test_the_payout_books_the_deduction_share_3_000_revenue_750_moms(self) -> None:
    recognition = recognition_of(invoice())
    assert recognition["totalSek"] == 3750
    assert net_by_account(recognition["lines"]) == {"3001": 3000, "2611": 750}
    assert recognition["lines"][0]["line_description"] == "Försäljning faktura 1042, ROT-avdrag"

  def test_payment_plus_payout_equal_the_faktureringsmetod_registration_on_every_revenue_and_moms_account(self) -> None:
    cases = [
      invoice(),
      # A legacy öre deduction, a second rate, a rabatt and an own revenue account.
      invoice(
        total=3098.25,
        items=[
          item(unit_price=1234.5, line_total=1234.5, vat_amount=308.63, deduction_amount=462.94),
          item(
            id="item-2",
            sort_order=1,
            line_total=900,
            vat_amount=108,
            vat_rate=12,
            revenue_account="3041",
            deduction_type="rut",
            deduction_amount=504,
          ),
          item(id="item-3", sort_order=2, line_total=437.7, vat_amount=109.42, deduction_type=None, deduction_amount=0),
        ],
      ),
    ]
    for inv in cases:
      registration = net_by_account(lines_module("build_invoice_registration_lines")(inv, "aktiebolag", None, {"deferAccruals": False}))
      paid = net_by_account([*cash(inv), *recognition_of(inv)["lines"]])
      compared = [a for a in registration if not a.startswith("15")]
      assert compared
      for account in compared:
        assert paid.get(account) == registration[account], f"account {account}"

  def test_a_partly_approved_claim_books_revenue_and_moms_on_what_skatteverket_paid_only(self) -> None:
    # Beslut: 3 000 of the 3 750 requested.
    recognition = recognition_of(invoice(), 3000)
    assert recognition["totalSek"] == 3000
    assert net_by_account(recognition["lines"]) == {"3001": 2400, "2611": 600}
    # Nothing paid: nothing booked.
    assert recognition_of(invoice(), 0) == {"lines": [], "totalSek": 0}

  def test_scales_several_deduction_lines_to_the_paid_kronor_the_ore_residual_on_the_largest(self) -> None:
    split = lines_module("split_deduction_share")([item(deduction_amount=1000), item(id="item-2", deduction_amount=2000)], "SEK")
    scaled = lines_module("scale_deduction_items")(split["deductionItems"], 1000.01)
    totals = [round_ore(_dec(row["line_total"]) + _dec(row["vat_amount"])) for row in scaled]
    assert totals == [D("333.34"), D("666.67")]
    assert sum(totals) == D("1000.01")

  def test_the_year_end_carry_of_the_share_alone_balances_1513_against_the_shares_revenue_and_moms(self) -> None:
    lines = lines_module("build_deduction_carry_lines")(invoice(), "aktiebolag")
    assert balanced(lines)
    assert net_by_account(lines) == {"1513": -3750, "3001": 3000, "2611": 750}


class TestFaktureringsmetodenIsUnchanged:
  def test_a_kontantfaktura_without_the_flag_books_the_full_revenue_and_moms_with_1513_for_the_deduction(self) -> None:
    lines = lines_module("build_invoice_cash_lines")(invoice(), "aktiebolag", None, "1930")["lines"]
    assert net_by_account(lines) == {"1930": -19250, "1513": -3750, "3001": 18400, "2611": 4600}

  def test_the_registration_still_books_1510_plus_1513_against_the_full_revenue_and_moms(self) -> None:
    lines = lines_module("build_invoice_registration_lines")(invoice(), "aktiebolag")
    assert net_by_account(lines) == {"1510": -19250, "1513": -3750, "3001": 18400, "2611": 4600}


def credit_note_lines(*options: dict[str, Any]) -> list[dict[str, Any]]:
  """The kreditfaktura's verifikat: the original's rows negated, the deduction a positive magnitude
  (buildCreditNoteItem)."""
  rows = [{**row, "quantity": -1, "line_total": -row["line_total"], "vat_amount": -row["vat_amount"]} for row in skv_items()]
  note = invoice(id="cn-1", invoice_number="K-7", subtotal=-18400, vat_amount=-4600, total=-23000, items=rows)
  return lines_module("build_credit_note_lines")(note, "aktiebolag", "A-42", *options)


@INVOICE_LINES_HEAD
class TestAKreditfakturaOfAKontantmetodRotRutInvoice:
  def test_reverses_only_the_customers_share_back_onto_1510_while_skatteverkets_share_is_unbooked(self) -> None:
    lines = credit_note_lines({"deductionBookedSek": 0})
    assert balanced(lines)
    assert net_by_account(lines) == {"3001": -15400, "2611": -3850, "1510": 19250}
    # Together with the payment entry nothing is left on any account but the refund owed.
    assert net_by_account([*cash(invoice()), *lines]) == {"1930": -19250, "3001": 0, "2611": 0, "1510": 19250}

  def test_reverses_it_all_1513_included_once_the_payout_booked_the_share_and_without_the_flag(self) -> None:
    lines = credit_note_lines()
    assert net_by_account(lines) == {"3001": -18400, "2611": -4600, "1510": 19250, "1513": 3750}
    # The whole share booked by the payout is exactly the full reversal.
    assert credit_note_lines({"deductionBookedSek": 3750}) == lines
    assert credit_note_lines({"deductionBookedSek": None}) == lines

  def test_after_a_partial_payout_reverses_only_what_the_payout_booked_of_the_share_1513_for_what_is_owed_back(self) -> None:
    """Issue #93. Beslut: 3 000 of the 3 750 requested; the payout booked 2 400 revenue and 600 moms."""
    lines = credit_note_lines({"deductionBookedSek": 3000})
    assert balanced(lines)
    assert net_by_account(lines) == {"3001": -17800, "2611": -4450, "1510": 19250, "1513": 3000}
    # Payment, payout and credit: no revenue or moms left, the refund owed to the customer on 1510 and what
    # Skatteverket paid owed back on 1513.
    payout = recognition_of(invoice(), 3000)["lines"]
    bank = {"account_number": "1930", "debit_amount": 3000, "credit_amount": 0}
    assert net_by_account([*cash(invoice()), bank, *payout, *lines]) == {"1930": -22250, "3001": 0, "2611": 0, "1510": 19250, "1513": 3000}
    # The old rule reversed the whole share: the refused 750 kr, 600 revenue and 150 moms, too much.
    whole = net_by_account([*cash(invoice()), *payout, *credit_note_lines()])
    assert whole["2611"] == -150
    assert whole["3001"] == -600
