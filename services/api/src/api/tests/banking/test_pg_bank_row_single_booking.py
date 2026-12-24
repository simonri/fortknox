"""Port of tests/pg/bank-row-single-booking.pg.test.ts (8). #205: a bank row is booked once, decided where the verifikat
is posted.

A booking door asks the gate, posts the verifikat, then claims the row in a second write. Two bookings of one row that
both passed the gate were both posted (a double submit, two tabs), and a verifikat whose claim never landed was booked
beside again. The verifikat names its bank rows in the transaction that posts it (bank_booking_context); the kept trigger
guard_bank_row_single_booking refuses the posting when another posted verifikat already books one of them, under the
company and row locks the posting holds. Reached through commit_journal_entry (api.bookkeeping.journal_rpc). The race runs
on a scratch database of this module's own."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.tests.banking.pg_world import Refused, backend_pid, pending_refusal, refusal, rows, scalar, scratch_engine_for, wait_blocked
from api.tests.fixtures.bank_row_shapes import AMOUNT, DATE, Books, bank_lines, books, correction_of, entry, link, reverse, set_pointer
from api.tests.fixtures.pg import insert_lines, insert_posted_bank_journal_entry, insert_transaction
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

BOOKED = Refused("PT409", "BANK_ROW_ALREADY_BOOKED")


async def bank_row(session: AsyncSession, b: Books) -> UUID:
  return await insert_transaction(session, b.company_id, b.user_id, transaction_date=DATE, amount=-AMOUNT, cash_account_id=b.cash)


async def context_of(session: AsyncSession, txs: Sequence[UUID]) -> list[dict[str, Any]]:
  """The row as a door declares it in bank_booking_context."""
  return await rows(
    session,
    """SELECT t.id::text AS transaction_id, t.cash_account_id::text AS cash_account_id, t.date::text AS date, t.amount::float8 AS amount,
              COALESCE(t.currency, 'SEK') AS currency,
              public.bank_anchor_settlement_account(t.company_id, t.cash_account_id, t.currency) AS settlement_account
         FROM transactions t WHERE t.id = ANY(:ids) ORDER BY t.id""",
    ids=list(txs),
  )


async def draft(session: AsyncSession, b: Books, *, booked_from: UUID | None = None, names: Sequence[UUID] = ()) -> UUID:
  """A draft as a door leaves it before commit_journal_entry: booked from a row, or naming rows in its context only."""
  entry_id = uuid4()
  named = [*([booked_from] if booked_from else []), *names]
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
         source_type, source_id, status, bank_booking_context)
      VALUES (:id, :u, :c, :fp, 0, 'A', :d, 'Bankavgift', :type, :source, 'draft', CAST(:context AS jsonb))
    """),
    {
      "id": entry_id,
      "u": b.user_id,
      "c": b.company_id,
      "fp": b.period,
      "d": DATE,
      "type": "bank_transaction" if booked_from else "manual",
      "source": booked_from,
      "context": json.dumps(await context_of(session, named)),
    },
  )
  await insert_lines(session, entry_id, bank_lines(-AMOUNT))
  return entry_id


async def commit(session: AsyncSession, b: Books, entry_id: UUID) -> int:
  return (await commit_journal_entry(session, b.company_id, entry_id))["voucher_number"]


async def state(session: AsyncSession, entry_id: UUID) -> dict[str, Any]:
  return (await rows(session, "SELECT status, voucher_number FROM journal_entries WHERE id = :id", id=entry_id))[0]


async def last_number(session: AsyncSession, b: Books) -> int:
  sql = "SELECT last_number FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = :fp AND voucher_series = 'A'"
  return await scalar(session, sql, c=b.company_id, fp=b.period) or 0


async def posted_from(session: AsyncSession, tx: UUID) -> list[UUID]:
  sql = "SELECT id FROM journal_entries WHERE source_type = 'bank_transaction' AND source_id = :t AND status = 'posted' ORDER BY id"
  return [r["id"] for r in await rows(session, sql, t=tx)]


def detail_of(refused: Refused) -> dict[str, str]:
  assert refused.detail is not None
  return json.loads(refused.detail)


