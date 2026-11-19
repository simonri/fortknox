"""Port of tests/pg/transactions-potential-journal-entry.pg.test.ts (8): the persisted journal-entry match
suggestion on transactions. The all-or-nothing CHECK transactions_potential_je_check on the trio, the kept SQL
BEFORE trigger clear_potential_journal_entry_on_close (self-clear on link or ignore, and the sibling-clear once the
suggested verifikat is consumed), clear_je_suggestions_on_reversal on the storno status transition, and the two
sweep-summary JSONB columns. The TS wrote through the superuser pool; here the rows go through the test's session on
the trusted path, every accounting guard on. Fixture verifikat keep Accounted's voucher number 0.
"""

from decimal import Decimal
from typing import Any

import pytest
from api.tests.banking.pg_world import insert_transaction, rows
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_posted_entry(session: AsyncSession, s: Seeded) -> str:
  """The suggested expense voucher matching the outgoing bank fixtures, all lines inserted before posting."""
  entry_id = await insert_posted_journal_entry(session, s, voucher_number=0, lines=(Line("4000", debit_amount=100), Line("1930", credit_amount=100)))
  return str(entry_id)


async def set_suggestion(session: AsyncSession, tx_id: str, je_id: str) -> None:
  await session.execute(
    text("""UPDATE transactions
               SET potential_journal_entry_id = :je, potential_match_method = 'auto_date_range', potential_match_confidence = 0.85
             WHERE id = :id"""),
    {"id": tx_id, "je": je_id},
  )


async def get_suggestion(session: AsyncSession, tx_id: str) -> dict[str, Any]:
  found = await rows(
    session,
    """SELECT potential_journal_entry_id::text AS potential_journal_entry_id, potential_match_method, potential_match_confidence
         FROM transactions WHERE id = :id""",
    id=tx_id,
  )
  return found[0]


async def link(session: AsyncSession, tx_id: str, je_id: str) -> None:
  await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"id": tx_id, "je": je_id})


class TestSchema:
  async def test_accepts_a_full_suggestion_trio_on_an_unlinked_transaction(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je_id = await insert_posted_entry(session, s)
    tx_id = await insert_transaction(session, s.company_id, s.user_id)

    await set_suggestion(session, tx_id, je_id)

    row = await get_suggestion(session, tx_id)
    assert row["potential_journal_entry_id"] == je_id
    assert row["potential_match_method"] == "auto_date_range"
    assert Decimal(row["potential_match_confidence"]) == Decimal("0.85")

  async def test_rejects_a_partial_trio_id_without_method_or_confidence(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je_id = await insert_posted_entry(session, s)
    tx_id = await insert_transaction(session, s.company_id, s.user_id)

    async with refused(session, "transactions_potential_je_check"):
      await session.execute(text("UPDATE transactions SET potential_journal_entry_id = :je WHERE id = :id"), {"id": tx_id, "je": je_id})


class TestSelfClearTrigger:
  async def test_clears_the_suggestion_when_the_transaction_is_linked_to_any_journal_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    suggested_je = await insert_posted_entry(session, s)
    other_je = await insert_posted_entry(session, s)
    tx_id = await insert_transaction(session, s.company_id, s.user_id)
    await set_suggestion(session, tx_id, suggested_je)

    # Link the row elsewhere (any path setting journal_entry_id qualifies).
    await link(session, tx_id, other_je)

    row = await get_suggestion(session, tx_id)
    assert row["potential_journal_entry_id"] is None
    assert row["potential_match_method"] is None
    assert row["potential_match_confidence"] is None

  async def test_clears_the_suggestion_when_the_transaction_is_ignored(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je_id = await insert_posted_entry(session, s)
    tx_id = await insert_transaction(session, s.company_id, s.user_id)
    await set_suggestion(session, tx_id, je_id)

    await session.execute(text("UPDATE transactions SET is_ignored = true WHERE id = :id"), {"id": tx_id})

    assert (await get_suggestion(session, tx_id))["potential_journal_entry_id"] is None


class TestSiblingClearOnConsumption:
  async def test_clears_other_rows_suggesting_a_verifikat_once_any_transaction_links_to_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je_id = await insert_posted_entry(session, s)
    tx_a = await insert_transaction(session, s.company_id, s.user_id, external_id="ext-a")
    tx_b = await insert_transaction(session, s.company_id, s.user_id, external_id="ext-b")
    await set_suggestion(session, tx_a, je_id)
    await set_suggestion(session, tx_b, je_id)

    # tx_a consumes the verifikat.
    await link(session, tx_a, je_id)

    # tx_b's suggestion is gone: bulk confirm can no longer double-consume.
    row_b = await get_suggestion(session, tx_b)
    assert row_b["potential_journal_entry_id"] is None
    assert row_b["potential_match_method"] is None

  async def test_does_not_clear_suggestions_pointing_at_other_verifikat(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je1 = await insert_posted_entry(session, s)
    je2 = await insert_posted_entry(session, s)
    tx_a = await insert_transaction(session, s.company_id, s.user_id, external_id="ext-a2")
    tx_b = await insert_transaction(session, s.company_id, s.user_id, external_id="ext-b2")
    await set_suggestion(session, tx_a, je1)
    await set_suggestion(session, tx_b, je2)

    await link(session, tx_a, je1)

    assert (await get_suggestion(session, tx_b))["potential_journal_entry_id"] == je2


class TestClearOnReversal:
  async def test_clears_suggestions_pointing_at_an_entry_that_is_reversed_via_storno(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je_id = await insert_posted_entry(session, s)
    tx_id = await insert_transaction(session, s.company_id, s.user_id)
    await set_suggestion(session, tx_id, je_id)

    # The storno path's status transition (posted -> reversed).
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": je_id})

    assert (await get_suggestion(session, tx_id))["potential_journal_entry_id"] is None


class TestSweepSummaryColumns:
  async def test_bank_file_imports_sie_sweep_and_bank_connections_last_sie_sweep_exist_as_jsonb(self, session: AsyncSession) -> None:
    found = await rows(
      session,
      """SELECT table_name, column_name, data_type
           FROM information_schema.columns
          WHERE table_schema = 'public'
            AND ((table_name = 'bank_file_imports' AND column_name = 'sie_sweep')
              OR (table_name = 'bank_connections' AND column_name = 'last_sie_sweep'))""",
    )
    assert len(found) == 2
    for row in found:
      assert row["data_type"] == "jsonb"
