"""src/lib/invoices/backfill-invoice-payment-rows.ts (invoicing.api.03): the planner for the #2019 backfill of paid or
partially paid customer invoices settled through "Markera som betald" (or the Stripe sync) before settleInvoicePayment
wrote the AR sub-ledger row. Pure: the caller owns the reads and writes.

Deterministic on purpose (never guess). A row is planned only when the invoice has exactly ONE posted payment voucher,
so the journal link is unambiguous. Everything else is reported and skipped: zero vouchers (imported or migrated
invoices never booked here), several vouchers (partials whose split cannot be reconstructed from the header), or a row
already present (bank-matched, link-to-voucher, or an earlier run).

The math runs in the TS's doubles; amounts come back as Decimals.
"""

import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from api.money import from_double, round_ore_double, to_double

BACKFILL_NOTES_TAG = "backfill:#2019"
"""Tag written to invoice_payments.notes so one DELETE reverts a whole run."""

PAYMENT_VOUCHER_SOURCE_TYPES = ("invoice_paid", "invoice_cash_payment")
"""Source types settleInvoicePayment produces (lib/bookkeeping/invoice-entries.ts)."""


def _d(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


def settlement_sek_from_lines(lines: Sequence[Mapping[str, Any]]) -> Any:
  """settlementSekFromLines: what a voucher applied to the receivable, in SEK: the 1510 credit of a clearing entry
  (faktureringsmetoden), else the debit on the settlement account (19xx / 1686) of a kontantmetoden cash entry; None
  when neither leg exists."""
  credit_1510 = 0.0
  for line in lines:
    if line["account_number"] == "1510":
      credit_1510 = credit_1510 + _d(line.get("credit_amount"))
  if credit_1510 > 0:
    return from_double(round_ore_double(credit_1510))
  settlement_debit = 0.0
  for line in lines:
    if line["account_number"].startswith("19") or line["account_number"] == "1686":
      settlement_debit = settlement_debit + _d(line.get("debit_amount"))
  if settlement_debit > 0:
    return from_double(round_ore_double(settlement_debit))
  return None


_UNDEFINED = object()


def plan_invoice_payment_backfill(
  invoice: Mapping[str, Any],
  vouchers: Sequence[Mapping[str, Any]],
  existing: Mapping[str, Any],
  options: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """planInvoicePaymentBackfill: what to do for one invoice given every voucher whose source_id points at it and the
  invoice_payments rows it already has ({count, sum}). {kind: 'insert', row} or {kind: 'skip', reason, voucherIds?}.

  Rows present but summing to less than paid_amount are `rows_short`: reported for a human, never patched. A voucher
  without `settlement_sek` (the caller did not load lines) is unverifiable, like one whose lines carry no settlement
  leg. `options.isPeriodClosed(date)` reports a row dated into a closed or locked period instead of writing it."""
  is_period_closed: Callable[[str], bool] | None = (options or {}).get("isPeriodClosed")
  paid_amount_raw = _d(invoice.get("paid_amount"))
  if _d(existing.get("count")) > 0:
    short = round_ore_double(paid_amount_raw - _d(existing.get("sum")))
    return {"kind": "skip", "reason": "rows_short"} if short > 0 else {"kind": "skip", "reason": "has_rows"}
  if invoice.get("document_type") and invoice["document_type"] != "invoice":
    return {"kind": "skip", "reason": "not_invoice"}
  if invoice.get("status") not in ("paid", "partially_paid"):
    return {"kind": "skip", "reason": "not_paid"}
  paid_amount = paid_amount_raw
  if not math.isfinite(paid_amount) or paid_amount <= 0:
    return {"kind": "skip", "reason": "no_paid_amount"}

  payment_vouchers = [
    v for v in vouchers if v.get("source_id") == invoice["id"] and v.get("status") == "posted" and v.get("source_type") in PAYMENT_VOUCHER_SOURCE_TYPES
  ]
  if len(payment_vouchers) == 0:
    return {"kind": "skip", "reason": "no_payment_voucher"}
  if len(payment_vouchers) > 1:
    return {"kind": "skip", "reason": "multiple_payment_vouchers", "voucherIds": [v["id"] for v in payment_vouchers]}
  voucher = payment_vouchers[0]

  # The row must agree with what the voucher booked: SEK invoices to the öre band, foreign ones through the invoice
  # rate within 1 %. An unreadable voucher or a rate-less foreign invoice is left to a human.
  settlement_raw = voucher.get("settlement_sek", _UNDEFINED)
  if settlement_raw is _UNDEFINED or settlement_raw is None:
    return {"kind": "skip", "reason": "voucher_amount_unverifiable", "voucherIds": [voucher["id"]]}
  settlement_sek = to_double(settlement_raw)
  currency = invoice.get("currency") if invoice.get("currency") is not None else "SEK"
  if currency == "SEK":
    if abs(settlement_sek - paid_amount) > 0.5:
      return {"kind": "skip", "reason": "voucher_amount_mismatch", "voucherIds": [voucher["id"]]}
  else:
    rate = _d(invoice.get("exchange_rate"))
    if not rate > 0:
      return {"kind": "skip", "reason": "voucher_amount_unverifiable", "voucherIds": [voucher["id"]]}
    if abs(settlement_sek / rate - paid_amount) > paid_amount * 0.01:
      return {"kind": "skip", "reason": "voucher_amount_mismatch", "voucherIds": [voucher["id"]]}

  # The voucher's entry_date is the affärshändelse date (BFL 5 kap 7 §). paid_at is NOT usable: before 2026-08-02
  # (#1332) it was the wall-clock registration time.
  payment_date = voucher["entry_date"]

  if is_period_closed is not None and is_period_closed(payment_date):
    return {"kind": "skip", "reason": "period_closed", "voucherIds": [voucher["id"]]}

  return {
    "kind": "insert",
    "row": {
      "user_id": invoice["user_id"],
      "company_id": invoice["company_id"],
      "invoice_id": invoice["id"],
      "payment_date": payment_date,
      "amount": from_double(round_ore_double(paid_amount)),
      "currency": currency,
      "exchange_rate": invoice.get("exchange_rate"),
      "journal_entry_id": voucher["id"],
      "transaction_id": None,
      "notes": f"{BACKFILL_NOTES_TAG} Markera som betald utan betalningsrad; verifikat {voucher['id']}",
    },
  }
