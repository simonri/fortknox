"""Link-basis coverage ratchet: every NEW link records why it exists (api.bookkeeping.link_basis). Port of
src/lib/links/__tests__/link-basis-coverage.test.ts (4 cases). Coverage can only grow.

The scan (link_writer_scan) finds every writer of a link in the Python code and every SQL function the database holds
that writes one. A writer that does not stamp link_basis must be listed below, as a move or restore of an existing link
(no new link, nothing to say) or as a writer not stamped yet. The counts are exact: a new unstamped writer fails here
until it stamps, and a listed writer that starts stamping fails here until its entry is removed, so the list only ever
shrinks.

Accounted's not-yet-stamped list is empty at the pin. Fortknox's holds the writers whose port still stands at the
previous pin: the chunk that brings each file to the pin stamps it and removes its entry (docs/port/FOLLOWUPS.md).
"""

import re
from collections.abc import Sequence

import pytest
from api.bookkeeping.link_basis import LINK_BASES
from api.tests.bookkeeping.link_writer_scan import (
  LINK_COLUMN_TABLES,
  LINK_ROW_TABLES,
  LinkWriterSite,
  scan_application_writers,
  scan_source,
  sql_body_writes_link,
  unstamped_by_file,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Writes that move or restore an existing link: no new link, so no basis to record.
MOVES_AND_RESTORES: dict[str, tuple[int, str]] = {
  "bookkeeping/journal_rpc.py": (
    3,
    "delete_last_voucher points bank rows and voucher links back at the original when the correction is deleted, and clears the rest.",
  ),
  "bookkeeping/storno_service.py": (
    2,
    "_relink_transactions_to_entry moves the pointer and the voucher links to the correction; the basis follows (the kept trigger keeps it on"
    + " transactions, the voucher-link update leaves it alone).",
  ),
  "documents/service.py": (1, "relink_documents_to_correction moves underlag onto the correction; the update leaves link_basis as it was."),
  "reconciliation/bank_reconciliation.py": (1, "link_transaction_to_vouchers puts the pointer back to its previous value after a failed junction insert."),
  "transactions/link_journal_entry.py": (1, "rollback_tx_link restores the row as it was read before a failed settlement."),
}

# Writers of a new link that do not stamp a basis yet, with the module whose chunks bring them to the pin. Shrink-only,
# never add.
NOT_YET_STAMPED: dict[str, tuple[int, str]] = {
  "documents/inbox_convert.py": (1, "purchasing"),
  "expenses/claims_service.py": (1, "purchasing"),
  "expenses/payout_batch_rpc.py": (1, "purchasing"),
  "invoices/invoice_payment_row.py": (1, "invoicing"),
  "invoices/issue_and_book.py": (1, "invoicing"),
  "invoices/rot_rut_settle.py": (1, "invoicing"),
  "invoices/voucher_matching.py": (1, "invoicing"),
  "supplier_invoices/credit.py": (1, "purchasing"),
  "supplier_invoices/inbox_item_routes.py": (1, "purchasing"),
  "supplier_invoices/voucher_settlement_rpc.py": (2, "purchasing"),
  "transactions/bulk_book.py": (3, "banking"),
  "transactions/categorize_core.py": (1, "banking"),
  "transactions/document_attach.py": (1, "banking"),
  "transactions/endpoints.py": (6, "banking"),
  "transactions/ingest.py": (1, "banking"),
  "transactions/invoice_match_endpoints.py": (2, "banking"),
  "transactions/link_journal_entry.py": (1, "banking"),
  "transactions/stranded_relink.py": (1, "banking"),
  "transactions/supplier_match_endpoints.py": (3, "banking"),
}


@pytest.fixture(scope="module")
def writers() -> Sequence[LinkWriterSite]:
  return scan_application_writers()


class TestLinkBasisCoverageRatchet:
  def test_finds_the_link_writers_it_is_meant_to_watch(self, writers: Sequence[LinkWriterSite]) -> None:
    # A scan that silently stopped seeing the code would pass the ratchet vacuously. These writers are known to exist
    # and to stamp.
    stamped = {s.file for s in writers if s.stamped}
    assert {
      "bookkeeping/customer_invoice_underlag.py",
      "bookkeeping/document_service.py",
      "documents/link_document.py",
      "reconciliation/ledger_settlement_store.py",
      "reconciliation/match_batch_allocate.py",
      "transactions/bank_link.py",
    } <= stamped
    assert len(writers) >= 40

  def test_every_unstamped_writer_is_listed_with_its_exact_count(self, writers: Sequence[LinkWriterSite]) -> None:
    expected: dict[str, int] = {}
    for listed in (MOVES_AND_RESTORES, NOT_YET_STAMPED):
      for file, (count, _) in listed.items():
        expected[file] = expected.get(file, 0) + count
    sites = "\n  ".join(f"{s.file}:{s.line} {s.op} {s.table}" for s in writers if not s.stamped)
    assert unstamped_by_file(writers) == expected, (
      f"Unstamped link writers:\n  {sites}\nA new link writer stamps its basis: write link_basis_columns(...) into the row"
      + " (api.bookkeeping.link_stamp). A listed file that now stamps more sites lowers or drops its entry."
    )

  @pytest.mark.asyncio
  async def test_no_function_the_database_holds_writes_a_link_without_a_basis(self, session: AsyncSession) -> None:
    """Accounted's two (delete_last_voucher, relink_documents_to_correction) and its stamped ones moved to Python."""
    bodies = (await session.execute(text("SELECT proname, prosrc FROM pg_proc WHERE pronamespace IN ('public'::regnamespace, 'app'::regnamespace)"))).all()
    assert len(bodies) > 100
    assert [name for name, body in bodies if sql_body_writes_link(body) and not re.search(r"\blink_basis\b", body, re.I)] == []

  @pytest.mark.asyncio
  async def test_the_vocabulary_in_code_is_the_one_every_check_constraint_enforces(self, session: AsyncSession) -> None:
    checks = (
      await session.execute(
        text("SELECT conrelid::regclass::text, pg_get_constraintdef(oid) FROM pg_constraint WHERE contype = 'c' AND conname LIKE '%\\_link\\_basis\\_check'")
      )
    ).all()
    assert sorted(table for table, _ in checks) == sorted((*LINK_ROW_TABLES, *LINK_COLUMN_TABLES))
    for table, definition in checks:
      assert tuple(re.findall(r"'([a-z_]+)'", definition)) == LINK_BASES, table


class TestTheScan:
  """The shapes of a writer the scan reads."""

  @pytest.mark.parametrize(
    ("source", "expected"),
    [
      ('q = "INSERT INTO invoice_payments (id) VALUES (1)"', [("invoice_payments", "insert", False)]),
      ('q = "INSERT INTO transactions (id) VALUES (1)"', []),
      ('q = "INSERT INTO document_attachments (journal_entry_id, link_basis) VALUES (:j, :b)"', [("document_attachments", "insert", True)]),
      ('q = "UPDATE transactions SET journal_entry_id = NULL WHERE id = :id"', []),
      ('q = "UPDATE transactions t SET is_business = true WHERE journal_entry_id = :j"', []),
      ('q = "UPDATE transactions t SET journal_entry_id = :j WHERE id = :id"', [("transactions", "update", False)]),
      ('q = "UPDATE supplier_invoice_payments SET transaction_id = :t WHERE id = :id"', [("supplier_invoice_payments", "update", False)]),
      (
        'def f():\n  sets = "journal_entry_id = :j, link_basis = :b"\n  run(f"UPDATE transactions SET {sets} WHERE id = :id")',
        [("transactions", "update", True)],
      ),
      (
        'def write(values):\n  sets = ", ".join(values)\n  run(f"UPDATE transactions SET {sets} WHERE id = :id")\n'
        + 'def link(j):\n  write({"journal_entry_id": j})\ndef clear():\n  write({"journal_entry_id": None})',
        [("transactions", "update", False)],
      ),
      (
        'def f():\n  for table in ("transactions", "journal_entries"):\n    run(f"UPDATE {table} SET journal_entry_id = :to WHERE id = :id")',
        [("transactions", "update", False)],
      ),
      ('async def f(j):\n  await upload_document(s, u, c, file, {"journal_entry_id": j})', [("document_attachments", "upload_document", False)]),
      (
        'async def f(j):\n  meta = {}\n  meta["journal_entry_id"] = j\n  meta["linkBasis"] = basis\n  await upload_document(s, u, c, file, meta)',
        [("document_attachments", "upload_document", True)],
      ),
    ],
  )
  def test_reads_a_writer(self, source: str, expected: list[tuple[str, str, bool]]) -> None:
    assert [(s.table, s.op, s.stamped) for s in scan_source(source)] == expected

  def test_reads_a_sql_function_body(self) -> None:
    assert sql_body_writes_link("BEGIN UPDATE public.transactions SET journal_entry_id = v_id WHERE id = p; END")
    assert sql_body_writes_link("INSERT INTO public.transaction_voucher_links (id) VALUES (v)")
    assert not sql_body_writes_link("-- UPDATE transactions SET journal_entry_id = v\nUPDATE transactions SET journal_entry_id = NULL WHERE id = p;")
