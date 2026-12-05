"""Port of src/lib/bookkeeping/__tests__/engine.pg.test.ts: triggers and RPCs that mocks cannot catch.

- run: the balance triggers on a directly inserted posted header, the period lock, posted immutability, the cancel
  gate and its field lock, the storno reversed_by_id path, enforce_opening_balance_immutability's two-step IB unlink,
  and journal_entry_lines_amounts_non_negative.
- needs_stub: commit_journal_entry and next_voucher_number are bookkeeping's python_service RPCs (the engine's
  commit_entry, PLAN 4.3), so those two cases call api.bookkeeping.service with every expected value kept. Accounted ran
  the two commits on two pooled connections at once; the test session is one rolled-back transaction, so they run one
  after the other here and the row lock on voucher_sequences is the engine's own concurrency test to add.

Accounted's direct-posted fixture (insertDraftJournalEntry with status 'posted') is insert_posted_journal_entry:
draft, balanced lines, then draft -> posted, every guard on.
"""

from decimal import Decimal
from uuid import UUID

import pytest
from api.bookkeeping.service import commit_journal_entry, next_voucher_number
from api.tests.fixtures.pg import commit_checks, insert_balanced_lines, insert_draft_journal_entry, insert_posted_journal_entry, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

POSTED_HEADER = """
  INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
  VALUES (:u, :c, :fp, 1, 'A', '2026-06-01', 'Direct posted insert', 'manual', 'posted') RETURNING id
"""


async def _posted_header(session: AsyncSession) -> UUID:
  seeded = await seed_company(session)
  return await scalar(session, POSTED_HEADER, u=seeded.user_id, c=seeded.company_id, fp=seeded.fiscal_period_id)


