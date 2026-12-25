"""The supplier invoice list's tabs that other surfaces link into, as rules over a list row: port of
src/lib/supplier-invoices/list-tabs.ts. The ?tab= names and the default tab are the web's
(apps/web/src/lib/supplier-invoices/list-tabs.ts)."""

from collections.abc import Mapping
from typing import Any

from api.supplier_invoices.lifecycle import can_approve_supplier_invoice
from api.supplier_invoices.lifecycle_stages import SETTLED_SUPPLIER_INVOICE_STATUSES, open_payment_marker
from api.supplier_invoices.reported_status import is_attested_awaiting_payment
from api.supplier_invoices.to_pay import waits_to_be_paid

# The markers that keep an invoice out of Att betala: no new payment is made of such an invoice.
_AT_THE_BANK = frozenset({"bank_payment", "bank_payment_unsigned", "bank_entered"})


def is_outstanding_in_list(invoice: Mapping[str, Any]) -> bool:
  """Att hantera: every invoice that is not settled, the same ones status=unsettled answers."""
  return invoice["status"] not in SETTLED_SUPPLIER_INVOICE_STATUSES


def is_awaiting_attest_in_list(invoice: Mapping[str, Any]) -> bool:
  """Registrerade: what can still be attested, an unattested invoice stored as 'overdue' included."""
  return can_approve_supplier_invoice(invoice)


def is_attested_in_list(invoice: Mapping[str, Any]) -> bool:
  """Attesterade: attested and nothing paid yet, one stored as 'overdue' included (#207)."""
  return is_attested_awaiting_payment(invoice)


def is_to_pay_in_list(invoice: Mapping[str, Any]) -> bool:
  """Att betala: what waits for someone to pay it, the invoices the Att göra Betala row counts. An invoice in a payment
  file stays: a generated file may never have reached the bank."""
  return waits_to_be_paid(invoice, at_the_bank=open_payment_marker(invoice) in _AT_THE_BANK, waits_for_attest=invoice.get("waits_for_attest") is True)
