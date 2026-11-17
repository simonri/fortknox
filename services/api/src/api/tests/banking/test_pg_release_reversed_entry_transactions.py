"""Port of tests/pg/release-reversed-entry-transactions.pg.test.ts (5): the storno helper
release_reversed_entry_transactions (api.transactions.service, the python_service port of the SQL function, ported
early by banking.api.02; issue #2061).

The SQL function was SECURITY INVOKER and scoped by RLS alone. Fortknox drops RLS (PLAN 4.2): the caller's company
comes from its RequestContext, and the statements filter on that company_id. So the outsider case runs the helper
with the outsider's own company (what its request context carries), and the viewer case is the storno request a
viewer sends, refused by the route's write gate before the helper runs.
"""

from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.conftest import set_role
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_company_member, insert_posted_journal_entry, insert_transaction, insert_user, scalar, seed_company
from api.transactions.service import release_reversed_entry_transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_link(session: AsyncSession, s: Seeded, transaction_id: UUID, journal_entry_id: UUID, amount: int, role: str) -> UUID:
  link_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transaction_voucher_links (id, user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
      VALUES (:id, :u, :c, :t, :je, :amount, :role)
    """),
    {"id": link_id, "u": s.user_id, "c": s.company_id, "t": transaction_id, "je": journal_entry_id, "amount": amount, "role": role},
  )
  return link_id


async def seed_residual_booking(session: AsyncSession, s: Seeded | None = None) -> tuple[Seeded, UUID, UUID, UUID]:
  """A residual booking as lib/reconciliation/residual.ts leaves it: the bank row points at the main verifikat and one
  'other' link anchors the residual."""
  s = s or await seed_company(session)
  main = await insert_posted_journal_entry(session, s, voucher_number=1, lines=[Line("6212", 1000, 0), Line("1930", 0, 1000)])
  residual = await insert_posted_journal_entry(session, s, voucher_number=2, lines=[Line("6570", 10, 0), Line("1930", 0, 10)])
  tx = await insert_transaction(session, s.company_id, s.user_id, amount=-1010, journal_entry_id=main)
  await session.execute(
    text("UPDATE transactions SET is_business = true, category = 'office', reconciliation_method = 'manual' WHERE id = :id"), {"id": tx}
  )
  await insert_link(session, s, tx, residual, -10, "other")
  return s, main, residual, tx


async def read_tx(session: AsyncSession, tx: UUID) -> dict[str, object]:
  row = (
    (await session.execute(text("SELECT journal_entry_id, is_business, category, reconciliation_method FROM transactions WHERE id = :id"), {"id": tx}))
    .mappings()
    .one()
  )
  return dict(row)


async def count_links(session: AsyncSession, tx: UUID) -> int:
  return int(await scalar(session, "SELECT count(*) FROM transaction_voucher_links WHERE transaction_id = :t", t=tx))


class TestReleaseReversedEntryTransactions:
  async def test_storno_of_the_main_verifikat_releases_the_row_whole_pointer_reset_and_the_residual_link_dropped(self, session: AsyncSession) -> None:
    s, main, residual, tx = await seed_residual_booking(session)
    assert await release_reversed_entry_transactions(session, s.company_id, main) == {"released": 1, "dropped": 1}
    assert await read_tx(session, tx) == {"journal_entry_id": None, "is_business": None, "category": None, "reconciliation_method": None}
    assert await count_links(session, tx) == 0
    # is_transaction_booked() is the SQL twin of the readers that used to disagree with the worklist.
    assert await scalar(session, "SELECT public.is_transaction_booked(:t)", t=tx) is False
    # The residual verifikat is untouched: still posted, lines intact.
    row = (
      await session.execute(
        text("SELECT je.status, (SELECT count(*) FROM journal_entry_lines l WHERE l.journal_entry_id = je.id) AS n FROM journal_entries je WHERE je.id = :id"),
        {"id": residual},
      )
    ).one()
    assert (row.status, row.n) == ("posted", 2)

  async def test_storno_of_the_residual_verifikat_touches_nothing_the_row_keeps_its_pointer_and_its_link(self, session: AsyncSession) -> None:
    s, main, residual, tx = await seed_residual_booking(session)
    assert await release_reversed_entry_transactions(session, s.company_id, residual) == {"released": 0, "dropped": 0}
    state = await read_tx(session, tx)
    assert state["journal_entry_id"] == main
    assert state["is_business"] is True
    # The 'other' link to the residual is the junction cleanup's job in reverse_entry, not this helper's.
    assert await count_links(session, tx) == 1

  async def test_leaves_a_bank_line_link_to_the_reversed_entry_itself_for_the_junction_cleanup(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await insert_posted_journal_entry(session, s, voucher_number=1)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=1000, journal_entry_id=entry)
    await session.execute(text("UPDATE transactions SET is_business = true WHERE id = :id"), {"id": tx})
    await insert_link(session, s, tx, entry, 1000, "bank_line")
    assert await release_reversed_entry_transactions(session, s.company_id, entry) == {"released": 1, "dropped": 0}
    assert (await read_tx(session, tx))["journal_entry_id"] is None
    assert await count_links(session, tx) == 1

  async def test_is_tenant_scoped_a_member_of_another_company_releases_nothing(self, session: AsyncSession) -> None:
    _, main, _, tx = await seed_residual_booking(session)
    outsider = await insert_user(session)
    other_company = await insert_company(session, outsider)
    await insert_company_member(session, other_company, outsider, "owner")
    # The outsider's request context carries its own company: the victim's rows are out of scope.
    assert await release_reversed_entry_transactions(session, other_company, main) == {"released": 0, "dropped": 0}
    assert (await read_tx(session, tx))["journal_entry_id"] == main
    assert await count_links(session, tx) == 1

  async def test_a_viewer_cannot_release_the_writer_role_gate_stops_the_write(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = Seeded(user.id, company, await scalar(session, "SELECT id FROM fiscal_periods WHERE company_id = :c", c=company) or (await _period(session, user.id, company)))
    _, main, _, tx = await seed_residual_booking(session, s)
    await set_role(session, company, user.id, "viewer")
    res = await client.post(f"/bookkeeping/journal-entries/{main}/reverse")
    assert res.status_code == 403
    assert (await read_tx(session, tx))["journal_entry_id"] == main
    assert await scalar(session, "SELECT status FROM journal_entries WHERE id = :id", id=main) == "posted"


async def _period(session: AsyncSession, user_id: UUID, company_id: UUID) -> UUID:
  from api.tests.fixtures.pg import insert_fiscal_period

  return await insert_fiscal_period(session, user_id, company_id)