class TestTriggersAndRpcs:
  async def test_rejects_a_directly_inserted_posted_journal_entry_with_no_lines(self, session: AsyncSession) -> None:
    async with refused(session, match="(?i)has zero total"):
      await _posted_header(session)
      await commit_checks(session)

  async def test_rejects_an_unbalanced_directly_inserted_posted_journal_entry_at_constraint_time(self, session: AsyncSession) -> None:
    entry_id = await _posted_header(session)
    await session.execute(
      text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:je, '1930', 100, 0)"), {"je": entry_id}
    )
    async with refused(session, match="(?i)not balanced"):
      await session.execute(text("SET CONSTRAINTS check_balance_on_posted_insert IMMEDIATE"))

  async def test_allows_balanced_lines_to_follow_a_posted_header_in_the_same_transaction(self, session: AsyncSession) -> None:
    entry_id = await _posted_header(session)
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
        VALUES (:je, '1930', 100, 0), (:je, '3001', 0, 100)
      """),
      {"je": entry_id},
    )
    await session.execute(text("SET CONSTRAINTS check_balance_on_posted_insert IMMEDIATE"))
    assert await scalar(session, "SELECT status FROM journal_entries WHERE id = :id", id=entry_id) == "posted"

  async def test_rejects_insert_into_journal_entries_when_the_fiscal_period_is_closed(self, session: AsyncSession) -> None:
    seeded = await seed_company(session, is_closed=True)
    async with refused(session, match="(?i)locked/closed fiscal period"):
      await insert_draft_journal_entry(session, seeded)

  async def test_commit_journal_entry_assigns_sequential_voucher_numbers(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_a = await insert_draft_journal_entry(session, seeded)
    entry_b = await insert_draft_journal_entry(session, seeded)
    await insert_balanced_lines(session, entry_a)
    await insert_balanced_lines(session, entry_b)
    first = await commit_journal_entry(session, seeded.company_id, entry_a)
    second = await commit_journal_entry(session, seeded.company_id, entry_b)
    assert sorted([int(first["voucher_number"]), int(second["voucher_number"])]) == [1, 2]

  async def test_rejects_update_to_a_posted_journal_entry(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    async with refused(session, match="(?i)Cannot modify a posted journal entry"):
      await session.execute(text("UPDATE journal_entries SET description = 'tampered' WHERE id = :id"), {"id": entry_id})

  async def test_rejects_a_status_only_cancel_of_a_posted_entry_outside_cancel_orphaned_entry(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    # Migration 20260929220100: posted -> cancelled needs the flag only cancel_orphaned_entry sets.
    async with refused(session, match="Cannot cancel a posted journal entry"):
      await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id"), {"id": entry_id})
    assert await scalar(session, "SELECT status FROM journal_entries WHERE id = :id", id=entry_id) == "posted"

  async def test_rejects_changing_another_field_while_cancelling_a_posted_entry(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    async with refused(session, match="(?i)Cannot modify fields of a posted entry during cancellation"):
      await session.execute(text("UPDATE journal_entries SET status = 'cancelled', description = 'tampered' WHERE id = :id"), {"id": entry_id})

  async def test_still_allows_the_storno_path_to_set_reversed_by_id_while_reversing(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    original = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    storno = await insert_posted_journal_entry(session, seeded, voucher_number=2)
    # The cancelled branch is field-locked with a full-row comparison; the reversed branch must not be.
    await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id"), {"s": storno, "id": original})
    row = (await session.execute(text("SELECT status, reversed_by_id FROM journal_entries WHERE id = :id"), {"id": original})).one()
    assert (row[0], row[1]) == ("reversed", storno)

  async def test_next_voucher_number_falls_back_to_the_company_owner_when_there_is_no_user(self, session: AsyncSession) -> None:
    # No app.user_id: the service-role shape (repair scripts, cron). The sequence row is attributed to
    # companies.created_by.
    seeded = await seed_company(session)
    assert await next_voucher_number(session, seeded.company_id, seeded.fiscal_period_id) == 1
    assert await next_voucher_number(session, seeded.company_id, seeded.fiscal_period_id) == 2
    owner = await scalar(
      session,
      "SELECT user_id FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = :fp AND voucher_series = 'A'",
      c=seeded.company_id,
      fp=seeded.fiscal_period_id,
    )
    assert owner == seeded.user_id

  async def test_enforce_opening_balance_immutability_forces_a_two_step_ib_unlink(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    fp = seeded.fiscal_period_id
    ib_entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    # Linking is legal: the trigger only guards the pointer once it is set.
    await session.execute(
      text("UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true WHERE id = :id"), {"e": ib_entry, "id": fp}
    )
    # Clearing both at once still reads OLD.opening_balances_set = true: the write reverseEntry must never emit.
    async with refused(session, match="(?i)opening balances are immutable once set"):
      await session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = NULL, opening_balances_set = false WHERE id = :id"), {"id": fp})
    # Flag first, pointer second: the order reverseEntry uses.
    await session.execute(text("UPDATE fiscal_periods SET opening_balances_set = false WHERE id = :id"), {"id": fp})
    await session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = NULL WHERE id = :id"), {"id": fp})
    row = (await session.execute(text("SELECT opening_balance_entry_id, opening_balances_set FROM fiscal_periods WHERE id = :id"), {"id": fp})).one()
    assert (row[0], row[1]) == (None, False)


class TestAmountsNonNegative:
  async def _line(self, session: AsyncSession, entry_id: UUID, account: str, debit: str, credit: str) -> None:
    await session.execute(
      text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:je, :a, :d, :c)"),
      {"je": entry_id, "a": account, "d": Decimal(debit), "c": Decimal(credit)},
    )

  async def test_rejects_a_line_with_a_negative_debit_amount(self, session: AsyncSession) -> None:
    entry_id = await insert_draft_journal_entry(session, await seed_company(session))
    async with refused(session, match="journal_entry_lines_amounts_non_negative"):
      await self._line(session, entry_id, "3740", "-0.25", "0")

  async def test_rejects_a_line_with_a_negative_credit_amount(self, session: AsyncSession) -> None:
    entry_id = await insert_draft_journal_entry(session, await seed_company(session))
    async with refused(session, match="journal_entry_lines_amounts_non_negative"):
      await self._line(session, entry_id, "3004", "0", "-0.5")

  async def test_accepts_the_same_amounts_on_the_opposite_side(self, session: AsyncSession) -> None:
    entry_id = await insert_draft_journal_entry(session, await seed_company(session))
    await self._line(session, entry_id, "3740", "0", "0.25")
    await self._line(session, entry_id, "6110", "0.25", "0")
    assert await scalar(session, "SELECT count(*) FROM journal_entry_lines WHERE journal_entry_id = :je", je=entry_id) == 2


# The balance trigger and line_balance give one answer: the amounts are the lines as journal_entry_lines stores them
# (stored_line_amount, to the öre). line-balance.ts is bookkeeping's (bookkeeping.api.15): needs_stub.
BALANCE_CASES: list[tuple[str, list[str], list[str]]] = [
  ("even lines", ["100"], ["60", "40"]),
  ("one öre apart", ["100"], ["100.01"]),
  ("raw sums that balance, stored amounts that do not", ["100.004", "100.004"], ["200.01"]),
  ("raw sums a fifth of an öre apart, stored amounts that balance", ["100.004", "100.004"], ["200"]),
  ("a half öre, stored up", ["1.005"], ["1.01"]),
  ("nothing but sub-öre amounts", ["0.004"], ["0.004"]),
]


@pytest.mark.needs_stub("api.bookkeeping.line_balance.line_balance")
class TestTheBalanceTriggerAndLineBalanceGiveOneAnswer:
  @pytest.mark.parametrize(("name", "debits", "credit_amounts"), BALANCE_CASES, ids=[c[0] for c in BALANCE_CASES])
  async def test_case(self, session: AsyncSession, name: str, debits: list[str], credit_amounts: list[str]) -> None:
    from api.bookkeeping.line_balance import BalanceLine, line_balance, stored_line_amount
    from sqlalchemy.exc import DBAPIError

    lines: list[BalanceLine] = [{"debit_amount": Decimal(d), "credit_amount": Decimal(0)} for d in debits]
    lines += [{"debit_amount": Decimal(0), "credit_amount": Decimal(c)} for c in credit_amounts]
    entry_id = await _posted_header(session)
    for line in lines:
      await session.execute(
        text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:je, '1930', :d, :c)"),
        {"je": entry_id, "d": stored_line_amount(line.get("debit_amount")), "c": stored_line_amount(line.get("credit_amount"))},
      )
    try:
      async with session.begin_nested():
        await session.execute(text("SET CONSTRAINTS check_balance_on_posted_insert IMMEDIATE"))
      accepted = True
    except DBAPIError:
      accepted = False
    assert accepted is line_balance(lines).balanced
