"""document-actions.ts and inbox-item-actions.ts (documents.api.02). Accounted tests these through the v1 operations
(lib/operations/documents.ts and inbox-items.ts, agent's), not on their own; these cases pin the ported rules against
the migrated database until those tests land with the operations: the archive's metadata read and the delete dry run,
the list keyset, and the inbox item's read, delete, unmatch and field correction.

The v1 cursor codec (public_api) and the booked-state resolvers (banking) are stubs; they are faked here with the TS
behavior while they raise PortStub.
"""

import base64
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.logger import create_logger
from api.documents import repository
from api.documents.document_actions import get_document_metadata, list_documents_page, next_day, remove_document
from api.documents.inbox_item_actions import delete_inbox_item, get_inbox_item, list_inbox_items_page, unmatch_inbox_item_transaction, update_inbox_item_fields
from api.documents.operation_context import OperationContext
from api.public_v1 import service as public_v1
from api.tests.documents.conftest import fake_while_stubbed, insert_classification, insert_doc, row, seed
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, insert_transaction
from api.transactions import service as transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def cursor_codec(monkeypatch: pytest.MonkeyPatch) -> None:
  """encodeDefaultCursor / decodeDefaultCursor (lib/api/v1/pagination.ts) while public_api's stubs."""

  def encode(r: dict[str, Any] | None) -> str | None:
    return base64.urlsafe_b64encode(json.dumps({"ts": r["created_at"], "id": r["id"]}).encode()).decode().rstrip("=") if r else None

  def decode(cursor: str | None) -> dict[str, str] | None:
    if not cursor:
      return None
    try:
      parsed = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except ValueError:
      return None
    return {"ts": parsed["ts"], "id": parsed["id"]}

  fake_while_stubbed(monkeypatch, public_v1, "encode_default_cursor", encode)
  fake_while_stubbed(monkeypatch, public_v1, "decode_default_cursor", decode)


