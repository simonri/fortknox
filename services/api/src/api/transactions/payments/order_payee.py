"""Which account a bank payment goes to (port of src/lib/payments/orders/payee.ts).

Two sources can name the payee: the supplier card (the account the company has on file) and the invoice document itself
(supplier_invoices.payee_*, what the scan, Peppol or a person read off this invoice). Both are resolved with the same strict rules the
payment file uses (resolve_supplier_payee), so a payee a bank payment accepts is one a file could carry too.

  - only one source names a payee: pay it;
  - both name the same account: pay the card's;
  - they disagree: the default is the card, the account the company has on file; paying the invoice's account is a deliberate choice
    (use_stated_payee), and the other account is returned so a person can compare them.

How sure we are about the account is not decided here: create_payment_orders derives payee_check ('changed' when the sources disagree,
'known' only after a person approved a payment to it, else 'new') and refuses a payee that is not the account its source names. 'new'
and 'changed' need a person's confirmation at approval: a changed account on an otherwise familiar invoice is the classic invoice
fraud, and an account backfilled onto the card from this very invoice is no confirmation at all.
"""

from collections.abc import Mapping
from typing import Any

from api.common.zod import js_trim
from api.transactions.payments.supplier_payee import resolve_supplier_payee

_STATED_PAYEE_FIELDS = ("payee_bankgiro", "payee_plusgiro", "payee_clearing", "payee_account")


def _has_stated_payee(invoice: Mapping[str, Any]) -> bool:
  return any(js_trim(invoice.get(field) or "") for field in _STATED_PAYEE_FIELDS)


def _paid(payee: Mapping[str, str], source: str, alternative: Mapping[str, str] | None = None) -> dict[str, Any]:
  return {"ok": True, "payee": payee, "source": source, "alternative": alternative}


def resolve_order_payee(invoice: Mapping[str, Any], supplier: Mapping[str, Any], *, use_stated_payee: bool = False) -> dict[str, Any]:
  """resolveOrderPayee: `{ok: True, payee, source: "invoice" | "supplier", alternative}` (the other account when the sources disagree),
  or `{ok: False, reason: "payee_missing" | "payee_invalid"}`."""
  card = resolve_supplier_payee(supplier)
  stated = (
    resolve_supplier_payee(
      {
        "bankgiro": invoice.get("payee_bankgiro"),
        "plusgiro": invoice.get("payee_plusgiro"),
        "bank_account": None,
        "clearing_number": invoice.get("payee_clearing"),
        "account_number": invoice.get("payee_account"),
      }
    )
    if _has_stated_payee(invoice)
    else None
  )
  if stated is not None and stated["ok"]:
    if not card["ok"]:
      return _paid(stated["payee"], "invoice")
    if stated["payee"] == card["payee"]:
      return _paid(card["payee"], "supplier")
    if use_stated_payee:
      return _paid(stated["payee"], "invoice", card["payee"])
    return _paid(card["payee"], "supplier", stated["payee"])
  if card["ok"]:
    return _paid(card["payee"], "supplier")
  # Neither resolves: the card's reason wins (it is what the person can fix), unless the card is simply empty and the invoice's payee
  # was invalid.
  if card["reason"] == "payee_missing" and stated is not None:
    return {"ok": False, "reason": stated["reason"]}
  return {"ok": False, "reason": card["reason"]}
