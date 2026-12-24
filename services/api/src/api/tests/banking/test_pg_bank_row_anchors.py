"""Port of tests/pg/bank-row-anchors.pg.test.ts (28 with its parameters): public.bank_row_anchors is the one answer to
"does a live verifikat book this bank row?", and public.open_bank_rows is its complement with the triage: not ignored, not
private, no anchor. Each shape of a row goes through the views, public.is_transaction_booked and the bank status, and they
must say the same.

An anchor at a reversed verifikat books nothing, with one exception this file pins: when a posted correction of that
verifikat books on a bank account, the row's money is on the ledger through the correction (such rows exist from before a
correction was refused from moving a bank leg; correct_entry also logs a failed relink and carries on), and offering the row
for booking would book the same money twice.

The PostgREST computed column is_booked has no counterpart: Fortknox's lists filter with booked_filter, asked here in its
place."""

import re
from decimal import Decimal
from uuid import UUID

import pytest
from api.cash_accounts.ledger_suggestions import cash_account_booked_rows
from api.reconciliation.bank_facts import get_bank_reconciliation_facts
from api.reconciliation.bank_reconciliation import unlink_reconciliation
from api.tests.banking.pg_world import rows, scalar, subset
from api.tests.fixtures.bank_row_shapes import (
  AMOUNT,
  DATE,
  SHAPES,
  Books,
  Shape,
  bank_lines,
  books,
  correction_of,
  entry,
  link,
  payment,
  reverse,
  row,
  set_pointer,
)
from api.tests.fixtures.nested_plans import main_tree_scans, statement_plans
from api.tests.fixtures.pg import as_user, insert_posted_bank_journal_entry, insert_transaction
from api.transactions.unbooked import booked_filter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def open_rows(session: AsyncSession, company_id: UUID) -> list[UUID]:
  return [r["id"] for r in await rows(session, "SELECT id FROM open_bank_rows WHERE company_id = :c", c=company_id)]


@pytest.mark.parametrize("shape", list(SHAPES))
async def test_the_view_the_filter_the_function_and_the_bank_status_give_one_answer(session: AsyncSession, shape: Shape) -> None:
  expected = SHAPES[shape]
  b = await books(session)
  tx = await row(session, b, shape, AMOUNT)

  async with as_user(session, b.user_id, b.company_id):
    booked = await scalar(session, "SELECT public.is_transaction_booked(:t)", t=tx)
    anchors = await rows(session, "SELECT transaction_id FROM bank_row_anchors WHERE company_id = :c", c=b.company_id)
    listed = await rows(session, f"SELECT id FROM transactions WHERE company_id = :c AND {booked_filter()}", c=b.company_id)
    unbooked = await open_rows(session, b.company_id)
    facts = await get_bank_reconciliation_facts(session, b.company_id, "1930", "SEK", str(b.cash), True, "2026-01-01", "2026-12-31")

  assert booked is expected.booked
  assert {r["transaction_id"] for r in anchors} == ({tx} if expected.booked else set())
  assert [r["id"] for r in listed] == ([tx] if expected.booked else [])
  assert unbooked == ([tx] if expected.open else [])
  assert (facts["bank"]["matched_count"], facts["bank"]["unmatched_count"]) == (
    1 if expected.booked else 0,
    1 if not expected.booked and shape != "ignored" else 0,
  )


class TestAnAnchorReadsInsideTheRowsCompany:
  async def test_a_payment_row_of_another_company_naming_this_row_anchors_nothing(self, session: AsyncSession) -> None:
    b = await books(session)
    other = await books(session)
    tx = await row(session, b, "free", AMOUNT)
    await payment(session, other, tx, await entry(session, other, AMOUNT), AMOUNT)

    # No user in the context, as the service role: only the view's join stands here.
    assert await open_rows(session, b.company_id) == [tx]


class TestTheViewsStayTheTable:
  @pytest.mark.parametrize("view", ["open_bank_rows", "unbooked_bank_rows"])
  async def test_carries_every_column_of_transactions_a_new_column_is_added_at_the_end_of_the_view(self, session: AsyncSession, view: str) -> None:
    async def columns(name: str) -> set[str]:
      sql = "SELECT column_name::text AS name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :n"
      return {r["name"] for r in await rows(session, sql, n=name)}

    table = await columns("transactions")
    assert table
    assert await columns(view) == table


class TestTheShapeKeepsItsPlan:
  # Arms with a join or a WHERE cannot take the row's id, and the anchors of the whole company get built per pass or per row:
  # the bench read that at 2,544 ms for a month count. Small tables plan any way they like, so this reads the view's text.
  async def test_bank_row_anchors_has_four_arms_with_no_where_and_one_join_to_journal_entries(self, session: AsyncSession) -> None:
    definition = await scalar(session, "SELECT pg_get_viewdef('public.bank_row_anchors'::regclass, true)")
    arms = definition[definition.index("FROM (") : definition.rindex(") a")]
    assert arms.count("UNION ALL") == 3
    assert not re.search(r"WHERE|JOIN", arms)
    assert definition.count("JOIN journal_entries") == 1
    assert "e.company_id = a.company_id" in definition

  async def test_a_stale_pointer_is_found_from_the_verifikat_no_longer_posted_through_its_partial_index(self, session: AsyncSession) -> None:
    definition = await scalar(session, "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = 'idx_journal_entries_company_not_posted'")
    assert definition is not None
    assert re.search(r"\(company_id, id\) WHERE \(\(?status\)?(::text)? <> 'posted'", definition)


