"""The payee check at registration (port of src/lib/payments/payee-registration.ts): what a new supplier invoice states, compared
with the supplier card before any create path touches the card (payee_alerts has the rest of the story)."""

from collections.abc import Mapping
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.transactions.payments.payee_alerts import load_paid_suppliers, read_payee_card
from api.transactions.payments.payee_change import PayeeAlert, classify_payee_change, payee_alert_for, stated_payee_key
from api.transactions.payments.payment_details import StatedPayeeColumns, stated_payee_columns


class RegisteredPayeeAssessment(TypedDict):
  stated: StatedPayeeColumns
  """The supplier_invoices.payee_* columns: what the document states, validated."""
  alert: PayeeAlert | None
  """Set when the invoice alerts; the caller then leaves the supplier card alone."""
  backfill: bool
  """Whether the card may take the document's details the card lacks."""
  stated_key: str | None
  """The account the document states, as a payee key; None when none."""
  card_key: str | None
  """The card's payment account, as a payee key; None when none."""


class PayeeAlertWarning(TypedDict):
  code: str
  message_sv: str
  message_en: str


async def assess_registered_payee(
  session: AsyncSession, company_id: UUID | str, supplier_id: UUID | str, details: Mapping[str, Any] | None
) -> RegisteredPayeeAssessment:
  """What a new invoice states, compared with the supplier card BEFORE the card is touched. A decision already on file for the
  account does not reopen the backfill: a person who confirmed an account without putting it on the card chose to keep the card
  as it is."""
  stated = stated_payee_columns(details)
  stated_key = stated_payee_key(stated)
  if stated_key is None:
    return {"stated": stated, "alert": None, "backfill": True, "stated_key": None, "card_key": None}
  # Never stops a registration: without the card nothing can be compared, and the payment paths compare again before any money
  # moves.
  try:
    async with session.begin_nested():
      card = await read_payee_card(session, company_id, supplier_id)
  except DBAPIError:
    card = None
  if card is None:
    return {"stated": stated, "alert": None, "backfill": True, "stated_key": stated_key, "card_key": None}

  change = classify_payee_change(stated, card)
  paid = False
  if change["kind"] == "new_supplier_account":
    try:
      async with session.begin_nested():
        paid = str(supplier_id) in await load_paid_suppliers(session, company_id, [str(supplier_id)], frozenset())
    except DBAPIError:
      paid = False
  alert = payee_alert_for(change["kind"], paid)
  return {"stated": stated, "alert": alert, "backfill": alert is None, "stated_key": change["stated_key"], "card_key": change["card_key"]}


def payee_alert_warning(alert: PayeeAlert) -> PayeeAlertWarning:
  """The warning a registration that alerts carries, for the person booking the invoice."""
  if alert == "changed":
    return {
      "code": "SUPPLIER_PAYEE_CHANGED",
      "message_sv": (
        "Fakturan anger andra bankuppgifter än leverantörskortet. Betalningen är spärrad tills någon har godkänt de nya uppgifterna under Att göra."
      ),
      "message_en": (
        "The invoice states different bank details than the supplier card. Payment is held until someone approves the new details under Att göra."
      ),
    }
  return {
    "code": "SUPPLIER_PAYEE_NEW",
    "message_sv": (
      "Fakturan anger bankuppgifter för en leverantör ni redan har betalat utan sådana på kortet. "
      + "Betalningen är spärrad tills någon har godkänt dem under Att göra."
    ),
    "message_en": (
      "The invoice states bank details for a supplier you have paid before without any on its card. Payment is held until someone approves them under Att göra."
    ),
  }
