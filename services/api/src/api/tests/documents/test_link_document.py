"""Port of src/lib/documents/__tests__/link-document.test.ts (ported early by documents.delta.01 with
api.documents.link_document). The rules run against the migrated database instead of the TS's queued reads."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.engine import reverse_entry
from api.documents import link_document, repository
from api.documents.link_document import LinkDocumentInput, LinkDocumentRefusal, LinkDocumentResult, LinkDocumentTarget
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.documents.conftest import insert_doc, row, seed
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _entry(session: AsyncSession, s: Seeded, number: int = 1, **kwargs: Any) -> UUID:
  return await insert_posted_journal_entry(session, s, voucher_number=number, fiscal_period_id=s.fiscal_period_id, **kwargs)


async def _hold(session: AsyncSession, document_id: UUID, entry_id: UUID, line_id: UUID | None = None) -> None:
  await session.execute(
    text("UPDATE document_attachments SET journal_entry_id = :je, journal_entry_line_id = :line WHERE id = :d"),
    {"je": entry_id, "line": line_id, "d": document_id},
  )


async def _line_of(session: AsyncSession, entry_id: UUID, offset: int = 0) -> UUID:
  return (
    await session.execute(text("SELECT id FROM journal_entry_lines WHERE journal_entry_id = :je ORDER BY id OFFSET :o LIMIT 1"), {"je": entry_id, "o": offset})
  ).scalar_one()


async def _inbox_item(session: AsyncSession, s: Seeded, document_id: UUID) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO invoice_inbox_items (company_id, user_id, document_id, status, source)
        VALUES (:c, :u, :d, 'received', 'upload') RETURNING id
      """),
      {"c": s.company_id, "u": s.user_id, "d": document_id},
    )
  ).scalar_one()


