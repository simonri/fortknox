"""Port of tests/pg/bank-rows-booked-twice.pg.test.ts (9 cases): the bank rows a fiscal period books twice
(api.transactions.bank_rows_booked_twice), which the year-end readiness report names as a reminder.

guard_bank_row_single_booking refuses such a second posting today, so the copies here are posted with it switched off, as
the ones posted before it were. The function runs as the signed-in user; Accounted's row level security for a caller with
no access is the membership check in the statement."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
from api.tests.fixtures.bank_row_shapes import AMOUNT, DATE, Books, bank_lines, books, link, set_pointer
from api.tests.fixtures.pg import (
  Line,
  as_user,
  insert_company_member,
  insert_fiscal_period,
  insert_posted_bank_journal_entry,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
)
from api.transactions.bank_rows_booked_twice import bank_rows_booked_twice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# The same purchase as bank_lines, put on another cost account.
OTHER_LINES = (Line("1930", credit_amount=AMOUNT), Line("6570", debit_amount=AMOUNT))


@dataclass(frozen=True, slots=True)
class Copy:
  voucher_number: int
  posted_at: int
  """Minutes past 10:00 on the entry date: the order the copies were posted in."""
  lines: Sequence[Line] = bank_lines(-AMOUNT)


async def bank_row(session: AsyncSession, b: Books, *, ignored: bool = False, on: date = DATE) -> UUID:
  tx = await insert_transaction(session, b.company_id, b.user_id, transaction_date=on, amount=-AMOUNT, cash_account_id=b.cash)
  if ignored:
    await session.execute(text("UPDATE transactions SET is_ignored = true WHERE id = :t"), {"t": tx})
  return tx


async def booked_from(session: AsyncSession, b: Books, tx: UUID, *copies: Copy, period: UUID | None = None, on: date = DATE) -> list[UUID]:
  """Verifikat booked from `tx` the way the copies posted before guard_bank_row_single_booking exist."""
  seeded = replace(b.seeded, fiscal_period_id=period or b.period)
  await session.execute(text("ALTER TABLE journal_entries DISABLE TRIGGER guard_bank_row_single_booking"))
  try:
    return [
      await insert_posted_bank_journal_entry(
        session,
        seeded,
        transaction_id=tx,
        voucher_number=copy.voucher_number,
        lines=copy.lines,
        entry_date=on,
        committed_at=datetime(on.year, on.month, on.day, 10, copy.posted_at, tzinfo=UTC),
      )
      for copy in copies
    ]
  finally:
    await session.execute(text("ALTER TABLE journal_entries ENABLE TRIGGER guard_bank_row_single_booking"))


async def storno_of(session: AsyncSession, b: Books, entry_id: UUID, voucher_number: int, *, mark_reversed: bool = False) -> None:
  """A posted storno of `entry_id`, which keeps its status unless `mark_reversed`."""
  reversed_lines = [Line(line.account_number, debit_amount=line.credit_amount, credit_amount=line.debit_amount) for line in bank_lines(-AMOUNT)]
  storno = await insert_posted_journal_entry(
    session, b.seeded, voucher_number=voucher_number, lines=reversed_lines, entry_date=DATE, source_type="storno", reverses_id=entry_id
  )
  if mark_reversed:
    await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :e"), {"s": storno, "e": entry_id})


async def booked_twice(session: AsyncSession, user_id: UUID, company_id: UUID, period: UUID) -> list[dict[str, Any]]:
  async with as_user(session, user_id, company_id):
    return await bank_rows_booked_twice(session, company_id, period)


def reported(tx: UUID, kept: tuple[UUID, int], *extras: tuple[UUID, int]) -> dict[str, Any]:
  return {
    "transaction_id": tx,
    "kept_journal_entry_id": kept[0],
    "kept_voucher_series": "A",
    "kept_voucher_number": kept[1],
    "extra_entries": [{"journal_entry_id": str(entry), "voucher_series": "A", "voucher_number": number} for entry, number in extras],
  }


async def test_reports_an_ignored_row_booked_three_times_with_the_same_lines_the_first_posted_stays(session: AsyncSession) -> None:
  b = await books(session)
  tx = await bank_row(session, b, ignored=True)
  first, second, third = await booked_from(session, b, tx, Copy(11, 0), Copy(12, 1), Copy(13, 2))

  assert await booked_twice(session, b.user_id, b.company_id, b.period) == [reported(tx, (first, 11), (second, 12), (third, 13))]


async def test_keeps_the_copy_the_bank_row_points_at_whichever_was_posted_first(session: AsyncSession) -> None:
  b = await books(session)
  tx = await bank_row(session, b)
  first, named = await booked_from(session, b, tx, Copy(21, 0), Copy(22, 1))
  await set_pointer(session, tx, named)

  assert await booked_twice(session, b.user_id, b.company_id, b.period) == [reported(tx, (named, 22), (first, 21))]


async def test_leaves_out_a_copy_a_posted_storno_reverses_even_while_it_is_still_labelled_posted(session: AsyncSession) -> None:
  b = await books(session)

  # Two copies, one stornoed and still 'posted': one stands.
  pair = await bank_row(session, b)
  _, stornoed = await booked_from(session, b, pair, Copy(31, 0), Copy(32, 1))
  await storno_of(session, b, stornoed, 33)

  # Three copies, one stornoed: the other two are still a set.
  triple = await bank_row(session, b)
  kept, extra, reversed_one = await booked_from(session, b, triple, Copy(41, 0), Copy(42, 1), Copy(43, 2))
  await storno_of(session, b, reversed_one, 44)

  # The way it is meant to go: reversed, then booked again through the guard, which lets the second booking through.
  rebooked = await bank_row(session, b)
  (original,) = await booked_from(session, b, rebooked, Copy(51, 0))
  await storno_of(session, b, original, 52, mark_reversed=True)
  await insert_posted_bank_journal_entry(session, b.seeded, transaction_id=rebooked, voucher_number=53, lines=bank_lines(-AMOUNT), entry_date=DATE)

  assert await booked_twice(session, b.user_id, b.company_id, b.period) == [reported(triple, (kept, 41), (extra, 42))]


async def test_leaves_out_a_copy_another_bank_row_is_booked_on_by_its_pointer_or_a_voucher_link(session: AsyncSession) -> None:
  b = await books(session)

  pointed = await bank_row(session, b)
  _, taken_by_pointer = await booked_from(session, b, pointed, Copy(61, 0), Copy(62, 1))
  other_row = await bank_row(session, b)
  await set_pointer(session, other_row, taken_by_pointer)
  await session.execute(text("UPDATE transactions SET reconciliation_method = 'manual' WHERE id = :t"), {"t": other_row})

  linked = await bank_row(session, b)
  _, taken_by_link = await booked_from(session, b, linked, Copy(71, 0), Copy(72, 1))
  await link(session, b, await bank_row(session, b), taken_by_link, -AMOUNT)

  assert await booked_twice(session, b.user_id, b.company_id, b.period) == []


async def test_reports_only_verifikat_with_the_same_lines(session: AsyncSession) -> None:
  b = await books(session)

  # Booked twice on different accounts: not copies of each other.
  differs = await bank_row(session, b)
  await booked_from(session, b, differs, Copy(81, 0), Copy(82, 1, OTHER_LINES))

  # Two copies and a third booking with other lines: the copies only.
  mixed = await bank_row(session, b)
  copy, _, again = await booked_from(session, b, mixed, Copy(91, 0), Copy(92, 1, OTHER_LINES), Copy(93, 2))

  assert await booked_twice(session, b.user_id, b.company_id, b.period) == [reported(mixed, (copy, 91), (again, 93))]


async def test_does_not_report_a_row_booked_once(session: AsyncSession) -> None:
  b = await books(session)
  tx = await bank_row(session, b)
  (once,) = await booked_from(session, b, tx, Copy(101, 0))
  await set_pointer(session, tx, once)

  assert await booked_twice(session, b.user_id, b.company_id, b.period) == []


async def test_reads_only_the_company_asked_about(session: AsyncSession) -> None:
  a = await books(session)
  other = await books(session)
  # One person with both companies, so membership hides neither.
  await insert_company_member(session, other.company_id, a.user_id, "owner")
  in_a = await bank_row(session, a)
  await booked_from(session, a, in_a, Copy(111, 0), Copy(112, 1))
  in_other = await bank_row(session, other)
  await booked_from(session, other, in_other, Copy(111, 0), Copy(112, 1))

  assert [r["transaction_id"] for r in await booked_twice(session, a.user_id, a.company_id, a.period)] == [in_a]
  assert [r["transaction_id"] for r in await booked_twice(session, a.user_id, other.company_id, other.period)] == [in_other]
  # A period of another company names nothing of this one.
  assert await booked_twice(session, a.user_id, a.company_id, other.period) == []


async def test_reads_only_the_fiscal_period_asked_about(session: AsyncSession) -> None:
  b = await books(session)
  last_year = await insert_fiscal_period(session, b.user_id, b.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
  tx = await bank_row(session, b, on=date(2025, 6, 10))
  await booked_from(session, b, tx, Copy(121, 0), Copy(122, 1), period=last_year, on=date(2025, 6, 10))

  assert await booked_twice(session, b.user_id, b.company_id, b.period) == []
  assert [r["transaction_id"] for r in await booked_twice(session, b.user_id, b.company_id, last_year)] == [tx]


async def test_gives_a_caller_with_no_access_to_the_company_nothing(session: AsyncSession) -> None:
  b = await books(session)
  tx = await bank_row(session, b, ignored=True)
  await booked_from(session, b, tx, Copy(131, 0), Copy(132, 1))
  stranger = await insert_user(session)

  assert await booked_twice(session, stranger, b.company_id, b.period) == []
  assert [r["transaction_id"] for r in await booked_twice(session, b.user_id, b.company_id, b.period)] == [tx]
