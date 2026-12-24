"""Port of tests/pg/bank-second-leg-link.pg.test.ts (8 cases): the second leg of a transfer meets its own account's bank
row (20261129103517, api.reconciliation.candidates).

A verifikat with lines on two accounts that both carry bank rows (here 1930 to the 1940 savings account) got one row
linked, never both: the matcher's candidate list dropped a verifikat once any bank row of the company held it, on
whichever account. A verifikat that a row of an account it has no line on holds is no proven second leg and stays off
the matcher's list, as before.

Every case runs the app's own code (the sweep a bank file import runs, the link a typed verifikat's door runs, the two
duplicate guards) signed in as the company's owner. Of the last case, the EXECUTE grants have no counterpart (PLAN 4.1
step 4: no anonymous database caller)."""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.voucher_duplicate_check import detect_voucher_duplicates
from api.common.gl_lines import get_unlinked_gl_lines
from api.reconciliation.candidates import bank_account_unlinked_entries, bank_account_unlinked_lines
from api.reconciliation.gl_lines import get_account_gl_lines_for_matching
from api.reconciliation.items import list_account_items
from api.reconciliation.unattended_sweep import UnattendedSweepResult, run_unattended_reconciliation_sweep
from api.reconciliation.voucher_bank_link import link_open_bank_rows_to_voucher
from api.tests.banking.pg_world import rows, scalar, subset
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_cash_account,
  insert_posted_bank_journal_entry,
  insert_posted_journal_entry,
  insert_transaction,
  seed_company,
  set_active_company,
)
from api.transactions.booking_duplicate import detect_booking_duplicate
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import CapturingLogger

pytestmark = pytest.mark.asyncio

DAY = date(2026, 3, 16)
AMOUNT = 5000
YEAR = (date(2026, 1, 1), date(2026, 12, 31))
TRANSFER = (Line("1940", debit_amount=AMOUNT), Line("1930", credit_amount=AMOUNT))


@dataclass(slots=True)
class Books:
  session: AsyncSession
  seeded: Seeded
  cash_1930: UUID
  cash_1940: UUID
  voucher_number: int = 0

  @property
  def company_id(self) -> UUID:
    return self.seeded.company_id

  def next_number(self) -> int:
    self.voucher_number += 1
    return self.voucher_number

  async def typed(self, description: str, lines: tuple[Line, ...]) -> UUID:
    return await insert_posted_journal_entry(
      self.session, self.seeded, voucher_number=self.next_number(), lines=lines, entry_date=DAY, description=description
    )

  async def typed_transfer(self) -> UUID:
    """The transfer typed by hand: 1930 to 1940, both legs on one verifikat."""
    return await self.typed("Till sparkontot", TRANSFER)

  async def row(self, cash: UUID | None, amount: int, entry: UUID | None = None) -> UUID:
    return await insert_transaction(
      self.session, self.company_id, self.seeded.user_id, transaction_date=DAY, amount=amount, cash_account_id=cash, journal_entry_id=entry
    )

  async def transfer_booked_from_row(self) -> UUID:
    """The transfer booked from its 1930 row, the counter leg on 1940: what Bokför on that row writes."""
    row_1930 = await self.row(self.cash_1930, -AMOUNT)
    entry = await insert_posted_bank_journal_entry(
      self.session,
      self.seeded,
      transaction_id=row_1930,
      voucher_number=self.next_number(),
      lines=TRANSFER,
      entry_date=DAY,
      description="Överföring till sparkonto",
    )
    await self.session.execute(text("UPDATE transactions SET journal_entry_id = :e WHERE id = :t"), {"e": entry, "t": row_1930})
    return entry

  async def pointer(self, tx: UUID) -> UUID | None:
    return await scalar(self.session, "SELECT journal_entry_id FROM transactions WHERE id = :t", t=tx)

  async def sweep(self) -> UnattendedSweepResult:
    """The sweep a bank file import runs over the rows it brought in."""
    async with as_user(self.session, self.seeded.user_id, self.company_id):
      return await run_unattended_reconciliation_sweep(
        self.session, self.company_id, self.seeded.user_id, date_from="2026-03-01", date_to="2026-03-31"
      )

  async def unlinked_on(self, account: str) -> dict[UUID, bool]:
    async with as_user(self.session, self.seeded.user_id, self.company_id):
      return {line.journal_entry_id: line.linked_elsewhere for line in await get_unlinked_gl_lines(self.session, self.company_id, account, *YEAR)}

  async def matching_on(self, account: str) -> set[UUID]:
    async with as_user(self.session, self.seeded.user_id, self.company_id):
      return {line["journal_entry_id"] for line in await get_account_gl_lines_for_matching(self.session, self.company_id, account, *YEAR)}


