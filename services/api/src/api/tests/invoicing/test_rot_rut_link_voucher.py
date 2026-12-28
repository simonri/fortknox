"""Port of src/lib/invoices/__tests__/rot-rut-link-voucher.test.ts (10): link_rot_rut_payout_voucher and
list_rot_rut_payout_voucher_candidates over real begäran and vouchers. Where the TS queued the RPC's answer, the case
builds the state that makes the ported RPC answer it."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.rot_rut_link_voucher import link_rot_rut_payout_voucher, list_rot_rut_payout_voucher_candidates, two_step_payout_shape
from api.models.user import User
from api.tests.invoicing.test_rot_rut_payout_request_routes import REQUEST_ID, insert_request, insert_request_item
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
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
        "share_credit": 0,
      }
    ]

  async def test_returns_nothing_when_no_line_credits_1513(self, session: AsyncSession, company: UUID, user: User) -> None:
    await voucher(session, company, user, [("1930", 100, 0), ("3001", 0, 100)], 1, number=1)
    assert await list_rot_rut_payout_voucher_candidates(session, company, "2026-08-25") == []

  async def test_returns_nothing_when_the_company_has_no_verifikat_since_the_begaran(self, session: AsyncSession, company: UUID, user: User) -> None:
    await voucher(session, company, user, PAYOUT, 1, number=177)
    assert await list_rot_rut_payout_voucher_candidates(session, company, "2026-09-02") == []

  async def test_passes_a_failed_read_through_as_the_error(self, session: AsyncSession, company: UUID) -> None:
    with pytest.raises(DBAPIError):
      async with session.begin_nested():
        await list_rot_rut_payout_voucher_candidates(session, company, "not-a-date")

  async def test_drops_a_reversed_voucher(self, session: AsyncSession, company: UUID, user: User) -> None:
    je = await voucher(session, company, user, PAYOUT, 1, number=177)
    storno = await voucher(session, company, user, [("1930", 0, 671), ("3740", 0, "0.25"), ("1513", "671.25", 0)], 2, number=178, source_type="storno")
    assert [c["journal_entry_id"] for c in await list_rot_rut_payout_voucher_candidates(session, company, "2026-08-25")] == [str(je)]
    await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id"), {"s": storno, "id": je})
    assert await list_rot_rut_payout_voucher_candidates(session, company, "2026-08-25") == []

  async def test_under_kontantmetoden_offers_a_hand_booked_two_step_payout_of_exactly_the_expected_amount_and_nothing_alike(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    share = [("3001", 0, 3000), ("2611", 0, 750)]
    payout = await voucher(session, company, user, [("1930", 3750, 0), *share], 5, number=10)
    # A set-off on the skattekonto, a customer's kontantmetod payment, a customer receivable, a cost, another amount.
    await voucher(session, company, user, [("1630", 3750, 0), *share], 5, number=11, source_type="system")
    await voucher(session, company, user, [("1930", 3750, 0), *share], 5, number=12, source_type="invoice_cash_payment")
    await voucher(session, company, user, [("1930", 3750, 0), ("1510", 0, 3750)], 5, number=13)
    await voucher(session, company, user, [("5410", 3750, 0), ("2440", 0, 3750)], 5, number=14)
    await voucher(session, company, user, [("1930", 3751, 0), ("3001", 0, 3751)], 5, number=15)

    data = await list_rot_rut_payout_voucher_candidates(session, company, "2026-08-25", two_step_amount=Decimal(3750))
    assert [(c["journal_entry_id"], c["receivable_credit"], c["share_credit"]) for c in data] == [(str(payout), 0, 3750)]
    # Without two_step_amount (faktureringsmetoden) nothing is offered.
    assert await list_rot_rut_payout_voucher_candidates(session, company, "2026-08-25") == []


class TestTwoStepPayoutShape:
  async def test_nets_money_in_1513_and_the_share_and_refuses_any_other_account(self) -> None:
    def lines(*rows: tuple[str, int, int]) -> list[dict[str, Any]]:
      return [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in rows]

    assert two_step_payout_shape(lines(("1930", 4000, 0), ("1513", 0, 250), ("3041", 0, 3000), ("2611", 0, 750))) == (4000, 250, 3750)
    assert two_step_payout_shape(lines(("1930", 100, 0), ("1513", 0, 100))) is None
    assert two_step_payout_shape(lines(("1930", 125, 0), ("3001", 0, 100), ("2440", 0, 25))) is None
