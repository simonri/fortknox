"""Port of src/lib/transactions/__tests__/detail-columns.test.ts (2): TRANSACTION_DETAIL_COLUMNS against the migrated
transactions table (the TS replayed the migration files)."""

import pytest
from api.transactions.detail_columns import TRANSACTION_DETAIL_COLUMNS
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ON_LIST = [column.strip() for column in TRANSACTION_DETAIL_COLUMNS.split(",")]

# Read parity: a column stored on a bank row is on the detail read, or named here with the reason it is left out. A
# migration adding a column fails this test until someone decides which. Prefer moving a column onto the read.
LEFT_OUT = {
  "company_id": "tenancy: the caller named the company",
  "user_id": "a person id; agent reads name people, never by id",
  "bank_connection_id": "internal connection row; cash_account_id names the account",
  "bank_file_import_id": "internal import batch id",
  "raw_document_id": "the archived raw bank page, an internal audit artefact",
  "enrichment": "raw enrichment payload; its readable parts are columns already on the read",
  "enriched_at": "internal timestamp of the enrichment run; is_enriched is on the read",
  "potential_rot_rut_payout_request_id": "not decided yet (2026-11-09): ROT/RUT payout suggestion pointer",
  "mcc_code": "not decided yet (2026-11-09): card merchant category code, no screen shows it",
  "notes": "not decided yet (2026-11-09)",
  "bank_transaction_code": "not decided yet (2026-11-09): ISO 20022 bank transaction code",
  "proprietary_bank_transaction_code": "not decided yet (2026-11-09)",
  "link_basis": "the verifikat link's basis: served on that link in gnubok_get_record, not as a row field",
  "link_evidence": "served with link_basis on the verifikat link in gnubok_get_record",
}


async def _table_columns(session: AsyncSession) -> set[str]:
  found = await session.execute(text("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'transactions'"))
  return set(found.scalars())


class TestTransactionDetailColumns:
  async def test_names_only_columns_the_transactions_table_has(self, session: AsyncSession) -> None:
    assert [column for column in ON_LIST if column not in await _table_columns(session)] == []
    assert len(ON_LIST) == len(set(ON_LIST))
    # The bank's own text and ids (an agent tells a resent row apart by them).
    assert {"external_id", "original_description", "provider_transaction_id", "end_to_end_id", "value_date"} <= set(ON_LIST)

  async def test_returns_every_transactions_column_or_names_it_as_left_out_with_a_reason(self, session: AsyncSession) -> None:
    columns = await _table_columns(session)
    # gnubok_get_transaction also selects is_ignored and is_booked (returned as booked).
    on_read = {*ON_LIST, "is_ignored", "is_booked"}
    assert columns - on_read - LEFT_OUT.keys() == set()
    # The list only shrinks: a name the read now returns, or the table no longer has, goes.
    assert [column for column in LEFT_OUT if column in on_read or column not in columns] == []
