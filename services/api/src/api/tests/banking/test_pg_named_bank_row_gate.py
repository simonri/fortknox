"""Port of tests/pg/named-bank-row-gate.pg.test.ts (9). #203: a bank row a posted verifikat was booked from, while no
pointer or link anchors it, is booked. A door posts the verifikat and claims the row in a second write; when the claim and its
compensating storno both failed (the busy bank-account lock), the verifikat stood beside a row that read open, and the row was
booked a second time. The gate every booking door asks (api.transactions.is_booked) reads the posted verifikat booked from
the row too, on real Postgres here:

- the row is refused, naming the verifikat, by the gate, the categorize door and a new samlingsverifikat;
- a storno of the verifikat opens the row again (the storno is 'storno', the reversed original is not posted), and a
  cancelled draft names nothing;
- a correction of the verifikat does not: the correction books the row's money on, as public.standing_correction reads it;
- linking the verifikat to the row is the way on: the row is then booked once, by its pointer;
- a verifikat that names the row only in its bank booking context is not read by the gate. The database refuses a second
  verifikat over the row where it is posted (guard_bank_row_single_booking, #205).

bank_row_anchors and the work lists still read the row as open; that is #148, not this gate."""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.engine import reverse_entry
from api.tests.banking.pg_world import refusal, rows, scalar
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.bank_row_shapes import AMOUNT, DATE, Books, bank_lines, books, correction_of, reverse, set_pointer
from api.tests.fixtures.pg import as_user, insert_draft_journal_entry, insert_posted_bank_journal_entry, insert_posted_journal_entry, insert_transaction
from api.transactions.bulk_book import bulk_book_transactions
from api.transactions.categorize_core import categorize_transaction
from api.transactions.is_booked import assert_transaction_bookable, decide_bank_row_rebooking
from api.transactions.link_journal_entry import link_transaction_to_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


async def bank_row(session: AsyncSession, b: Books) -> UUID:
  return await insert_transaction(session, b.company_id, b.user_id, transaction_date=DATE, amount=-AMOUNT, cash_account_id=b.cash)


async def booked_from(session: AsyncSession, b: Books, tx: UUID, voucher_number: int) -> UUID:
  return await insert_posted_bank_journal_entry(session, b.seeded, transaction_id=tx, voucher_number=voucher_number, entry_date=DATE, lines=bank_lines(-AMOUNT))


async def unclaimed(session: AsyncSession, b: Books) -> tuple[UUID, UUID]:
  """An open row and a posted verifikat booked from it whose claim never landed."""
  tx = await bank_row(session, b)
  return tx, await booked_from(session, b, tx, 31)


async def stored(session: AsyncSession, tx: UUID) -> dict[str, Any]:
  [row] = await rows(session, "SELECT id, journal_entry_id, reconciliation_method, is_ignored FROM transactions WHERE id = :t", t=tx)
  return row


async def gate(session: AsyncSession, b: Books, tx: UUID, *, replace: bool = False) -> str | tuple[str, str, str | None]:
  """The gate's answer as the signed-in owner: open, replace, or (via, verifikat, its label) of a refusal."""
  row = await stored(session, tx)
  async with as_user(session, b.user_id, b.company_id):
    decision = await decide_bank_row_rebooking(session, b.company_id, row, replace=replace)
  if decision["outcome"] != "refuse":
    return decision["outcome"]
  return decision["via"], str(decision["journalEntryId"]), decision["voucher"]


async def bookable(session: AsyncSession, b: Books, tx: UUID) -> dict[str, Any]:
  row = await stored(session, tx)
  async with as_user(session, b.user_id, b.company_id):
    return dict(await assert_transaction_bookable(session, b.company_id, row))


async def as_person[T](session: AsyncSession, b: Books, call: Callable[[], Awaitable[T]]) -> T:
  async with as_user(session, b.user_id, b.company_id):
    return await run_with_actor(CommitActor(type="user"), call)


async def entry_count(session: AsyncSession, b: Books) -> int:
  return await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=b.company_id)