async def stale_link(session: AsyncSession, b: Books) -> UUID:
  tx = await insert_transaction(session, b.company_id, b.user_id, transaction_date=DATE, amount=AMOUNT, cash_account_id=b.cash)
  reversed_entry = await entry(session, b, AMOUNT)
  await set_pointer(session, tx, reversed_entry)
  await session.execute(text("UPDATE transactions SET reconciliation_method = 'auto_exact' WHERE id = :t"), {"t": tx})
  await reverse(session, reversed_entry)
  return tx


async def method(session: AsyncSession, tx: UUID) -> str | None:
  return await scalar(session, "SELECT reconciliation_method FROM transactions WHERE id = :t", t=tx)


class TestAPointerWrittenOnTheRowsOwnBookingClearsTheMethod:
  async def test_a_booking_from_the_row_over_a_stale_link_leaves_no_method_so_koppla_bort_cannot_detach_it(self, session: AsyncSession) -> None:
    b = await books(session)
    tx = await stale_link(session, b)
    own = await insert_posted_bank_journal_entry(session, b.seeded, transaction_id=tx, voucher_number=0, entry_date=DATE, lines=bank_lines(AMOUNT))
    # What categorize, the book route and the Inkorg direct booking write.
    await set_pointer(session, tx, own)

    assert await method(session, tx) is None
    async with as_user(session, b.user_id, b.company_id):
      unlinked = await unlink_reconciliation(session, b.company_id, str(tx), b.user_id)
    assert subset(unlinked, {"success": False, "code": "LINK_IS_BOOKING"})

  async def test_a_link_to_a_verifikat_that_stands_on_its_own_keeps_its_method(self, session: AsyncSession) -> None:
    b = await books(session)
    tx = await stale_link(session, b)
    own_standing = await entry(session, b, AMOUNT)
    await session.execute(text("UPDATE transactions SET journal_entry_id = :e, reconciliation_method = 'manual' WHERE id = :t"), {"t": tx, "e": own_standing})
    assert await method(session, tx) == "manual"

  async def test_a_correction_that_moves_the_pointer_keeps_the_links_method(self, session: AsyncSession) -> None:
    b = await books(session)
    tx = await insert_transaction(session, b.company_id, b.user_id, transaction_date=DATE, amount=AMOUNT, cash_account_id=b.cash)
    original = await entry(session, b, AMOUNT)
    await set_pointer(session, tx, original)
    await session.execute(text("UPDATE transactions SET reconciliation_method = 'manual' WHERE id = :t"), {"t": tx})
    corrected = await correction_of(session, b, original, AMOUNT)
    await reverse(session, original)
    await session.execute(text("UPDATE transactions SET journal_entry_id = :e WHERE id = :t"), {"t": tx, "e": corrected})
    assert await method(session, tx) == "manual"


class TestCashAccountBookedRows:
  async def bank_row(self, session: AsyncSession, b: Books, amount: Decimal | int) -> UUID:
    return await insert_transaction(session, b.company_id, b.user_id, transaction_date=DATE, amount=amount, cash_account_id=b.cash)

  async def test_counts_a_row_booked_through_a_link_and_not_a_stale_pointer(self, session: AsyncSession) -> None:
    b = await books(session)
    await link(session, b, await self.bank_row(session, b, 700), await entry(session, b, 700), 700)
    stale = await self.bank_row(session, b, 800)
    reversed_entry = await entry(session, b, 800)
    await set_pointer(session, stale, reversed_entry)
    await reverse(session, reversed_entry)
    assert await cash_account_booked_rows(session, b.company_id, b.cash) == 1

  async def test_reads_the_anchors_once_and_probes_the_lines_per_anchor_not_per_bank_row(self, session: AsyncSession) -> None:
    # On a generic plan the EXISTS over anchors joined to lines ran every anchor's line probe again for each bank row (seen
    # 2026-11-12: 1 071 rows with 181 anchors took 2 s and 1.5 million buffers). The rows being counted must be scanned on
    # their own, with no join above them, and a member gets the same count as the owner of the data.
    b = await books(session)
    await link(session, b, await self.bank_row(session, b, 700), await entry(session, b, 700), 700)
    await self.bank_row(session, b, 55)

    async with as_user(session, b.user_id, b.company_id):
      assert await cash_account_booked_rows(session, b.company_id, b.cash) == 1

    async def call() -> None:
      # The function's own statement, now the port's: under a generic plan, as inside a SQL function.
      await session.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
      async with as_user(session, b.user_id, b.company_id):
        await cash_account_booked_rows(session, b.company_id, b.cash)

    own = [p for p in await statement_plans(session, call) if "booked AS MATERIALIZED" in p["query"]]
    assert len(own) == 1
    scans = main_tree_scans(own[0]["plan"], "transactions")
    assert len(scans) > 0
    assert [scan for scan in scans if scan["under_join"]] == []
