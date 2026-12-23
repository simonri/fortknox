"""Bank payments already signed for a supplier invoice (src/lib/payments/orders/signed-payment.ts).

Stubs (PLAN 4.10), needed by purchasing.delta.02 (the "Inlagd i banken" mark); banking.api.15 ports them.
"""

from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


class SignedBankPayment(TypedDict):
  id: str
  status: str
  requested_execution_date: str | None


async def find_signed_bank_payment(session: AsyncSession, company_id: UUID | str, supplier_invoice_id: str) -> SignedBankPayment | None:
  """The newest payment order of the invoice that is signed or being signed: the bank pays it unless it is cancelled."""
  raise PortStub("src/lib/payments/orders/signed-payment.ts:findSignedBankPayment")


def signed_bank_payment_details(payment: SignedBankPayment) -> dict[str, Any]:
  """What a refusal beside a signed bank payment says about it."""
  raise PortStub("src/lib/payments/orders/signed-payment.ts:signedBankPaymentDetails")
