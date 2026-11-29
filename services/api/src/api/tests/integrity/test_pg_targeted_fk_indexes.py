"""Port of tests/pg/targeted-fk-indexes.pg.test.ts (20260901140000_targeted_fk_indexes.sql).

These indexes serve referential-integrity probes (`SELECT 1 FROM <child> WHERE <fk> = $1 FOR KEY SHARE`) that Postgres
runs once per deleted parent row. What has to hold for that to work is a catalog property, so that is what this
asserts:

- the index exists on the expected table,
- its LEADING key column is the fk column (a trailing position does not give the RI check a probe),
- a partial index's predicate is exactly `<col> IS NOT NULL`, which the RI qual `<col> = $1` implies.

Deliberately not asserted, as in Accounted: that EXPLAIN of the probe contains no "Seq Scan" (a fresh fixture holds a
handful of rows, where the planner correctly prefers a seq scan whatever indexes exist).
"""

from dataclasses import dataclass

import pytest
from api.tests.port_manifest import behind_pin
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

pytestmark = pytest.mark.asyncio


@dataclass(frozen=True, slots=True)
class IndexSpec:
  table: str
  index: str
  column: str
  # None for a plain index, otherwise the expected pg_get_expr predicate.
  predicate: str | None


EXPECTED = (
  IndexSpec("event_log", "idx_event_log_company_sequence", "company_id", None),
  IndexSpec("sie_imports", "idx_sie_imports_opening_balance_entry", "opening_balance_entry_id", "(opening_balance_entry_id IS NOT NULL)"),
  IndexSpec("skattekonto_transactions", "idx_skattekonto_transactions_je", "journal_entry_id", "(journal_entry_id IS NOT NULL)"),
  IndexSpec("skattekonto_transactions", "idx_skattekonto_transactions_suggested_je", "suggested_journal_entry_id", "(suggested_journal_entry_id IS NOT NULL)"),
  IndexSpec("supplier_invoices", "idx_supplier_invoices_payment_je", "payment_journal_entry_id", "(payment_journal_entry_id IS NOT NULL)"),
  IndexSpec("supplier_invoices", "idx_supplier_invoices_registration_je", "registration_journal_entry_id", "(registration_journal_entry_id IS NOT NULL)"),
  IndexSpec("supplier_invoices", "idx_supplier_invoices_transaction_id", "transaction_id", "(transaction_id IS NOT NULL)"),
  IndexSpec("transactions", "idx_transactions_potential_journal_entry", "potential_journal_entry_id", "(potential_journal_entry_id IS NOT NULL)"),
  IndexSpec("transactions", "idx_transactions_invoice_id", "invoice_id", "(invoice_id IS NOT NULL)"),
  IndexSpec("transactions", "idx_transactions_potential_invoice_id", "potential_invoice_id", "(potential_invoice_id IS NOT NULL)"),
  IndexSpec("invoices", "idx_invoices_credited_invoice_id", "credited_invoice_id", "(credited_invoice_id IS NOT NULL)"),
  IndexSpec("document_attachments", "idx_document_attachments_superseded_by_id", "superseded_by_id", "(superseded_by_id IS NOT NULL)"),
  IndexSpec("document_attachments", "idx_document_attachments_uploaded_by", "uploaded_by", None),
  IndexSpec("invoice_inbox_items", "idx_inbox_items_created_supplier_invoice", "created_supplier_invoice_id", "(created_supplier_invoice_id IS NOT NULL)"),
  IndexSpec("invoice_inbox_items", "idx_inbox_items_matched_supplier", "matched_supplier_id", "(matched_supplier_id IS NOT NULL)"),
  IndexSpec("invoice_inbox_items", "idx_inbox_items_document_id", "document_id", None),
  IndexSpec("deadlines", "idx_deadlines_customer_id", "customer_id", "(customer_id IS NOT NULL)"),
  IndexSpec("journal_entry_no_doc_required", "idx_jenodoc_user", "user_id", None),
)


@dataclass(frozen=True, slots=True)
class IndexRow:
  index_name: str
  table_name: str
  leading_column: str
  predicate: str | None


async def load_indexes(session: AsyncSession) -> dict[str, IndexRow]:
  rows = await session.execute(
    text("""
      SELECT ci.relname AS index_name,
             ct.relname AS table_name,
             a.attname AS leading_column,
             pg_get_expr(i.indpred, i.indrelid) AS predicate
        FROM pg_index i
        JOIN pg_class ci ON ci.oid = i.indexrelid
        JOIN pg_class ct ON ct.oid = i.indrelid
        JOIN pg_namespace n ON n.oid = ct.relnamespace AND n.nspname = 'public'
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
       WHERE ci.relname = ANY(:names)
    """).bindparams(bindparam("names", type_=ARRAY(Text()))),
    {"names": [spec.index for spec in EXPECTED]},
  )
  return {row.index_name: IndexRow(**row._asdict()) for row in rows}


class TestTargetedFkIndexes:
  async def test_creates_every_index_from_20260901140000_on_the_expected_table(self, session: AsyncSession) -> None:
    found = await load_indexes(session)
    assert [spec.index for spec in EXPECTED if spec.index not in found] == []
    for spec in EXPECTED:
      assert found[spec.index].table_name == spec.table

  async def test_puts_the_foreign_key_column_first_so_the_ri_check_gets_a_probe(self, session: AsyncSession) -> None:
    found = await load_indexes(session)
    for spec in EXPECTED:
      assert f"{spec.index}:{found[spec.index].leading_column}" == f"{spec.index}:{spec.column}"

  async def test_restricts_partial_indexes_to_a_predicate_the_ri_qual_implies(self, session: AsyncSession) -> None:
    found = await load_indexes(session)
    for spec in EXPECTED:
      assert f"{spec.index}:{found[spec.index].predicate or 'none'}" == f"{spec.index}:{spec.predicate or 'none'}"

  @behind_pin("files", "tests/pg/targeted-fk-indexes.pg.test.ts", "idx_invoices_journal_entry_id became idx_invoices_journal_entry_id_unique at the pin")
  async def test_leaves_already_covered_foreign_keys_with_a_single_leading_index(self, session: AsyncSession) -> None:
    # These three plan as Index Cond probes because their existing partial index leads on the fk column and its
    # predicate is implied by `col = $1`. A second index would be a pure duplicate, the mistake migration
    # 20260710101000 already had to undo on journal_entry_lines.
    covered = (
      ("transactions", "document_id", "idx_transactions_document_id"),
      ("invoices", "journal_entry_id", "idx_invoices_journal_entry_id"),
      ("invoice_payments", "journal_entry_id", "idx_invoice_payments_je_inv_unique"),
    )
    for table, column, expected_index in covered:
      rows = await session.execute(
        text("""
          SELECT ci.relname AS index_name
            FROM pg_index i
            JOIN pg_class ci ON ci.oid = i.indexrelid
            JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
           WHERE i.indrelid = CAST(:t AS regclass)
             AND a.attname = :col
           ORDER BY ci.relname
        """),
        {"t": f"public.{table}", "col": column},
      )
      assert list(rows.scalars()) == [expected_index]
