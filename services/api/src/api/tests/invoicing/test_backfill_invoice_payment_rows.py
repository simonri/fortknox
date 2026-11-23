"""Port of src/lib/invoices/__tests__/backfill-invoice-payment-rows.test.ts (10 cases): the #2019 backfill planner."""

from decimal import Decimal as D
from typing import Any

from api.invoices.backfill_invoice_payment_rows import BACKFILL_NOTES_TAG, plan_invoice_payment_backfill, settlement_sek_from_lines


def invoice(**over: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "company_id": "co-1",
    "user_id": "user-1",
    "invoice_number": "001",
    "status": "paid",
    "document_type": "invoice",
    "currency": "SEK",
    "exchange_rate": None,
    "paid_amount": 12500,
    "paid_at": "2026-08-28T12:00:00+00:00",
    **over,
  }


def voucher(**over: Any) -> dict[str, Any]:
  return {
    "id": "je-1",
    "source_id": "inv-1",
    "source_type": "invoice_cash_payment",
    "status": "posted",
    "entry_date": "2026-08-28",
    "settlement_sek": 12500,
    **over,
  }


NONE = {"count": 0, "sum": 0}


def matches(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
  """toMatchObject, one level of nesting."""
  for key, value in expected.items():
    if isinstance(value, dict):
      if not matches(actual.get(key) or {}, value):
        return False
    elif actual.get(key, object()) != value:
      return False
  return True


def test_plans_one_tagged_row_from_the_single_posted_payment_voucher() -> None:
  plan = plan_invoice_payment_backfill(invoice(), [voucher()], NONE)
  notes = plan["row"].pop("notes")
  assert BACKFILL_NOTES_TAG in notes
  assert plan == {
    "kind": "insert",
    "row": {
      "user_id": "user-1",
      "company_id": "co-1",
      "invoice_id": "inv-1",
      "payment_date": "2026-08-28",
      "amount": 12500,
      "currency": "SEK",
      "exchange_rate": None,
      "journal_entry_id": "je-1",
      "transaction_id": None,
    },
  }
  assert notes == "backfill:#2019 Markera som betald utan betalningsrad; verifikat je-1"


def test_takes_the_payment_date_from_the_voucher_never_from_paid_at() -> None:
  partial = plan_invoice_payment_backfill(
    invoice(status="partially_paid", paid_amount=5000, paid_at=None),
    [voucher(source_type="invoice_paid", entry_date="2026-08-20", settlement_sek=5000)],
    NONE,
  )
  assert matches(partial, {"kind": "insert", "row": {"payment_date": "2026-08-20", "amount": 5000}})

  # Pre-#1332 paid_at was the wall-clock registration time: a December payment booked in January stays in December.
  registered_later = plan_invoice_payment_backfill(invoice(paid_at="2026-01-08T09:12:44Z"), [voucher(entry_date="2025-12-30")], NONE)
  assert matches(registered_later, {"kind": "insert", "row": {"payment_date": "2025-12-30"}})


def test_keeps_the_invoice_currency_and_rate_on_the_row() -> None:
  plan = plan_invoice_payment_backfill(
    invoice(currency="EUR", exchange_rate=11.5, paid_amount=1000), [voucher(source_type="invoice_paid", settlement_sek=11500)], NONE
  )
  assert matches(plan, {"kind": "insert", "row": {"currency": "EUR", "exchange_rate": 11.5, "amount": 1000}})


def test_skips_invoices_that_already_have_a_sub_ledger_row() -> None:
  assert plan_invoice_payment_backfill(invoice(), [voucher()], {"count": 1, "sum": 12500}) == {"kind": "skip", "reason": "has_rows"}


def test_reports_rows_that_sum_to_less_than_paid_amount_instead_of_patching_the_difference() -> None:
  # Manual partial 4 000 (no row) followed by a bank-matched 6 000 (row).
  assert plan_invoice_payment_backfill(invoice(paid_amount=10000), [voucher(), voucher(id="je-bank")], {"count": 1, "sum": 6000}) == {
    "kind": "skip",
    "reason": "rows_short",
  }
  # Öre noise is not a shortfall.
  assert plan_invoice_payment_backfill(invoice(paid_amount=10000), [voucher()], {"count": 1, "sum": 9999.996}) == {"kind": "skip", "reason": "has_rows"}


def test_skips_non_invoices_unpaid_invoices_and_zero_paid_amounts() -> None:
  assert matches(plan_invoice_payment_backfill(invoice(document_type="proforma"), [voucher()], NONE), {"kind": "skip", "reason": "not_invoice"})
  assert matches(plan_invoice_payment_backfill(invoice(status="sent"), [voucher()], NONE), {"kind": "skip", "reason": "not_paid"})
  assert matches(plan_invoice_payment_backfill(invoice(paid_amount=0), [voucher()], NONE), {"kind": "skip", "reason": "no_paid_amount"})


def test_refuses_a_row_whose_amount_the_voucher_never_booked() -> None:
  # Header says 12 500 paid, the clearing entry credited 1510 with 12 000.
  assert plan_invoice_payment_backfill(invoice(), [voucher(settlement_sek=12000)], NONE) == {
    "kind": "skip",
    "reason": "voucher_amount_mismatch",
    "voucherIds": ["je-1"],
  }
  # Öre absorption on 3740 (voucher 12 500.40 vs paid 12 500) is inside the band.
  assert matches(plan_invoice_payment_backfill(invoice(), [voucher(settlement_sek=12500.4)], NONE), {"kind": "insert"})
  # Foreign currency: SEK leg checked through the invoice rate within 1 %.
  assert plan_invoice_payment_backfill(invoice(currency="EUR", exchange_rate=11.5, paid_amount=1000), [voucher(settlement_sek=11000)], NONE) == {
    "kind": "skip",
    "reason": "voucher_amount_mismatch",
    "voucherIds": ["je-1"],
  }
  # No rate and no readable settlement leg cannot be verified.
  assert plan_invoice_payment_backfill(invoice(currency="EUR", exchange_rate=None, paid_amount=1000), [voucher(settlement_sek=11500)], NONE) == {
    "kind": "skip",
    "reason": "voucher_amount_unverifiable",
    "voucherIds": ["je-1"],
  }
  assert plan_invoice_payment_backfill(invoice(), [voucher(settlement_sek=None)], NONE) == {
    "kind": "skip",
    "reason": "voucher_amount_unverifiable",
    "voucherIds": ["je-1"],
  }


def test_reads_the_applied_amount_from_the_1510_credit_else_from_the_settlement_debit() -> None:
  assert (
    settlement_sek_from_lines(
      [
        {"account_number": "1930", "debit_amount": 12500.4, "credit_amount": 0},
        {"account_number": "1510", "debit_amount": 0, "credit_amount": 12500},
        {"account_number": "3740", "debit_amount": 0, "credit_amount": 0.4},
      ]
    )
    == 12500
  )
  # Kontantmetoden ROT: the 1513 leg is Skatteverket's share, not customer money.
  assert (
    settlement_sek_from_lines(
      [
        {"account_number": "1930", "debit_amount": 17500, "credit_amount": 0},
        {"account_number": "1513", "debit_amount": 7500, "credit_amount": 0},
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 20000},
        {"account_number": "2611", "debit_amount": 0, "credit_amount": 5000},
      ]
    )
    == 17500
  )
  assert settlement_sek_from_lines(
    [{"account_number": "1686", "debit_amount": 1250, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 1250}]
  ) == D(1250)
  assert settlement_sek_from_lines([]) is None


