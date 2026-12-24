"""Port of src/lib/supplier-invoices/__tests__/payment-details-backfill.test.ts (6): the payment details a scanned
invoice carries for its supplier, read from its extraction and written only where the supplier lacks them. The validation
of each detail moved to payments at f55bc8614 (src/lib/payments/__tests__/payment-details.test.ts).

The TS queued the supplier select and asserted the update call; here the supplier is a row and the cases assert the
row afterwards.
"""

from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.supplier_invoices.payment_details_backfill import (
  backfill_supplier_payment_details,
  inbox_stated_payment_details,
  plan_supplier_payment_backfill,
)
from api.tests.purchasing.si_fakes import insert_supplier, rows
from api.transactions.payments.payment_details import stated_payee_columns
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestPlanSupplierPaymentBackfill:
  async def test_fills_only_what_the_supplier_lacks_and_never_overwrites(self) -> None:
    existing = {"bankgiro": "991-2346", "plusgiro": None, "iban": None, "bic": None}
    assert plan_supplier_payment_backfill(existing, {"bankgiro": "5050-1055", "iban": "DE89370400440532013000"}) == {"iban": "DE89370400440532013000"}
    assert plan_supplier_payment_backfill({"bankgiro": "", "plusgiro": "", "iban": "", "bic": ""}, {"bankgiro": "5050-1055"}) == {"bankgiro": "5050-1055"}


async def payment_columns(session: AsyncSession, supplier_id: str) -> dict[str, Any]:
  [row] = await rows(session, "SELECT bankgiro, plusgiro, iban, bic FROM suppliers WHERE id = CAST(:id AS uuid)", id=supplier_id)
  return row


class TestBackfillSupplierPaymentDetails:
  async def test_writes_the_missing_bankgiro_to_the_supplier(self, session: AsyncSession, company: UUID, user: User) -> None:
    supplier = await insert_supplier(session, company, user.id, bankgiro=None, plusgiro=None, iban=None, bic=None)
    written = await backfill_supplier_payment_details(session, company, supplier, {"bankgiro": "5050-1055"})
    assert written == {"bankgiro": "5050-1055"}
    assert await payment_columns(session, supplier) == {"bankgiro": "5050-1055", "plusgiro": None, "iban": None, "bic": None}

  async def test_touches_nothing_when_the_details_are_invalid_or_already_there(self, session: AsyncSession, company: UUID, user: User) -> None:
    supplier = await insert_supplier(session, company, user.id, bankgiro=None)
    assert await backfill_supplier_payment_details(session, company, supplier, {"bankgiro": "12"}) == {}
    assert (await payment_columns(session, supplier))["bankgiro"] is None

    known = await insert_supplier(session, company, user.id, supplier_id="550e8400-e29b-41d4-a716-446655440009", bankgiro="991-2346")
    assert await backfill_supplier_payment_details(session, company, known, {"bankgiro": "5050-1055"}) == {}
    assert (await payment_columns(session, known))["bankgiro"] == "991-2346"

  async def test_keeps_the_columns_it_does_not_fill(self, session: AsyncSession, company: UUID, user: User) -> None:
    """Not in the TS: every column is written, so the untouched ones must carry the value they already hold."""
    supplier = await insert_supplier(session, company, user.id, bankgiro=None, iban="DE89370400440532013000", bic="ESSESESS")
    assert await backfill_supplier_payment_details(session, company, supplier, {"bankgiro": "5050-1055"}) == {"bankgiro": "5050-1055"}
    assert await payment_columns(session, supplier) == {"bankgiro": "5050-1055", "plusgiro": None, "iban": "DE89370400440532013000", "bic": "ESSESESS"}

  async def test_never_writes_another_company_supplier(self, session: AsyncSession, company: UUID, user: User) -> None:
    """Not in the TS: the select and the update are scoped to the company, so a foreign supplier id writes nothing."""
    supplier = await insert_supplier(session, company, user.id, bankgiro=None)
    other_company = UUID("00000000-0000-4000-8000-00000000abcd")
    assert await backfill_supplier_payment_details(session, other_company, supplier, {"bankgiro": "5050-1055"}) == {}
    assert (await payment_columns(session, supplier))["bankgiro"] is None


class TestInboxStatedPaymentDetails:
  async def test_reads_the_giro_iban_and_bic_an_extraction_states_for_its_supplier_and_nothing_else(self) -> None:
    supplier = {"name": "Derome Bygg AB", "organizationNumber": "5566778899", "bankgiro": "9020-0007", "iban": "SE45 5000 0000 0583 9825 7466"}
    assert inbox_stated_payment_details({"supplier": supplier, "invoice": {"invoiceNumber": "F-1"}}) == {
      "bankgiro": "9020-0007",
      "plusgiro": None,
      "iban": "SE45 5000 0000 0583 9825 7466",
      "bic": None,
    }

  async def test_is_none_when_the_extraction_states_no_payment_details_has_no_supplier_or_is_not_there(self) -> None:
    assert inbox_stated_payment_details({"supplier": {"name": "Derome Bygg AB", "bankgiro": "  ", "plusgiro": 1234566}}) is None
    assert inbox_stated_payment_details({"invoice": {"invoiceNumber": "F-1"}}) is None
    assert inbox_stated_payment_details({"supplier": "Derome Bygg AB"}) is None
    assert inbox_stated_payment_details(None) is None

  async def test_leaves_validation_to_the_columns_a_misread_bankgiro_is_read_but_never_stored(self) -> None:
    details = inbox_stated_payment_details({"supplier": {"bankgiro": "5050-1056", "plusgiro": "123456-6"}})
    assert details == {"bankgiro": "5050-1056", "plusgiro": "123456-6", "iban": None, "bic": None}
    assert stated_payee_columns(details) == {"payee_bankgiro": None, "payee_plusgiro": "123456-6", "payee_iban": None, "payee_bic": None}
