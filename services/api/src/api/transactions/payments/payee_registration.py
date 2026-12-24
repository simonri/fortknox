"""The payee check at registration: src/lib/payments/payee-registration.ts, what a new supplier invoice states compared with
the supplier card before any create path touches the card.

Stubs (PLAN 4.10), needed by purchasing.delta.11 (create_supplier_invoice); banking.api.17 ports the file with
payee-alerts.ts and payee-change.ts.
"""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.transactions.payments.payment_details import StatedPayeeColumns, SupplierPaymentDetails, stated_payee_columns

type PayeeAlert = Literal["changed", "new_supplier_account"]


@dataclass(frozen=True, slots=True)
class RegisteredPayeeAssessment:
  # The supplier_invoices.payee_* columns: what the document states, validated.
  stated: StatedPayeeColumns
  # Set when the invoice alerts; the caller then leaves the supplier card alone.
  alert: PayeeAlert | None
  # Whether the card may take the document's details the card lacks (the backfill).
  backfill: bool
  # The account the document states and the card's payment account, as payee keys; None when none.
  stated_key: str | None = None
  card_key: str | None = None


async def assess_registered_payee(
  session: AsyncSession, company_id: UUID | str, supplier_id: str, details: SupplierPaymentDetails | None
) -> RegisteredPayeeAssessment:
  """assessRegisteredPayee. Behaving stub: what the document states, and the TS's answer when the supplier card cannot be
  read (no alert, the card takes the details it lacks); it compares nothing yet."""
  return RegisteredPayeeAssessment(stated=stated_payee_columns(details), alert=None, backfill=True)


def payee_alert_warning(alert: PayeeAlert) -> dict[str, Any]:
  """payeeAlertWarning: the warning a registration that alerts carries, for the person booking the invoice (the TS body)."""
  if alert == "changed":
    sv = "Fakturan anger andra bankuppgifter än leverantörskortet. Betalningen är spärrad tills någon har godkänt de nya uppgifterna under Att göra."
    en = "The invoice states different bank details than the supplier card. Payment is held until someone approves the new details under Att göra."
    return {"code": "SUPPLIER_PAYEE_CHANGED", "message_sv": sv, "message_en": en}
  sv = " ".join(
    (
      "Fakturan anger bankuppgifter för en leverantör ni redan har betalat utan sådana på kortet.",
      "Betalningen är spärrad tills någon har godkänt dem under Att göra.",
    )
  )
  en = " ".join(
    (
      "The invoice states bank details for a supplier you have paid before without any on its card.",
      "Payment is held until someone approves them under Att göra.",
    )
  )
  return {"code": "SUPPLIER_PAYEE_NEW", "message_sv": sv, "message_en": en}
