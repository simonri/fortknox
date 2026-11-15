"""Port of tests/pg/gl_lines_rpc_tenant_guard.pg.test.ts (20260611120000_gl_lines_rpc_tenant_guard.sql).

get_unlinked_gl_lines (platform, python_service: api.common.gl_lines) and get_account_gl_lines_for_matching
(reconciliation, python_service: stub) were SECURITY DEFINER and executable by anon/authenticated, so without the guard
any signed-in user could read another company's general ledger. The guard enforces membership for a signed-in caller
while the trusted server path (no user: Accounted's service role and direct connections) is untouched.

Accounted's single case asserted both RPCs in one `it`; here the matching RPC's assertions are a case of their own,
waiting for reconciliation's port (needs_stub), so the unlinked-lines half runs now.

Dropped under PLAN 4.1 step 4: 'rejects an anon (unauthenticated) caller outright: EXECUTE revoked from anon + PUBLIC'
asserts a role grant; Fortknox has no anon role and no grants.
"""

from datetime import date
from uuid import UUID

import pytest
from api.common.gl_lines import get_unlinked_gl_lines
from api.reconciliation.service import get_account_gl_lines_for_matching
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_posted_bank_journal_entry, insert_transaction, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_posted_entry(session: AsyncSession, seeded: Seeded, entry_date: date, voucher_number: int, amount: int = 1500) -> UUID:
  transaction_id = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=amount, transaction_date=entry_date)
  return await insert_posted_bank_journal_entry(
    session,
    seeded,
    transaction_id=transaction_id,
    voucher_number=voucher_number,
    entry_date=entry_date,
    description="Bank tx",
    lines=(Line("1930", debit_amount=amount), Line("2091", credit_amount=amount)),
  )


async def unlinked(session: AsyncSession, company_id: UUID) -> list[UUID]:
  return [row.journal_entry_id for row in await get_unlinked_gl_lines(session, company_id)]


async def matching(session: AsyncSession, company_id: UUID) -> list[UUID]:
  rows = await get_account_gl_lines_for_matching(session, company_id, "1930", None, None, include_matched=True)
  return [row["journal_entry_id"] for row in rows]


class TestGlLineReadRpcsTenantIsolationGuard:
  async def test_lets_a_member_read_its_own_company_but_blocks_an_authenticated_non_member(self, session: AsyncSession) -> None:
    a = await seed_company(session)  # userA is owner-member of companyA
    b = await seed_company(session)  # userB belongs to companyB only
    entry_a = await insert_posted_entry(session, a, date(2026, 3, 15), 1)

    # The trusted server path (no user): the bypass the reconciliation cron relies on. Data is visible.
    assert entry_a in await unlinked(session, a.company_id)

    # A member of company A sees A's line.
    async with as_user(session, a.user_id):
      assert entry_a in await unlinked(session, a.company_id)

    # A member of company B probing company A gets nothing: the cross-tenant read the guard closes.
    async with as_user(session, b.user_id):
      assert await unlinked(session, a.company_id) == []

  @pytest.mark.needs_stub("api.reconciliation.service.get_account_gl_lines_for_matching")
  async def test_lets_a_member_read_its_own_company_but_blocks_an_authenticated_non_member_for_matching(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    entry_a = await insert_posted_entry(session, a, date(2026, 3, 15), 1)

    async with as_user(session, a.user_id):
      assert entry_a in await matching(session, a.company_id)

    async with as_user(session, b.user_id):
      assert await matching(session, a.company_id) == []
