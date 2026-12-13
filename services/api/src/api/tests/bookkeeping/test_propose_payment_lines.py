"""lib/bookkeeping/__tests__/propose-payment-lines.test.ts: the payment dialog's proposed rows (subject ported early by
bookkeeping.api.06) for both accounting methods, öresavrundning, partials, dimensions, FX and ROT/RUT. invoicing's and
ledger's owner stubs the line builders call are faked with their TS bodies while they are PortStubs."""

from typing import Any

import pytest
from api.bookkeeping.invoice_lines import InvoiceFxRateMissingError
from api.bookkeeping.propose_payment_lines import propose_payment_lines
from api.money import js_math_round
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs
from api.tests.port_manifest import behind_pin

PROPOSAL_HEAD = behind_pin("files", "src/lib/bookkeeping/propose-payment-lines.ts", "1510 is cleared at what it carries (carried_sek)")
CASH_ROT_HEAD = behind_pin("files", "src/lib/bookkeeping/propose-payment-lines.ts", "the cash proposal defers the ROT/RUT share to the payout")
CASH_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-lines.ts", "buildInvoiceCashLines takes { deferDeductionShare }")


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)


def make_item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "description": "Konsulttjänst",
    "quantity": 1,
    "unit": "st",
    "unit_price": 10000,
    "line_total": 10000,
    "vat_rate": 25,
    "vat_amount": 2500,
    "sort_order": 0,
    "created_at": "2025-01-01",
    **overrides,
  }


def make_invoice_input(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "invoice_number": "2025-001",
    "total": 12500,
    "total_sek": None,
    "subtotal": 10000,
    "subtotal_sek": None,
    "vat_amount": 2500,
    "vat_amount_sek": None,
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "items": [make_item()],
    **overrides,
  }


EUR = {"total": 1000, "total_sek": 10000, "currency": "EUR", "exchange_rate": 10}


def propose(invoice: dict[str, Any], method: str, entity_type: str = "enskild_firma", **extra: Any) -> list[dict[str, Any]]:
  return propose_payment_lines({"invoice": invoice, "accountingMethod": method, "entityType": entity_type, "paymentAccount": "1930", **extra})


def matches(line: dict[str, Any], **expected: Any) -> bool:
  """toMatchObject."""
  return all(line.get(k) == v for k, v in expected.items())


def find(lines: list[dict[str, Any]], account: str) -> dict[str, Any]:
  return next(line for line in lines if line["account_number"] == account)


def parse_float(value: str) -> float:
  try:
    return float(value)
  except ValueError:
    return 0.0


def totals(lines: list[dict[str, Any]]) -> tuple[float, float]:
  debit = credit = 0.0
  for line in lines:
    debit += parse_float(line["debit_amount"])
    credit += parse_float(line["credit_amount"])
  return debit, credit


def assert_balanced(lines: list[dict[str, Any]]) -> None:
  debit, credit = totals(lines)
  assert js_math_round(debit * 100) == js_math_round(credit * 100)


# ── accrual method ─────────────────────────────────────────────────────────────────────────────────────────────


def test_accrual_sek_invoice_two_lines() -> None:
  lines = propose(make_invoice_input(), "accrual")
  assert lines == [
    {"account_number": "1930", "debit_amount": "12500", "credit_amount": "", "line_description": "Betalning faktura 2025-001"},
    {"account_number": "1510", "debit_amount": "", "credit_amount": "12500", "line_description": "Betalning faktura 2025-001"},
  ]


def test_accrual_custom_bank_account_1920() -> None:
  lines = propose(make_invoice_input(), "accrual", paymentAccount="1920")
  assert [line["account_number"] for line in lines] == ["1920", "1510"]