@pytest.fixture(autouse=True)
def booked_state(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  """resolveBookedJournalEntryIds / resolveUnderlagAnchoring (lib/transactions/inbox-underlag.ts) while banking's
  stubs: the transaction's own journal_entry_id, and 'anchored' when the item's document sits on that verifikat."""
  seen: dict[str, Any] = {"tx_ids": [], "items": []}

  seen["booked"] = {}

  async def booked(session: AsyncSession, company_id: Any, tx_ids: list[str]) -> dict[str, str]:
    seen["tx_ids"].append(tx_ids)
    return {tx: seen["booked"][tx] for tx in tx_ids if tx in seen["booked"]}

  async def anchoring(session: AsyncSession, company_id: Any, items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    seen["items"].append(items)
    out = {}
    for item in items:
      entry = (await session.execute(text("SELECT journal_entry_id FROM document_attachments WHERE id = :d"), {"d": item["document_id"]})).scalar_one_or_none()
      out[item["id"]] = {"status": "anchored" if str(entry) == item["journalEntryId"] else "unlinked", "document_journal_entry_id": entry}
    return out

  fake_while_stubbed(monkeypatch, transactions, "resolve_booked_journal_entry_ids", booked)
  fake_while_stubbed(monkeypatch, transactions, "resolve_underlag_anchoring", anchoring)
  return seen


def ctx_of(session: AsyncSession, seeded: Seeded) -> OperationContext:
  return OperationContext(session=session, company_id=seeded.company_id, user_id=seeded.user_id, log=create_logger("test"))


async def insert_item(session: AsyncSession, seeded: Seeded, **columns: Any) -> UUID:
  item: dict[str, Any] = {"company_id": seeded.company_id, "user_id": seeded.user_id, "status": "received", "source": "upload", **columns}
  if "extracted_data" in item:
    item["extracted_data"] = json.dumps(item["extracted_data"])
  values = ", ".join(f"CAST(:{k} AS jsonb)" if k == "extracted_data" else f":{k}" for k in item)
  return (await session.execute(text(f"INSERT INTO invoice_inbox_items ({', '.join(item)}) VALUES ({values}) RETURNING id"), item)).scalar_one()


class TestDocumentMetadata:
  async def test_answers_not_found_for_a_malformed_id_and_for_another_companys_document(self, session: AsyncSession, seeded: Seeded) -> None:
    other = await seed(session, name="Annat AB")
    foreign = await insert_doc(session, other)
    assert await get_document_metadata(ctx_of(session, seeded), "not-a-uuid") == {"ok": False, "code": "DOC_NOT_FOUND"}
    assert await get_document_metadata(ctx_of(session, seeded), str(foreign)) == {"ok": False, "code": "DOC_NOT_FOUND"}

  async def test_reads_the_metadata_with_the_transactions_and_the_inbox_item_that_hold_it(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded, file_name="kvitto.pdf")
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id)
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": doc, "t": tx})
    item = await insert_item(session, seeded, document_id=doc)
    out = await get_document_metadata(ctx_of(session, seeded), str(doc))
    assert out["ok"] is True
    data = out["data"]
    assert (data["document_id"], data["file_name"], data["linked"], data["is_current_version"]) == (doc, "kvitto.pdf", False, True)
    assert (data["transaction_ids"], data["inbox_item_id"]) == ([tx], item)
    assert data["doc_type"] is None

  async def test_names_a_booked_documents_type_from_its_classification_and_spreads_the_parts_it_was_asked_for(
    self, session: AsyncSession, seeded: Seeded
  ) -> None:
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    doc = await insert_doc(session, seeded, journal_entry_id=entry, page_count=2)
    await insert_classification(session, seeded, doc, doc_type="receipt")
    calls: list[tuple[Any, ...]] = []

    async def read_detail(s: Any, company_id: Any, document: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
      calls.append((company_id, document, options))
      return {"pages": [{"page": 1, "text": "Kvitto"}]}

    ctx = ctx_of(session, seeded)
    plain = await get_document_metadata(ctx, str(doc), {"read_detail": read_detail})
    assert (plain["data"]["doc_type"], "pages" in plain["data"], calls) == ("receipt", False, [])

    out = await get_document_metadata(ctx, str(doc), {"include": ["pages"], "from_page": 2, "max_chars": 500, "read_detail": read_detail})
    assert out["data"]["pages"] == [{"page": 1, "text": "Kvitto"}]
    [(company_id, document, options)] = calls
    assert company_id == seeded.company_id
    assert (document["id"], document["doc_type"], document["page_count"], document["journal_entry_id"]) == (doc, "receipt", 2, entry)
    assert (options["include"], options["from_page"], options["max_chars"]) == (["pages"], 2, 500)
    assert options["hints"] == {"file": "the file (GET /documents/{id}/download)"}

  async def test_answers_a_failed_read_of_the_detail_as_unknown_error(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)

    async def read_detail(*_: Any) -> dict[str, Any]:
      raise RuntimeError("pages read failed")

    out = await get_document_metadata(ctx_of(session, seeded), str(doc), {"include": ["pages"], "read_detail": read_detail})
    assert (out["ok"], out["code"], str(out["error"])) == (False, "UNKNOWN_ERROR", "pages read failed")


class TestRemoveDocumentDryRun:
  async def test_answers_not_found_for_a_missing_document(self, session: AsyncSession, seeded: Seeded) -> None:
    assert await remove_document(ctx_of(session, seeded), str(uuid4()), dry_run=True) == {"ok": False, "code": "DOC_NOT_FOUND"}
    assert await remove_document(ctx_of(session, seeded), "nope", dry_run=True) == {"ok": False, "code": "DOC_NOT_FOUND"}

  async def test_refuses_a_document_linked_to_a_verifikat_line(self, session: AsyncSession, seeded: Seeded) -> None:
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    line = (await session.execute(text("SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e LIMIT 1"), {"e": entry})).scalar_one()
    doc = await insert_doc(session, seeded, journal_entry_line_id=line)
    out = await remove_document(ctx_of(session, seeded), str(doc), dry_run=True)
    assert out == {"ok": False, "code": "DOC_DELETE_LINKED", "details": {"journal_entry_id": None, "journal_entry_line_id": line}}

  async def test_refuses_a_document_a_bank_transaction_holds(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id)
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": doc, "t": tx})
    out = await remove_document(ctx_of(session, seeded), str(doc), dry_run=True)
    assert out == {"ok": False, "code": "DOCUMENT_DELETE_BLOCKED_BY_TRANSACTION", "details": {"blocked_by": "bank_transaction"}}

  async def test_previews_the_delete_of_a_loose_document_and_writes_nothing(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded, file_name="kvitto.pdf")
    out = await remove_document(ctx_of(session, seeded), str(doc), dry_run=True)
    preview = {"document_id": doc, "file_name": "kvitto.pdf", "would_delete": True, "inbox_item_ids_deleted_too": []}
    assert out == {"ok": True, "dryRun": True, "preview": preview}
    assert await row(session, "SELECT id FROM document_attachments WHERE id = :d", d=doc) is not None

  async def test_names_the_inbox_items_that_go_with_the_document_and_keeps_the_matched_one(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded, file_name="faktura.pdf")
    emptied = await insert_item(session, seeded, document_id=doc)
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id)
    await insert_item(session, seeded, document_id=doc, matched_transaction_id=tx)
    out = await remove_document(ctx_of(session, seeded), str(doc), dry_run=True)
    assert out["ok"] is True
    assert out["preview"]["inbox_item_ids_deleted_too"] == [str(emptied)]
    assert await row(session, "SELECT id FROM invoice_inbox_items WHERE id = :i", i=emptied) is not None

  async def test_refuses_a_document_an_open_signing_request_covers(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    await session.execute(
      text("""
        INSERT INTO signing_requests (company_id, created_by, created_via, document_id, document_sha256, title, expires_at)
        VALUES (:c, :u, 'app', :d, :h, 'Avtal', now() + interval '30 days')
      """),
      {"c": seeded.company_id, "u": seeded.user_id, "d": doc, "h": "c" * 64},
    )
    out = await remove_document(ctx_of(session, seeded), str(doc), dry_run=True)
    assert out == {"ok": False, "code": "SIGNING_DOCUMENT_IN_USE", "details": {"blocked_by": "signing_request"}}


class TestListDocumentsPage:
  async def test_pages_newest_first_on_the_keyset_and_filters_current_and_linked(self, session: AsyncSession, seeded: Seeded) -> None:
    docs = []
    for day in range(1, 6):
      docs.append(await insert_doc(session, seeded, created_at=f"2026-03-0{day}T10:00:00Z"))
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    await session.execute(text("UPDATE document_attachments SET journal_entry_id = :e WHERE id = :d"), {"e": entry, "d": docs[0]})
    ctx = ctx_of(session, seeded)

    first = await list_documents_page(ctx, {"limit": 2})
    assert [d["document_id"] for d in first["data"]["documents"]] == [docs[4], docs[3]]
    second = await list_documents_page(ctx, {"limit": 2, "cursor": first["data"]["next_cursor"]})
    assert [d["document_id"] for d in second["data"]["documents"]] == [docs[2], docs[1]]
    third = await list_documents_page(ctx, {"limit": 2, "cursor": second["data"]["next_cursor"]})
    assert ([d["document_id"] for d in third["data"]["documents"]], third["data"]["next_cursor"]) == ([docs[0]], None)

    linked = await list_documents_page(ctx, {"linked": "true"})
    assert [d["document_id"] for d in linked["data"]["documents"]] == [docs[0]]
    window = await list_documents_page(ctx, {"uploaded_from": "2026-03-02", "uploaded_to": "2026-03-03"})
    assert [d["document_id"] for d in window["data"]["documents"]] == [docs[2], docs[1]]
    # The v1 DATE regex lets an impossible calendar day through; V8 rolls it over (2026-02-30 is 2026-03-02, so the
    # bound is 2026-03-03) and answers a page, not a 500.
    rolled = await list_documents_page(ctx, {"uploaded_to": "2026-02-30"})
    assert [d["document_id"] for d in rolled["data"]["documents"]] == [docs[1], docs[0]]

  async def test_filters_on_the_type_readers_show_the_rows_or_a_booked_documents_classification(self, session: AsyncSession, seeded: Seeded) -> None:
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    typed = await insert_doc(session, seeded, doc_type="receipt", created_at="2026-03-05T10:00:00Z")
    # Booked, typed after its period closed: the type sits on the classification only.
    booked = await insert_doc(session, seeded, journal_entry_id=entry, created_at="2026-03-04T10:00:00Z")
    await insert_classification(session, seeded, booked, doc_type="receipt")
    # Unbooked with a classification: readers show no type, so it lists as untyped.
    loose = await insert_doc(session, seeded, created_at="2026-03-03T10:00:00Z")
    await insert_classification(session, seeded, loose, doc_type="receipt")
    other = await insert_doc(session, seeded, doc_type="supplier_invoice", created_at="2026-03-02T10:00:00Z")
    ctx = ctx_of(session, seeded)

    receipts = await list_documents_page(ctx, {"types": ["receipt"]})
    assert [(d["document_id"], d["doc_type"]) for d in receipts["data"]["documents"]] == [(typed, "receipt"), (booked, "receipt")]
    either = await list_documents_page(ctx, {"types": ["receipt", "supplier_invoice"]})
    assert [d["document_id"] for d in either["data"]["documents"]] == [typed, booked, other]
    untyped = await list_documents_page(ctx, {"types": None})
    assert [(d["document_id"], d["doc_type"]) for d in untyped["data"]["documents"]] == [(loose, None)]
    everything = await list_documents_page(ctx, {})
    assert [(d["document_id"], d["doc_type"]) for d in everything["data"]["documents"]] == [
      (typed, "receipt"),
      (booked, "receipt"),
      (loose, None),
      (other, "supplier_invoice"),
    ]

  async def test_answers_a_failed_type_read_as_unknown_error_instead_of_an_untyped_page(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    await insert_doc(session, seeded, journal_entry_id=entry)
    failing = repository.fetch

    async def fetch(s: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> repository.Fetched:
      if "document_classifications" in sql:
        return repository.Fetched(rows=[], error={"code": "42501", "message": "permission denied for table document_classifications"})
      return await failing(s, sql, params)

    monkeypatch.setattr(repository, "fetch", fetch)
    out = await list_documents_page(ctx_of(session, seeded), {})
    assert (out["ok"], out["code"], getattr(out["error"], "code", None)) == (False, "UNKNOWN_ERROR", "42501")


@pytest.mark.parametrize(
  ("day", "expected"),
  [
    ("2026-03-03", "2026-03-04"),
    ("2026-12-31", "2027-01-01"),
    ("2026-02-30", "2026-03-03"),
    ("2026-04-31", "2026-05-02"),
    ("0000-01-01", "0000-01-02"),
    ("9999-12-31", "+010000-01"),
  ],
)
async def test_next_day_rolls_over_as_v8_date_does(day: str, expected: str) -> None:
  """nextDay(): `new Date(`${date}T00:00:00Z`)`, setUTCDate(+1), toISOString().slice(0, 10), values from node."""
  assert next_day(day) == expected


@pytest.mark.parametrize("day", ["2026-01-32", "20260105", "2026-13-01", "+275760-09-13"])
async def test_next_day_raises_where_v8_throws(day: str) -> None:
  """An Invalid Date (or a result past the time value range) makes toISOString() throw RangeError."""
  with pytest.raises(ValueError, match="Invalid time value"):
    next_day(day)


class TestInboxItems:
  async def test_reads_an_item_with_the_documents_reading_standing_in(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded, file_name="kvitto.jpg", extracted_data={"supplier": {"name": "ICA"}, "totals": {"total": 125}})
    item = await insert_item(session, seeded, document_id=doc, email_body_text="Hej")
    out = await get_inbox_item(ctx_of(session, seeded), str(item))
    data = out["data"]
    assert (data["file_name"], data["vendor_name"], data["amount"], data["extraction_skipped"], data["email_body_text"]) == (
      "kvitto.jpg",
      "ICA",
      125,
      False,
      "Hej",
    )
    assert (data["processed"], data["underlag_status"]) == (False, None)
    assert await get_inbox_item(ctx_of(session, seeded), "x") == {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}

  @pytest.mark.parametrize("reading", [{}, []])
  async def test_an_empty_document_reading_still_stands_in_as_js_truthiness_has_it(self, session: AsyncSession, seeded: Seeded, reading: Any) -> None:
    """`document?.extracted_data` is truthy for {} and []: it replaces the item's null reading and clears extraction_skipped."""
    doc = await insert_doc(session, seeded, extracted_data=reading)
    item = await insert_item(session, seeded, document_id=doc, extraction_skipped=True)
    data = (await get_inbox_item(ctx_of(session, seeded), str(item)))["data"]
    assert (data["extracted_data"], data["extraction_skipped"]) == (reading, False)

  async def test_a_reading_that_is_not_an_object_lists_with_a_null_summary(self, session: AsyncSession, seeded: Seeded) -> None:
    """`extracted?.supplier` on an array, a string or a number is undefined: the summary is null and the page still lists."""
    items = [await insert_item(session, seeded, extracted_data=reading) for reading in (["ICA", 125], "kvitto", 42)]
    listed = await list_inbox_items_page(ctx_of(session, seeded), {})
    by_id = {i["inbox_item_id"]: i for i in listed["data"]["inbox_items"]}
    for item in items:
      assert {k: by_id[item][k] for k in ("vendor_name", "amount", "currency", "invoice_date")} == dict.fromkeys(
        ("vendor_name", "amount", "currency", "invoice_date")
      )
    single = (await get_inbox_item(ctx_of(session, seeded), str(items[0])))["data"]
    assert (single["vendor_name"], single["extracted_data"]) == (None, ["ICA", 125])

  async def test_lists_the_unprocessed_items_and_reports_a_booked_matchs_verifikat(
    self, session: AsyncSession, seeded: Seeded, booked_state: dict[str, Any]
  ) -> None:
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id)
    # The transaction is booked on the verifikat (as banking resolves it); the item's document never reached it.
    booked_state["booked"][str(tx)] = str(entry)
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :t"), {"je": entry, "t": tx})
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    loose = await insert_doc(session, seeded)
    matched = await insert_item(session, seeded, document_id=loose, matched_transaction_id=tx)
    open_item = await insert_item(session, seeded)
    ctx = ctx_of(session, seeded)

    everything = await list_inbox_items_page(ctx, {})
    by_id = {i["inbox_item_id"]: i for i in everything["data"]["inbox_items"]}
    assert (by_id[matched]["processed"], by_id[matched]["matched_transaction_journal_entry_id"], by_id[matched]["underlag_status"]) == (
      True,
      str(entry),
      "unlinked",
    )
    unprocessed = await list_inbox_items_page(ctx, {"unprocessed_only": "true"})
    assert [i["inbox_item_id"] for i in unprocessed["data"]["inbox_items"]] == [open_item]

  async def test_the_open_filter_drops_an_item_a_verifikat_holds_the_document_of_and_the_page_runs_short_with_a_cursor(
    self, session: AsyncSession, seeded: Seeded
  ) -> None:
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    held_doc = await insert_doc(session, seeded, journal_entry_id=entry)
    older = await insert_item(session, seeded, created_at=datetime(2026, 3, 1, tzinfo=UTC))
    held = await insert_item(session, seeded, document_id=held_doc, created_at=datetime(2026, 3, 3, tzinfo=UTC))
    newest = await insert_item(session, seeded, created_at=datetime(2026, 3, 4, tzinfo=UTC))
    routed = await insert_item(session, seeded, routed_to_arkiv_at=datetime(2026, 3, 5, tzinfo=UTC), created_at=datetime(2026, 3, 2, tzinfo=UTC))
    ctx = ctx_of(session, seeded)

    # The item's own columns pass it; the verifikat holding its document leaves a page of two with one item.
    first = (await list_inbox_items_page(ctx, {"unprocessed_only": "true", "limit": 2}))["data"]
    assert [i["inbox_item_id"] for i in first["inbox_items"]] == [newest]
    assert first["next_cursor"] is not None
    rest = (await list_inbox_items_page(ctx, {"unprocessed_only": "true", "limit": 2, "cursor": first["next_cursor"]}))["data"]
    assert [i["inbox_item_id"] for i in rest["inbox_items"]] == [older]
    # Unfiltered, both list; the held and the routed item read as processed.
    everything = {i["inbox_item_id"]: i["processed"] for i in (await list_inbox_items_page(ctx, {}))["data"]["inbox_items"]}
    assert everything == {newest: False, held: True, routed: True, older: False}

  async def test_answers_the_door_the_purchase_category_and_the_bank_match_of_an_item(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.documents import inbox_item_actions

    mcp_doc = await insert_doc(session, seeded, upload_source="api")
    via_mcp = await insert_item(session, seeded, document_id=mcp_doc)
    by_mail = await insert_item(session, seeded, source="email")
    stamped = await insert_item(session, seeded, source="upload", channel_context=json.dumps({"intake_source": "kivra"}))
    plain = await insert_item(session, seeded)
    ctx = ctx_of(session, seeded)
    doors = {item: (await get_inbox_item(ctx, str(item)))["data"]["intake_source"] for item in (via_mcp, by_mail, stamped, plain)}
    assert doors == {via_mcp: "mcp", by_mail: "intake_email", stamped: "kivra", plain: "upload"}

    # No category until purchasing reads one; a bank match that cannot be read is no proposal, never a failed read.
    data = (await get_inbox_item(ctx, str(plain)))["data"]
    assert (data["purchase_category"], data["bank_match"]) == (None, None)
    assert "reading" not in data

    async def proposal(_session: Any, _company_id: Any, item: dict[str, Any]) -> dict[str, Any]:
      return {"transaction_id": "tx-1", "for": item["id"]}

    monkeypatch.setattr(inbox_item_actions, "read_inbox_bank_match", proposal)
    assert (await get_inbox_item(ctx, str(plain)))["data"]["bank_match"] == {"transaction_id": "tx-1", "for": plain}

  async def test_answers_the_one_reading_when_the_caller_passes_its_loader_and_fails_with_it(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded, extracted_data={"supplier": {"name": "ICA"}})
    item = await insert_item(session, seeded, document_id=doc)
    asked: list[dict[str, Any]] = []

    async def reading(_session: Any, _company_id: Any, of: dict[str, Any]) -> dict[str, Any]:
      asked.append(of)
      return {"source": "document"}

    data = (await get_inbox_item(ctx_of(session, seeded), str(item), reading=reading))["data"]
    assert data["reading"] == {"source": "document"}
    # The item as stored: the document's reading has not stood in for its own yet.
    assert asked[0]["item"]["extracted_data"] is None

    async def broken(*_args: Any) -> dict[str, Any]:
      raise RuntimeError("reading failed")

    out = await get_inbox_item(ctx_of(session, seeded), str(item), reading=broken)
    assert out["ok"] is False

  async def test_refuses_to_delete_a_booked_item_previews_and_deletes_a_loose_one(self, session: AsyncSession, seeded: Seeded) -> None:
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    booked = await insert_item(session, seeded, created_journal_entry_id=entry)
    loose = await insert_item(session, seeded)
    ctx = ctx_of(session, seeded)
    assert await delete_inbox_item(ctx, str(booked)) == {"ok": False, "code": "INBOX_ITEM_DELETE_BOOKED", "details": {"journal_entry_id": entry}}
    preview = (await delete_inbox_item(ctx, str(loose), dry_run=True))["preview"]
    assert preview == {
      "inbox_item_id": loose,
      "document_id": None,
      "inbox_item_deleted": True,
      "document_kept": True,
      "can_be_put_back": False,
      "file_name": None,
      "supplier_name": None,
      "amount": None,
      "currency": None,
      "invoice_date": None,
      "email_from": None,
      "email_subject": None,
      "received_at": preview["received_at"],
    }
    assert preview["received_at"] is not None
    assert await delete_inbox_item(ctx, str(loose)) == {"ok": True, "data": {"id": str(loose), "deleted": True}}
    assert await row(session, "SELECT id FROM invoice_inbox_items WHERE id = :i", i=loose) is None
    assert await delete_inbox_item(ctx, str(uuid4())) == {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}

  async def test_unmatch_clears_the_transactions_pin_only_while_it_is_still_this_items_document(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    other_doc = await insert_doc(session, seeded)
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id)
    tx_other = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-200)
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": doc, "t": tx})
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": other_doc, "t": tx_other})
    mine = await insert_item(session, seeded, document_id=doc, matched_transaction_id=tx)
    theirs = await insert_item(session, seeded, document_id=doc, matched_transaction_id=tx_other)
    ctx = ctx_of(session, seeded)

    preview = await unmatch_inbox_item_transaction(ctx, str(mine), dry_run=True)
    assert preview["preview"] == {"inbox_item_id": mine, "released_transaction_id": tx, "clears_transaction_document": True}
    assert await unmatch_inbox_item_transaction(ctx, str(mine)) == {
      "ok": True,
      "data": {"id": str(mine), "matched_transaction_id": None, "released_transaction_id": tx},
    }
    await unmatch_inbox_item_transaction(ctx, str(theirs))
    pins = {r.id: r.document_id for r in await session.execute(text("SELECT id, document_id FROM transactions WHERE id IN (:a, :b)"), {"a": tx, "b": tx_other})}
    assert pins == {tx: None, tx_other: other_doc}
    assert (await row(session, "SELECT matched_transaction_id FROM invoice_inbox_items WHERE id = :i", i=mine)) == {"matched_transaction_id": None}

  async def test_a_field_correction_merges_into_the_reading_and_keeps_what_it_did_not_name(self, session: AsyncSession, seeded: Seeded) -> None:
    reading = {"supplier": {"name": "Gamla AB", "orgNumber": "556000-0000"}, "totals": {"total": 100}, "totalSource": "prominent", "legibility": "good"}
    item = await insert_item(session, seeded, extracted_data=reading)
    ctx = ctx_of(session, seeded)
    body = {"supplier": {"name": "Nya AB"}, "totals": {"total": 125.5}, "documentKind": "credit_note"}

    preview = await update_inbox_item_fields(ctx, str(item), body, dry_run=True)
    assert preview["preview"]["extracted_data"]["supplier"] == {"name": "Nya AB", "orgNumber": "556000-0000"}
    out = await update_inbox_item_fields(ctx, str(item), body)
    assert out["ok"] is True
    stored = out["data"]["extracted_data"]
    assert stored == {
      "supplier": {"name": "Nya AB", "orgNumber": "556000-0000"},
      "totals": {"total": 125.5},
      "totalSource": None,
      "legibility": "good",
      "invoice": {},
      "lineItems": [],
      "vatBreakdown": [],
      "confidence": 0,
      "documentKind": "credit_note",
      # The paths the correction named, beside the reading (person-corrections.ts), in PERSON_FIELD_PATHS order.
      "personFields": ["documentKind", "supplier.name", "totals.total"],
    }

  async def test_a_hand_set_total_is_the_amount_due_and_drops_a_read_prepaid_deduction(self, session: AsyncSession, seeded: Seeded) -> None:
    reading = {"totals": {"total": 900, "prepaidAmount": 100}, "personFields": ["supplier.name"]}
    item = await insert_item(session, seeded, extracted_data=reading)
    out = await update_inbox_item_fields(ctx_of(session, seeded), str(item), {"totals": {"total": 1000}}, dry_run=True)
    merged = out["preview"]["extracted_data"]
    assert merged["totals"] == {"total": 1000, "prepaidAmount": None}
    assert merged["personFields"] == ["supplier.name", "totals.total"]
    # A correction that leaves the total alone keeps the deduction.
    out = await update_inbox_item_fields(ctx_of(session, seeded), str(item), {"totals": {"vatAmount": 20}}, dry_run=True)
    assert out["preview"]["extracted_data"]["totals"] == {"total": 900, "prepaidAmount": 100, "vatAmount": 20}

  @pytest.mark.parametrize(
    ("reading", "spread"),
    [(["ICA", 125], {"0": "ICA", "1": 125}), ("ab\U0001f600", {"0": "a", "1": "b", "2": "\ud83d", "3": "\ude00"}), (42, {})],
  )
  async def test_a_correction_spreads_a_non_object_reading_as_js_does(
    self, session: AsyncSession, seeded: Seeded, reading: Any, spread: dict[str, Any]
  ) -> None:
    """`{...current}` spreads an array's or a string's indices (per UTF-16 code unit) and nothing of a number."""
    item = await insert_item(session, seeded, extracted_data=reading)
    out = await update_inbox_item_fields(ctx_of(session, seeded), str(item), {"supplier": {"name": "Nya AB"}}, dry_run=True)
    assert out["preview"]["extracted_data"] == {
      **spread,
      "supplier": {"name": "Nya AB"},
      "invoice": {},
      "totals": {},
      "lineItems": [],
      "vatBreakdown": [],
      "confidence": 0,
      "personFields": ["supplier.name"],
    }