def test_reports_a_row_that_would_land_in_a_closed_or_locked_period_instead_of_writing_it() -> None:
  def closed_before_2026(date: str) -> bool:
    return date < "2026-01-01"

  assert plan_invoice_payment_backfill(invoice(), [voucher(entry_date="2025-12-30")], NONE, {"isPeriodClosed": closed_before_2026}) == {
    "kind": "skip",
    "reason": "period_closed",
    "voucherIds": ["je-1"],
  }
  assert matches(
    plan_invoice_payment_backfill(invoice(), [voucher()], NONE, {"isPeriodClosed": closed_before_2026}),
    {"kind": "insert", "row": {"payment_date": "2026-08-28"}},
  )


def test_never_guesses_the_voucher_zero_or_several_posted_payment_vouchers_are_skipped() -> None:
  assert plan_invoice_payment_backfill(invoice(), [], NONE) == {"kind": "skip", "reason": "no_payment_voucher"}
  # A reversed voucher, a registration entry and a voucher of another invoice are not payment vouchers of this one.
  assert plan_invoice_payment_backfill(
    invoice(),
    [voucher(status="reversed"), voucher(id="je-reg", source_type="invoice_created"), voucher(id="je-other", source_id="inv-2")],
    NONE,
  ) == {"kind": "skip", "reason": "no_payment_voucher"}
  assert plan_invoice_payment_backfill(invoice(), [voucher(), voucher(id="je-2")], NONE) == {
    "kind": "skip",
    "reason": "multiple_payment_vouchers",
    "voucherIds": ["je-1", "je-2"],
  }
