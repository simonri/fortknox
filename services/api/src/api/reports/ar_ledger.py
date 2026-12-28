"""Kundreskontra with aging analysis (port of src/lib/reports/ar-ledger.ts). BFL 5 kap. 4 §, sidoordnad bokföring."""

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.credit_note_state import is_credit_note_document
from api.bookkeeping.skatteverket_share import live_receivable_outstanding, outstanding_less_payouts, skatteverket_settled_by_invoice
from api.common.dates import days_past_due, today_iso_stockholm
from api.currency.currency_utils import resolve_sek_amount
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES
from api.money import js_round2, round_ore
from api.reports.ar_ledger_invoices import fetch_ar_ledger_invoices
from api.reports.credit_note_settlement import credit_note_credit_used, outstanding_with_credit_used
from api.reports.credited_pairs import CreditedPairs, fetch_credited_invoice_ids, net_credited_pairs
from api.reports.invoice_register_coverage import NO_INVOICE_REGISTER_COVERAGE, fetch_invoice_register_coverage
from api.reports.reskontra_payments import outstanding_as_of, payments_as_of_from_facts

_ZERO = Decimal(0)
AGING_BUCKETS = ("current", "days_1_30", "days_31_60", "days_61_90", "days_90_plus")

# Invoice statuses in the live kundreskontra. 'credited' originals are kept so they net against their credit notes; paid
# invoices whose ROT/RUT deduction Skatteverket has yet to pay out join them. get_ar_ledger_invoices spells these out in
# SQL and a pg test holds the two together.
AR_LEDGER_STATUSES: tuple[str, ...] = (*OWED_INVOICE_STATUSES, "credited")


def decimal_of(value: Any) -> Decimal:
  """`Number(value) || 0` of a numeric column."""
  return _ZERO if value is None else Decimal(str(value))


async def customer_receivables(session: AsyncSession, company_id: UUID | str, invoices: list[dict[str, Any]], as_of_date: str | None = None) -> CreditedPairs:
  """Each invoice's open amount in its own currency, with the credit a credit note used (credit_note_settlement) and what
  Skatteverket paid out of a ROT/RUT deduction (skatteverket_share) taken into account, then each credit note set against
  the invoice it credits (credited_pairs). `as_of_date` reconstructs a past day from the payment history. The ledger and
  its customer drill-down read their figures from this one walk."""
  payments = payments_as_of_from_facts(invoices) if as_of_date else None
  credit_used = credit_note_credit_used(invoices, as_of_date)
  settled = skatteverket_settled_by_invoice(invoices, as_of_date)
  own: dict[str, Decimal] = {}
  for inv in invoices:
    total = decimal_of(inv["total"])
    live = round_ore(total - decimal_of(inv["paid_amount"]))
    if payments is not None and as_of_date is not None:
      outstanding = outstanding_less_payouts(outstanding_as_of(inv, total, live, payments, as_of_date), settled.get(inv["id"]))
    else:
      outstanding = live_receivable_outstanding(inv, live, settled.get(inv["id"]))
    own[inv["id"]] = outstanding_with_credit_used(decimal_of(outstanding), credit_used.get(inv["id"]))
  credit_notes = [inv["id"] for inv in invoices if is_credit_note_document(inv)]
  return net_credited_pairs(invoices, own, await fetch_credited_invoice_ids(session, company_id, credit_notes))


def is_settled_row(inv: dict[str, Any], pairs: CreditedPairs) -> bool:
  """A row with nothing left that is not listed: a paid invoice (only read for a deduction Skatteverket has yet to pay out,
  or as open on an earlier day), a credited invoice, or a credit note its original used up."""
  return pairs.outstanding.get(inv["id"], _ZERO) == 0 and (inv["status"] in ("paid", "credited") or inv["id"] in pairs.settled_by_credit)


def outstanding_in_sek(outstanding: Decimal, inv: dict[str, Any]) -> Decimal | None:
  """The open amount in kronor at the invoice's own rate; None for a foreign invoice without one, which no SEK total may
  include."""
  has_rate = inv["exchange_rate"] is not None and inv["exchange_rate"] > 0
  if inv["currency"] and inv["currency"] != "SEK" and not has_rate:
    return None
  return decimal_of(resolve_sek_amount(outstanding, None, inv["currency"], inv["exchange_rate"]))


def aging_bucket(days_overdue: float) -> str:
  if days_overdue <= 0:
    return "current"
  if days_overdue <= 30:
    return "days_1_30"
  if days_overdue <= 60:
    return "days_31_60"
  return "days_61_90" if days_overdue <= 90 else "days_90_plus"