def test_accrual_foreign_currency_with_exchange_rate_gain() -> None:
  lines = propose(make_invoice_input(**EUR), "accrual", exchangeRateDifference=500)
  assert len(lines) == 3
  # Bank: actual received = 10000 + 500 = 10500; the receivable clears at the booked amount; the gain on 3960.
  assert matches(lines[0], account_number="1930", debit_amount="10500")
  assert matches(lines[1], account_number="1510", credit_amount="10000")
  assert matches(lines[2], account_number="3960", credit_amount="500")


def test_accrual_foreign_currency_with_exchange_rate_loss() -> None:
  lines = propose(make_invoice_input(**EUR), "accrual", exchangeRateDifference=-300)
  assert len(lines) == 3
  assert lines[0]["debit_amount"] == "9700"
  assert matches(lines[2], account_number="7960", debit_amount="300")


# ── cash method ────────────────────────────────────────────────────────────────────────────────────────────────


def test_cash_single_vat_rate() -> None:
  lines = propose(make_invoice_input(), "cash")
  # The texts are buildInvoiceCashLines', as createInvoiceCashEntry books them.
  assert lines == [
    {"account_number": "1930", "debit_amount": "12500", "credit_amount": "", "line_description": "Kontantbetalning kundfaktura 2025-001"},
    {"account_number": "3001", "debit_amount": "", "credit_amount": "10000", "line_description": "Försäljning faktura 2025-001"},
    {"account_number": "2611", "debit_amount": "", "credit_amount": "2500", "line_description": "Utgående moms 25% faktura 2025-001"},
  ]


def test_cash_mixed_vat_rates_multiple_credit_lines() -> None:
  items = [
    make_item(id="i1", vat_rate=25, line_total=8000, vat_amount=2000, unit_price=8000),
    make_item(id="i2", vat_rate=12, line_total=2000, vat_amount=240, unit_price=2000),
  ]
  lines = propose(make_invoice_input(total=12240, subtotal=10000, vat_amount=2240, items=items), "cash")
  assert len(lines) == 5
  assert lines[0]["account_number"] == "1930"
  accounts = [line["account_number"] for line in lines[1:]]
  for account in ("3001", "2611", "3002", "2621"):
    assert account in accounts


def test_cash_defaults_payment_account_to_1930() -> None:
  assert propose(make_invoice_input(), "cash")[0]["account_number"] == "1930"


def test_cash_uses_custom_payment_account() -> None:
  assert propose(make_invoice_input(), "cash", paymentAccount="1910")[0]["account_number"] == "1910"


# ── öresavrundning (3740) ──────────────────────────────────────────────────────────────────────────────────────

ROUNDS_UP = {"total": 1234.75, "subtotal": 987.8, "vat_amount": 246.95, "items": [make_item(line_total=987.8, vat_amount=246.95, unit_price=987.8)]}


def test_ore_accrual_rounded_up_total() -> None:
  lines = propose(make_invoice_input(**ROUNDS_UP), "accrual", companyOreRounding=True)
  assert len(lines) == 3
  assert matches(lines[0], account_number="1930", debit_amount="1235")
  assert matches(lines[1], account_number="1510", credit_amount="1234.75")
  assert lines[2] == {"account_number": "3740", "debit_amount": "", "credit_amount": "0.25", "line_description": "Öresavrundning"}


def test_ore_accrual_rounded_down_total() -> None:
  lines = propose(make_invoice_input(total=1234.25), "accrual", companyOreRounding=True)
  assert len(lines) == 3
  assert matches(lines[0], account_number="1930", debit_amount="1234")
  assert matches(lines[1], account_number="1510", credit_amount="1234.25")
  assert matches(lines[2], account_number="3740", debit_amount="0.25", credit_amount="")


def test_ore_cash_bank_leg_is_the_rounded_amount_and_3740_balances() -> None:
  lines = propose(make_invoice_input(**ROUNDS_UP), "cash", companyOreRounding=True)
  assert matches(lines[0], account_number="1930", debit_amount="1235")
  assert matches(lines[-1], account_number="3740", credit_amount="0.25")
  debit, credit = totals(lines)
  assert js_math_round((debit - credit) * 100) == 0


