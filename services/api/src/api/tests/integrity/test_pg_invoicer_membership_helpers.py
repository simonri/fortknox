"""The shared membership checks leave the invoicer role out (Accounted migration 20261027130000 part 2, revision
0014_invoicer_membership_helpers, tenancy.delta.08).

user_company_ids() and caller_can_write_company() stay in SQL because kept triggers call them: an invoicer is no member
to caller_is_company_member, and the aa_enforce_company_writer_role trigger refuses its write with RLS's "no write
access" message, while a member's identical write goes through.
"""

from uuid import UUID

import pytest
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INSERT_ORDER = text("INSERT INTO sales_orders (company_id, user_id, customer_id) VALUES (:c, :u, :cu) RETURNING id")


async def _customer(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  return (
    await session.execute(text("INSERT INTO customers (company_id, user_id, name) VALUES (:c, :u, 'Acme AB') RETURNING id"), {"c": company_id, "u": user_id})
  ).scalar_one()


class TestInvoicerMembershipHelpers:
  async def test_an_invoicer_is_no_member_to_the_shared_checks_a_member_is(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoicer = await insert_user(session)
    await insert_company_member(session, s.company_id, invoicer, "invoicer")
    member = await insert_user(session)
    await insert_company_member(session, s.company_id, member, "member")
    checks = text("SELECT public.caller_is_company_member(:c), :c IN (SELECT public.user_company_ids()), public.caller_can_write_company(:c)")

    async with as_user(session, invoicer):
      assert tuple((await session.execute(checks, {"c": s.company_id})).one()) == (False, False, False)
    async with as_user(session, member):
      assert tuple((await session.execute(checks, {"c": s.company_id})).one()) == (True, True, True)

  async def test_the_writer_role_trigger_refuses_an_invoicers_write_and_lets_a_member_through(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer_id = await _customer(session, s.company_id, s.user_id)
    invoicer = await insert_user(session)
    await insert_company_member(session, s.company_id, invoicer, "invoicer")
    member = await insert_user(session)
    await insert_company_member(session, s.company_id, member, "member")

    async with as_user(session, invoicer, s.company_id):
      async with refused(session, "no write access") as refusal:
        await session.execute(INSERT_ORDER, {"c": s.company_id, "u": invoicer, "cu": customer_id})
    assert refusal.sqlstate == "42501"

    async with as_user(session, member, s.company_id):
      inserted = (await session.execute(INSERT_ORDER, {"c": s.company_id, "u": member, "cu": customer_id})).scalar_one()
    assert inserted is not None
