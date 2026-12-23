"""Skatteverket's share of a ROT/RUT invoice (port of src/lib/bookkeeping/skatteverket-share.ts): one definition of what
is still open on 1513.

Under fakturamodellen the deduction is a fordran on Skatteverket carried on 1513, never on the customer. Once the buyer
has paid their share the invoice is 'paid', but the claim stays on 1513 until the payout voucher of its begäran clears it
(rot_rut_payout_requests.settlement_journal_entry_id), which writes nothing to the invoice. The kundreskontra and its
1510 + 1513 reconciliation read the open share from here, so a paid invoice awaiting Skatteverket is still listed and a
settled one is not.

What a payout cleared on one invoice: a begäran settled in full ('paid') cleared the whole deduction not reclaimed, öre
included; a partly paid one cleared the item's decided_amount and leaves the refused rest on 1513 until a
rot_rut_reclaim moves it onto the customer (deduction_reclaimed_total).

An invoice is its row: {deduction_total, deduction_reclaimed_total}, positive magnitudes or None. A settled item is
{request_status, decided_amount}, and settlement_entry_date where its voucher's date counts. The arithmetic is the TS's,
in doubles.
"""

import math
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any

from api.common.js_json import js_to_number
from api.money import Number, round_ore, round_ore_double, to_double

_ZERO = Decimal(0)


def _number(value: Any) -> float:
  """JS Number() of a numeric column: null is 0."""
  if value is None:
    return 0.0
  return js_to_number(value) if isinstance(value, str) else to_double(value)


def _number_or_zero(value: Any) -> float:
  """`Number(value) || 0`: NaN is 0 too."""
  number = _number(value)
  return 0.0 if math.isnan(number) else number


def _has_deduction(invoice: Mapping[str, Any]) -> bool:
  # `> 0` also catches NaN.
  return _number(invoice.get("deduction_total")) > 0


def _claim_before_payouts(invoice: Mapping[str, Any]) -> float:
  """The claim on Skatteverket before any payout: the deduction not reclaimed."""
  if not _has_deduction(invoice):
    return 0.0
  return max(0.0, round_ore_double(_number(invoice.get("deduction_total")) - _number_or_zero(invoice.get("deduction_reclaimed_total"))))


def skatteverket_settled(invoice: Mapping[str, Any], items: Iterable[Mapping[str, Any]]) -> Decimal:
  """skatteverketSettled: the part of the invoice's deduction Skatteverket has paid out, from the items of its settled
  begäran. Never more than the claim: a re-request after a partial payout is settled 'paid' for the rest only."""
  claim = _claim_before_payouts(invoice)
  settled = 0.0
  for item in items:
    settled += claim if item["request_status"] == "paid" else _number_or_zero(item.get("decided_amount"))
  return round_ore(min(claim, round_ore_double(settled)))


def open_skatteverket_share(invoice: Mapping[str, Any], settled: Number) -> Decimal:
  """openSkatteverketShare: what Skatteverket still owes on the invoice after `settled` was paid out."""
  return max(_ZERO, round_ore(_claim_before_payouts(invoice) - to_double(settled)))


def outstanding_less_payouts(outstanding: Number, settled: Number | None) -> Number:
  """outstandingLessPayouts: an invoice's outstanding (total - paid_amount, live or as of a date) less what Skatteverket
  has paid out on it: what the invoice still carries on 1510 and 1513 together. With nothing settled the outstanding is
  returned untouched."""
  if not settled:
    return outstanding
  return round_ore(to_double(outstanding) - to_double(settled))


def live_receivable_outstanding(invoice: Mapping[str, Any], outstanding: Number, settled: Number | None) -> Number:
  """liveReceivableOutstanding: the live reskontra rule. A paid invoice with a deduction owes nothing more from the
  customer: what it still carries is Skatteverket's open share, whatever paid_amount says. Every other invoice is its
  outstanding less the payouts."""
  if invoice.get("status") == "paid" and _has_deduction(invoice):
    return open_skatteverket_share(invoice, 0 if settled is None else settled)
  return outstanding_less_payouts(outstanding, settled)


def skatteverket_settled_by_invoice(invoices: Iterable[Mapping[str, Any]], as_of_date: str | None = None) -> dict[str, Decimal]:
  """skatteverketSettledByInvoice: what Skatteverket has paid out per invoice id, from the begäran items each invoice
  carries (`payout_items`, as get_ar_ledger_invoices attaches them). Invoices without a deduction are ignored. With an
  `as_of_date` only the payouts whose voucher is dated on or before it count."""
  settled: dict[str, Decimal] = {}
  for invoice in invoices:
    if not _has_deduction(invoice):
      continue
    items = [
      item
      for item in invoice.get("payout_items") or ()
      if not as_of_date or (item.get("settlement_entry_date") and str(item["settlement_entry_date"]) <= as_of_date)
    ]
    if items:
      settled[invoice["id"]] = skatteverket_settled(invoice, items)
  return settled