def test_ore_company_setting_off_and_no_invoice_override() -> None:
  lines = propose(make_invoice_input(total=1234.75), "accrual", companyOreRounding=False)
  assert len(lines) == 2
  assert lines[0]["debit_amount"] == "1234.75"


def test_ore_per_invoice_override_wins_over_the_company_setting() -> None:
  lines = propose({**make_invoice_input(total=1234.75), "ore_rounding": True}, "accrual", companyOreRounding=False)
  assert len(lines) == 3
  assert lines[2]["account_number"] == "3740"


def test_ore_whole_krona_total_no_3740_line() -> None:
  assert len(propose(make_invoice_input(total=12500), "accrual", companyOreRounding=True)) == 2


def test_ore_non_sek_invoice_never_rounds() -> None:
  lines = propose(make_invoice_input(total=1000.4, total_sek=10004, currency="EUR", exchange_rate=10), "accrual", companyOreRounding=True)
  assert all(line["account_number"] != "3740" for line in lines)


# ── remaining-aware partials (#1717) ───────────────────────────────────────────────────────────────────────────


def test_partial_sub_krona_remaining_bankless_ore_write_off() -> None:
  lines = propose({**make_invoice_input(total=12500.4), "paid_amount": 12500, "remaining_amount": 0.4}, "accrual")
  assert lines == [
    {"account_number": "3740", "debit_amount": "0.4", "credit_amount": "", "line_description": "Öresavrundning"},
    {"account_number": "1510", "debit_amount": "", "credit_amount": "0.4", "line_description": "Betalning faktura 2025-001"},
  ]


def test_partial_remaining_of_a_krona_or_more_clears_the_remaining() -> None:
  lines = propose({**make_invoice_input(total=12500), "paid_amount": 5000, "remaining_amount": 7500}, "accrual", paymentAccount="1920")
  assert len(lines) == 2
  assert matches(lines[0], account_number="1920", debit_amount="7500")
  assert matches(lines[1], account_number="1510", credit_amount="7500")


def test_partial_derives_remaining_from_paid_amount_when_remaining_amount_is_absent() -> None:
  lines = propose({**make_invoice_input(total=12500.4), "paid_amount": 12500}, "accrual")
  assert matches(lines[0], account_number="3740", debit_amount="0.4")
  assert matches(lines[1], account_number="1510", credit_amount="0.4")


def test_partial_fully_unpaid_invoice_keeps_the_fresh_proposal_byte_identical() -> None:
  fresh = propose(make_invoice_input(total=1234.75), "accrual", companyOreRounding=True)
  with_zero_paid = propose({**make_invoice_input(total=1234.75), "paid_amount": 0, "remaining_amount": 1234.75}, "accrual", companyOreRounding=True)
  assert with_zero_paid == fresh
  assert with_zero_paid[2]["account_number"] == "3740"


def test_partial_cash_method_keeps_the_legacy_full_invoice_proposal() -> None:
  lines = propose({**make_invoice_input(), "paid_amount": 5000, "remaining_amount": 7500}, "cash")
  assert matches(lines[0], account_number="1930", debit_amount="12500")


CARRIED_EUR = {"currency": "EUR", "exchange_rate": 11.123, "total": 176.7, "total_sek": 1965.43, "carried_sek": 1965.44}


@PROPOSAL_HEAD
def test_partial_a_foreign_invoice_proposes_what_1510_carries_so_the_ore_the_rate_misses_is_not_stranded() -> None:
  lines = propose(make_invoice_input(**CARRIED_EUR), "accrual", "aktiebolag")
  assert find(lines, "1510")["credit_amount"] == "1965.44"
  assert find(lines, "1930")["debit_amount"] == "1965.44"


