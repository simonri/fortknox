"""One part of a Bankgirot split as the bank feed delivers it (the TS suites' `part()`), and the open invoices they offer."""

from typing import Any


def part(**overrides: Any) -> dict[str, Any]:
  return {
    "amount": 500,
    "currency": "SEK",
    "counterparty_name": None,
    "counterparty_org_number": None,
    "counterparty_account": None,
    "reference": None,
    "invoice_numbers": [],
    "message": None,
    "provider_part_id": None,
    **overrides,
  }


def customer_invoice(id_: str, number: str, total: float, customer: dict[str, Any] | None = None, **overrides: Any) -> dict[str, Any]:
  return {
    "id": id_,
    "invoice_number": number,
    "status": "sent",
    "currency": "SEK",
    "total": total,
    "remaining_amount": total,
    "customer": customer,
    **overrides,
  }


def supplier_invoice(id_: str, supplier: dict[str, Any], total: float, **overrides: Any) -> dict[str, Any]:
  return {
    "id": id_,
    "currency": "SEK",
    "total": total,
    "remaining_amount": total,
    "supplier": supplier,
    "supplier_invoice_number": None,
    "payment_reference": None,
    **overrides,
  }


KUND_AB = {"name": "Kund AB", "org_number": "5560160680"}
BOLAGET = {"name": "Bolaget i Norr AB", "org_number": "5591234567"}
