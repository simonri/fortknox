"""Port of src/lib/supplier-invoices/__tests__/payment-details-backfill.test.ts (6): the payment details a scanned
invoice carries for its supplier, validated one by one and written only where the supplier lacks them.

The TS queued the supplier select and asserted the update call; here the supplier is a row and the cases assert the
row afterwards.
"""

from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.supplier_invoices.payment_details_backfill import (
  backfill_supplier_payment_details,
  clean_supplier_payment_details,
  is_valid_bic,
  is_valid_iban,
  plan_supplier_payment_backfill,
)
from api.tests.purchasing.si_fakes import insert_supplier, rows
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestIsValidIban:
  async def test_accepts_a_real_iban_with_or_without_spaces_and_rejects_a_misread_digit(self) -> None:
    assert is_valid_iban("SE45 5000 0000 0583 9825 7466") is True
    assert is_valid_iban("DE89370400440532013000") is True
    assert is_valid_iban("SE4550000000058398257467") is False
    assert is_valid_iban("991-2346") is False
    assert is_valid_iban(None) is False


class TestIsValidBic:
  async def test_takes_8_or_11_characters_only(self) -> None:
    assert is_valid_bic("ESSESESS") is True
    assert is_valid_bic("DEUTDEFF500") is True
    assert is_valid_bic("ESSE") is False


class TestCleanSupplierPaymentDetails:
  async def test_keeps_each_valid_detail_on_its_own_and_drops_the_invalid_ones(self) -> None:
    details = {"bankgiro": "5050-1055", "plusgiro": "123-4", "iban": "SE45 5000 0000 0583 9825 7466", "bic": "essesess"}
    assert clean_supplier_payment_details(details) == {"bankgiro": "5050-1055", "iban": "SE4550000000058398257466", "bic": "ESSESESS"}
    assert clean_supplier_payment_details({"bankgiro": "12", "plusgiro": None}) == {}
    assert clean_supplier_payment_details(None) == {}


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
