"""Port of tests/pg/account-reconciliations.pg.test.ts (migration 20260823140000_account_reconciliations).

The account_key CHECK, the one-active-per-date partial unique index (a reopened row frees the slot) and the reopen pair
CHECK are kept SQL and tested as they are. Accounted's RLS (PLAN 4.1 step 4) is the company scope for reads and
reconciliation's signoff_store for writes: insert_signoff carries the INSERT policy (writer role, signed_by = the
caller) and stamp_reopen the UPDATE policy's writer predicate. There was no DELETE policy, so a member's DELETE touched
nothing; the table has no delete trigger, so the port's counterpart is that no write path deletes: the store has no
delete function and no route deletes a sign-off.
"""

from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.reconciliation import AccountReconciliation
from api.reconciliation import signoff_store
from api.reconciliation.account_endpoints import router as account_router
from api.reconciliation.endpoints import router as attachments_router
from api.tests.fixtures.pg import as_user, insert_cash_account, insert_company_member, insert_user, refused, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_signoff_row(
  session: AsyncSession, company_id: UUID, signed_by: UUID, *, account_key: str = "skattekonto", through_date: str = "2026-07-31"
) -> UUID:
  """insertSignoff: the superuser pool's write, past every policy."""
  row_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO account_reconciliations
        (id, company_id, account_key, through_date, external_balance, ledger_balance, unexplained_difference, signed_by)
      VALUES (:id, :c, :key, CAST(CAST(:d AS text) AS date), 100.00, 100.00, 0, :u)
    """),
    {"id": row_id, "c": company_id, "key": account_key, "d": through_date, "u": signed_by},
  )
  return row_id


def signoff_input(signed_by: UUID, through_date: str) -> dict[str, object]:
  return {"account_key": "skattekonto", "through_date": through_date, "signed_by": str(signed_by)}


async def visible(session: AsyncSession, row_id: UUID) -> int:
  return len((await session.execute(select(AccountReconciliation.id).where(AccountReconciliation.id == row_id))).all())


class TestAccountReconciliationsAccess:
  async def test_lets_company_members_read_strangers_see_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_signoff_row(session, s.company_id, s.user_id)
    stranger = await insert_user(session)

    async with company_scope(session, s.user_id, s.company_id):
      assert await visible(session, row_id) == 1
    async with company_scope(session, stranger, s.company_id):
      assert await visible(session, row_id) == 0

  async def test_lets_viewers_read_but_not_sign(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_signoff_row(session, s.company_id, s.user_id)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")

    async with company_scope(session, viewer, s.company_id):
      assert await visible(session, row_id) == 1
      with pytest.raises(RuntimeError, match="row-level security"):
        await signoff_store.insert_signoff(session, s.company_id, signoff_input(viewer, "2026-08-31"))

  async def test_lets_members_sign_as_themselves_but_not_as_someone_else(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    member = await insert_user(session)
    await insert_company_member(session, s.company_id, member, "member")

    async with company_scope(session, member, s.company_id):
      inserted = await signoff_store.insert_signoff(session, s.company_id, signoff_input(member, "2026-08-31"))
      assert inserted["id"]
      with pytest.raises(RuntimeError, match="row-level security"):
        await signoff_store.insert_signoff(session, s.company_id, signoff_input(s.user_id, "2026-09-30"))

  async def test_lets_members_stamp_a_reopen_but_never_delete(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_signoff_row(session, s.company_id, s.user_id)

    async with company_scope(session, s.user_id, s.company_id):
      reopened = await signoff_store.stamp_reopen(session, s.company_id, str(row_id), reopened_by=s.user_id, reason="sen rad")
    assert reopened is not None
    assert reopened["reopened_at"] is not None

    # No DELETE policy: no write path deletes a sign-off (no store function, no route), so the row stays.
    assert not [name for name in vars(signoff_store) if "delete" in name.lower()]
    deleting = [
      route.path  # type: ignore[attr-defined]
      for route in [*account_router.routes, *attachments_router.routes]
      if "DELETE" in getattr(route, "methods", set()) and "signoff" in route.path  # type: ignore[attr-defined]
    ]
    assert deleting == []
    assert (await session.execute(text("SELECT count(*) FROM account_reconciliations WHERE id = :id"), {"id": row_id})).scalar_one() == 1

  async def test_a_viewer_cannot_stamp_a_reopen(self, session: AsyncSession) -> None:
    """The UPDATE policy's other half (owner/admin/member only), which the reopen above passes: a viewer's stamp
    matched no row."""
    s = await seed_company(session)
    row_id = await insert_signoff_row(session, s.company_id, s.user_id)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")

    async with as_user(session, viewer, s.company_id):
      assert await signoff_store.stamp_reopen(session, s.company_id, str(row_id), reopened_by=viewer, reason="sen rad") is None

  async def test_a_member_of_another_company_can_neither_sign_nor_reopen_here(self, session: AsyncSession) -> None:
    """The write policies' company half: membership of the row's own company, not of any company."""
    s = await seed_company(session)
    row_id = await insert_signoff_row(session, s.company_id, s.user_id)
    other = await seed_company(session)

    async with as_user(session, other.user_id, other.company_id):
      with pytest.raises(RuntimeError, match="row-level security"):
        await signoff_store.insert_signoff(session, s.company_id, signoff_input(other.user_id, "2026-08-31"))
      assert await signoff_store.stamp_reopen(session, s.company_id, str(row_id), reopened_by=other.user_id, reason="x") is None
    reopened = (await session.execute(text("SELECT reopened_at FROM account_reconciliations WHERE id = :id"), {"id": row_id})).scalar_one()
    assert reopened is None


class TestAccountReconciliationsConstraints:
  async def test_rejects_an_account_key_that_is_not_bank_uuid_skattekonto_or_manual_nnnn(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "(?i)account_key"):
      await insert_signoff_row(session, s.company_id, s.user_id, account_key="1930")
    async with refused(session, "(?i)account_key"):
      await insert_signoff_row(session, s.company_id, s.user_id, account_key="bank:not-a-uuid")
    cash_id = await insert_cash_account(session, s.company_id, "1930")
    assert await insert_signoff_row(session, s.company_id, s.user_id, account_key=f"bank:{cash_id}")
    assert await insert_signoff_row(session, s.company_id, s.user_id, account_key="manual:1910")

  async def test_allows_one_active_signoff_per_account_and_date_a_reopened_one_frees_the_slot(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    first = await insert_signoff_row(session, s.company_id, s.user_id, through_date="2026-07-31")
    async with refused(session, "ux_account_reconciliations_active|duplicate key"):
      await insert_signoff_row(session, s.company_id, s.user_id, through_date="2026-07-31")
    # A different existing account on the same date is fine.
    cash_id = await insert_cash_account(session, s.company_id, "1930")
    assert await insert_signoff_row(session, s.company_id, s.user_id, account_key=f"bank:{cash_id}", through_date="2026-07-31")

    await session.execute(text("UPDATE account_reconciliations SET reopened_at = now(), reopened_by = :u WHERE id = :id"), {"id": first, "u": s.user_id})
    assert await insert_signoff_row(session, s.company_id, s.user_id, through_date="2026-07-31")

  async def test_requires_reopened_at_and_reopened_by_together(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_signoff_row(session, s.company_id, s.user_id)
    async with refused(session, "(?i)account_reconciliations_reopen_pair"):
      await session.execute(text("UPDATE account_reconciliations SET reopened_at = now() WHERE id = :id"), {"id": row_id})