class TestASecondVerifikatOverABookedBankRow:
  async def test_is_refused_where_it_is_numbered_stays_a_draft_and_uses_no_voucher_number(self, session: AsyncSession) -> None:
    b = await books(session)
    tx = await bank_row(session, b)
    first = await draft(session, b, booked_from=tx)
    assert await commit(session, b, first) == 1

    second = await draft(session, b, booked_from=tx)
    refused = await refusal(session, commit(session, b, second))
    assert refused == BOOKED
    assert detail_of(refused) == {"transaction_id": str(tx), "journal_entry_id": str(first)}
    assert await state(session, second) == {"status": "draft", "voucher_number": 0}
    assert await last_number(session, b) == 1

    # The series goes on with no gap.
    other = await draft(session, b, booked_from=await bank_row(session, b))
    assert await commit(session, b, other) == 2
    assert await posted_from(session, tx) == [first]

  async def test_is_refused_when_the_first_names_the_row_only_in_its_bank_booking_context(self, session: AsyncSession) -> None:
    b = await books(session)
    tx = await bank_row(session, b)
    await commit(session, b, await draft(session, b, names=[tx]))
    assert await refusal(session, commit(session, b, await draft(session, b, booked_from=tx))) == BOOKED

  async def test_is_refused_when_the_row_is_booked_by_its_pointer_or_a_bank_line_link_not_by_a_supplementary_link(self, session: AsyncSession) -> None:
    b = await books(session)
    pointed = await bank_row(session, b)
    await set_pointer(session, pointed, await entry(session, b, -AMOUNT))
    assert await refusal(session, commit(session, b, await draft(session, b, booked_from=pointed))) == BOOKED

    linked = await bank_row(session, b)
    await link(session, b, linked, await entry(session, b, -AMOUNT), -AMOUNT)
    assert await refusal(session, commit(session, b, await draft(session, b, booked_from=linked))) == BOOKED

    residual = await bank_row(session, b)
    await link(session, b, residual, await entry(session, b, -10), -10, "other")
    booked = await draft(session, b, booked_from=residual)
    await commit(session, b, booked)
    assert (await state(session, booked))["status"] == "posted"

  async def test_refuses_a_samlingsverifikat_as_a_whole_when_one_of_its_rows_is_booked(self, session: AsyncSession) -> None:
    b = await books(session)
    open_row = await bank_row(session, b)
    booked = await bank_row(session, b)
    await commit(session, b, await draft(session, b, booked_from=booked))

    samling = await draft(session, b, names=[open_row, booked])
    assert await refusal(session, commit(session, b, samling)) == BOOKED
    assert (await state(session, samling))["status"] == "draft"

  async def test_is_refused_once_the_first_is_corrected_the_correction_books_the_rows_money_on(self, session: AsyncSession) -> None:
    b = await books(session)
    tx = await bank_row(session, b)
    first = await draft(session, b, booked_from=tx)
    await commit(session, b, first)
    correction = await correction_of(session, b, first, -AMOUNT)
    await reverse(session, first)

    refused = await refusal(session, commit(session, b, await draft(session, b, booked_from=tx)))
    assert refused == BOOKED
    assert detail_of(refused) == {"transaction_id": str(tx), "journal_entry_id": str(correction)}

  async def test_is_posted_once_the_first_is_reversed_the_storno_names_no_bank_row(self, session: AsyncSession) -> None:
    b = await books(session)
    tx = await bank_row(session, b)
    first = await draft(session, b, booked_from=tx)
    await commit(session, b, first)
    await reverse(session, first)

    again = await draft(session, b, booked_from=tx)
    await commit(session, b, again)
    assert await posted_from(session, tx) == [again]


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "bank_row_single_booking") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_bank_row_single_booking") as engine:
    yield engine


class TestTwoBookingsOfOneRowAtOnce:
  async def test_posts_the_first_the_second_waits_for_it_and_is_refused(self, scratch_engine: AsyncEngine) -> None:
    async with AsyncSession(scratch_engine) as seed:
      b = await books(seed)
      tx = await bank_row(seed, b)
      a = await draft(seed, b, booked_from=tx)
      c = await draft(seed, b, booked_from=tx)
      await seed.commit()

    async with AsyncSession(scratch_engine) as holder, AsyncSession(scratch_engine) as other:
      pid = await backend_pid(other)
      await commit(holder, b, a)
      # Both passed the gate; the second commit starts while the first is open.
      pending = asyncio.create_task(commit(other, b, c))
      await wait_blocked(scratch_engine, pid)
      await holder.commit()
      assert await pending_refusal(pending) == BOOKED
      await other.rollback()

      assert await posted_from(holder, tx) == [a]
      assert await state(holder, c) == {"status": "draft", "voucher_number": 0}
      assert await last_number(holder, b) == 1


class TestARowBookedTwiceBeforeThisRule:
  async def test_keeps_both_and_refuses_a_third(self, session: AsyncSession) -> None:
    b = await books(session)
    tx = await bank_row(session, b)
    # The 22 production pairs were posted before the trigger existed.
    await session.execute(text("ALTER TABLE journal_entries DISABLE TRIGGER guard_bank_row_single_booking"))
    pair = [
      await insert_posted_bank_journal_entry(session, b.seeded, transaction_id=tx, voucher_number=number, entry_date=DATE, lines=bank_lines(-AMOUNT))
      for number in (31, 33)
    ]
    await session.execute(text("ALTER TABLE journal_entries ENABLE TRIGGER guard_bank_row_single_booking"))

    assert await refusal(session, commit(session, b, await draft(session, b, booked_from=tx))) == BOOKED
    assert await posted_from(session, tx) == sorted(pair)
