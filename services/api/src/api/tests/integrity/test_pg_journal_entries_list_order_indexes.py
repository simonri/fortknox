"""Port of tests/pg/journal-entries-list-order-indexes.pg.test.ts (20261031110200).

The verifikat list's all-years path orders one company's entries by date (entry_date, voucher_series, voucher_number,
id) or by voucher (voucher_series, voucher_number, id), all keys in one direction, and keeps the first page. What makes
that a bounded range scan is a catalog property: a plain (non-partial) btree whose keys are company_id followed by
exactly the list's sort keys, in that order. That is what this asserts, so a later "redundant index" cleanup cannot
drop or reorder them unnoticed.

Deliberately not asserted, as in Accounted: the EXPLAIN shape (a fresh fixture holds a handful of rows, where the
planner rightly prefers a sort or a seq scan whatever indexes exist).
"""

from typing import Any

import pytest
import pytest_asyncio
from api.tests.banking.pg_world import rows
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EXPECTED = {
  "idx_journal_entries_company_date_voucher": ["company_id", "entry_date", "voucher_series", "voucher_number", "id"],
  "idx_journal_entries_company_voucher": ["company_id", "voucher_series", "voucher_number", "id"],
}


@pytest_asyncio.fixture
async def indexes(session: AsyncSession) -> dict[str, dict[str, Any]]:
  found = await rows(
    session,
    """
    SELECT ci.relname AS index_name,
           am.amname AS method,
           array_agg(a.attname::text ORDER BY k.ord) AS columns,
           pg_get_expr(i.indpred, i.indrelid) AS predicate,
           i.indisunique AS is_unique
      FROM pg_index i
      JOIN pg_class ci ON ci.oid = i.indexrelid
      JOIN pg_am am ON am.oid = ci.relam
      CROSS JOIN LATERAL unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
      JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
     WHERE i.indrelid = 'public.journal_entries'::regclass
       AND ci.relname = ANY(CAST(:names AS text[]))
     GROUP BY ci.relname, am.amname, i.indpred, i.indrelid, i.indisunique
    """,
    names=list(EXPECTED),
  )
  return {row["index_name"]: row for row in found}


class TestJournalEntriesListOrderIndexes:
  async def test_both_indexes_exist_on_journal_entries(self, indexes: dict[str, dict[str, Any]]) -> None:
    assert sorted(indexes) == sorted(EXPECTED)

  async def test_keys_each_index_on_company_id_followed_by_exactly_the_list_sort_keys(self, indexes: dict[str, dict[str, Any]]) -> None:
    assert {name: row["columns"] for name, row in indexes.items()} == EXPECTED

  async def test_keeps_them_plain_btrees_with_no_predicate_and_not_unique(self, indexes: dict[str, dict[str, Any]]) -> None:
    assert {name: (row["method"], row["predicate"], row["is_unique"]) for name, row in indexes.items()} == dict.fromkeys(EXPECTED, ("btree", None, False))
