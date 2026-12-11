"""src/lib/documents/__tests__/inbox-item-fields-mirror.test.ts: updateInboxItemFields mirrors the corrected reading
onto the document row (document_attachments.extracted_data), best effort: the edit stands whatever the mirror answers,
a dry run, a frozen item and a conflict write nothing to the document.

The mirror is spied on as the TS's vi.mock did (its port, reading-correction.ts, is documents.api.05's); the rows are
real, and the conflict is the zero-row answer of the guarded UPDATE.
"""

from datetime import date
from typing import Any
from uuid import uuid4

import pytest
from api.documents import service as documents_service
from api.documents.inbox_item_actions import update_inbox_item_fields
from api.documents.repository import Fetched
from api.tests.documents.conftest import insert_doc, row
from api.tests.documents.inbox_removal_spies import StatementHook, statements_fixture  # noqa: F401 (fixture)
from api.tests.documents.test_document_actions import ctx_of, insert_item
from api.tests.documents.test_inbox_match import insert_supplier
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

READING = {"supplier": {"name": "Telia"}, "invoice": {"currency": "SEK"}, "totals": {"total": 500}, "lineItems": [], "vatBreakdown": [], "confidence": 0.9}


class MirrorSpy:
  def __init__(self) -> None:
    self.calls: list[dict[str, Any]] = []
    self.answer = "mirrored"


@pytest.fixture(name="mirror")
def mirror_fixture(monkeypatch: pytest.MonkeyPatch) -> MirrorSpy:
  spy = MirrorSpy()

  async def mirror(session: Any, *, document_id: Any, company_id: Any, reading: dict[str, Any]) -> str:
    spy.calls.append({"documentId": document_id, "companyId": company_id, "reading": reading})
    return spy.answer

  monkeypatch.setattr(documents_service, "mirror_corrected_reading_to_document", mirror)
  return spy


async def item_with_document(session: AsyncSession, seeded: Seeded, **columns: object) -> tuple[str, Any]:
  doc = await insert_doc(session, seeded)
  return str(await insert_item(session, seeded, document_id=doc, extracted_data=READING, **columns)), doc


class TestTheDocumentFollowsTheCorrection:
  async def test_mirrors_the_saved_reading_onto_the_items_document(self, session: AsyncSession, seeded: Seeded, mirror: MirrorSpy) -> None:
    item, doc = await item_with_document(session, seeded)

    outcome = await update_inbox_item_fields(ctx_of(session, seeded), item, {"totals": {"total": 450}})

    assert outcome["ok"] is True
    saved = outcome["data"]["extracted_data"]
    assert saved["totals"] == {"total": 450}
    assert saved["totalSource"] is None
    assert mirror.calls == [{"documentId": doc, "companyId": seeded.company_id, "reading": saved}]

  @pytest.mark.parametrize("answer", ["locked", "failed", "no_document"])
  async def test_keeps_the_edit_when_the_mirror_answers(self, session: AsyncSession, seeded: Seeded, mirror: MirrorSpy, answer: str) -> None:
    mirror.answer = answer
    item, _ = await item_with_document(session, seeded)

    outcome = await update_inbox_item_fields(ctx_of(session, seeded), item, {"supplier": {"name": "Telia Sverige AB"}})

    assert outcome["ok"] is True
    stored = await row(session, "SELECT extracted_data FROM invoice_inbox_items WHERE id = :i", i=item)
    assert stored is not None
    assert stored["extracted_data"]["supplier"] == {"name": "Telia Sverige AB"}

  async def test_writes_nothing_to_the_document_on_a_dry_run(self, session: AsyncSession, seeded: Seeded, mirror: MirrorSpy) -> None:
    item, _ = await item_with_document(session, seeded)
    outcome = await update_inbox_item_fields(ctx_of(session, seeded), item, {"totals": {"total": 450}}, dry_run=True)
    assert outcome["ok"] is True
    assert mirror.calls == []

  async def test_writes_nothing_to_the_document_for_a_frozen_item_a_conflict_or_a_missing_item(
    self, session: AsyncSession, seeded: Seeded, mirror: MirrorSpy, statements: list[StatementHook]
  ) -> None:
    ctx = ctx_of(session, seeded)
    supplier = await insert_supplier(session, seeded)
    invoice = (
      await session.execute(
        text("""
          INSERT INTO supplier_invoices (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date)
          VALUES (:c, :u, :s, 1, 'F-1', :d, :d) RETURNING id
        """),
        {"c": seeded.company_id, "u": seeded.user_id, "s": supplier, "d": date(2026, 11, 1)},
      )
    ).scalar_one()
    frozen, _ = await item_with_document(session, seeded, created_supplier_invoice_id=invoice)
    assert (await update_inbox_item_fields(ctx, frozen, {"totals": {"total": 450}}))["code"] == "INBOX_ITEM_EDIT_LOCKED"

    raced, _ = await item_with_document(session, seeded)
    statements.append(lambda sql, params: Fetched(rows=[]) if sql.lstrip().startswith("UPDATE invoice_inbox_items") else None)
    assert await update_inbox_item_fields(ctx, raced, {"totals": {"total": 450}}) == {"ok": False, "code": "INBOX_ITEM_EDIT_CONFLICT"}
    statements.clear()

    assert await update_inbox_item_fields(ctx, str(uuid4()), {"totals": {"total": 450}}) == {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}

    assert mirror.calls == []
