"""Port of src/lib/core/documents/__tests__/underlag-counts.test.ts (3 cases): the verifikat list asks for a whole
page's counts at once, the reads go out in chunks and merge into one answer. What counts is covered through the counts
route (tests/documents/test_document_collection_routes.py). Real verifikat and documents; the session records each
read's ids."""

from typing import Any

import pytest
from api.bookkeeping.underlag_counts import UNDERLAG_COUNTS_CHUNK, UnderlagCounts, count_underlag_for_journal_entries
from api.tests.bookkeeping.reverse_entry_harness import replica
from api.tests.fixtures.pg import insert_document, insert_draft_journal_entry, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
  """(SQL, the ids it asked for) of each statement from here on."""
  seen: list[tuple[str, list[str]]] = []
  real = session.execute

  async def execute(statement: Any, params: Any = None, **kwargs: Any) -> Any:
    seen.append((str(statement), list((params or {}).get("ids", []))))
    return await real(statement, params, **kwargs)

  monkeypatch.setattr(session, "execute", execute)
  return seen


def sizes(reads: list[tuple[str, list[str]]], table: str) -> list[int]:
  return [len(ids) for sql, ids in reads if f"FROM {table}" in sql]


class TestCountUnderlagForJournalEntries:
  async def test_reads_in_chunks_and_merges_them_into_one_answer(self, session: AsyncSession, reads: list[tuple[str, list[str]]]) -> None:
    s = await seed_company(session)
    entries = [await insert_draft_journal_entry(session, s) for _ in range(121)]
    ids = [str(e) for e in entries[:120]]
    for entry in entries:
      await insert_document(session, s, entry)
    # The first asked entry of each chunk is also on a customer invoice; every tenth, and one nobody asks about, is
    # marked "Inget underlag krävs".
    for n in (0, 50, 100):
      await replica(
        session,
        """
          INSERT INTO invoices (user_id, company_id, invoice_number, invoice_date, due_date, status, journal_entry_id)
          VALUES (:u, :c, :n, DATE '2026-06-01', DATE '2026-07-01', 'sent', :je)
        """,
        u=s.user_id,
        c=s.company_id,
        n=f"F-{n}",
        je=entries[n],
      )
    for n in range(0, 121, 10):
      await replica(
        session,
        "INSERT INTO journal_entry_no_doc_required (journal_entry_id, company_id, user_id, reason) VALUES (:je, :c, :u, 'Bankavgift')",
        je=entries[n],
        c=s.company_id,
        u=s.user_id,
      )
    reads.clear()

    result = await count_underlag_for_journal_entries(session, s.company_id, ids)

    assert UNDERLAG_COUNTS_CHUNK == 50
    assert sizes(reads, "document_attachments") == [50, 50, 20]
    assert result.counts == dict.fromkeys(ids, 1)
    assert result.invoice_references == {ids[n]: 1 for n in (0, 50, 100)}
    # Only the asked rows' exemptions, read per chunk with the counts (never the company's whole exemption list).
    assert sizes(reads, "journal_entry_no_doc_required") == [50, 50, 20]
    assert result.no_doc_required == {ids[n]: "Bankavgift" for n in range(0, 120, 10)}

  async def test_reads_nothing_for_no_ids(self, session: AsyncSession, reads: list[tuple[str, list[str]]]) -> None:
    s = await seed_company(session)
    reads.clear()
    assert await count_underlag_for_journal_entries(session, s.company_id, []) == UnderlagCounts()
    assert reads == []

  async def test_raises_the_first_read_error(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    real = session.execute

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "FROM document_attachments" in str(statement):
        raise RuntimeError("boom")
      return await real(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    with pytest.raises(RuntimeError, match="boom"):
      await count_underlag_for_journal_entries(session, s.company_id, ["00000000-0000-4000-8000-000000000001"])
