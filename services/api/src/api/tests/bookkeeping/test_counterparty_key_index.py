"""Port of src/lib/bookkeeping/__tests__/counterparty-key-index.test.ts (3 cases): idx_transactions_booked_counterparty_key
(Accounted migration 20261123193000) stores normalize_counterparty_key's result for every booked bank row. Postgres
does not rebuild an expression index when the function behind it is redefined, so a later revision that redefines the
function must rebuild the index in the same file; otherwise rows written before it are looked up under their old key.

Fortknox: the TS read Accounted's supabase/migrations; here the same checks read Fortknox's own revisions. The index
and the function arrive in revision 0007 (baseline/0007_platform_schema_02.sql, from the pinned schema dump, so the
index is a plain CREATE INDEX: the dump carries no CONCURRENTLY). The function's reader (booking_precedents) is the
banking module's PortStub, so the "word for word" case waits on it.
"""

import re
from pathlib import Path

import pytest
from api.models.banking import Transaction

MIGRATIONS = Path(__file__).resolve().parents[4] / "migrations"
INDEX_REVISION = "0007_platform_schema_02"
INDEX = "idx_transactions_booked_counterparty_key"
EXPRESSION = "public.normalize_counterparty_key(COALESCE(NULLIF(merchant_name, ''::text), NULLIF(original_description, ''::text), description))"

REDEFINES = re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+(?:public\.)?normalize_counterparty_key\s*\(", re.I)
REBUILDS = re.compile(rf"REINDEX\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:public\.)?{INDEX}\b", re.I)


def revision_files() -> list[Path]:
  return sorted([*(MIGRATIONS / "versions").glob("*.py"), *(MIGRATIONS / "baseline").glob("*.sql")], key=lambda p: p.name)


class TestCounterpartyKeyIndex:
  def test_the_index_revision_is_in_the_tree_and_indexes_the_function(self) -> None:
    sql = (MIGRATIONS / "baseline" / f"{INDEX_REVISION}.sql").read_text()
    assert f"CREATE INDEX {INDEX} ON public.transactions" in sql
    assert EXPRESSION in sql
    index = next(i for i in Transaction.__table__.indexes if i.name == INDEX)
    assert any("normalize_counterparty_key(COALESCE(NULLIF(merchant_name" in str(e) for e in index.expressions)

  @pytest.mark.needs_stub("supabase/migrations/20261123193100_booking_precedents.sql:booking_precedents")
  def test_the_function_reads_the_rows_by_the_indexed_expression_word_for_word(self) -> None:
    source = (Path(__file__).resolve().parents[2] / "transactions" / "booking_precedent.py").read_text()
    assert (
      "public.normalize_counterparty_key(coalesce(nullif(t.merchant_name, ''), nullif(t.original_description, ''), t.description)) = k.counterparty_key"
      in source
    )
    assert "AND t.journal_entry_id IS NOT NULL" in source

  def test_every_later_revision_that_redefines_the_function_rebuilds_the_index(self) -> None:
    files = revision_files()
    assert any(f.name.startswith(INDEX_REVISION) for f in files)
    later = [f for f in files if f.name[:4] > INDEX_REVISION[:4]]
    missing = [f.name for f in later if REDEFINES.search(f.read_text()) and not REBUILDS.search(f.read_text())]
    assert missing == []