@pytest_asyncio.fixture
async def b(session: AsyncSession) -> Books:
  """A company with its checking account 1930 (primary) and a savings account 1940, both bank-fed."""
  seeded = await seed_company(session)
  await set_active_company(session, seeded.user_id, seeded.company_id)
  return Books(
    session,
    seeded,
    await insert_cash_account(session, seeded.company_id, "1930", is_primary=True),
    await insert_cash_account(session, seeded.company_id, "1940"),
  )


async def test_rows_first_then_the_typed_verifikat_the_door_links_the_row_on_each_account(b: Books) -> None:
  row_1930 = await b.row(b.cash_1930, -AMOUNT)
  row_1940 = await b.row(b.cash_1940, AMOUNT)
  entry = await b.typed_transfer()

  async with as_user(b.session, b.seeded.user_id, b.company_id):
    result = await link_open_bank_rows_to_voucher(
      b.session,
      b.company_id,
      b.seeded.user_id,
      {"journal_entry_id": entry, "entry_date": DAY, "lines": [{"account_number": "1940"}, {"account_number": "1930"}]},
      CapturingLogger(),
    )

  assert (result, await b.pointer(row_1930), await b.pointer(row_1940)) == ({"linked": 2, "suggested": 0}, entry, entry)

  # A verifikat typed again for the 1940 money now meets the booked 1940 row: the typed-voucher guard names the transfer.
  typed_again: dict[str, Any] = {
    "entry_date": DAY.isoformat(),
    "description": "Insättning sparkonto",
    "lines": [
      {"account_number": "1940", "debit_amount": AMOUNT, "credit_amount": 0},
      {"account_number": "2893", "debit_amount": 0, "credit_amount": AMOUNT},
    ],
  }
  async with as_user(b.session, b.seeded.user_id, b.company_id):
    warnings = await detect_voucher_duplicates(b.session, b.company_id, typed_again)
  details = next(w["details"] for w in warnings if w["code"] == "BANK_MOVEMENT_ALREADY_BOOKED")
  assert (str(details["transaction_id"]), details["account"], str(details["journal_entry_id"])) == (str(row_1940), "1940", str(entry))


async def test_the_verifikat_first_then_the_rows_arrive_the_import_sweep_links_both(b: Books) -> None:
  entry = await b.typed_transfer()
  row_1930 = await b.row(b.cash_1930, -AMOUNT)
  row_1940 = await b.row(b.cash_1940, AMOUNT)

  result = await b.sweep()

  assert (result.errors, await b.pointer(row_1930), await b.pointer(row_1940)) == (0, entry, entry)


async def test_booked_from_its_1930_row_the_list_the_bokfor_guard_and_the_sweep_all_see_the_open_1940_leg(b: Books) -> None:
  entry = await b.transfer_booked_from_row()
  row_1940 = await b.row(b.cash_1940, AMOUNT)

  # The matcher's list and the manual match list name the same verifikat on each account (they part only over a row of
  # an account the verifikat has no line on, a case below).
  assert (await b.unlinked_on("1940")).get(entry) is True
  assert entry not in await b.unlinked_on("1930")
  for account in ("1930", "1940"):
    assert set(await b.unlinked_on(account)) == await b.matching_on(account), account

  async with as_user(b.session, b.seeded.user_id, b.company_id):
    # The reconciliation listing shows it as a verifikat without its 1940 row.
    listed = await list_account_items(
      b.session, b.company_id, f"bank:{b.cash_1940}", window_from="2026-01-01", window_to="2026-12-31", today="2026-12-31"
    )
    assert listed is not None
    item = next(item for item in listed["items"] if str(item["item_id"]) == str(entry))
    assert subset(item, {"bucket": "unmatched_ledger", "ib_eligible": False})

    # Bokför on the 1940 row would move the money a second time: the guard names the transfer.
    (target,) = await rows(b.session, "SELECT * FROM transactions WHERE id = :t", t=row_1940)
    duplicate = await detect_booking_duplicate(b.session, b.company_id, {**target, "date": target["date"].isoformat()})
  assert duplicate is not None
  assert (str(duplicate["journal_entry_id"]), duplicate["transaction_id"], duplicate["account_number"]) == (str(entry), None, "1940")

  result = await b.sweep()
  assert (result.errors, await b.pointer(row_1940)) == (0, entry)
  assert entry not in await b.unlinked_on("1940")


