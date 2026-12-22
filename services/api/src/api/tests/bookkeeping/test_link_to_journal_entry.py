"""Port of src/lib/core/documents/__tests__/link-to-journal-entry.test.ts (4 cases) against
api.bookkeeping.document_service.link_to_journal_entry, on real rows.

A document is pinned to a line only when the line is one of the verifikat's: the line FK only checks existence, and the
immutability trigger makes a set line permanent.
"""

from typing import Any

import pytest
from api.bookkeeping import document_service as svc
from api.tests.fixtures.pg import Seeded, insert_document, insert_posted_journal_entry, scalar, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [
  pytest.mark.asyncio,
  behind_pin("files", "src/lib/core/documents/document-service.ts", "linkToJournalEntry takes the link basis and checks the line"),
]

CONFIRMED = {"link_basis": "user_confirmed", "link_evidence": None}


async def line_of(session: AsyncSession, entry: Any) -> str:
  return str(await scalar(session, "SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order LIMIT 1", e=entry))


async def link_of(session: AsyncSession, document_id: Any) -> tuple[str | None, str | None, str | None, Any]:
  found = (
    await session.execute(
      text("SELECT journal_entry_id::text, journal_entry_line_id::text, link_basis, link_evidence FROM document_attachments WHERE id = :d"), {"d": document_id}
    )
  ).one()
  return found[0], found[1], found[2], found[3]


async def seeded(session: AsyncSession) -> tuple[Seeded, str, str]:
  """A company with a posted verifikat and a floating document."""
  s = await seed_company(session)
  return s, str(await insert_posted_journal_entry(session, s, voucher_number=1)), str(await insert_document(session, s, None))


class TestLinkToJournalEntryLineCheck:
  async def test_refuses_a_line_that_is_not_on_the_verifikat_and_writes_nothing(self, session: AsyncSession) -> None:
    s, entry, doc = await seeded(session)
    foreign = await seed_company(session)
    lines = [
      await line_of(session, await insert_posted_journal_entry(session, s, voucher_number=2)),
      await line_of(session, await insert_posted_journal_entry(session, foreign, voucher_number=1)),
    ]
    for line in lines:
      with pytest.raises(RuntimeError, match="journal entry line not found"):
        await svc.link_to_journal_entry(session, s.company_id, doc, entry, CONFIRMED, line)
    assert await link_of(session, doc) == (None, None, None, None)

  async def test_pins_a_line_of_the_verifikat(self, session: AsyncSession) -> None:
    s, entry, doc = await seeded(session)
    line = await line_of(session, entry)
    linked = await svc.link_to_journal_entry(session, s.company_id, doc, entry, CONFIRMED, line)
    assert linked["journal_entry_line_id"] == line
    assert await link_of(session, doc) == (entry, line, "user_confirmed", None)

  async def test_needs_no_line_lookup_without_a_line(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, entry, doc = await seeded(session)
    original = session.execute
    statements: list[str] = []

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      statements.append(str(statement))
      return await original(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    await svc.link_to_journal_entry(session, s.company_id, doc, entry, {"link_basis": "system_derived", "link_evidence": None})
    assert statements
    assert not any("journal_entry_lines" in statement for statement in statements)

  async def test_records_why_the_document_is_the_underlag(self, session: AsyncSession) -> None:
    s, entry, doc = await seeded(session)
    basis = {"link_basis": "system_derived", "link_evidence": {"rule_id": "invoice_document_anchor"}}
    await svc.link_to_journal_entry(session, s.company_id, doc, entry, basis)
    assert await link_of(session, doc) == (entry, None, "system_derived", {"rule_id": "invoice_document_anchor"})