@PROPOSAL_HEAD
def test_partial_a_stated_difference_keeps_the_bank_at_what_arrived_the_ledger_gap_lands_on_3960_7960() -> None:
  lines = propose(make_invoice_input(**CARRIED_EUR), "accrual", "aktiebolag", exchangeRateDifference=13.61)
  assert find(lines, "1930")["debit_amount"] == "1979.04"
  assert find(lines, "1510")["credit_amount"] == "1965.44"
  assert find(lines, "3960")["credit_amount"] == "13.6"


@PROPOSAL_HEAD
def test_partial_adds_no_zero_line_when_the_stated_difference_closes_the_ledger_gap() -> None:
  lines = propose(make_invoice_input(**CARRIED_EUR), "accrual", "aktiebolag", exchangeRateDifference=0.01)
  assert [line["account_number"] for line in lines] == ["1930", "1510"]


def test_partial_foreign_currency_keeps_the_legacy_proposal() -> None:
  lines = propose({**make_invoice_input(**EUR), "paid_amount": 500, "remaining_amount": 500}, "accrual")
  assert matches(lines[0], account_number="1930", debit_amount="10000")
  assert all(line["account_number"] != "3740" for line in lines)


def test_partial_rot_rut_invoice_keeps_the_deduction_aware_proposal() -> None:
  lines = propose({**make_invoice_input(), "deduction_total": 3750, "paid_amount": 8750, "remaining_amount": 3750}, "accrual", "aktiebolag")
  assert matches(lines[0], account_number="1930", debit_amount="8750")
  assert matches(lines[1], account_number="1510", credit_amount="8750")


def test_partial_write_off_lines_carry_the_invoice_default_dimensions() -> None:
  bag = {"6": "P001"}
  lines = propose({**make_invoice_input(total=1000.25), "paid_amount": 1000, "remaining_amount": 0.25, "default_dimensions": bag}, "accrual")
  assert len(lines) == 2
  for line in lines:
    assert line["dimensions"] == bag
    assert line["dimensions"] is not bag


# ── dimensions propagation (PR7) ───────────────────────────────────────────────────────────────────────────────

BAG = {"1": "KS01", "6": "P001"}


def test_dimensions_accrual_every_line_carries_a_copy_of_the_bag() -> None:
  bag = dict(BAG)
  lines = propose({**make_invoice_input(), "default_dimensions": bag}, "accrual")
  assert len(lines) == 2
  for line in lines:
    assert line["dimensions"] == bag
    assert line["dimensions"] is not bag
  assert lines[0]["dimensions"] is not lines[1]["dimensions"]


def test_dimensions_accrual_with_fx_difference_the_3960_line_carries_the_bag() -> None:
  lines = propose({**make_invoice_input(**EUR), "default_dimensions": BAG}, "accrual", exchangeRateDifference=500)
  assert len(lines) == 3
  assert lines[2]["account_number"] == "3960"
  for line in lines:
    assert line["dimensions"] == BAG


def test_dimensions_cash_payment_revenue_and_vat_lines_all_carry_the_bag() -> None:
  lines = propose({**make_invoice_input(), "default_dimensions": BAG}, "cash")
  assert [line["account_number"] for line in lines] == ["1930", "3001", "2611"]
  for line in lines:
    assert line["dimensions"] == BAG


def test_dimensions_absent_or_empty_bag_no_dimensions_key() -> None:
  for line in propose(make_invoice_input(), "accrual"):
    assert "dimensions" not in line
  for line in propose({**make_invoice_input(), "default_dimensions": {}}, "cash"):
    assert "dimensions" not in line


# ── foreign currency without an exchange rate ──────────────────────────────────────────────────────────────────


def test_fx_cash_method_refuses_with_invoice_fx_rate_missing() -> None:
  with pytest.raises(InvoiceFxRateMissingError) as raised:
    propose(make_invoice_input(currency="EUR", exchange_rate=None), "cash")
  assert raised.value.code == "INVOICE_FX_RATE_MISSING"
  assert raised.value.currency == "EUR"