async def test_a_first_leg_whose_row_has_no_cash_account_legacy_still_leaves_the_second_leg_to_link(b: Books) -> None:
  entry = await b.typed_transfer()
  # An unassigned row settles on the primary account (1930), and its outflow cannot be the 1940 inflow.
  legacy = await b.row(None, -AMOUNT, entry)
  row_1940 = await b.row(b.cash_1940, AMOUNT)

  assert entry not in await b.unlinked_on("1930")
  assert (await b.unlinked_on("1940")).get(entry) is True

  await b.sweep()
  assert (await b.pointer(row_1940), await b.pointer(legacy)) == (entry, entry)


async def test_a_verifikat_held_by_a_row_of_an_account_it_has_no_line_on_stays_off_the_list_as_before(b: Books) -> None:
  entry = await b.typed_transfer()
  # The 1940 row was linked while its cash account was 1940, and the account was then moved to 1945: which line of the
  # verifikat that row books can no longer be told, so the 1930 line is no second leg.
  await b.row(b.cash_1940, AMOUNT, entry)
  await b.session.execute(text("UPDATE cash_accounts SET ledger_account = '1945' WHERE id = :id"), {"id": b.cash_1940})
  row_1930 = await b.row(b.cash_1930, -AMOUNT)

  assert entry not in await b.unlinked_on("1930")
  await b.sweep()
  assert await b.pointer(row_1930) is None


async def test_an_ambiguous_amount_on_the_second_account_stays_unlinked_two_rows_of_it_on_its_day(b: Books) -> None:
  entry = await b.transfer_booked_from_row()
  first = await b.row(b.cash_1940, AMOUNT)
  second = await b.row(b.cash_1940, AMOUNT)

  result = await b.sweep()

  assert (result.errors, await b.pointer(first), await b.pointer(second)) == (0, None, None)
  # Still listed for a person to pick.
  assert (await b.unlinked_on("1940")).get(entry) is True


async def test_an_ambiguous_amount_on_the_second_account_stays_unlinked_another_verifikat_books_the_row_as_well(b: Books) -> None:
  entry = await b.transfer_booked_from_row()
  row_1940 = await b.row(b.cash_1940, AMOUNT)
  # An owner's deposit to the savings account, typed by hand, same day and amount.
  deposit = await b.typed("Insättning", (Line("1940", debit_amount=AMOUNT), Line("2893", credit_amount=AMOUNT)))

  await b.sweep()

  # The transfer's second leg never takes the row; the deposit, which no row holds, is paired as the sweep paired it
  # before second legs were listed.
  assert await b.pointer(row_1940) == deposit
  assert (await b.unlinked_on("1940")).get(entry) is True


async def test_tells_a_signed_in_user_of_another_company_nothing(b: Books) -> None:
  entry = await b.transfer_booked_from_row()
  await b.row(b.cash_1940, AMOUNT)
  stranger = await seed_company(b.session)
  assert (await b.unlinked_on("1940")).get(entry) is True

  async with as_user(b.session, stranger.user_id, stranger.company_id):
    assert await bank_account_unlinked_entries(b.session, b.company_id, "1940", None, None) == []
    assert await bank_account_unlinked_lines(b.session, b.company_id, "1940", None, None, [entry]) == []
    assert await get_unlinked_gl_lines(b.session, b.company_id, "1940") == []
