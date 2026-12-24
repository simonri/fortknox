"""Port of src/lib/supplier-invoices/__tests__/create-payee.test.ts (3): the manual path (POST /api/supplier-invoices
and v1) runs the payee check at registration like the inbox path. The invoice keeps the account its document states, a
supplier card with other accounts is never backfilled with a new one, and a card without accounts is (for a supplier
never paid).

The TS answered each table from a queue and read the write payloads; here the item, the card and the paid history are
rows and the writes are read back. The claims writer is `Seams` (si_fakes), as the TS mocked it.
"""

from typing import Any
from uuid import UUID

import pytest
import structlog
from api.supplier_invoices import create as create_service
from api.tests.port_manifest import behind_pin
from api.tests.purchasing.si_fakes import INBOX_UUID, VALID_UUID, Seams, insert_si, put, rows, seams, stub_registration
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["seams"]

log = structlog.get_logger("test")
payee_check = behind_pin("files", "src/lib/supplier-invoices/create.ts", "the payee check at registration (lib/payments/payee-registration.ts)")

EMPTY_CARD = {"bankgiro": None, "plusgiro": None, "iban": None, "bic": None}


async def register(session: AsyncSession, company: UUID, s: Seams, card: dict[str, Any], *, paid_before: bool = False) -> dict[str, Any]:
  """An item whose document states 9020-0007, registered as privately paid against `card`; the new invoice row."""
  await stub_registration(session, company, s.user, supplier=card, arrival=7)
  if paid_before:
    await insert_si(session, company, s.user.id, supplier_id=VALID_UUID, supplier_invoice_number="LF-OLD", status="paid", remaining_amount=0)
  await put(
    session,
    "invoice_inbox_items",
    {"id": INBOX_UUID, "user_id": s.user.id, "company_id": company, "extracted_data": {"supplier": {"bankgiro": "9020-0007"}}},
  )
  body = {
    "supplier_id": VALID_UUID,
    "supplier_invoice_number": "LF-1",
    "invoice_date": "2024-06-01",
    "due_date": "2024-07-01",
    "paid_with_private_funds": True,
    "inbox_item_id": INBOX_UUID,
    "items": [{"description": "Material", "amount": 1000, "account_number": "4010", "vat_rate": 0.25}],
  }
  result = await create_service.create_supplier_invoice(session, company, s.user.id, log, body)
  assert result.ok is True
  # Settled by the person who paid: nothing waits for a payment, so no payee warning.
  assert "SUPPLIER_PAYEE_CHANGED" not in [w["code"] for w in result.warnings]
  [invoice] = await rows(
    session,
    "SELECT payee_bankgiro, paid_with_private_funds FROM supplier_invoices WHERE company_id = :c AND supplier_invoice_number = 'LF-1'",
    c=company,
  )
  return invoice


async def card_of(session: AsyncSession) -> dict[str, Any]:
  [card] = await rows(session, "SELECT bankgiro, plusgiro, iban, bic FROM suppliers WHERE id = CAST(:id AS uuid)", id=VALID_UUID)
  return card


class TestTheAccountTheDocumentStates:
  @payee_check
  async def test_keeps_a_changed_account_on_the_invoice_and_leaves_the_supplier_card_alone(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    invoice = await register(session, company, seams, {"bankgiro": "5050-1055"})
    assert invoice == {"payee_bankgiro": "9020-0007", "paid_with_private_funds": True}
    assert await card_of(session) == {**EMPTY_CARD, "bankgiro": "5050-1055"}

  async def test_fills_an_empty_card_for_a_supplier_never_paid(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await register(session, company, seams, {})
    assert await card_of(session) == {**EMPTY_CARD, "bankgiro": "9020-0007"}

  @payee_check
  async def test_leaves_an_empty_card_alone_for_a_supplier_paid_before(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    # That account waits for a person.
    invoice = await register(session, company, seams, {}, paid_before=True)
    assert await card_of(session) == EMPTY_CARD
    assert invoice["payee_bankgiro"] == "9020-0007"