def test_fx_cash_method_refuses_a_zero_rate_the_same_way() -> None:
  with pytest.raises(InvoiceFxRateMissingError) as raised:
    propose(make_invoice_input(currency="EUR", exchange_rate=0), "cash")
  assert raised.value.code == "INVOICE_FX_RATE_MISSING"


def test_fx_cash_method_with_a_rate_proposes_converted_balanced_lines() -> None:
  lines = propose(
    make_invoice_input(
      currency="EUR",
      exchange_rate=11.5,
      subtotal=1000,
      vat_amount=250,
      total=1250,
      items=[make_item(line_total=1000, unit_price=1000, vat_rate=25, vat_amount=250)],
    ),
    "cash",
  )
  assert find(lines, "3001")["credit_amount"] == "11500"
  assert find(lines, "2611")["credit_amount"] == "2875"
  assert find(lines, "1930")["debit_amount"] == "14375"
  assert_balanced(lines)


def test_fx_sek_cash_method_without_a_rate_is_unaffected() -> None:
  lines = propose(make_invoice_input(currency="SEK", exchange_rate=None), "cash")
  assert find(lines, "1930")["debit_amount"] == "12500"
  assert_balanced(lines)


def test_fx_cash_method_still_proposes_from_invoice_level_sek_when_there_are_no_items() -> None:
  lines = propose(
    make_invoice_input(
      currency="EUR", exchange_rate=None, items=[], subtotal=1000, subtotal_sek=11500, vat_amount=250, vat_amount_sek=2875, total=1250, total_sek=14375
    ),
    "cash",
  )
  assert find(lines, "3001")["credit_amount"] == "11500"
  assert find(lines, "2611")["credit_amount"] == "2875"
  assert find(lines, "1930")["debit_amount"] == "14375"


# ── ROT/RUT-avdrag (fakturamodellen) ───────────────────────────────────────────────────────────────────────────


def rot_invoice(**overrides: Any) -> dict[str, Any]:
  # 10 000 labour + 25 % = 12 500; ROT 30 % = 3 750. The customer pays 8 750; 3 750 is a receivable on 1513.
  return {**make_invoice_input(**overrides), "deduction_total": 3750}


def test_rot_accrual_bank_and_1510_legs_carry_the_customer_share() -> None:
  lines = propose(rot_invoice(), "accrual", "aktiebolag")
  assert len(lines) == 2
  assert matches(lines[0], account_number="1930", debit_amount="8750")
  assert matches(lines[1], account_number="1510", credit_amount="8750")


def test_rot_accrual_with_ore_rounding_bank_leg_is_the_rounded_att_betala() -> None:
  lines = propose(rot_invoice(total=12500.4), "accrual", "aktiebolag", companyOreRounding=True)
  # Att betala: round(12 500,40) - 3 750 = 8 750; 1510 clears 8 750,40; the 0,40 lands on 3740.
  assert find(lines, "1930")["debit_amount"] == "8750"
  assert find(lines, "1510")["credit_amount"] == "8750.4"
  assert find(lines, "3740")["debit_amount"] == "0.4"


@CASH_LINES_HEAD
@CASH_ROT_HEAD
def test_rot_cash_method_bank_gets_the_customer_share_revenue_and_moms_on_the_customers_share_only() -> None:
  # Bokslutsmetoden's first step (ML 2023:200 7 kap. 16 §; Skatteverket, "Så fungerar rotavdraget"): the 3 750 kr
  # avdrag (3 000 + 750 moms) is booked when Skatteverket pays, so no 1513 leg here.
  lines = propose({**rot_invoice(), "items": [make_item(deduction_type="rot")]}, "cash", "aktiebolag")
  assert find(lines, "1930")["debit_amount"] == "8750"
  assert not any(line["account_number"] == "1513" for line in lines)
  assert find(lines, "3001")["credit_amount"] == "7000"
  assert find(lines, "2611")["credit_amount"] == "1750"
  debit, credit = totals(lines)
  assert js_math_round((debit - credit) * 100) == 0


