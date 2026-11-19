"""Port of tests/pg/transactions-transaction-method.pg.test.ts (10 counted; 1 ported): the closed-vocabulary CHECK on
transactions.transaction_method accepts the vocabulary and NULL and refuses anything else with 23514.

The other nine cases run the one-time data backfill migration 20260808090100_transactions_transaction_method_backfill
over existing rows. Fortknox starts fresh on a schema-only baseline (PLAN 1 Data) and ships no counterpart of that SQL,
so they are not ported (the bas2026 precedent, DECISIONS banking.tests.03). Rows get their method at ingest from
api.transactions.transaction_method, whose classification, phrase strip and adjective guard
test_transaction_method_lib.py covers.
"""

import pytest
from api.tests.banking.pg_world import insert_transaction
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestCheckConstraint:
  async def test_accepts_vocabulary_values_and_null_rejects_anything_else(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id)

    await session.execute(text("UPDATE transactions SET transaction_method = 'card' WHERE id = :id"), {"id": tx})
    await session.execute(text("UPDATE transactions SET transaction_method = NULL WHERE id = :id"), {"id": tx})
    async with refused(session) as refusal:
      await session.execute(text("UPDATE transactions SET transaction_method = 'bankid' WHERE id = :id"), {"id": tx})
    assert refusal.sqlstate == "23514"
