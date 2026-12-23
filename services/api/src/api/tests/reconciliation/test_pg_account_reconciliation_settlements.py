"""Port of tests/pg/account-reconciliation-settlements.pg.test.ts (migration 20261011120000).

The one-live-settlement-per-verifikat index, the CHECKs and the freeze trigger are kept SQL and tested as they are.
Accounted's RLS (PLAN 4.1 step 4) is the company scope for reads and ledger_settlement_store for writes:
insert_ledger_settlement carries the INSERT policy (writer role, settled_by = the caller, the company's own verifikat)
and stamp_ledger_settlement_undone the UPDATE policy. People had no DELETE grant: the port's counterpart is that the
store has no delete. A settlement leaves the verifikat and the candidate reads exactly as they were: the reconciliation
reader decides what a settlement means, never the ledger.

The fixture is the shape of crm#1074: one verifikat that wrongly credits the bank account, and a rättelse booked by hand
a month later, with no bank rows.
"""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.gl_lines import get_unlinked_gl_lines
from api.companies.scoping import company_scope
from api.models.reconciliation import AccountReconciliationSettlement
from api.reconciliation import ledger_settlement_store as store
from api.reconciliation.gl_lines import get_account_gl_lines_for_matching
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_company_member, insert_posted_journal_entry, insert_user, refused, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

RLS = "row-level security"


async def wrong_and_correction(session: AsyncSession, owner: Seeded) -> tuple[UUID, UUID]:
  wrong = await insert_posted_journal_entry(
    session,
    owner,
    voucher_number=1,
    entry_date=date(2026, 3, 18),
    description="Betalning bokad en gång för mycket",
    lines=[Line("2440", debit_amount=1250), Line("1930", credit_amount=1250)],
  )
  correction = await insert_posted_journal_entry(
    session,
    owner,
    voucher_number=2,
    entry_date=date(2026, 4, 21),
    description="Rättelse av betalning bokad en gång för mycket",
    lines=[Line("1930", debit_amount=1250), Line("2440", credit_amount=1250)],
  )
  return wrong, correction


async def insert_rows(session: AsyncSession, company_id: UUID, settled_by: UUID, entries: Sequence[tuple[UUID, int]], account_number: str = "1930") -> UUID:
  """insertSettlement: the superuser pool's write, past every policy."""
  settlement_id = uuid4()
  for entry_id, amount in entries:
    await session.execute(
      text("""
        INSERT INTO account_reconciliation_settlements (company_id, settlement_id, account_number, journal_entry_id, amount, settled_by)
        VALUES (:c, :s, :account, :e, :amount, :u)
      """),
      {"c": company_id, "s": settlement_id, "account": account_number, "e": entry_id, "amount": amount, "u": settled_by},
    )
  return settlement_id


async def settled_pair(session: AsyncSession, owner: Seeded) -> tuple[UUID, UUID, UUID]:
  wrong, correction = await wrong_and_correction(session, owner)
  return wrong, correction, await insert_rows(session, owner.company_id, owner.user_id, [(wrong, -1250), (correction, 1250)])


async def stamp_rows(session: AsyncSession, settlement_id: UUID, undone_by: UUID) -> None:
  await session.execute(
    text("UPDATE account_reconciliation_settlements SET undone_at = now(), undone_by = :u WHERE settlement_id = :s"), {"s": settlement_id, "u": undone_by}
  )


async def settle(session: AsyncSession, company_id: UUID, settled_by: UUID, *entries: tuple[UUID, int], settlement_id: UUID | None = None) -> str:
  """The store's insert: "" when it wrote, else the refusal."""
  written = await store.insert_ledger_settlement(
    session,
    company_id,
    settlement_id=str(settlement_id or uuid4()),
    account_number="1930",
    settled_by=settled_by,
    entries=[{"journal_entry_id": str(e), "amount": a} for e, a in entries],
  )
  assert written.ok == (written.message == "")
  return written.message


async def undo(session: AsyncSession, company_id: UUID, settlement_id: UUID, undone_by: UUID) -> list[str]:
  return await store.stamp_ledger_settlement_undone(session, company_id, "1930", str(settlement_id), undone_by)


