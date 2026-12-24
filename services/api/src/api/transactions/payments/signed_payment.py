"""Stub (PLAN 4.10): src/lib/payments/orders/signed-payment.ts, the bank payment that will pay a supplier invoice unless
someone cancels it (an order signed, or being signed, with BankID). Banking's port replaces find_signed_bank_payment; the
doors that settle an invoice another way refuse with SI_BANK_PAYMENT_UNDER_WAY on what it returns."""

from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


class SignedBankPayment(TypedDict):
  id: str
  status: str
  requested_execution_date: str | None


async def find_signed_bank_payment(_session: AsyncSession, _company_id: UUID | str, _supplier_invoice_id: UUID | str) -> SignedBankPayment | None:
  """findSignedBankPayment: the invoice's newest signed order. Every link to a verifikat asks, so the stub answers None (as
  the doors behaved before the rule existed) instead of raising."""
  return None


def signed_bank_payment_details(payment: SignedBankPayment) -> dict[str, Any]:
  """signedBankPaymentDetails: what the refusal says about the order."""
  return {
    "payment_order_id": payment["id"],
    "payment_order_status": payment["status"],
    "requested_execution_date": payment["requested_execution_date"],
  }
