"""Port of tests/pg/tax-loss-carryforwards.pg.test.ts (20261030030000_tax_loss_carryforwards.sql): the underskottsregister
stays with its company (members read, writing members write, viewers and strangers do not), one row per company and
räkenskapsår, the period belonging to the same company, the shape CHECKs on the spärrar and the ownership change, and the
audit trail.

RLS for a session is the CompanyScoped hook for reads and the kept aa_enforce_company_writer_role trigger for writes
(PLAN 4.2). The policies' `updated_by = auth.uid()` (a write in someone else's name) has no RLS to live in: it is the
door's, closing's save_loss_carryforward, which writes the caller whatever the request says; that half of 'refuses a write
in someone else's name' is a needs_stub case of its own.

Dropped under PLAN 4.1 step 4 (1 case): 'is never deleted by a member: no DELETE grant or policy' asserted a missing
DELETE grant to the authenticated role; Fortknox has no client database role and no door deletes the row.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.fiscal_year_service import OperationContext
from api.closing.loss_carryforward import save_loss_carryforward
from api.common.logger import create_logger
from api.companies.scoping import company_scope
from api.models.tax import TaxLossCarryforward
from api.settings import settings
from api.tests.fixtures.pg import insert_company_member, insert_fiscal_period, insert_user, refused, scalar, seed_company, step
from sqlalchemy import Select, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CHANGE_DATE = date(2026, 6, 1)
INSERT = "INSERT INTO tax_loss_carryforwards (company_id, fiscal_period_id, updated_by) VALUES (:c, :p, :u)"


async def insert_row(session: AsyncSession, company_id: UUID, period_id: UUID, user_id: UUID, **values: Any) -> UUID:
  row = {"id": uuid4(), "company_id": company_id, "fiscal_period_id": period_id, "updated_by": user_id, "brought_forward": 100000, **values}
  await step(session, text(f"INSERT INTO tax_loss_carryforwards ({', '.join(row)}) VALUES ({', '.join(f':{column}' for column in row)})"), row)
  return row["id"]


async def member_of(session: AsyncSession, company_id: UUID, role: str) -> UUID:
  user_id = await insert_user(session)
  await insert_company_member(session, company_id, user_id, role)
  return user_id


def brought_forward(period_id: UUID) -> Select[Any]:
  return select(TaxLossCarryforward.brought_forward).where(TaxLossCarryforward.fiscal_period_id == period_id)


class TestTaxLossCarryforwardsRls:
  async def test_lets_company_members_read_strangers_see_nothing(self, session: AsyncSession) -> None:
    s, other = await seed_company(session), await seed_company(session)
    await insert_row(session, s.company_id, s.fiscal_period_id, s.user_id)
    for user_id, company_id, seen in (
      (s.user_id, s.company_id, [Decimal("100000.00")]),
      (other.user_id, other.company_id, []),
      (other.user_id, s.company_id, []),
    ):
      async with company_scope(session, user_id, company_id):
        assert (await session.execute(brought_forward(s.fiscal_period_id))).scalars().all() == seen

  async def test_lets_a_member_write_in_their_own_name_upserting_the_one_row_per_period(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    member = await member_of(session, s.company_id, "member")
    async with company_scope(session, member, s.company_id):
      for amount in (50000, 75000):
        await session.execute(
          text("""
            INSERT INTO tax_loss_carryforwards (company_id, fiscal_period_id, brought_forward, updated_by) VALUES (:c, :p, :amount, :u)
            ON CONFLICT (company_id, fiscal_period_id)
            DO UPDATE SET brought_forward = EXCLUDED.brought_forward, updated_by = EXCLUDED.updated_by
          """),
          {"c": s.company_id, "p": s.fiscal_period_id, "amount": amount, "u": member},
        )
      assert (await session.execute(brought_forward(s.fiscal_period_id))).scalars().all() == [Decimal("75000.00")]

  async def test_refuses_a_viewers_write_and_a_strangers_write(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    for user_id in (await member_of(session, s.company_id, "viewer"), await insert_user(session)):
      async with company_scope(session, user_id, s.company_id):
        async with refused(session, "row-level security") as refusal:
          await session.execute(text(INSERT), {"c": s.company_id, "p": s.fiscal_period_id, "u": user_id})
      assert refusal.sqlstate == "42501"

  @pytest.mark.needs_stub("api.closing.loss_carryforward.save_loss_carryforward")
  async def test_a_write_carries_the_callers_own_name(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", str(s.company_id))
    await insert_row(session, s.company_id, s.fiscal_period_id, s.user_id)
    member = await member_of(session, s.company_id, "member")
    async with company_scope(session, member, s.company_id):
      ctx = OperationContext(session=session, company_id=s.company_id, user_id=member, log=create_logger("test"))
      outcome = await save_loss_carryforward(ctx, {"fiscal_period_id": str(s.fiscal_period_id), "brought_forward": 50000, "source": "manual"})
    assert outcome.ok
    writers = "SELECT updated_by FROM tax_loss_carryforwards WHERE fiscal_period_id = :p"
    assert await scalar(session, writers, p=s.fiscal_period_id) == member

  async def test_lets_a_viewer_read_but_not_change_a_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_row(session, s.company_id, s.fiscal_period_id, s.user_id)
    viewer = await member_of(session, s.company_id, "viewer")
    async with company_scope(session, viewer, s.company_id):
      assert (await session.execute(brought_forward(s.fiscal_period_id))).scalars().all() == [Decimal("100000.00")]
      async with refused(session, "row-level security") as refusal:
        await session.execute(
          update(TaxLossCarryforward)
          .where(TaxLossCarryforward.id == row_id)
          .values(brought_forward=1, updated_by=viewer)
          .execution_options(synchronize_session=False)
        )
    assert refusal.sqlstate == "42501"


class TestTaxLossCarryforwardsConstraintsAndAudit:
  async def test_keeps_one_row_per_company_and_rakenskapsar_one_per_year_across_years(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_row(session, s.company_id, s.fiscal_period_id, s.user_id)
    async with refused(session, "period_key"):
      await insert_row(session, s.company_id, s.fiscal_period_id, s.user_id)
    next_year = await insert_fiscal_period(session, s.user_id, s.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))
    assert await insert_row(session, s.company_id, next_year, s.user_id)

  async def test_refuses_a_fiscal_period_of_another_company(self, session: AsyncSession) -> None:
    own, other = await seed_company(session), await seed_company(session)
    async with refused(session, "fiscal_period_fkey"):
      await insert_row(session, own.company_id, other.fiscal_period_id, own.user_id)

  @pytest.mark.parametrize(
    ("values", "constraint"),
    [
      pytest.param({"brought_forward": -1}, "brought_forward_check", id="a negative deficit brought forward"),
      pytest.param({"amount_block_reduction": 80000, "group_block_reduction": 30000}, "reductions_check", id="spärrar above what was brought forward"),
      pytest.param({"carried_forward": -5}, "carried_forward_check", id="a negative carried-forward deficit"),
      pytest.param(
        {"ownership_change_date": CHANGE_DATE, "ownership_change_source": "manual"}, "ownership_change_check", id="an ownership change date without a spärr"
      ),
      pytest.param({"amount_block_applies": True}, "ownership_change_check", id="a spärr without a date"),
      pytest.param({"ownership_change_date": CHANGE_DATE, "amount_block_applies": True}, "ownership_source_check", id="a date without its source"),
      pytest.param({"acquisition_cost": 1000}, "amount_block_basis_check", id="an utgift without a beloppsspärr"),
      pytest.param(
        {"ownership_change_date": CHANGE_DATE, "ownership_change_source": "manual", "group_block_applies": True},
        "group_block_end_check",
        id="a koncernbidragsspärr without its last year",
      ),
      pytest.param({"source": "guess"}, "source_check", id="an unknown source"),
    ],
  )
  async def test_refuses(self, session: AsyncSession, values: dict[str, Any], constraint: str) -> None:
    s = await seed_company(session)
    async with refused(session, constraint):
      await insert_row(session, s.company_id, s.fiscal_period_id, s.user_id, **values)

  async def test_accepts_an_ownership_change_with_both_sparrar_entered_by_hand(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_row(
      session,
      s.company_id,
      s.fiscal_period_id,
      s.user_id,
      ownership_change_date=CHANGE_DATE,
      ownership_change_source="manual",
      amount_block_applies=True,
      acquisition_cost=20000,
      capital_contributions=5000,
      amount_block_reduction=55000,
      amount_block_manual=False,
      group_block_applies=True,
      group_block_last_year=2031,
      source="tax_assessment",
    )
    stored = select(TaxLossCarryforward.amount_block_reduction, TaxLossCarryforward.group_block_last_year).where(TaxLossCarryforward.id == row_id)
    assert (await session.execute(stored)).one() == (Decimal("55000.00"), 2031)

  async def test_stays_editable_after_the_rakenskapsar_is_closed(self, session: AsyncSession) -> None:
    s = await seed_company(session, is_closed=True)
    row_id = await insert_row(session, s.company_id, s.fiscal_period_id, s.user_id)
    async with company_scope(session, s.user_id, s.company_id):
      written = await session.execute(
        update(TaxLossCarryforward)
        .where(TaxLossCarryforward.id == row_id)
        .values(carried_forward=20000, updated_by=s.user_id)
        .execution_options(synchronize_session=False)
      )
    assert written.rowcount == 1  # type: ignore[attr-defined]

  async def test_writes_every_change_to_audit_log_with_the_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_row(session, s.company_id, s.fiscal_period_id, s.user_id)
    await step(session, text("UPDATE tax_loss_carryforwards SET note = 'Enligt slutskattebesked' WHERE id = :id"), {"id": row_id})
    rows = await session.execute(
      text("""
        SELECT action, company_id FROM audit_log WHERE table_name = 'tax_loss_carryforwards' AND record_id = :id
         ORDER BY created_at, xmin::text::bigint
      """),
      {"id": row_id},
    )
    assert [tuple(row) for row in rows] == [("INSERT", s.company_id), ("UPDATE", s.company_id)]
