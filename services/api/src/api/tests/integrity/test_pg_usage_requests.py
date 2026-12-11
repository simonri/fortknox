"""Port of tests/pg/usage-requests.pg.test.ts (migration 20261102204343_usage_requests_bank_accounts): members read
their own company's priced-usage requests, the kinds bank_account and ai_document are accepted where kinds are, and a
byrå client's statement can be manual.

The members' read is the CompanyScoped hook (api.companies.scoping.company_scope, PLAN 4.2), so it reads through the
ORM. Dropped under PLAN 4.1 step 4 (no RLS, no `authenticated` role; the API is the only database client): the
"write nothing" half of the first case, the member's INSERT and UPDATE refused for want of grants. The server writes
requests (POST /api/billing/usage/requests) and no route lets a member write one.
"""

from uuid import UUID

import pytest
from api.companies.scoping import company_scope
from api.models.platform import UsageRequest
from api.tests.fixtures.pg import insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_request(session: AsyncSession, company_id: UUID, kind: str = "signing") -> UUID:
  return await scalar(session, "INSERT INTO usage_requests (company_id, kind) VALUES (:c, :k) RETURNING id", c=company_id, k=kind)


class TestUsageRequests:
  async def test_lets_members_read_their_own_company_only(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    member = await insert_user(session)
    await insert_company_member(session, a.company_id, member, "member")
    id_a = await insert_request(session, a.company_id)
    await insert_request(session, b.company_id)

    async with company_scope(session, member, a.company_id):
      ids = (await session.execute(select(UsageRequest.id))).scalars().all()
    assert ids == [id_a]

  async def test_refuses_an_unknown_kind_and_an_answer_before_the_question(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    async with refused(session, "check") as unknown:
      await insert_request(session, a.company_id, "fax")
    assert unknown.constraint == "usage_requests_kind_check"
    async with refused(session, "check") as early:
      await session.execute(
        text("INSERT INTO usage_requests (company_id, kind, created_at, handled_at) VALUES (:c, 'signing', now(), now() - interval '1 day')"),
        {"c": a.company_id},
      )
    assert early.constraint == "usage_requests_check"


class TestUsageKindsAndTheManualStatus:
  async def test_takes_bank_account_and_ai_document_as_kinds_and_manual_as_a_statement_status(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    await session.execute(
      text("INSERT INTO usage_consents (company_id, kind, unit_price_ore, included) VALUES (:c, 'bank_account', 2000, 2)"), {"c": a.company_id}
    )
    await insert_request(session, a.company_id, "bank_account")
    await session.execute(
      text("""
        INSERT INTO usage_statements (company_id, period, kind, used, included, billable, unit_price_ore, amount_ore, status, reason)
        VALUES (:c, '2026-11', 'bank_account', 4, 2, 2, 2000, 4000, 'manual', 'byra_agreement'),
               (:c, '2026-11', 'ai_document', 31, 25, 0, NULL, 0, 'preview', 'no_price')
      """),
      {"c": a.company_id},
    )
    async with refused(session, "usage_statements_status_check"):
      await session.execute(
        text("""
          INSERT INTO usage_statements (company_id, period, kind, used, billable, amount_ore, status)
          VALUES (:c, '2026-12', 'signing', 1, 0, 0, 'invoiced')
        """),
        {"c": a.company_id},
      )
