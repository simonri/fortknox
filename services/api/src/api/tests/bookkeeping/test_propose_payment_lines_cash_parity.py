"""lib/bookkeeping/__tests__/propose-payment-lines-cash-parity.test.ts: the kontantmetoden payment dialog submits its
proposed lines verbatim, so the proposal is the entry createInvoiceCashEntry books (buildInvoiceCashLines)."""

from typing import Any, cast

import pytest
from api.bookkeeping.invoice_lines import build_invoice_cash_lines
from api.bookkeeping.propose_payment_lines import propose_payment_lines
from api.money import to_double
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs
from api.tests.port_manifest import behind_pin

# What a kontantmetod door books at head: buildInvoiceCashLines with overpaymentAccount and { deferDeductionShare }.
CASH_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-lines.ts", "buildInvoiceCashLines takes overpaymentAccount and { deferDeductionShare }")
cash_lines = cast(Any, build_invoice_cash_lines)
PROPOSAL_HEAD = behind_pin("files", "src/lib/bookkeeping/propose-payment-lines.ts", "the cash proposal defers the ROT/RUT share to the payout")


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
    "unit_price": 1000,
    "line_total": 1000,
    "vat_rate": 25,
    "vat_amount": 250,
    "sort_order": 0,
    "created_at": "2026-09-01",
    **overrides,
  }


def invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "invoice_number": "2026-042",
    "total": 1250,
    "total_sek": None,
    "subtotal": 1000,
    "subtotal_sek": None,
    "vat_amount": 250,
    "vat_amount_sek": None,
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "items": [item()],
    **overrides,
  }


def _number(value: Any) -> float:
  if value == "" or value is None:
    return 0.0
  n = to_double(value)
  return n if n == n else 0.0


def signature(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [
    {
      "account": line["account_number"],
      "debit": _number(line["debit_amount"]),
      "credit": _number(line["credit_amount"]),
      "dimensions": line.get("dimensions") or None,
    }
    for line in lines
  ]


def propose(inv: dict[str, Any], **extra: Any) -> list[dict[str, Any]]:
  return propose_payment_lines({"invoice": inv, "accountingMethod": "cash", "entityType": "aktiebolag", "paymentAccount": "1930", **extra})


def booked(inv: dict[str, Any]) -> list[dict[str, Any]]:
  # What a kontantmetod door books (settleInvoicePayment, the bank match).
  return cash_lines(inv, "aktiebolag", None, "1930", None, None, {"deferDeductionShare": True})["lines"]


def accounts(lines: list[dict[str, Any]]) -> list[str]:
  return [line["account_number"] for line in lines]


@CASH_LINES_HEAD
def test_credits_an_item_on_its_own_revenue_account_not_the_vat_rate_default() -> None:
  inv = invoice(items=[item(revenue_account="3041")])
  assert signature(propose(inv)) == signature(booked(inv))
  assert accounts(propose(inv)) == ["1930", "3041", "2611"]


@CASH_LINES_HEAD
def test_a_momsfri_item_on_its_own_account_stays_there() -> None:
  inv = invoice(
    vat_treatment="exempt",
    total=200,
    subtotal=200,
    vat_amount=0,
    items=[item(revenue_account="3221", vat_rate=0, vat_amount=0, unit_price=200, line_total=200)],
  )
  assert signature(propose(inv)) == signature(booked(inv))
  assert accounts(propose(inv)) == ["1930", "3221"]


@CASH_LINES_HEAD
def test_goods_delivered_to_another_eu_country_book_3108() -> None:
  inv = invoice(vat_treatment="reverse_charge", delivery_country="DE", total=1000, vat_amount=0, items=[item(vat_rate=0, vat_amount=0)])
  assert signature(propose(inv)) == signature(booked(inv))
  assert accounts(propose(inv)) == ["1930", "3108"]


@CASH_LINES_HEAD
def test_items_tagged_differently_keep_their_own_revenue_lines_and_bags() -> None:
  inv = invoice(
    total=2500,
    subtotal=2000,
    vat_amount=500,
    default_dimensions={"6": "P1"},
    items=[item(id="a", dimensions={"1": "K1"}), item(id="b", dimensions={"1": "K2"})],
  )
  proposed = propose(inv)
  assert signature(proposed) == signature(booked(inv))
  assert [line.get("dimensions") for line in proposed if line["account_number"] == "3001"] == [{"6": "P1", "1": "K1"}, {"6": "P1", "1": "K2"}]


@CASH_LINES_HEAD
@PROPOSAL_HEAD
def test_rot_bank_gets_the_customer_share_revenue_and_moms_on_that_share_only_no_1513() -> None:
  # 1 000 labour + 25 % = 1 250; ROT 30 % = 375 (300 + 75 moms) waits for the payout.
  inv = invoice(deduction_total=375, items=[item(deduction_type="rot")])
  assert signature(propose(inv)) == signature(booked(inv))
  assert next(line for line in propose(inv) if line["account_number"] == "1930")["debit_amount"] == "875"
  assert not any(line["account_number"] == "1513" for line in propose(inv))


@CASH_LINES_HEAD
def test_ore_rounding_is_the_one_addition() -> None:
  inv = invoice(
    total=1250.4, subtotal=1000.32, vat_amount=250.08, items=[item(revenue_account="3041", unit_price=1000.32, line_total=1000.32, vat_amount=250.08)]
  )
  proposed = propose(inv, companyOreRounding=True)
  bank, *rest = signature(booked(inv))
  assert signature(proposed) == [{**bank, "debit": 1250}, *rest, {"account": "3740", "debit": 0.4, "credit": 0, "dimensions": None}]
