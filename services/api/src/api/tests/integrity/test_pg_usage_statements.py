"""Port of tests/pg/usage-statements.pg.test.ts (migration 20261102164704_usage_statements): members read their own
company's acceptances and statements, one open acceptance per company and kind, one statement per company, month and
kind, and a statement's amount is always the unit price times what is billable.

The members' reads are the CompanyScoped hook (api.companies.scoping.company_scope, PLAN 4.2), so they read through
the ORM. Dropped under PLAN 4.1 step 4 (no RLS, no `authenticated` role; the API is the only database client): the
"write nothing" halves of the two read cases, a member's INSERT and UPDATE refused for want of grants. The server
writes both tables and no route lets a member write either.
"""

from uuid import UUID

import pytest
from api.companies.scoping import company_scope
from api.models.platform import UsageConsent, UsageStatement
from api.tests.fixtures.pg import insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_statement(
  session: AsyncSession,
  company_id: UUID,
  *,
  period: str = "2026-10",
  kind: str = "bank_payment",
  used: int = 14,
  included: int | None = 10,
  billable: int = 4,
  unit_price_ore: int | None = 200,
  amount_ore: int = 800,
  status: str = "preview",
  stripe_invoice_item_id: str | None = None,
) -> UUID:
  return await scalar(
    session,
    """
      INSERT INTO usage_statements
        (company_id, period, kind, used, included, billable, unit_price_ore, amount_ore, status, stripe_invoice_item_id)
      VALUES (:c, :period, :kind, :used, :included, :billable, :unit_price_ore, :amount_ore, :status, :item)
      RETURNING id
    """,
    c=company_id,
    period=period,
    kind=kind,
    used=used,
    included=included,
    billable=billable,
    unit_price_ore=unit_price_ore,
    amount_ore=amount_ore,
    status=status,
    item=stripe_invoice_item_id,
  )


async def insert_consent(
  session: AsyncSession, company_id: UUID, *, kind: str = "bank_payment", accepted_by: UUID | None = None, revoked: bool = False
) -> UUID:
  return await scalar(
    session,
    """
      INSERT INTO usage_consents (company_id, kind, unit_price_ore, included, accepted_by, revoked_at)
      VALUES (:c, :kind, 200, 10, :accepted_by, CASE WHEN :revoked THEN now() END)
      RETURNING id
    """,
    c=company_id,
    kind=kind,
    accepted_by=accepted_by,
    revoked=revoked,
  )


class TestUsageConsents:
  async def test_lets_members_read_their_own_company_only(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    member = await insert_user(session)
    await insert_company_member(session, a.company_id, member, "admin")
    id_a = await insert_consent(session, a.company_id, accepted_by=member)
    await insert_consent(session, b.company_id)

    async with company_scope(session, member, a.company_id):
      ids = (await session.execute(select(UsageConsent.id))).scalars().all()
    assert ids == [id_a]

  async def test_keeps_one_open_acceptance_per_company_and_kind_and_the_closed_ones_beside_it(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    await insert_consent(session, a.company_id, revoked=True)
    await insert_consent(session, a.company_id, revoked=True)
    await insert_consent(session, a.company_id)
    await insert_consent(session, a.company_id, kind="peppol_send")
    async with refused(session, "usage_consents_one_open"):
      await insert_consent(session, a.company_id)

  async def test_refuses_an_acceptance_of_nothing_or_closed_by_someone_at_no_time(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    async with refused(session, "check") as free:
      await session.execute(
        text("INSERT INTO usage_consents (company_id, kind, unit_price_ore, included) VALUES (:c, 'bank_payment', 0, 10)"), {"c": a.company_id}
      )
    assert free.constraint == "usage_consents_unit_price_ore_check"
    user = await insert_user(session)
    async with refused(session, "usage_consents_revoked_shape"):
      await session.execute(
        text("INSERT INTO usage_consents (company_id, kind, unit_price_ore, included, revoked_by) VALUES (:c, 'bank_payment', 200, 10, :u)"),
        {"c": a.company_id, "u": user},
      )


class TestUsageStatements:
  async def test_lets_members_read_their_own_company_only(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    id_a = await insert_statement(session, a.company_id)
    await insert_statement(session, b.company_id)
    member = await insert_user(session)
    await insert_company_member(session, a.company_id, member, "member")

    async with company_scope(session, member, a.company_id):
      ids = (await session.execute(select(UsageStatement.id))).scalars().all()
    assert ids == [id_a]

  async def test_keeps_one_statement_per_company_month_and_kind(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    await insert_statement(session, a.company_id, kind="bank_payment")
    await insert_statement(session, a.company_id, kind="peppol_send", used=12, billable=2, unit_price_ore=100, amount_ore=200)
    await insert_statement(session, a.company_id, kind="bank_payment", period="2026-11")
    async with refused(session, "usage_statements_company_period_kind_key"):
      await insert_statement(session, a.company_id, kind="bank_payment")

  async def test_refuses_an_amount_that_is_not_the_unit_price_times_what_is_billable(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    async with refused(session, "usage_statements_amount_shape"):
      await insert_statement(session, a.company_id, amount_ore=801)
    async with refused(session, "usage_statements_amount_shape"):
      await insert_statement(session, a.company_id, kind="kivra_send", unit_price_ore=None, included=None, amount_ore=800)
    await insert_statement(session, a.company_id, kind="kivra_send", unit_price_ore=None, included=None, billable=0, amount_ore=0)

  async def test_refuses_a_billed_statement_without_its_stripe_line_and_a_malformed_month_or_kind(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    async with refused(session, "usage_statements_billed_shape"):
      await insert_statement(session, a.company_id, status="billed")
    await insert_statement(session, a.company_id, status="billed", stripe_invoice_item_id="ii_1")
    async with refused(session, "check") as month:
      await insert_statement(session, a.company_id, period="2026-13")
    assert month.constraint == "usage_statements_period_check"
    async with refused(session, "check") as kind:
      await insert_statement(session, a.company_id, kind="fax")
    assert kind.constraint == "usage_statements_kind_check"