class TestCheckDocumentLink:
  @pytest.mark.parametrize("status", ["posted", "draft", "reversed"])
  async def test_refuses_a_document_held_by_another_verifikat_naming_the_holder(self, session: AsyncSession, status: str) -> None:
    s = await seed(session)
    if status in ("posted", "reversed"):
      holder = await _entry(session, s, 7)
      if status == "reversed":
        await insert_accounts(session, s.company_id, s.user_id, "1930", "3001")
        await reverse_entry(session, s.company_id, s.user_id, str(holder))
    else:
      holder = await insert_draft_journal_entry(session, s, voucher_number=7)
    entry = await _entry(session, s, 20)
    doc = await insert_doc(session, s)
    await _hold(session, doc, holder)
    result = await link_document.check_document_link(session, s.company_id, LinkDocumentInput(document_id=str(doc), journal_entry_id=str(entry)))
    assert result == LinkDocumentRefusal(
      code="DOC_LINK_ALREADY_LINKED",
      details={
        "holder": {"journal_entry_id": str(holder), "status": status, "voucher_series": "A", "voucher_number": 7},
        "current_journal_entry_id": str(holder),
        "line_change": False,
      },
    )

  async def test_allows_a_re_link_to_the_verifikat_already_holding_the_document(self, session: AsyncSession) -> None:
    s = await seed(session)
    entry = await _entry(session, s)
    doc = await insert_doc(session, s)
    await _hold(session, doc, entry)
    result = await link_document.check_document_link(session, s.company_id, LinkDocumentInput(document_id=str(doc), journal_entry_id=str(entry)))
    assert isinstance(result, LinkDocumentTarget)

  async def test_refuses_a_change_of_a_set_line_on_the_same_verifikat(self, session: AsyncSession) -> None:
    """The trigger never lets it change."""
    s = await seed(session)
    entry = await _entry(session, s)
    doc = await insert_doc(session, s)
    await _hold(session, doc, entry, await _line_of(session, entry, 0))
    result = await link_document.check_document_link(
      session,
      s.company_id,
      LinkDocumentInput(document_id=str(doc), journal_entry_id=str(entry), journal_entry_line_id=str(await _line_of(session, entry, 1))),
    )
    assert isinstance(result, LinkDocumentRefusal)
    assert (result.code, result.details["line_change"]) == ("DOC_LINK_ALREADY_LINKED", True)

  async def test_refuses_a_line_that_is_not_on_the_verifikat(self, session: AsyncSession) -> None:
    s = await seed(session)
    entry = await _entry(session, s)
    other = await _entry(session, s, 2)
    doc = await insert_doc(session, s)
    result = await link_document.check_document_link(
      session,
      s.company_id,
      LinkDocumentInput(document_id=str(doc), journal_entry_id=str(entry), journal_entry_line_id=str(await _line_of(session, other))),
    )
    assert result == LinkDocumentRefusal(code="NOT_FOUND", details={"resource": "journal_entry_line", "field": "journal_entry_line_id"})

  async def test_not_found_for_a_document_or_a_verifikat_outside_the_company(self, session: AsyncSession) -> None:
    s = await seed(session)
    stranger = await seed(session, name="Annat AB")
    entry = await _entry(session, s)
    doc = await insert_doc(session, s)
    foreign_doc = await insert_doc(session, stranger)
    foreign_entry = await _entry(session, stranger)
    check = link_document.check_document_link
    assert await check(session, s.company_id, LinkDocumentInput(document_id=str(foreign_doc), journal_entry_id=str(entry))) == LinkDocumentRefusal(
      code="NOT_FOUND", details={"resource": "document"}
    )
    assert await check(session, s.company_id, LinkDocumentInput(document_id=str(doc), journal_entry_id=str(foreign_entry))) == LinkDocumentRefusal(
      code="NOT_FOUND", details={"resource": "journal_entry", "field": "journal_entry_id"}
    )

  async def test_refuses_a_verifikat_in_a_locked_period_before_anything_is_written(self, session: AsyncSession) -> None:
    s = await seed(session)
    entry = await _entry(session, s)
    doc = await insert_doc(session, s)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": s.fiscal_period_id})
    result = await link_document.check_document_link(session, s.company_id, LinkDocumentInput(document_id=str(doc), journal_entry_id=str(entry)))
    assert isinstance(result, LinkDocumentRefusal)
    assert (result.code, str(result.details["period"]["id"])) == ("PERIOD_LOCKED", str(s.fiscal_period_id))

  async def test_raises_a_database_failure_instead_of_answering_not_found(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed(session)

    async def timeout(*_: Any, **__: Any) -> repository.Fetched:
      return repository.Fetched(rows=[], error={"code": "57014", "message": "canceling statement due to statement timeout"})

    monkeypatch.setattr(repository, "fetch", timeout)
    with pytest.raises(Exception) as raised:
      await link_document.check_document_link(session, s.company_id, LinkDocumentInput(document_id=str(uuid4()), journal_entry_id=str(uuid4())))
    assert getattr(raised.value, "code", None) == "57014"


class TestLinkDocumentToVoucher:
  async def test_a_dry_run_checks_every_rule_and_writes_nothing(self, session: AsyncSession) -> None:
    s = await seed(session)
    entry = await _entry(session, s)
    doc = await insert_doc(session, s)
    result = await link_document.link_document_to_voucher(
      session, s.company_id, LinkDocumentInput(document_id=str(doc), journal_entry_id=str(entry)), dry_run=True
    )
    assert isinstance(result, LinkDocumentResult)
    assert (result.dry_run, str(result.target.document["id"]), str(result.target.entry["id"])) == (True, str(doc), str(entry))
    assert await row(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :d", d=doc) == {"journal_entry_id": None}

  async def test_links_and_stamps_the_inbox_item_that_carries_the_document_whatever_inbox_item_id_names(self, session: AsyncSession) -> None:
    s = await seed(session)
    entry = await _entry(session, s)
    doc = await insert_doc(session, s)
    carrying = await _inbox_item(session, s, doc)
    unrelated = await _inbox_item(session, s, await insert_doc(session, s, file_name="annan.pdf"))
    result = await link_document.link_document_to_voucher(
      session, s.company_id, LinkDocumentInput(document_id=str(doc), journal_entry_id=str(entry), inbox_item_id=str(unrelated))
    )
    assert isinstance(result, LinkDocumentResult)
    assert result.document is not None
    assert (result.dry_run, str(result.document["id"]), str(result.document["journal_entry_id"])) == (False, str(doc), str(entry))
    assert await row(session, "SELECT created_journal_entry_id FROM invoice_inbox_items WHERE id = :i", i=carrying) == {"created_journal_entry_id": entry}
    assert await row(session, "SELECT created_journal_entry_id FROM invoice_inbox_items WHERE id = :i", i=unrelated) == {"created_journal_entry_id": None}

  async def test_stamps_the_carrying_inbox_item_without_inbox_item_id_too(self, session: AsyncSession) -> None:
    """One inbox rule on every door."""
    s = await seed(session)
    entry = await _entry(session, s)
    doc = await insert_doc(session, s)
    item = await _inbox_item(session, s, doc)
    result = await link_document.link_document_to_voucher(session, s.company_id, LinkDocumentInput(document_id=str(doc), journal_entry_id=str(entry)))
    assert isinstance(result, LinkDocumentResult)
    assert await row(session, "SELECT created_journal_entry_id FROM invoice_inbox_items WHERE id = :i", i=item) == {"created_journal_entry_id": entry}

  async def test_returns_a_refusal_without_touching_the_document(self, session: AsyncSession) -> None:
    s = await seed(session)
    entry = await _entry(session, s)
    holder = await _entry(session, s, 3)
    doc = await insert_doc(session, s)
    await _hold(session, doc, holder)
    item = await _inbox_item(session, s, doc)
    result = await link_document.link_document_to_voucher(session, s.company_id, LinkDocumentInput(document_id=str(doc), journal_entry_id=str(entry)))
    assert isinstance(result, LinkDocumentRefusal)
    assert result.code == "DOC_LINK_ALREADY_LINKED"
    assert await row(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :d", d=doc) == {"journal_entry_id": holder}
    assert await row(session, "SELECT created_journal_entry_id FROM invoice_inbox_items WHERE id = :i", i=item) == {"created_journal_entry_id": None}
