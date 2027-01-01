"""The document operations run their services (src/lib/operations/documents.ts). Accounted tests them through its doors, whose test files
come with the v1 routes and the MCP tools (public_api.api.04, mcp.api.04); what each operation says of itself and accepts is pinned to
Accounted in tests/parity/agent/test_parity_agent_api07_part3.py."""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
import structlog
from api.common.zod import parse, zod_output
from api.documents.classify.taxonomy import DOC_TYPES
from api.operations.document_type_names_sv import DOC_TYPE_NAMES_SV, UNTYPED_SV, swedish_type_name
from api.operations.documents import (
  DOCUMENTS_DELETE,
  DOCUMENTS_GET,
  DOCUMENTS_LIST,
  DOCUMENTS_SET_TYPE,
  TRANSACTIONS_ATTACH_DOCUMENT,
  TRANSACTIONS_DETACH_DOCUMENT,
)
from api.operations.types import Operation, OperationContext, OperationOutcome
from api.public_v1 import service as public_v1
from api.tests.documents.conftest import fake_while_stubbed, insert_classification, insert_doc, insert_page, row
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_posted_journal_entry, insert_transaction, insert_user, seed_company
from pydantic_core import to_jsonable_python
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SV = json.loads((Path(__file__).resolve().parents[6] / "apps/web/src/messages/sv.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def cursor_codec(monkeypatch: pytest.MonkeyPatch) -> None:
  """The v1 cursor codec while public_api's stubs: these cases read one page."""
  fake_while_stubbed(monkeypatch, public_v1, "decode_default_cursor", lambda cursor: None)
  fake_while_stubbed(monkeypatch, public_v1, "encode_default_cursor", lambda row: f"after {row['id']}")


class Desk:
  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session, self.seeded = session, seeded

  async def run(self, operation: Operation, body: dict[str, Any] | None = None, *, dry_run: bool = False, user_id: Any = None) -> OperationOutcome:
    """As a door runs it: the input parsed, then the operation."""
    ctx = OperationContext(session=self.session, company_id=self.seeded.company_id, user_id=user_id or self.seeded.user_id, log=structlog.get_logger("test"))
    return await operation.run(ctx, zod_output(parse(operation.input, body or {})), dry_run=dry_run)

  async def answer(self, operation: Operation, body: dict[str, Any] | None = None) -> Any:
    """What the operation answers, held to its output as the door writes it."""
    outcome = await self.run(operation, body)
    assert outcome.ok, outcome
    answered = to_jsonable_python(outcome.data)
    parse(operation.output, answered)
    return answered

  async def doc(self, **columns: Any) -> str:
    return str(await insert_doc(self.session, self.seeded, **columns))

  async def transaction(self, **columns: Any) -> str:
    return str(await insert_transaction(self.session, self.seeded.company_id, self.seeded.user_id, **columns))

  async def pinned(self, transaction_id: str) -> str | None:
    found = (await self.session.execute(text("SELECT document_id FROM transactions WHERE id = :t"), {"t": transaction_id})).scalar_one()
    return str(found) if found else None

  async def listed(self, **filters: Any) -> set[str]:
    return {document["document_id"] for document in (await self.answer(DOCUMENTS_LIST, filters))["documents"]}


@pytest_asyncio.fixture
async def desk(session: AsyncSession) -> Desk:
  return Desk(session, await seed_company(session))


@pytest.mark.asyncio
class TestReading:
  async def test_the_list_filters_by_type_folder_and_link(self, desk: Desk) -> None:
    receipt, loan, untyped = await desk.doc(doc_type="receipt"), await desk.doc(doc_type="agreement.loan"), await desk.doc()
    booked = await desk.doc(journal_entry_id=await insert_posted_journal_entry(desk.session, desk.seeded, voucher_number=1))
    assert await desk.listed() == {receipt, loan, untyped, booked}
    assert await desk.listed(doc_type="receipt") == {receipt}
    assert await desk.listed(doc_type="agreements") == {loan}
    assert await desk.listed(doc_type="untyped") == {untyped, booked}
    assert await desk.listed(doc_type="untyped", linked="true") == {booked}
    page = await desk.answer(DOCUMENTS_LIST, {"limit": "1"})
    assert page["next_cursor"] == f"after {page['documents'][0]['document_id']}"

  async def test_one_document_says_what_holds_it_and_adds_only_the_parts_asked_for(self, desk: Desk) -> None:
    document = await desk.doc(doc_type="receipt", page_count=1)
    await insert_page(desk.session, desk.seeded, document, 1, "Totalt 500 kr")
    transaction = await desk.transaction()
    await desk.answer(TRANSACTIONS_ATTACH_DOCUMENT, {"transaction_id": transaction, "document_id": document})
    ref = {"document_id": document}
    plain = await desk.answer(DOCUMENTS_GET, ref)
    assert (plain["doc_type"], plain["linked"], plain["transaction_ids"], plain["inbox_item_id"]) == ("receipt", False, [transaction], None)
    assert not {"text", "reading", "links", "arrivals", "notice"} & set(plain)

    parts = await desk.answer(DOCUMENTS_GET, {**ref, "include": "text,links", "max_chars": "200"})
    assert parts["text"]["max_chars"] == 200
    assert "Totalt 500 kr" in parts["text"]["pages"][0]["text"]
    assert [held["transaction_id"] for held in parts["links"]["transactions"]] == [transaction]
    assert not {"reading", "arrivals"} & set(parts)
    assert (await desk.run(DOCUMENTS_GET, {"document_id": str(uuid4())})).code == "DOC_NOT_FOUND"


@pytest.mark.asyncio
class TestDelete:
  async def test_a_document_nothing_holds_goes_and_one_on_a_verifikat_stays(self, desk: Desk) -> None:
    free = {"document_id": await desk.doc()}
    assert (await desk.run(DOCUMENTS_DELETE, free, dry_run=True)).preview["would_delete"] is True
    assert await desk.listed() == {free["document_id"]}
    assert await desk.answer(DOCUMENTS_DELETE, free) == {**free, "deleted": True}
    assert await desk.listed() == set()

    booked = {"document_id": await desk.doc(journal_entry_id=await insert_posted_journal_entry(desk.session, desk.seeded, voucher_number=1))}
    for dry_run in (True, False):
      assert (await desk.run(DOCUMENTS_DELETE, booked, dry_run=dry_run)).code == "DOC_DELETE_LINKED"
    assert await desk.listed() == {booked["document_id"]}


@pytest.mark.asyncio
class TestSetType:
  async def test_the_type_is_previewed_in_swedish_and_then_set_by_the_person(self, desk: Desk) -> None:
    body = {"document_id": await desk.doc(file_name="protokoll.pdf"), "doc_type": "minutes.board"}
    assert (await desk.run(DOCUMENTS_SET_TYPE, body, dry_run=True)).preview == {
      "document_id": body["document_id"],
      "file_name": "protokoll.pdf",
      "current_type": "Utan typ",
      "new_type": "Styrelseprotokoll",
      "doc_type_before": None,
      "doc_type": "minutes.board",
    }
    assert await desk.listed(doc_type="untyped") == {body["document_id"]}
    assert await desk.answer(DOCUMENTS_SET_TYPE, body) == {**body, "previous_doc_type": None}
    current = await row(desk.session, "SELECT doc_type, decided_by FROM document_classifications WHERE document_id = :d AND is_current", d=body["document_id"])
    assert current == {"doc_type": "minutes.board", "decided_by": "human"}
    assert await desk.answer(DOCUMENTS_SET_TYPE, {**body, "doc_type": "receipt"}) == {**body, "doc_type": "receipt", "previous_doc_type": "minutes.board"}

  async def test_the_preview_of_a_booked_document_reads_the_type_its_classification_keeps(self, desk: Desk) -> None:
    document = await desk.doc(journal_entry_id=await insert_posted_journal_entry(desk.session, desk.seeded, voucher_number=1))
    await insert_classification(desk.session, desk.seeded, document, doc_type="receipt")
    preview = (await desk.run(DOCUMENTS_SET_TYPE, {"document_id": document, "doc_type": "credit_note"}, dry_run=True)).preview
    assert (preview["current_type"], preview["doc_type_before"]) == ("Kvitto", "receipt")

  async def test_another_companys_document_is_not_found_and_a_reader_is_refused(self, desk: Desk) -> None:
    foreign = {"document_id": str(await insert_doc(desk.session, await seed_company(desk.session))), "doc_type": "receipt"}
    for dry_run in (True, False):
      assert (await desk.run(DOCUMENTS_SET_TYPE, foreign, dry_run=dry_run)).code == "DOC_NOT_FOUND"
    reader = await insert_user(desk.session)
    await insert_company_member(desk.session, desk.seeded.company_id, reader, "viewer")
    own = {"document_id": await desk.doc(), "doc_type": "receipt"}
    assert (await desk.run(DOCUMENTS_SET_TYPE, own, user_id=reader)).code == "FORBIDDEN"
    assert await desk.listed(doc_type="untyped") == {own["document_id"]}

  async def test_every_type_is_named_as_dokument_names_it(self) -> None:
    def named(node: dict[str, Any], prefix: str = "") -> dict[str, str]:
      names: dict[str, str] = {}
      for key, value in node.items():
        names |= named(value, f"{prefix}{key}.") if isinstance(value, dict) else {f"{prefix}{key}": value}
      return names

    assert named(SV["arkiv"]["types"]) == DOC_TYPE_NAMES_SV
    assert SV["arkiv"]["folder_untyped"] == UNTYPED_SV
    assert set(DOC_TYPES) <= set(DOC_TYPE_NAMES_SV)
    assert swedish_type_name("agreement.nope") == "agreement.nope"


@pytest.mark.asyncio
class TestThePin:
  async def test_a_document_is_pinned_moved_and_taken_off(self, desk: Desk) -> None:
    document, first, second = await desk.doc(file_name="kvitto.pdf"), await desk.transaction(description="CLAS OHLSON"), await desk.transaction()
    body = {"transaction_id": first, "document_id": document}
    outcome = await desk.run(TRANSACTIONS_ATTACH_DOCUMENT, body, dry_run=True)
    mcp = TRANSACTIONS_ATTACH_DOCUMENT.mcp
    assert mcp is not None
    assert mcp.stage is not None
    assert mcp.stage.title(body, outcome.preview) == "Koppla bilaga: kvitto.pdf → CLAS OHLSON"
    assert await desk.pinned(first) is None

    assert await desk.answer(TRANSACTIONS_ATTACH_DOCUMENT, body) == {
      **body,
      "previous_document_id": None,
      "journal_entry_id": None,
      "moved_from_transaction_ids": [],
    }
    moved = await desk.answer(TRANSACTIONS_ATTACH_DOCUMENT, {**body, "transaction_id": second})
    assert moved["moved_from_transaction_ids"] == [first]
    assert (await desk.pinned(first), await desk.pinned(second)) == (None, document)

    ref = {"transaction_id": second}
    assert (await desk.run(TRANSACTIONS_DETACH_DOCUMENT, ref, dry_run=True)).preview["would_detach"] is True
    assert await desk.pinned(second) == document
    assert await desk.answer(TRANSACTIONS_DETACH_DOCUMENT, ref) == {**ref, "document_id": None, "detached_document_id": document}
    assert await desk.pinned(second) is None

  async def test_a_document_of_another_purchase_needs_a_reason(self, desk: Desk) -> None:
    document, transaction = await desk.doc(), await desk.transaction(description="CLAS OHLSON")
    extracted = {
      "documentKind": "supplier_invoice",
      "supplier": {"name": "Advokatbyrån Norr AB"},
      "totals": {"total": 90000},
      "invoice": {"currency": "SEK", "invoiceDate": "2026-06-01"},
    }
    await desk.session.execute(
      text("""
        INSERT INTO invoice_inbox_items (company_id, user_id, status, source, document_id, extracted_data)
        VALUES (:c, :u, 'received', 'upload', :d, CAST(:x AS jsonb))
      """),
      {"c": desk.seeded.company_id, "u": desk.seeded.user_id, "d": document, "x": json.dumps(extracted)},
    )
    body = {"transaction_id": transaction, "document_id": document}
    assert (await desk.run(TRANSACTIONS_ATTACH_DOCUMENT, body)).code == "DOC_ROW_MISMATCH"
    assert await desk.pinned(transaction) is None
    assert (await desk.answer(TRANSACTIONS_ATTACH_DOCUMENT, {**body, "mismatch_reason": "Delbetalning"}))["document_id"] == document
