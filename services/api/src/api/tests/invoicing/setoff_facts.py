"""The July case of Accounted's kvittning tests: a customer invoice of 1 388 kr and a self-billed supplier invoice of 4 504 kr to the
same counterparty, as the planner reads them."""

from decimal import Decimal
from typing import Any

from api.invoices.counterparty_setoff_plan import SetoffInvoiceFacts, SetoffSupplierInvoiceFacts

PARTY = "party-exempel-energi"
TODAY = "2026-10-21"


def d(value: str | int) -> Decimal:
  return Decimal(str(value))


def invoice(**over: Any) -> SetoffInvoiceFacts:
  facts: dict[str, Any] = {
    "id": "inv-1",
    "number": "2631",
    "status": "sent",
    "document_type": "invoice",
    "credited_invoice_id": None,
    "currency": "SEK",
    "total": d(1388),
    "remaining": d(1388),
    "paid": d(0),
    "deduction_total": d(0),
    "invoice_date": "2026-08-31",
    "due_date": "2026-09-10",
    "booked": True,
    "party_id": PARTY,
    "collection_open": False,
  }
  return SetoffInvoiceFacts(**{**facts, **over})


def supplier_invoice(**over: Any) -> SetoffSupplierInvoiceFacts:
  facts: dict[str, Any] = {
    "id": "si-1",
    "number": "SF-CE-202607",
    "arrival_number": 41,
    "status": "registered",
    "is_credit_note": False,
    "currency": "SEK",
    "total": d(4504),
    "remaining": d(4504),
    "paid": d(0),
    "invoice_date": "2026-09-11",
    "due_date": "2026-10-11",
    "booked": True,
    "party_id": PARTY,
    "payment_in_flight": False,
  }
  return SetoffSupplierInvoiceFacts(**{**facts, **over})
