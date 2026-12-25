"""Leverantörsreskontra with aging analysis (port of src/lib/reports/supplier-ledger.ts)."""

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import days_past_due, today_iso_stockholm
from api.currency.currency_utils import resolve_sek_amount
from api.money import js_round2
from api.reports.ar_ledger import AGING_BUCKETS, aging_bucket, decimal_of
from api.reports.reskontra_payments import outstanding_as_of, payments_as_of_from_facts
from api.reports.supplier_ledger_invoices import fetch_supplier_ledger_invoices

_ZERO = Decimal(0)


async def generate_supplier_ledger(
  session: AsyncSession, company_id: UUID | str, as_of_date: str | None = None, *, strict: bool = False, include_invoices: bool = False
) -> dict[str, Any]:
  """generateSupplierLedger: the SupplierLedgerReport {entries: [{supplier_id, supplier_name, current, days_1_30, days_31_60,
  days_61_90, days_90_plus, total_outstanding, invoices?}], total_outstanding, total_current, total_overdue, unpaid_count,
  unconverted_fx_count}.

  With a backdated `as_of_date` the ledger is reconstructed as it stood on that date, outstanding amounts recomputed from the
  payment history (#1021). Without one, or with today or a future date, the live open-invoice state is used as it is.

  `strict` raises on a failed read instead of answering an empty ledger: a caller that hands the total on as a defined figure
  must not report a failed read as zero. `include_invoices` lists the open invoices behind each entry."""
  today = today_iso_stockholm()
  as_of = as_of_date or today
  historical = as_of_date if as_of < today else None
  try:
    invoices = await fetch_supplier_ledger_invoices(session, company_id, as_of_date=historical)
    payments = payments_as_of_from_facts(invoices) if historical else None
  except Exception:
    if strict:
      raise
    return {"entries": [], "total_outstanding": _ZERO, "total_current": _ZERO, "total_overdue": _ZERO, "unpaid_count": 0, "unconverted_fx_count": 0}

  by_supplier: dict[str, dict[str, Any]] = {}
  unconverted_fx_count = 0
  settled_skipped = 0
  for inv in invoices:
    outstanding = decimal_of(inv["remaining_amount"])
    if payments is not None and historical is not None:
      outstanding = decimal_of(outstanding_as_of(inv, decimal_of(inv["total"]), outstanding, payments, historical))
      # Paid invoices are only read to catch those still open on the date. One settled by then adds nothing and needs no
      # rate, so this runs before the check below, as in the kundreskontra.
      if inv["status"] == "paid" and outstanding == 0:
        settled_skipped += 1
        continue
    # A foreign invoice without a rate cannot be converted: adding the raw amount to a SEK total would be unsound.
    if inv["currency"] and inv["currency"] != "SEK" and not (inv["exchange_rate"] is not None and inv["exchange_rate"] > 0):
      unconverted_fx_count += 1
      continue
    entry = by_supplier.setdefault(
      inv["supplier_id"],
      {
        "supplier_id": inv["supplier_id"],
        "supplier_name": inv["supplier_name"] or "Okänd leverantör",
        **dict.fromkeys(AGING_BUCKETS, _ZERO),
        "total_outstanding": _ZERO,
        **({"invoices": []} if include_invoices else {}),
      },
    )
    days_overdue = days_past_due(inv["due_date"], as_of)
    # The 2440 line was posted in SEK at the invoice-date rate.
    amount = decimal_of(resolve_sek_amount(outstanding, None, inv["currency"], inv["exchange_rate"]))
    if include_invoices:
      entry["invoices"].append(
        {
          "supplier_invoice_id": inv["id"],
          "supplier_invoice_number": inv["supplier_invoice_number"],
          "arrival_number": inv["arrival_number"],
          "invoice_date": inv["invoice_date"] or "",
          "due_date": inv["due_date"],
          "currency": inv["currency"] or "SEK",
          "outstanding": outstanding,
          "outstanding_sek": amount,
          "days_overdue": days_overdue,
        }
      )
    entry[aging_bucket(days_overdue)] += amount
    entry["total_outstanding"] += amount

  entries = sorted(by_supplier.values(), key=lambda e: -e["total_outstanding"])
  total_outstanding = sum((e["total_outstanding"] for e in entries), _ZERO)
  total_current = sum((e["current"] for e in entries), _ZERO)
  return {
    "entries": entries,
    "total_outstanding": js_round2(total_outstanding),
    "total_current": js_round2(total_current),
    "total_overdue": js_round2(total_outstanding - total_current),
    "unpaid_count": len(invoices) - settled_skipped,
    "unconverted_fx_count": unconverted_fx_count,
  }
