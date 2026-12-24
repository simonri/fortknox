"""Port of tests/pg/bank-anchor-slice-direction.pg.test.ts (13): the kept guards of a 1:N bank split.

- 20261006121001: each bank_line junction slice is checked in its own direction (allocated_amount) against its verifikat,
  so a split may net verifikat booked in both directions into one bank row; whole-row anchors (the pointer, the bulk-book
  bank_line row carrying the row amount) keep the row's direction.
- 20261006121004: at COMMIT, a row whose bank_line slices include one against its direction must have slices summing to
  its amount, so a lone opposite-sign slice, a moved slice or a removed sibling is refused.

A TS transaction (or autocommitted statement) is `committed`: a savepoint whose deferred checks run at its end, as COMMIT
runs them.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.tests.banking.pg_world import Refused, insert_cash_account, insert_transaction, refusal, rows, scalar
from api.tests.fixtures.pg import Line, Seeded, commit_checks, insert_draft_journal_entry, insert_lines, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SETTLEMENT_CHANGED = Refused("PT409", "BANK_ANCHOR_SETTLEMENT_CHANGED")
SPLIT_UNBALANCED = Refused("PT409", "BANK_ANCHOR_SPLIT_UNBALANCED")


@asynccontextmanager
async def committed(session: AsyncSession) -> AsyncIterator[None]:
  async with session.begin_nested():
    yield
    await commit_checks(session)


@dataclass(frozen=True, slots=True)
class World:
  """One bulk payment of -100 out of the bank: -120 to a supplier, with a +20 credit note from the same supplier netted
  in it."""

  session: AsyncSession
  owner: Seeded
  cash: str
  tx: str
  payment: UUID
  credit_note: UUID

  async def sql(self, statement: str, **params: Any) -> None:
    """One autocommitted statement."""
    async with committed(self.session):
      await self.session.execute(text(statement), params)

  async def refused(self, statement: str, **params: Any) -> Refused:
    return await refusal(self.session, self.sql(statement, **params))

  async def slices_linked(self, *links: tuple[UUID, int], role: str = "bank_line", tx: str | None = None) -> None:
    """The slices written in one transaction, as a single request makes them."""
    async with committed(self.session):
      for entry, amount in links:
        await self.session.execute(
          text("""INSERT INTO transaction_voucher_links (company_id, user_id, transaction_id, journal_entry_id, allocated_amount, role)
                  VALUES (:c, :u, :t, :je, :amount, :role)"""),
          {"c": self.owner.company_id, "u": self.owner.user_id, "t": tx or self.tx, "je": entry, "amount": amount, "role": role},
        )

  async def link_refused(self, *links: tuple[UUID, int]) -> Refused:
    return await refusal(self.session, self.slices_linked(*links))

  async def mixed_split(self) -> None:
    """The balanced mixed split: -120 on the payment, +20 on the credit note."""
    await self.slices_linked((self.payment, -120), (self.credit_note, 20))

  async def slices(self, tx: str | None = None) -> list[tuple[UUID, int]]:
    found = await rows(
      self.session,
      "SELECT journal_entry_id, allocated_amount FROM transaction_voucher_links WHERE transaction_id = :t ORDER BY allocated_amount",
      t=tx or self.tx,
    )
    return [(r["journal_entry_id"], r["allocated_amount"]) for r in found]

  async def bank_row(self, amount: int) -> str:
    return await insert_transaction(self.session, self.owner.company_id, self.owner.user_id, amount=amount, cash_account_id=self.cash)

  async def draft(self, amount: int, **options: Any) -> UUID:
    """A draft that books `amount` on 1930 (debit when positive), committed later."""
    entry = await insert_draft_journal_entry(self.session, self.owner, entry_date=date(2026, 6, 1), description="PG slice draft", **options)
    value = abs(amount)
    lines = [Line("1930", value, 0), Line("2440", 0, value)] if amount > 0 else [Line("1930", 0, value), Line("2440", value, 0)]
    await insert_lines(self.session, entry, lines)
    return entry

  async def post(self, entry: UUID) -> None:
    async with committed(self.session):
      await commit_journal_entry(self.session, self.owner.company_id, entry)

  async def status(self, entry: UUID) -> str:
    return await scalar(self.session, "SELECT status FROM journal_entries WHERE id = :id", id=entry)


async def supplier_payment(session: AsyncSession, owner: Seeded, voucher_number: int, amount: int, description: str) -> UUID:
  lines = [Line("2440", debit_amount=amount), Line("1930", credit_amount=amount)]
  return await insert_posted_journal_entry(session, owner, voucher_number=voucher_number, description=description, lines=lines)


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  owner = await seed_company(session)
  cash = await insert_cash_account(session, owner.company_id, "1930")
  tx = await insert_transaction(session, owner.company_id, owner.user_id, amount=-100, cash_account_id=cash)
  payment = await supplier_payment(session, owner, 101, 120, "Leverantörsbetalning")
  credit_note = await insert_posted_journal_entry(
    session,
    owner,
    voucher_number=102,
    description="Kreditnota kvittad i betalningen",
    lines=[Line("1930", debit_amount=20), Line("2440", credit_amount=20)],
  )
  return World(session, owner, cash, tx, payment, credit_note)


class TestBankLineSlicesAreCheckedInTheirOwnDirection:
  async def test_links_a_mixed_sign_split_120_crediting_1930_and_20_debiting_it_settle_a_minus_100_row(self, w: World) -> None:
    await w.mixed_split()
    assert await w.slices() == [(w.payment, -120), (w.credit_note, 20)]

  async def test_refuses_a_slice_whose_sign_contradicts_its_own_verifikat(self, w: World) -> None:
    # The credit note only debits 1930: a negative slice on it has no line. And the payment only credits it.
    assert await w.link_refused((w.credit_note, -20)) == SETTLEMENT_CHANGED
    assert await w.link_refused((w.payment, 120)) == SETTLEMENT_CHANGED

  async def test_still_refuses_a_wrong_direction_link_through_the_pointer_and_through_a_whole_row_junction_row(self, w: World) -> None:
    pointed = await w.refused("UPDATE transactions SET journal_entry_id = :je WHERE id = :t", t=w.tx, je=w.credit_note)
    assert pointed == SETTLEMENT_CHANGED
    # bulk_book_transactions writes allocated_amount = the row amount.
    assert await w.link_refused((w.credit_note, -100)) == SETTLEMENT_CHANGED

  async def test_re_checks_a_slice_whose_sign_is_flipped_by_an_update(self, w: World) -> None:
    await w.slices_linked((w.payment, -120))
    allocate = "UPDATE transaction_voucher_links SET allocated_amount = :a WHERE transaction_id = :t AND journal_entry_id = :je"
    assert await w.refused(allocate, a=120, t=w.tx, je=w.payment) == SETTLEMENT_CHANGED
    # A same-sign change is not an anchor change.
    await w.sql(allocate, a=-110, t=w.tx, je=w.payment)
    assert await w.slices() == [(w.payment, -110)]

  async def test_keeps_clearing_and_other_roles_free_of_the_bank_direction_and_split_checks(self, w: World) -> None:
    await w.slices_linked((w.credit_note, -20), role="other")
    await w.slices_linked((w.payment, 50), role="clearing")
    assert await w.slices() == [(w.credit_note, -20), (w.payment, 50)]

  async def test_posts_a_draft_linked_as_one_slice_of_a_balanced_mixed_split_in_the_slice_direction(self, w: World) -> None:
    entry = await w.draft(20)
    await w.slices_linked((w.payment, -120), (entry, 20))
    await w.post(entry)
    assert await w.status(entry) == "posted"

  async def test_refuses_to_post_a_draft_whose_lines_were_edited_away_from_its_linked_slice_direction(self, w: World) -> None:
    entry = await w.draft(20)
    await w.slices_linked((w.payment, -120), (entry, 20))
    await w.sql("UPDATE journal_entry_lines SET debit_amount = credit_amount, credit_amount = debit_amount WHERE journal_entry_id = :id", id=entry)
    assert await refusal(w.session, w.post(entry)) == SETTLEMENT_CHANGED
    assert await w.status(entry) == "draft"


class TestSlicesAgainstTheRowDirectionMustAddUpToTheRow:
  """20261006121004."""

  DELETE_SLICE = "DELETE FROM transaction_voucher_links WHERE transaction_id = :t AND journal_entry_id = :je"
  DELETE_SPLIT = "DELETE FROM transaction_voucher_links WHERE transaction_id = :t"

  async def test_refuses_a_lone_opposite_sign_slice_at_commit(self, w: World) -> None:
    # The statement itself passes the per-slice check: the credit note does debit 1930. The row it would "explain" is an
    # outflow, which only the check at the end of the transaction sees.
    savepoint = await w.session.begin_nested()
    await w.session.execute(
      text("""INSERT INTO transaction_voucher_links (company_id, user_id, transaction_id, journal_entry_id, allocated_amount, role)
              VALUES (:c, :u, :t, :je, 20, 'bank_line')"""),
      {"c": w.owner.company_id, "u": w.owner.user_id, "t": w.tx, "je": w.credit_note},
    )
    assert await refusal(w.session, commit_checks(w.session)) == SPLIT_UNBALANCED
    await savepoint.rollback()
    # Same through a single autocommitted statement.
    assert await w.link_refused((w.credit_note, 20)) == SPLIT_UNBALANCED
    assert await w.slices() == []
    assert await scalar(w.session, "SELECT is_transaction_booked(CAST(:t AS uuid))", t=w.tx) is False

  async def test_refuses_a_mixed_split_that_does_not_add_up_to_the_row(self, w: World) -> None:
    assert await w.link_refused((w.payment, -110), (w.credit_note, 20)) == SPLIT_UNBALANCED

  async def test_refuses_moving_a_slice_onto_a_row_of_the_opposite_direction(self, w: World) -> None:
    # A -120 row settled 1:1 through the junction, and a +120 inflow.
    outflow, inflow = await w.bank_row(-120), await w.bank_row(120)
    await w.slices_linked((w.payment, -120), tx=outflow)
    moved = await w.refused("UPDATE transaction_voucher_links SET transaction_id = :to WHERE transaction_id = :from_", from_=outflow, to=inflow)
    assert moved == SPLIT_UNBALANCED
    assert await w.slices(outflow) == [(w.payment, -120)]

  async def test_refuses_removing_the_same_sign_sibling_of_a_mixed_split_but_not_the_whole_split(self, w: World) -> None:
    await w.mixed_split()
    assert await w.refused(self.DELETE_SLICE, t=w.tx, je=w.payment) == SPLIT_UNBALANCED
    assert len(await w.slices()) == 2
    # Koppla bort removes every slice at once.
    await w.sql(self.DELETE_SPLIT, t=w.tx)
    assert await w.slices() == []

  async def test_lets_a_storno_unwind_the_split_the_reversed_verifikat_slice_first_the_survivor_next(self, w: World) -> None:
    await w.mixed_split()
    # Storno of the payment, as reverse_entry leaves it: the mirrored storno posted, the original marked reversed.
    reversal = await w.draft(120)
    await w.sql("UPDATE journal_entries SET source_type = 'storno', reverses_id = :o WHERE id = :id", id=reversal, o=w.payment)
    await w.post(reversal)
    await w.sql("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :r WHERE id = :id", id=w.payment, r=reversal)
    # reverse_entry's first write: the reversed verifikat's slice goes.
    await w.sql("DELETE FROM transaction_voucher_links WHERE journal_entry_id = :je", je=w.payment)
    assert await w.slices() == [(w.credit_note, 20)]
    # Its next write: the surviving slice of the broken split.
    await w.sql(self.DELETE_SPLIT, t=w.tx)
    assert await w.slices() == []

  async def test_still_accepts_same_sign_slices_that_do_not_yet_add_up_to_the_row(self, w: World) -> None:
    second = await supplier_payment(w.session, w.owner, 103, 40, "Andra betalningen")
    # A full same-sign 1:N split, then a partial one (a samlingsverifikat still waiting for its last bank line is
    # legitimate).
    await w.slices_linked((w.payment, -60), (second, -40))
    await w.sql(self.DELETE_SLICE, t=w.tx, je=second)
    assert await w.slices() == [(w.payment, -60)]
