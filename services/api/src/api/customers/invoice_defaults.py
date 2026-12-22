"""What a new invoice takes from the customer card when nothing states it (ports of
src/lib/customers/invoice-reference.ts, crm#1200, and src/lib/customers/invoice-marking.ts, crm#1477).

- Fakturareferens (customers.invoice_reference) lands on the invoice as Er referens (invoices.your_reference), printed
  on the PDF and sent as Peppol BT-10 BuyerReference.
- Märkning (customers.invoice_marking) lands as invoices.invoice_marking, printed and sent as BT-13 OrderReference. A
  kundorder keeps a Märkning of its own; its invoices take that one, and the card's only when the order states none.

Both are COPIED when a new invoice is written, never read at print or send time, so an issued invoice keeps what it was
issued with after the card changes. Every door that writes a new invoice without a person at the field applies them; the
web editor prefills its fields instead, so a value the user clears there stays cleared. Blank (absent, null or
whitespace) states nothing: a stored blank cannot tell "cleared on purpose" from "never filled in".
"""

from collections.abc import Mapping
from typing import Any

from api.common.zod import js_trim


def _card_value(customer: Mapping[str, Any] | None, column: str) -> str | None:
  return js_trim((customer or {}).get(column) or "") or None


def _stated_or_card(stated: str | None, card: str | None) -> str | None:
  return stated if stated and js_trim(stated) != "" else card


def customer_invoice_reference(customer: Mapping[str, Any] | None) -> str | None:
  """The customer card's Fakturareferens, trimmed; None when it has none."""
  return _card_value(customer, "invoice_reference")


def your_reference_for_new_invoice(stated: str | None, customer: Mapping[str, Any] | None) -> str | None:
  """Er referens for a new invoice: what the caller or the source document states, else the card's Fakturareferens."""
  return _stated_or_card(stated, customer_invoice_reference(customer))


def customer_invoice_marking(customer: Mapping[str, Any] | None) -> str | None:
  """The customer card's Märkning, trimmed; None when it has none."""
  return _card_value(customer, "invoice_marking")


def invoice_marking_for_new_invoice(stated: str | None, customer: Mapping[str, Any] | None) -> str | None:
  """Märkning for a new invoice: what the caller or the source document states, else the card's Märkning."""
  return _stated_or_card(stated, customer_invoice_marking(customer))