def test_rot_foreign_invoice_with_a_deduction_and_no_booking_rate_refuses() -> None:
  with pytest.raises(Exception):  # noqa: B017 - the TS asserts only that it throws
    propose({**make_invoice_input(currency="EUR", total_sek=137500, exchange_rate=None), "deduction_total": 375}, "accrual", "aktiebolag")


def test_rot_no_deduction_unchanged_full_total_proposal() -> None:
  lines = propose({**make_invoice_input(), "deduction_total": 0}, "accrual", "aktiebolag")
  assert matches(lines[0], account_number="1930", debit_amount="12500")


# ── ROT/RUT invoice reopened by a reclaim (rot_rut_reclaim) ────────────────────────────────────────────────────


def test_reclaim_proposes_the_reopened_remaining_as_a_plain_1510_clearing() -> None:
  # 25 000 invoice, 7 500 deduction, customer paid 17 500, Skatteverket refused 2 500 and the reclaim moved it to 1510.
  lines = propose(
    {**make_invoice_input(total=25000), "deduction_total": 7500, "deduction_reclaimed_total": 2500, "paid_amount": 17500, "remaining_amount": 2500}, "accrual"
  )
  assert len(lines) == 2
  assert matches(lines[0], account_number="1930", debit_amount="2500")
  assert matches(lines[1], account_number="1510", credit_amount="2500")


def test_reclaim_leaves_a_rot_rut_invoice_without_a_reclaim_on_the_legacy_customer_share_proposal() -> None:
  lines = propose({**make_invoice_input(total=25000), "deduction_total": 7500, "paid_amount": 0, "remaining_amount": 17500}, "accrual")
  assert matches(lines[0], account_number="1930", debit_amount="17500")
  assert matches(lines[1], account_number="1510", credit_amount="17500")


# ── öresavrundning the issue verifikat already booked (crm#1553) ─────────────────────────────────────────────────


def rows(lines: list[dict[str, Any]]) -> list[list[str]]:
  return [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in lines]


@PROPOSAL_HEAD
def test_issue_ore_proposes_the_rounded_payment_against_what_1510_carries_with_no_3740() -> None:
  lines = propose({**make_invoice_input(total=17176.25), "ore_rounding": True, "carried_sek": 17176}, "accrual", "aktiebolag", companyOreRounding=True)
  assert rows(lines) == [["1930", "17176", ""], ["1510", "", "17176"]]


@PROPOSAL_HEAD
def test_issue_ore_rounded_up_at_issue_the_same_3064_both_legs() -> None:
  lines = propose({**make_invoice_input(total=3063.75), "ore_rounding": True, "carried_sek": 3064}, "accrual", "aktiebolag", companyOreRounding=True)
  assert rows(lines) == [["1930", "3064", ""], ["1510", "", "3064"]]


@PROPOSAL_HEAD
def test_issue_ore_rounding_off_for_the_invoice_the_exact_total_arrives_and_3740_gives_the_issue_ore_back() -> None:
  lines = propose({**make_invoice_input(total=17176.25), "ore_rounding": False, "carried_sek": 17176}, "accrual", "aktiebolag")
  assert rows(lines) == [["1930", "17176.25", ""], ["1510", "", "17176"], ["3740", "", "0.25"]]


@PROPOSAL_HEAD
def test_issue_ore_the_rest_of_a_part_paid_invoice_1510_what_it_carries_the_bank_the_remaining_3740_the_difference() -> None:
  lines = propose({**make_invoice_input(total=17176.25), "paid_amount": 5000, "remaining_amount": 12176.25, "carried_sek": 12176}, "accrual", "aktiebolag")
  assert rows(lines) == [["1930", "12176.25", ""], ["1510", "", "12176"], ["3740", "", "0.25"]]
