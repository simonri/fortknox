"""Port of tests/pg/rls-role-gate.pg.test.ts (migration 20260702093000_rls_role_gate_and_voucher_rpc_guards):

1. current_user_can_write() and the write-side RLS policies blocked `viewer` members (and non-members) from mutating
   tenant data over a direct connection, while non-viewer members could write.
2. commit_journal_entry() refuses a signed-in caller who is not a member of the target company (42501), while a member
   commits normally.

current_user_can_write is dropped with the write-side policies (drop_rls_helper); the write gate is auth's
require_write_permission (api.auth.service, stub), so its two cases assert that gate for the active company
(needs_stub). The member's customer insert runs: nothing in the database refuses it. The two commit_journal_entry
cases wait for bookkeeping's engine port (needs_stub).

Dropped under PLAN 4.1 step 4: 'blocks a viewer from INSERTing a customer under RLS' is the RLS WITH CHECK of the
customers write policy, which Fortknox does not have (customers has no writer-role trigger); routes gate it with
require_write_permission, as the two cases above assert, and the policy row is closed by the tenancy tests.
"""

import pytest
from api.auth.service import require_write_permission
from api.bookkeeping.service import commit_journal_entry
from api.tests.fixtures.pg import (
  as_user,
  insert_balanced_lines,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_user,
  seed_company,
  set_active_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestWriteAuthorizationRoleGate:
  @pytest.mark.needs_stub("api.auth.service.require_write_permission")
  async def test_the_write_gate_is_open_for_a_non_viewer_member(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)  # owner
    await set_active_company(session, seeded.user_id, seeded.company_id)
    async with as_user(session, seeded.user_id):
      assert (await require_write_permission(session, seeded.user_id)).ok is True

  @pytest.mark.needs_stub("api.auth.service.require_write_permission")
  async def test_the_write_gate_is_closed_for_a_viewer_member(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await insert_company_member(session, company_id, user_id, "viewer")
    await set_active_company(session, user_id, company_id)
    async with as_user(session, user_id):
      assert (await require_write_permission(session, user_id)).ok is False

  async def test_lets_a_non_viewer_member_insert_a_customer(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)  # owner
    await set_active_company(session, seeded.user_id, seeded.company_id)
    async with as_user(session, seeded.user_id):
      rows = await session.execute(
        text("INSERT INTO customers (company_id, user_id, name) VALUES (:c, :u, 'Acme AB') RETURNING id"),
        {"c": seeded.company_id, "u": seeded.user_id},
      )
      assert len(rows.all()) == 1


class TestCommitJournalEntryTenantGuard:
  @pytest.mark.needs_stub("api.bookkeeping.service.commit_journal_entry")
  async def test_lets_a_member_commit_their_own_draft_and_assigns_a_voucher_number(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, seeded)
    await insert_balanced_lines(session, entry_id)
    async with as_user(session, seeded.user_id):
      result = await commit_journal_entry(session, seeded.company_id, entry_id)
    assert int(result["voucher_number"]) > 0

  @pytest.mark.needs_stub("api.bookkeeping.service.commit_journal_entry")
  async def test_blocks_an_authenticated_non_member_from_committing_another_company_draft(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, seeded)
    await insert_balanced_lines(session, entry_id)

    outsider = await insert_user(session)
    async with as_user(session, outsider):
      with pytest.raises(Exception, match="^CASH_ACCOUNT_COMPANY_WRITE_DENIED$") as raised:  # noqa: PT011 - the RPC's error, read by its sqlstate
        await commit_journal_entry(session, seeded.company_id, entry_id)
    assert getattr(raised.value, "sqlstate", None) == "42501"
