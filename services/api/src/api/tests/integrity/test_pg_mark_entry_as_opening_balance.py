"""Port of tests/pg/mark-entry-as-opening-balance.pg.test.ts, the trigger half.

- the enforce_journal_entry_immutability carve-out: gnubok.allow_source_type_retag lets manual/import ->
  opening_balance through, and nothing else;
- block_transaction_link_to_opening_balance: a bank transaction never links to an opening balance entry.

The mark_entry_as_opening_balance RPC block (7 cases) moves with that RPC's port (python_service, import_export).
"""

from datetime import date
from uuid import UUID

import pytest
from api.common.db import sanctioned
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, insert_transaction, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

IMMUTABLE = r"(?i)Committed entries are immutable"
OPENING_BALANCE_LINK = r"(?i)opening balance entry"
# A realistic bank-account IB.
IB_LINES = (Line("1930", debit_amount=5000), Line("2099", credit_amount=5000))


async def _posted(session: AsyncSession, seeded: Seeded, source_type: str = "manual") -> UUID:
  return await insert_posted_journal_entry(
    session, seeded, voucher_number=1, source_type=source_type, entry_date=date(2026, 1, 1), description="Ingående balanser 2026", lines=IB_LINES
  )


class TestSourceTypeRetagCarveOut:
  async def test_blocks_a_bare_source_type_update_when_the_bypass_flag_is_not_set(self, session: AsyncSession) -> None:
    entry_id = await _posted(session, await seed_company(session))
    async with refused(session, IMMUTABLE):
      await session.execute(text("UPDATE journal_entries SET source_type = 'opening_balance' WHERE id = :id"), {"id": entry_id})

  async def test_allows_a_source_type_only_retag_when_the_bypass_flag_is_set(self, session: AsyncSession) -> None:
    entry_id = await _posted(session, await seed_company(session))
    async with sanctioned(session, "gnubok.allow_source_type_retag"):
      await session.execute(text("UPDATE journal_entries SET source_type = 'opening_balance' WHERE id = :id"), {"id": entry_id})
    assert await scalar(session, "SELECT source_type FROM journal_entries WHERE id = :id", id=entry_id) == "opening_balance"

  async def test_blocks_even_with_the_flag_when_another_field_also_changes(self, session: AsyncSession) -> None:
    entry_id = await _posted(session, await seed_company(session))
    async with refused(session, IMMUTABLE):
      async with sanctioned(session, "gnubok.allow_source_type_retag"):
        await session.execute(text("UPDATE journal_entries SET source_type = 'opening_balance', description = 'tampered' WHERE id = :id"), {"id": entry_id})

  async def test_blocks_even_with_the_flag_when_the_target_source_type_is_not_opening_balance(self, session: AsyncSession) -> None:
    entry_id = await _posted(session, await seed_company(session))
    async with refused(session, IMMUTABLE):
      async with sanctioned(session, "gnubok.allow_source_type_retag"):
        await session.execute(text("UPDATE journal_entries SET source_type = 'system' WHERE id = :id"), {"id": entry_id})


class TestTransactionLinkNotOpeningBalance:
  async def test_refuses_inserting_a_transaction_linked_to_an_opening_balance_entry(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await _posted(session, seeded, source_type="opening_balance")
    async with refused(session, OPENING_BALANCE_LINK):
      await insert_transaction(session, seeded.company_id, seeded.user_id, amount=5000, journal_entry_id=entry_id)

  async def test_refuses_updating_journal_entry_id_to_point_at_an_opening_balance_entry(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await _posted(session, seeded, source_type="opening_balance")
    transaction_id = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=5000)
    async with refused(session, OPENING_BALANCE_LINK):
      await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"je": entry_id, "id": transaction_id})

  async def test_allows_linking_to_an_ordinary_entry_and_unlinking_back_to_null(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await _posted(session, seeded)
    transaction_id = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=5000)
    linked = "SELECT journal_entry_id FROM transactions WHERE id = :id"
    await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"je": entry_id, "id": transaction_id})
    assert await scalar(session, linked, id=transaction_id) == entry_id
    await session.execute(text("UPDATE transactions SET journal_entry_id = NULL WHERE id = :id"), {"id": transaction_id})
    assert await scalar(session, linked, id=transaction_id) is None

  async def test_leaves_updates_that_do_not_change_journal_entry_id_alone(self, session: AsyncSession) -> None:
    """A same-value SET must not raise although the trigger's UPDATE OF column list matches."""
    seeded = await seed_company(session)
    entry_id = await _posted(session, seeded)
    transaction_id = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=5000, journal_entry_id=entry_id)
    await session.execute(text("UPDATE transactions SET journal_entry_id = journal_entry_id, description = 'touched' WHERE id = :id"), {"id": transaction_id})
    assert await scalar(session, "SELECT description FROM transactions WHERE id = :id", id=transaction_id) == "touched"