async def visible(session: AsyncSession, settlement_id: UUID) -> int:
  model = AccountReconciliationSettlement
  return len((await session.execute(select(model.id).where(model.settlement_id == settlement_id))).all())


async def undone_by_of(session: AsyncSession, settlement_id: UUID) -> list[UUID | None]:
  found = await session.execute(text("SELECT undone_by FROM account_reconciliation_settlements WHERE settlement_id = :s"), {"s": settlement_id})
  return list(found.scalars())


class TestAccountReconciliationSettlementsAccess:
  async def test_lets_company_members_read_a_member_of_another_company_sees_and_writes_nothing(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    wrong, _, settlement_id = await settled_pair(session, owner)
    # A full member, but of ANOTHER company.
    other = await seed_company(session)

    async with company_scope(session, owner.user_id, owner.company_id):
      assert await visible(session, settlement_id) == 2
    async with company_scope(session, other.user_id, other.company_id):
      assert await visible(session, settlement_id) == 0
    async with company_scope(session, other.user_id, owner.company_id):
      assert await visible(session, settlement_id) == 0

    async with as_user(session, other.user_id, other.company_id):
      # Cannot settle in a company they do not belong to.
      assert RLS in await settle(session, owner.company_id, other.user_id, (wrong, -1250))
      # Cannot undo there either: the row is invisible, so nothing is touched.
      assert await undo(session, owner.company_id, settlement_id, other.user_id) == []
    assert await undone_by_of(session, settlement_id) == [None, None]

  async def test_refuses_a_row_in_the_own_company_that_names_another_companys_verifikat(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    other = await seed_company(session)
    foreign_wrong, _ = await wrong_and_correction(session, other)

    async with as_user(session, owner.user_id, owner.company_id):
      assert RLS in await settle(session, owner.company_id, owner.user_id, (foreign_wrong, -1250))

  async def test_lets_viewers_read_but_not_settle_or_undo(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    wrong, _, settlement_id = await settled_pair(session, owner)
    viewer = await insert_user(session)
    await insert_company_member(session, owner.company_id, viewer, "viewer")

    async with company_scope(session, viewer, owner.company_id):
      assert await visible(session, settlement_id) == 2

    async with as_user(session, viewer, owner.company_id):
      assert RLS in await settle(session, owner.company_id, viewer, (wrong, -1250))
      assert await undo(session, owner.company_id, settlement_id, viewer) == []
    assert await undone_by_of(session, settlement_id) == [None, None]

  async def test_lets_a_member_settle_and_undo_as_themselves_never_as_someone_else_and_never_delete(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    wrong, correction = await wrong_and_correction(session, owner)
    member = await insert_user(session)
    await insert_company_member(session, owner.company_id, member, "member")

    settlement_id = uuid4()
    async with as_user(session, member, owner.company_id):
      assert RLS in await settle(session, owner.company_id, owner.user_id, (wrong, -1250))

      assert await settle(session, owner.company_id, member, (wrong, -1250), (correction, 1250), settlement_id=settlement_id) == ""
      assert await undone_by_of(session, settlement_id) == [None, None]

      with pytest.raises(RuntimeError, match=RLS):
        await undo(session, owner.company_id, settlement_id, owner.user_id)
      assert await undone_by_of(session, settlement_id) == [None, None]

      assert sorted(await undo(session, owner.company_id, settlement_id, member)) == sorted([str(wrong), str(correction)])
    assert await undone_by_of(session, settlement_id) == [member, member]

    # No DELETE grant for people: the store has no delete.
    assert not [name for name in vars(store) if "delete" in name.lower()]

  async def test_is_reachable_by_the_service_role(self, session: AsyncSession) -> None:
    """The v1 and MCP doors: a session without a user, which no policy filtered."""
    owner = await seed_company(session)
    wrong, correction = await wrong_and_correction(session, owner)
    settlement_id = uuid4()

    assert await settle(session, owner.company_id, owner.user_id, (wrong, -1250), (correction, 1250), settlement_id=settlement_id) == ""
    assert len(await undo(session, owner.company_id, settlement_id, owner.user_id)) == 2
    assert await undone_by_of(session, settlement_id) == [owner.user_id, owner.user_id]


class TestAccountReconciliationSettlementsConstraints:
  async def test_keeps_a_verifikat_in_at_most_one_live_settlement_per_account_an_undone_one_frees_it(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    wrong, correction, first = await settled_pair(session, owner)
    async with refused(session, "ux_account_reconciliation_settlements_active|duplicate key"):
      await insert_rows(session, owner.company_id, owner.user_id, [(wrong, -1250)])
    # The same verifikat on another ledger account is its own statement.
    await insert_rows(session, owner.company_id, owner.user_id, [(wrong, 1250)], "2440")

    await stamp_rows(session, first, owner.user_id)
    await insert_rows(session, owner.company_id, owner.user_id, [(wrong, -1250), (correction, 1250)])

  async def test_accepts_only_a_four_digit_account_number_and_an_undo_stamp_that_carries_its_time(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    wrong, _ = await wrong_and_correction(session, owner)
    async with refused(session, "account_number_check"):
      await insert_rows(session, owner.company_id, owner.user_id, [(wrong, -1250)], "bank")
    settlement_id = await insert_rows(session, owner.company_id, owner.user_id, [(wrong, -1250)])
    async with refused(session, "account_reconciliation_settlements_undo_stamp"):
      await session.execute(
        text("UPDATE account_reconciliation_settlements SET undone_by = :u WHERE settlement_id = :s"), {"s": settlement_id, "u": owner.user_id}
      )

  async def test_freezes_everything_but_the_undo_stamp_and_the_stamp_once_it_is_set(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    wrong, correction, settlement_id = await settled_pair(session, owner)

    async def update(assignment: str, **params: Any) -> None:
      await session.execute(
        text(f"UPDATE account_reconciliation_settlements SET {assignment} WHERE settlement_id = :s AND journal_entry_id = :wrong"),
        {"s": settlement_id, "wrong": wrong, **params},
      )

    async with refused(session, "append-only"):
      await update("amount = 0")
    async with refused(session, "append-only"):
      await update("journal_entry_id = :e", e=correction)
    someone = await insert_user(session)
    async with refused(session, "append-only"):
      await update("settled_by = :u", u=someone)

    await update("undone_at = now(), undone_by = :u", u=owner.user_id)
    async with refused(session, "cannot be restored"):
      await update("undone_at = NULL, undone_by = NULL")
    async with refused(session, "cannot be restored"):
      await update("undone_at = now() + interval '1 day'")


class TestASettlementNeverTouchesTheLedger:
  async def test_leaves_both_verifikat_posted_their_lines_unchanged_and_the_candidate_reads_as_they_were(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    wrong, correction = await wrong_and_correction(session, owner)

    async def snapshot() -> dict[str, list[Any]]:
      # ctid moves with any write to the row; updated_at, which the TS compared, stands still within one transaction.
      entries = await session.execute(
        text("SELECT id, status, entry_date, description, ctid::text FROM journal_entries WHERE id = ANY(:ids) ORDER BY id"), {"ids": [wrong, correction]}
      )
      lines = await session.execute(
        text("""
          SELECT journal_entry_id, account_number, debit_amount, credit_amount, ctid::text FROM journal_entry_lines
           WHERE journal_entry_id = ANY(:ids) ORDER BY journal_entry_id, sort_order
        """),
        {"ids": [wrong, correction]},
      )
      return {
        "entries": list(entries.all()),
        "lines": list(lines.all()),
        "unlinked": sorted(await get_unlinked_gl_lines(session, owner.company_id, "1930"), key=lambda r: str(r.journal_entry_id)),
        "candidates": sorted(await get_account_gl_lines_for_matching(session, owner.company_id, "1930"), key=lambda r: str(r["journal_entry_id"])),
      }

    before = await snapshot()
    # No bank rows: both verifikat are what the ledger claims and the bank does not show.
    assert {e.status for e in before["entries"]} == {"posted"}
    assert sorted(str(r.journal_entry_id) for r in before["unlinked"]) == sorted([str(wrong), str(correction)])
    assert len(before["candidates"]) == 2
    assert sum(r.debit_amount - r.credit_amount for r in before["unlinked"]) == 0

    settlement_id = await insert_rows(session, owner.company_id, owner.user_id, [(wrong, -1250), (correction, 1250)])
    assert await snapshot() == before

    await stamp_rows(session, settlement_id, owner.user_id)
    assert await snapshot() == before