async def generate_ar_ledger(session: AsyncSession, company_id: UUID | str, as_of_date: str | None = None, *, strict: bool = False) -> dict[str, Any]:
  """generateARLedger: the ARLedgerReport {entries: [{customer_id, customer_name, invoices, current, days_1_30, days_31_60,
  days_61_90, days_90_plus, total_outstanding}], total_outstanding, total_current, total_overdue, unpaid_count,
  unconverted_fx_count, register_coverage}.

  With a backdated `as_of_date` the ledger is reconstructed as it stood on that date (#1020). Without one, or with today
  or a future date, the live open-invoice state is used as it is.

  A failed read answers an empty ledger, which the screens show as "nothing open". `strict` makes it raise instead: a
  caller that hands the total on as a defined figure must not report a failed read as zero."""
  today = today_iso_stockholm()
  as_of = as_of_date or today
  historical = as_of_date if as_of < today else None
  try:
    invoices = await fetch_ar_ledger_invoices(session, company_id, as_of_date=historical)
  except Exception:
    if strict:
      raise
    return {
      "entries": [],
      "total_outstanding": _ZERO,
      "total_current": _ZERO,
      "total_overdue": _ZERO,
      "unpaid_count": 0,
      "unconverted_fx_count": 0,
      "register_coverage": dict(NO_INVOICE_REGISTER_COVERAGE),
    }
  register_coverage = await fetch_invoice_register_coverage(session, company_id)
  pairs = await customer_receivables(session, company_id, invoices, historical)

  # The population comes grouped per customer in first-seen order, so entries are created, and ties sorted below, as an
  # id-ordered walk of the whole population would. An invoice without a customer groups under None.
  by_customer: dict[str | None, dict[str, Any]] = {}
  unconverted_fx_count = 0
  for inv in invoices:
    entry = by_customer.setdefault(
      inv["customer_id"],
      {
        "customer_id": inv["customer_id"],
        "customer_name": inv["customer_name"] or "Okänd kund",
        "invoices": [],
        **dict.fromkeys(AGING_BUCKETS, _ZERO),
        "total_outstanding": _ZERO,
      },
    )
    if is_settled_row(inv, pairs):
      continue
    total = decimal_of(inv["total"])
    outstanding = pairs.outstanding.get(inv["id"], _ZERO)
    days_overdue = days_past_due(inv["due_date"], as_of)
    # Buckets and totals are in SEK so they reconcile with 1510. A foreign invoice without a rate is counted and listed
    # (outstanding_sek None) but left out of them: adding the raw foreign amount to a SEK total is unsound.
    outstanding_sek = outstanding_in_sek(outstanding, inv)
    entry["invoices"].append(
      {
        "invoice_id": inv["id"],
        # A self-billing invoice we received has no own number: the counterparty's.
        "invoice_number": inv["invoice_number"] or inv["external_invoice_number"] or "",
        "invoice_date": inv["invoice_date"] or "",
        "due_date": inv["due_date"],
        "total": total,
        "paid_amount": round_ore(total - outstanding),
        "outstanding": outstanding,
        "outstanding_sek": outstanding_sek,
        "days_overdue": days_overdue,
        "currency": inv["currency"] or "SEK",
      }
    )
    if outstanding_sek is None:
      unconverted_fx_count += 1
      continue
    entry[aging_bucket(days_overdue)] += outstanding_sek
    entry["total_outstanding"] += outstanding_sek

  entries = []
  for entry in by_customer.values():
    for key in (*AGING_BUCKETS, "total_outstanding"):
      entry[key] = js_round2(entry[key])
    entry["invoices"].sort(key=lambda i: i["due_date"])
    # A customer whose credit notes fully offset the open invoices (net 0) is noise. A 0 because the open invoices were
    # all unconvertible is "unknown", not "nothing": those rows are the ones unconverted_fx_count promises can be found.
    if entry["total_outstanding"] != 0 or any(i["outstanding_sek"] is None for i in entry["invoices"]):
      entries.append(entry)
  entries.sort(key=lambda e: -e["total_outstanding"])

  total_outstanding = sum((e["total_outstanding"] for e in entries), _ZERO)
  total_current = sum((e["current"] for e in entries), _ZERO)
  return {
    "entries": entries,
    "total_outstanding": js_round2(total_outstanding),
    "total_current": js_round2(total_current),
    "total_overdue": js_round2(total_outstanding - total_current),
    "unpaid_count": sum(1 for e in entries for i in e["invoices"] if i["outstanding"] != 0),
    "unconverted_fx_count": unconverted_fx_count,
    "register_coverage": register_coverage,
  }
