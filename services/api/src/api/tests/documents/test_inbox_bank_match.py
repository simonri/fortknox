"""src/lib/documents/inbox-bank-match.ts, the stored proposal and its read (ported early by documents.delta.02 for
getInboxItem's bank_match). The source key and the rule bases are pinned to the TS by
tests/parity/documents/test_parity_bank_match.py; the read runs on real rows.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.documents.inbox_bank_match import bank_match_check_key, bank_match_rules_of, read_inbox_bank_match, read_inbox_bank_matches
from api.documents.inbox_item_state import INBOX_ITEM_DOCUMENT_HOLD, with_document_hold
from api.tests.documents.conftest import insert_doc, row
from api.tests.documents.test_document_actions import insert_item
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

READING = {"supplier": {"name": "ICA Maxi"}, "totals": {"total": 125}, "invoice": {"currency": "SEK"}}


class TestRulesVersion:
  def test_the_rules_version_rides_on_the_stored_key(self) -> None:
    key = bank_match_check_key({"id": "x", "extracted_data": READING})
    assert key.endswith("-r2")
    assert (bank_match_rules_of(key), bank_match_rules_of("v1:abcdef01"), bank_match_rules_of(""), bank_match_rules_of(None)) == (2, 1, None, None)


@pytest.mark.asyncio
class TestReadInboxBankMatch:
  async def proposed(self, session: AsyncSession, seeded: Seeded, tx: UUID, **over: Any) -> dict[str, Any]:
    """An open item carrying a proposal for `tx`, made for the reading it has, as the getInboxItem read gives it."""
    item = await insert_item(session, seeded, extracted_data=READING)
    key = bank_match_check_key({"id": str(item), "extracted_data": READING})
    await session.execute(
      text("""
        UPDATE invoice_inbox_items SET bank_match_transaction_id = :t, bank_match_basis = 'rule_amount_date',
               bank_match_evidence_level = 'stark', bank_match_source_key = :k WHERE id = :i
      """),
      {"t": tx, "k": key, "i": item},
    )
    for column, value in over.items():
      await session.execute(text(f"UPDATE invoice_inbox_items SET {column} = :v WHERE id = :i"), {"v": value, "i": item})
    found = await row(session, f"SELECT *, {INBOX_ITEM_DOCUMENT_HOLD} FROM invoice_inbox_items WHERE id = :i", i=item)
    assert found is not None
    return with_document_hold(found)

  async def test_answers_the_proposal_while_the_item_is_open_reads_the_same_and_its_bank_row_is_free(self, session: AsyncSession, seeded: Seeded) -> None:
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-125)
    item = await self.proposed(session, seeded, tx)
    match = await read_inbox_bank_match(session, seeded.company_id, item)
    assert match is not None
    assert (match["transaction_id"], match["currency"], match["basis"], match["evidence_level"]) == (str(tx), "SEK", "rule_amount_date", "stark")
    assert float(match["amount"]) == -125
    assert await read_inbox_bank_matches(session, seeded.company_id, [item]) == {str(item["id"]): match}

  async def test_answers_none_once_the_item_is_no_longer_open_or_reads_otherwise(self, session: AsyncSession, seeded: Seeded) -> None:
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-125)
    routed = await self.proposed(session, seeded, tx, routed_to_arkiv_at=datetime(2026, 3, 1, 10, tzinfo=UTC))
    assert await read_inbox_bank_match(session, seeded.company_id, routed) is None
    edited = await self.proposed(session, seeded, tx)
    edited["extracted_data"] = {**READING, "totals": {"total": 130}}
    assert await read_inbox_bank_match(session, seeded.company_id, edited) is None

  async def test_answers_none_for_a_bank_row_booked_or_claimed_by_another_item(self, session: AsyncSession, seeded: Seeded) -> None:
    booked = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-125)
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :t"), {"je": entry, "t": booked})
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    assert await read_inbox_bank_match(session, seeded.company_id, await self.proposed(session, seeded, booked)) is None

    claimed = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-125)
    item = await self.proposed(session, seeded, claimed)
    await insert_item(session, seeded, matched_transaction_id=claimed)
    assert await read_inbox_bank_match(session, seeded.company_id, item) is None

  async def test_a_document_on_the_bank_row_must_be_the_items_own(self, session: AsyncSession, seeded: Seeded) -> None:
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-125)
    other = await insert_doc(session, seeded)
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": other, "t": tx})
    assert await read_inbox_bank_match(session, seeded.company_id, await self.proposed(session, seeded, tx)) is None
