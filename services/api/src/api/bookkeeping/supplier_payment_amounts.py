"""The SEK a manual supplier payment clears off leverantörsskulder (244x) (port of
lib/bookkeeping/supplier-payment-amounts.ts, #2955).

A payment is entered in the invoice's currency, but the verifikat is in SEK, and under faktureringsmetoden the skuld
sits on 2440 at the SEK the registration booked. Every manual door (dashboard mark-paid, its preview, v1 mark-paid)
resolves the SEK here:

- SEK invoice: the amount itself.
- Foreign invoice with a registration verifikat: the ledger, as ledger_carried_sek reads it. A full settlement clears
  exactly what the invoice carries, so no öre is stranded; a part payment its share. The rate is never used: it cannot
  reproduce the registration's per-line rounding, a rättelse of the skuld, or what an earlier bank match cleared.
- Foreign invoice whose registration the settlement books first (a deferring company's unbooked invoice): the 244x SEK
  of that registration as the Bokför dry run builds it (pendingRegistrationPayableSek).
- Foreign invoice without one (migrated from another system): its own booked rate; no rate is SI_FX_RATE_MISSING.

Links that contradict each other, or a ledger figure more than 10 % from what the invoice's rate says, are refused
(SI_PAID_SEK_UNRESOLVED) rather than guessed. An amount above what the invoice still owes never gets here:
plan_supplier_payment refuses it first on every door. The SEK that left the payment account is a separate input
(`amountSek`); the difference is the realised kursdifferens (3960/7960) buildSupplierInvoicePaymentLines books.

The arithmetic is the TS's doubles; SEK figures leave as Decimal (the double's shortest digits).
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.ledger_carried_sek import carried_sek, cleared_sek
from api.currency.currency_utils import sek_of_foreign
from api.money import from_double, round_ore_double, to_double

SI_PAID_SEK_UNRESOLVED = "SI_PAID_SEK_UNRESOLVED"


def _d(value: Any) -> float:
  return 0.0 if value is None else to_double(value)


def _is_sek_invoice(currency: str | None) -> bool:
  return not currency or currency == "SEK"


def supplier_payment_sek_input_issue(
  *, currency: str | None, amount_sek: Any = None, exchange_rate_difference: Any = None, has_lines: bool = False
) -> dict[str, str] | None:
  """supplierPaymentSekInputIssue: the cross-field rules of the SEK inputs, shared by every door ({field, message} or
  None). None stands for the TS's undefined."""
  if amount_sek is None:
    return None
  if _is_sek_invoice(currency):
    return {"field": "amount_sek", "message": "amount_sek applies to foreign-currency invoices only: for a SEK invoice, amount is already in SEK."}
  if exchange_rate_difference is not None:
    return {
      "field": "amount_sek",
      "message": "Send amount_sek or exchange_rate_difference, not both: the kursdifferens is derived from amount_sek.",
    }
  if has_lines:
    return {"field": "amount_sek", "message": "amount_sek cannot be combined with lines: the edited rows already state every SEK amount."}
  return None


async def resolve_supplier_payment_sek(session: AsyncSession, company_id: UUID | str, invoice: Mapping[str, Any], input_: Mapping[str, Any]) -> dict[str, Any]:
  """resolveSupplierPaymentSek: the SEK inputs of the 2440 clearing verifikat for a manual payment, what the doors
  hand createSupplierInvoicePaymentEntry / buildSupplierInvoicePaymentLines.

  input_: amount (invoice currency), amountSek? (SEK that left the payment account), exchangeRateDifference? (legacy
  v1), pendingRegistrationPayableSek? (the 244x SEK of a registration the settlement books first, used in place of the
  rate while none is linked). Returns {"ok": True, "clearingSek", "exchangeRateDifference"} (None for none) or {"ok": False, "code",
  "details"}. Validate the inputs with supplier_payment_sek_input_issue first.
  """
  amount = _d(input_["amount"])
  amount_sek = input_.get("amountSek")
  legacy_difference = input_.get("exchangeRateDifference")
  if _is_sek_invoice(invoice.get("currency")):
    # Unchanged: the amount is SEK already (`exchangeRateDifference || undefined`).
    return {"ok": True, "clearingSek": input_["amount"], "exchangeRateDifference": legacy_difference if legacy_difference else None}

  remaining = _d(invoice.get("remaining_amount"))
  rate = _d(invoice.get("exchange_rate"))
  pending = input_.get("pendingRegistrationPayableSek")
  if not invoice.get("registration_journal_entry_id") and pending is not None:
    clearing_sek = _d(cleared_sek(amount=amount, remaining=remaining, carried=pending, rate=rate))
  elif not invoice.get("registration_journal_entry_id"):
    if not rate > 0:
      return {"ok": False, "code": "SI_FX_RATE_MISSING", "details": {"invoice_currency": invoice.get("currency")}}
    clearing_sek = _d(sek_of_foreign(amount, rate))
  else:
    ledger = await carried_sek(session, company_id, "supplier", invoice["id"])
    if not ledger["ok"]:
      unresolved = {key: value for key, value in ledger.items() if key != "ok"}
      return {"ok": False, "code": SI_PAID_SEK_UNRESOLVED, "details": {**unresolved, "invoice_currency": invoice.get("currency")}}
    clearing_sek = _d(cleared_sek(amount=amount, remaining=remaining, carried=ledger["sek"], rate=rate))

  difference = round_ore_double(clearing_sek - _d(amount_sek)) if amount_sek is not None else (_d(legacy_difference) if legacy_difference is not None else 0.0)
  return {"ok": True, "clearingSek": from_double(clearing_sek), "exchangeRateDifference": from_double(difference) if difference != 0 else None}
