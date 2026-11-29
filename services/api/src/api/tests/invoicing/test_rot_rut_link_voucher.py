"""Port of src/lib/invoices/__tests__/rot-rut-link-voucher.test.ts (5): link_rot_rut_payout_voucher and
list_rot_rut_payout_voucher_candidates over real begäran and vouchers. Where the TS queued the RPC's answer, the case
builds the state that makes the ported RPC answer it."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.rot_rut_link_voucher import link_rot_rut_payout_voucher, list_rot_rut_payout_voucher_candidates
from api.models.user import User
from api.tests.invoicing.test_rot_rut_payout_request_routes import REQUEST_ID, insert_request, insert_request_item
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def voucher(
  session: AsyncSession, company: UUID, user: User, lines: list[tuple[str, Any, Any]], day: int, *, number: int, source_type: str = "manual"
) -> UUID:
  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar()
  period = period or await insert_period(session, company, user.id)
  entry, _ = await insert_entry(
    session, company, user.id, period, lines, entry_date=date(2026, 9, day), voucher_number=number, voucher_series="A", source_type=source_type
  )
  return entry


# The hand-booked payout: 1930 671 kr from Skatteverket, 3740 öresavrundning 0,25 kr, 1513 cleared by 671,25 kr.
PAYOUT = [("1930", Decimal("671.00"), 0), ("3740", Decimal("0.25"), 0), ("1513", 0, Decimal("671.25"))]


class TestLinkRotRutPayoutVoucher:
  async def test_returns_the_rpc_result_on_success(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_request(session, company, user, requested_total=671)
    await insert_request_item(session, company, user, 671)
    je = await voucher(session, company, user, PAYOUT, 1, number=177)
    outcome = await link_rot_rut_payout_voucher(session, company, request_ids=[str(REQUEST_ID)], journal_entry_id=str(je))
    assert outcome["ok"] is True
    assert outcome["result"]["rounding"] == Decimal("0.25")

  async def test_maps_an_rpc_refusal_to_its_code(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_request(session, company, user, requested_total=671)
    je = await voucher(session, company, user, PAYOUT, 1, number=177)
    # Another begäran is already settled by this verifikat.
    other = uuid4()
    await insert_request(session, company, user, id=other, name="ROT 2026-08", status="paid", settlement_journal_entry_id=je)
    outcome = await link_rot_rut_payout_voucher(session, company, request_ids=[str(REQUEST_ID)], journal_entry_id=str(je))
    assert outcome == {"ok": False, "kind": "code", "code": "ROT_RUT_LINK_VOUCHER_IN_USE"}

  async def test_passes_a_database_error_through(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_request(session, company, user, requested_total=671)
    # A voucher id the database cannot read refuses the RPC's statement.
    outcome = await link_rot_rut_payout_voucher(session, company, request_ids=[str(REQUEST_ID)], journal_entry_id="je-1")
    assert (outcome["ok"], outcome["kind"]) == (False, "error")
    assert outcome["error"] is not None
    # The session survives the refused statement.
    assert (await session.execute(text("SELECT 1"))).scalar() == 1


class TestListRotRutPayoutVoucherCandidates:
  async def test_nets_the_1513_and_bank_sides_and_drops_used_storno_and_non_crediting_vouchers(self, session: AsyncSession, company: UUID, user: User) -> None:
    je1 = await voucher(session, company, user, PAYOUT, 1, number=177)
    await voucher(session, company, user, [("1930", 100, 0), ("1513", 0, 100)], 2, number=180, source_type="storno")
    je3 = await voucher(session, company, user, [("1930", 100, 0), ("1513", 0, 100)], 3, number=181)
    await voucher(session, company, user, [("1513", 50, 0), ("1513", 0, 50)], 4, number=182)
    await insert_request(session, company, user, status="paid", settlement_journal_entry_id=je3)

    data = await list_rot_rut_payout_voucher_candidates(session, company, "2026-08-25")
    assert data == [
      {
        "journal_entry_id": str(je1),
        "entry_date": "2026-09-01",
        "voucher_series": "A",
        "voucher_number": 177,
        "description": "Verifikat",
        "bank_amount": 671,
        "receivable_credit": Decimal("671.25"),
      }
    ]

  async def test_returns_nothing_when_no_line_credits_1513(self, session: AsyncSession, company: UUID, user: User) -> None:
    await voucher(session, company, user, [("1930", 100, 0), ("3001", 0, 100)], 1, number=1)
    assert await list_rot_rut_payout_voucher_candidates(session, company, "2026-08-25") == []
