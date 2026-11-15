"""Port of tests/pg/securitydefiner_write_rpc_tenant_guards.pg.test.ts
(20260619130100_securitydefiner_write_rpc_tenant_guards.sql).

Four SECURITY DEFINER write RPCs were executable by `authenticated`, so without an in-function tenant guard a
signed-in user could call them with another company's p_company_id. The guard requires membership of p_company_id for
a signed-in caller (42501) and lets the trusted server path (no user: Accounted's service role, MCP, API-key and
migration paths) through. Accounted's `callAsUser` (claims + SET LOCAL ROLE authenticated) is as_user; `callBare`
(no claims) is the session with no user.

- needs_stub: mark_entry_as_opening_balance (import_export, api.sie.service) and rotate_company_inbox (purchasing,
  api.supplier_invoices.service).
- dropped: the reserve_voucher_range / release_voucher_range cases (two tenant-guard cases and the four
  'voucher-range RPCs: period-lock + sequence-integrity guards' cases). Both RPCs are dropped (db_objects disposition
  drop): old SIE import RPCs with no TS or SQL caller left; voucher numbering goes through the ported SIE writer.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.sie.service import mark_entry_as_opening_balance
from api.supplier_invoices.service import rotate_company_inbox
from api.tests.fixtures.pg import Seeded, as_user, commit_checks, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def outcome(session: AsyncSession, call: Any) -> BaseException | None:
  """Accounted's probes: run the call in a transaction of its own that is always rolled back, and return what it raised
  (None when it succeeded)."""
  try:
    async with session.begin_nested() as probe:
      await call()
      await probe.rollback()
  except Exception as error:  # noqa: BLE001 - the probe returns whatever the RPC raised
    return error
  return None


async def insert_posted_manual_ib(session: AsyncSession, seeded: Seeded) -> UUID:
  """A posted bank-account IB usable by mark_entry_as_opening_balance."""
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
      VALUES (:id, :u, :c, :fp, :n, 'A', '2026-01-01', 'Ingående balanser 2026', 'manual', 'draft')
    """),
    {"id": entry_id, "u": seeded.user_id, "c": seeded.company_id, "fp": seeded.fiscal_period_id, "n": 1 + uuid4().int % 100000},
  )
  await session.execute(
    text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:id, '1930', 5000, 0), (:id, '2099', 0, 5000)"),
    {"id": entry_id},
  )
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
  await commit_checks(session)
  return entry_id


def sqlstate(error: BaseException | None) -> str | None:
  return getattr(error, "sqlstate", None)


class TestSecurityDefinerWriteRpcsTenantIsolationGuard:
  @pytest.mark.needs_stub("api.sie.service.mark_entry_as_opening_balance")
  async def test_mark_entry_as_opening_balance_blocks_cross_company_passes_own_bypasses_for_no_claims(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    entry_a = await insert_posted_manual_ib(session, a)

    # userA (member of A only) targeting companyB: 42501 before any work.
    async with as_user(session, a.user_id):
      cross = await outcome(session, lambda: mark_entry_as_opening_balance(session, b.company_id, entry_a))
    assert sqlstate(cross) == "42501"

    # Own company, owner of A, valid posted manual IB: full success.
    async with as_user(session, a.user_id):
      own = await outcome(session, lambda: mark_entry_as_opening_balance(session, a.company_id, entry_a))
    assert own is None

    # The trusted server path cross-referencing companyB with A's entry: the guard is bypassed and a NON-guard domain
    # error follows ("Journal entry not found": the entry is not in companyB).
    bare = await outcome(session, lambda: mark_entry_as_opening_balance(session, b.company_id, entry_a))
    assert sqlstate(bare) != "42501"

  @pytest.mark.needs_stub("api.supplier_invoices.service.rotate_company_inbox")
  async def test_rotate_company_inbox_blocks_cross_company_passes_own_bypasses_for_no_claims(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)

    async with as_user(session, a.user_id):
      cross = await outcome(session, lambda: rotate_company_inbox(session, b.company_id))
    assert sqlstate(cross) == "42501"

    # Own company, owner of A: succeeds (creates an active inbox row).
    async with as_user(session, a.user_id):
      own = await outcome(session, lambda: rotate_company_inbox(session, a.company_id))
    assert own is None

    # The trusted server path cross-tenant: the tenant guard is bypassed. rotate_company_inbox is only ever called from
    # a user session, so the owner/admin check (no user: no membership) still refuses it; the bypass is proven by the
    # tenant guard's message NOT appearing.
    bare = await outcome(session, lambda: rotate_company_inbox(session, b.company_id))
    assert "caller is not a member of company" not in str(bare or "").lower()