class TestARowAPostedVerifikatNamesWithNoPointerAndNoLink:
  async def test_is_refused_by_the_gate_naming_the_verifikat(self, session: AsyncSession) -> None:
    b = await books(session)
    tx, first = await unclaimed(session, b)
    assert await gate(session, b, tx) == ("named", str(first), "A31")
    assert await bookable(session, b, tx) == {
      "ok": False,
      "code": "TRANSACTION_ALREADY_CATEGORIZED",
      "journalEntryId": str(first),
      "via": "named",
      "voucher": "A31",
    }

  async def test_is_refused_by_the_categorize_door_before_anything_is_written(self, session: AsyncSession) -> None:
    b = await books(session)
    tx, first = await unclaimed(session, b)
    before = await entry_count(session, b)

    outcome = await as_person(
      session,
      b,
      lambda: categorize_transaction(
        session, b.user_id, b.company_id, str(tx), {"is_business": True, "category": "expense_bank_fees"}, on_booked="update_flags"
      ),
    )

    assert (outcome["ok"], outcome["code"]) == (False, "TRANSACTION_ALREADY_CATEGORIZED")
    assert (str(outcome["details"]["journal_entry_id"]), outcome["details"]["via"]) == (str(first), "named")
    assert await entry_count(session, b) == before

  async def test_gets_no_new_samlingsverifikat(self, session: AsyncSession) -> None:
    b = await books(session)
    tx, first = await unclaimed(session, b)
    body = {
      "tx_ids": [str(tx)],
      "entry_description": "Bankavgift",
      "manual_lines": [
        {"account_number": "6110", "debit_amount": AMOUNT, "credit_amount": 0, "currency": "SEK"},
        {"account_number": "1930", "debit_amount": 0, "credit_amount": AMOUNT, "currency": "SEK"},
      ],
    }

    outcome = await as_person(session, b, lambda: bulk_book_transactions(session, b.company_id, b.user_id, structlog.get_logger("test"), body, dry_run=True))

    assert (outcome.ok, outcome.code) == (False, "BULK_BOOK_TX_ALREADY_BOOKED")
    assert outcome.details == {"tx_id": str(tx), "via": "named", "journal_entry_id": str(first), "voucher": "A31"}

  async def test_reads_open_to_the_gate_when_a_verifikat_names_it_only_in_its_bank_booking_context_and_the_database_refuses_a_second(
    self, session: AsyncSession
  ) -> None:
    b = await books(session)
    tx = await bank_row(session, b)
    context = await rows(
      session,
      """SELECT t.id AS transaction_id, t.cash_account_id, t.date::text AS date, t.amount::float8 AS amount,
                COALESCE(t.currency, 'SEK') AS currency,
                public.bank_anchor_settlement_account(t.company_id, t.cash_account_id, t.currency) AS settlement_account
           FROM transactions t WHERE t.id = :t""",
      t=tx,
    )
    manual = await insert_posted_journal_entry(
      session, b.seeded, entry_date=DATE, voucher_number=32, source_type="manual", bank_booking_context=context, lines=bank_lines(-AMOUNT)
    )

    # The database knows; the gate does not ask it.
    naming = await rows(session, "SELECT e FROM public.posted_entries_naming_bank_row(:c, :t) e", c=b.company_id, t=tx)
    assert [r["e"] for r in naming] == [manual]
    assert await gate(session, b, tx) == "open"

    # So a door gets as far as posting, and the database refuses it there (#205): nothing posted, no draft left.
    refused = await refusal(session, booked_from(session, b, tx, 33))
    assert (refused.code, refused.message.splitlines()[0]) == ("PT409", "BANK_ROW_ALREADY_BOOKED")
    count = "SELECT count(*) FROM journal_entries WHERE source_type = 'bank_transaction' AND source_id = :t"
    assert await scalar(session, count, t=tx) == 0

  async def test_opens_again_once_the_verifikat_is_reversed_the_storno_names_nothing(self, session: AsyncSession) -> None:
    b = await books(session)
    tx, first = await unclaimed(session, b)
    # The engine's storno resolves each line's account in the chart.
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
        VALUES (:u, :c, '1930', 'Bank', 1, 'asset', 'debit'), (:u, :c, '6110', 'Kontorsmaterial', 6, 'expense', 'debit')
        ON CONFLICT DO NOTHING
      """),
      {"u": b.user_id, "c": b.company_id},
    )

    storno = await run_with_actor(CommitActor(type="user"), lambda: reverse_entry(session, b.company_id, b.user_id, str(first), DATE.isoformat()))

    entries = await rows(
      session, "SELECT id::text, status, source_type FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[])) ORDER BY status", ids=[str(first), storno["id"]]
    )
    assert entries == [
      {"id": storno["id"], "status": "posted", "source_type": "storno"},
      {"id": str(first), "status": "reversed", "source_type": "bank_transaction"},
    ]
    assert await gate(session, b, tx) == "open"
    assert (await bookable(session, b, tx)) == {"ok": True}

  async def test_stays_refused_after_the_verifikat_is_corrected_the_correction_books_the_money_on(self, session: AsyncSession) -> None:
    b = await books(session)
    tx, first = await unclaimed(session, b)
    correction = await correction_of(session, b, first, -AMOUNT)
    await reverse(session, first)

    assert await gate(session, b, tx) == ("named", str(correction), None)
    verdict = await bookable(session, b, tx)
    assert (verdict["ok"], verdict["via"], verdict["journalEntryId"]) == (False, "named", str(correction))

  async def test_is_open_beside_a_draft_booked_from_it_that_was_cancelled_before_its_number_a_draft_names_nothing(self, session: AsyncSession) -> None:
    b = await books(session)
    tx = await bank_row(session, b)
    await insert_draft_journal_entry(session, b.seeded, entry_date=DATE, description="Avbrutet utkast", source_type="bank_transaction", source_id=tx)
    await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE source_id = :t"), {"t": tx})
    assert await gate(session, b, tx) == "open"

  async def test_is_booked_once_when_the_verifikat_is_linked_to_it_the_way_on_the_refusal_names(self, session: AsyncSession) -> None:
    b = await books(session)
    tx, first = await unclaimed(session, b)

    linked = await as_person(
      session,
      b,
      lambda: link_transaction_to_journal_entry(session, b.user_id, b.company_id, {"transactionId": str(tx), "journalEntryId": str(first)}),
    )

    assert linked["ok"], linked
    assert str((await stored(session, tx))["journal_entry_id"]) == str(first)
    assert await gate(session, b, tx) == ("pointer", str(first), "A31")


class TestThe203PairsAsTheyStandTheSecondBookingHoldsThePointerTheFirstStillNamesTheRow:
  async def test_never_replaces_the_second_while_the_first_books_the_row_too(self, session: AsyncSession) -> None:
    b = await books(session)
    tx, first = await unclaimed(session, b)
    # Posted before guard_bank_row_single_booking (#205), which refuses it now.
    await session.execute(text("ALTER TABLE journal_entries DISABLE TRIGGER guard_bank_row_single_booking"))
    second = await booked_from(session, b, tx, 33)
    await session.execute(text("ALTER TABLE journal_entries ENABLE TRIGGER guard_bank_row_single_booking"))
    await set_pointer(session, tx, second)

    assert await gate(session, b, tx) == ("pointer", str(second), "A33")
    assert await gate(session, b, tx, replace=True) == ("named", str(first), "A31")
