"""Port of src/lib/intake/__tests__/arrivals.test.ts, on real Postgres and the test's own documents bucket.

The TS queued supabase answers and storage mocks; here the rows are written and read for real, and the failures the
TS queued (a refused upload, a lost race, a database error) are made by replacing the one call that fails.
"""

import hashlib
import inspect
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import service as bookkeeping
from api.documents import arrivals, repository
from api.documents.arrivals import (
  ARRIVAL_SOURCES,
  RecordArrivalInput,
  api_key_arrival_actor,
  arrival_original_bucket,
  build_arrival_original_path,
  is_arrival_source,
  link_arrival_outputs,
  list_arrivals_for_outputs,
  record_arrival,
  record_document_arrival,
  safe_arrival_file_name,
  sanitise_arrival_json,
  store_arrival_original,
  summarise_arrivals,
)
from api.documents.intake_sources import INTAKE_SOURCE_IDS
from api.documents.repository import Fetched
from api.tests.documents.conftest import fake_while_stubbed, insert_doc, row, seed
from api.tests.fixtures.pg import Seeded
from sqlalchemy.ext.asyncio import AsyncSession

ITEM_ID = "44444444-4444-4444-8444-444444444444"


def base_input(company_id: UUID, **overrides: Any) -> RecordArrivalInput:
  return {  # type: ignore[return-value]
    "company_id": str(company_id),
    "source": "intake_email",
    "source_ref": "em_1",
    "received_at": "2026-10-15T08:00:00Z",
    "sender": {"from": "faktura@leverantor.example", "to": ["acme@inbox.example"]},
    "subject": "Faktura 1001",
    "message_text": "Hej, här kommer fakturan.",
    "fetched_by": {"type": "webhook", "label": "resend-inbound"},
    **overrides,
  }


async def arrival_rows(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  return [dict(r) for r in (await repository.fetch(session, "SELECT * FROM arrivals WHERE company_id = :c ORDER BY created_at", {"c": company_id})).rows]


async def put(path: str, data: bytes = b"x") -> None:
  assert await bookkeeping.upload_documents_bucket_object(path, data, "application/octet-stream", upsert=False) is None


def arrival_row(company_id: UUID, **overrides: Any) -> dict[str, Any]:
  """An arrival as list_arrivals_for_outputs answers it (no outputs)."""
  return {
    "id": str(uuid4()),
    "company_id": str(company_id),
    "source": "intake_email",
    "source_ref": "em_1",
    "received_at": "2026-10-15T08:00:00.000Z",
    "sender": {"from": "faktura@leverantor.example"},
    "subject": "Faktura 1001",
    "message_text": "Hej, här kommer fakturan.",
    "original_path": None,
    "original_sha256": None,
    "original_mime": None,
    "original_size": None,
    "fetched_by": {"type": "webhook", "label": "resend-inbound"},
    "source_meta": {},
    "created_at": "2026-10-15T08:00:01.000Z",
    "outputs": [],
    **overrides,
  }


@pytest.fixture
def signed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
  """The documents-bucket signings asked for (path, ttl), signed for real."""
  calls: list[tuple[str, int]] = []
  real = bookkeeping.sign_documents_bucket_url

  async def spy(path: str, ttl: int) -> tuple[str | None, str | None]:
    calls.append((path, ttl))
    return await real(path, ttl)

  monkeypatch.setattr(bookkeeping, "sign_documents_bucket_url", spy)
  return calls


class TestSourceVocabulary:
  def test_holds_exactly_the_canonical_door_ids(self) -> None:
    assert list(ARRIVAL_SOURCES) == [
      "intake_email", "mailbox", "whatsapp", "upload", "peppol", "partner_api", "mcp", "migration",
      "system", "bank_feed", "bank_file", "sie", "billo", "kivra", "paypal", "portal",
    ]  # fmt: skip
    assert is_arrival_source("peppol") is True
    assert is_arrival_source("email") is False
    assert is_arrival_source(None) is False

  def test_is_the_intake_sources_list_itself_not_a_copy_that_can_drift(self) -> None:
    assert ARRIVAL_SOURCES is INTAKE_SOURCE_IDS


class TestApiKeyArrivalActor:
  def test_names_a_service_accounts_key_as_the_account_with_its_sponsor_as_the_person(self) -> None:
    assert api_key_arrival_actor(user_id="u-1", api_key_id="k-1", actor={"type": "service_account", "label": "Partner"}, service_account={"id": "sa-1"}) == {
      "type": "service_account",
      "user_id": "u-1",
      "api_key_id": "k-1",
      "service_account_id": "sa-1",
      "label": "Partner",
    }

  def test_names_a_persons_key_as_the_key_labelled_with_its_name(self) -> None:
    assert api_key_arrival_actor(user_id="u-1", api_key_id="k-1", actor={"type": "api_key", "label": "My key"}, service_account=None) == {
      "type": "api_key",
      "user_id": "u-1",
      "api_key_id": "k-1",
      "label": "My key",
    }
    assert api_key_arrival_actor(user_id="u-1", actor={"type": "api_key"}) == {"type": "api_key", "user_id": "u-1"}

  def test_names_an_oauth_connection_the_way_the_commit_does(self) -> None:
    assert api_key_arrival_actor(user_id="u-1", api_key_id="k-1", actor={"type": "mcp_oauth", "label": "Claude (Anthropic)"}) == {
      "type": "mcp_oauth",
      "user_id": "u-1",
      "api_key_id": "k-1",
      "label": "Claude (Anthropic)",
    }


@pytest.mark.asyncio
class TestRecordArrival:
  async def test_returns_the_recorded_arrival_on_a_redelivery_without_fetching_or_storing_the_original_again(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    first = await record_arrival(session, base_input(seeded.company_id))
    assert first is not None and first["created"] is True
    fetched: list[int] = []
    uploads: list[str] = []

    async def fetch_original() -> Any:
      fetched.append(1)
      return None

    async def upload(path: str, *_: Any, **__: Any) -> None:
      uploads.append(path)

    monkeypatch.setattr(bookkeeping, "upload_documents_bucket_object", upload)
    again = await record_arrival(session, base_input(seeded.company_id, original=fetch_original))
    assert again == {"arrival": first["arrival"], "created": False}
    assert (fetched, uploads) == ([], [])
    assert len(await arrival_rows(session, seeded.company_id)) == 1

  async def test_stores_the_original_under_the_arrival_key_and_writes_its_hash_and_size_in_the_one_insert(self, session: AsyncSession, seeded: Seeded) -> None:
    data = b"From: a@b\r\nSubject: x\r\n\r\nbody"

    async def fetch_original() -> Any:
      return {"bytes": data, "filename": "em_1.eml", "mime": "message/rfc822"}

    result = await record_arrival(session, base_input(seeded.company_id, original=fetch_original))
    assert result is not None and result["created"] is True
    [stored] = await arrival_rows(session, seeded.company_id)
    assert stored["original_path"] == f"documents/{seeded.company_id}/arrivals/{stored['id']}/em_1.eml"
    assert stored["original_sha256"] == hashlib.sha256(data).hexdigest()
    assert stored["original_mime"] == "message/rfc822"
    assert stored["original_size"] == len(data)
    assert stored["received_at"].isoformat() == "2026-10-15T08:00:00+00:00"
    assert stored["sender"] == {"from": "faktura@leverantor.example", "to": ["acme@inbox.example"]}
    blob = await bookkeeping.download_documents_bucket_object(stored["original_path"])
    assert (blob.data, blob.content_type) == (data, "message/rfc822")

  async def test_still_records_the_arrival_when_the_original_cannot_be_fetched_or_stored_and_says_why(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def expired() -> Any:
      raise RuntimeError("raw download expired")

    failed_fetch = await record_arrival(session, base_input(seeded.company_id, original=expired))
    assert failed_fetch is not None and failed_fetch["created"] is True
    assert failed_fetch["arrival"]["original_path"] is None
    assert failed_fetch["arrival"]["source_meta"] == {"original_missing": "fetch_failed"}

    async def bucket_down(*_: Any, **__: Any) -> str:
      return "bucket down"

    monkeypatch.setattr(bookkeeping, "upload_documents_bucket_object", bucket_down)
    failed_store = await record_arrival(
      session, base_input(seeded.company_id, source_ref="em_2", original={"bytes": bytes([1, 2, 3]), "filename": "x.eml", "mime": "message/rfc822"})
    )
    assert failed_store is not None and failed_store["created"] is True
    assert failed_store["arrival"]["original_path"] is None
    assert failed_store["arrival"]["original_sha256"] is None
    assert failed_store["arrival"]["source_meta"] == {"original_missing": "store_failed"}

  async def test_points_at_an_archived_original_instead_of_storing_it_twice(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    uploads: list[str] = []

    async def upload(path: str, *_: Any, **__: Any) -> None:
      uploads.append(path)

    monkeypatch.setattr(bookkeeping, "upload_documents_bucket_object", upload)
    path = f"documents/{seeded.company_id}/u/peppol.xml"
    result = await record_arrival(
      session,
      base_input(
        seeded.company_id,
        source="peppol",
        original={"bytes": bytes([1]), "filename": "ignored.xml", "mime": "application/xml"},
        original_ref={"path": path, "sha256": "a" * 64, "mime": "application/xml", "size": 812},
      ),
    )
    assert result is not None
    arrival = result["arrival"]
    assert (arrival["original_path"], arrival["original_sha256"], arrival["original_mime"], arrival["original_size"]) == (
      path,
      "a" * 64,
      "application/xml",
      812,
    )
    assert uploads == []

  async def test_names_the_bucket_of_an_original_archived_outside_documents_an_sie_file(self, session: AsyncSession, seeded: Seeded) -> None:
    path = f"{seeded.company_id}/sie-originals/{'c' * 64}.se"
    result = await record_arrival(
      session,
      base_input(
        seeded.company_id,
        source="sie",
        source_meta={"sie_import_id": "import-1"},
        original_ref={"bucket": "sie-files", "path": path, "sha256": "c" * 64, "size": 40},
      ),
    )
    assert result is not None
    assert (result["arrival"]["original_path"], result["arrival"]["original_size"]) == (path, 40)
    assert result["arrival"]["source_meta"] == {"sie_import_id": "import-1", "original_bucket": "sie-files"}

  async def test_returns_the_concurrent_winner_when_the_insert_lost_the_race(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    winner = await record_arrival(session, base_input(seeded.company_id))
    assert winner is not None
    real = arrivals._find_arrival
    lookups: list[int] = []

    async def nothing_yet_then_real(*args: Any) -> Any:
      lookups.append(1)
      return None if len(lookups) == 1 else await real(*args)

    monkeypatch.setattr(arrivals, "_find_arrival", nothing_yet_then_real)
    result = await record_arrival(session, base_input(seeded.company_id))
    assert result == {"arrival": winner["arrival"], "created": False}
    assert len(lookups) == 2

  async def test_refuses_an_unknown_source_or_an_empty_reference_without_touching_the_database(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls: list[str] = []

    async def fetch(_session: Any, sql: str, *_: Any) -> Fetched:
      calls.append(sql)
      return Fetched(rows=[])

    monkeypatch.setattr(repository, "fetch", fetch)
    assert await record_arrival(session, base_input(seeded.company_id, source="email")) is None
    assert await record_arrival(session, base_input(seeded.company_id, source_ref="   ")) is None
    assert await record_arrival(session, {**base_input(seeded.company_id), "company_id": "company-1"}) is None
    assert calls == []

  async def test_never_throws_a_database_failure_returns_none(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    real = repository.fetch

    async def insert_refused(s: Any, sql: str, params: Any = None) -> Fetched:
      if "INSERT INTO arrivals" in sql:
        return Fetched(rows=[], error={"message": "permission denied for table arrivals"})
      return await real(s, sql, params)

    monkeypatch.setattr(repository, "fetch", insert_refused)
    assert await record_arrival(session, base_input(seeded.company_id)) is None

    async def connection_reset(*_: Any) -> Fetched:
      return Fetched(rows=[], error={"message": "connection reset"})

    monkeypatch.setattr(repository, "fetch", connection_reset)
    assert await record_arrival(session, base_input(seeded.company_id)) is None
    monkeypatch.setattr(repository, "fetch", real)
    assert await arrival_rows(session, seeded.company_id) == []

  async def test_strips_nul_characters_and_caps_the_message_text(self, session: AsyncSession, seeded: Seeded) -> None:
    result = await record_arrival(
      session,
      base_input(
        seeded.company_id,
        subject="Fak\u0000tura",
        message_text="a\u0000" * 60_000 + "b" * 60_000,
        sender={"from": "x\u0000@y.example"},
      ),
    )
    assert result is not None
    arrival = result["arrival"]
    assert arrival["subject"] == "Faktura"
    assert "\u0000" not in arrival["message_text"]
    assert len(arrival["message_text"]) == 100_000
    assert arrival["sender"] == {"from": "x@y.example"}


@pytest.mark.asyncio
class TestStoreArrivalOriginal:
  async def test_returns_none_instead_of_throwing_when_storage_refuses(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def network(*_: Any, **__: Any) -> None:
      raise ConnectionError("network")

    monkeypatch.setattr(bookkeeping, "upload_documents_bucket_object", network)
    company = str(uuid4())
    assert await store_arrival_original(company, str(uuid4()), {"bytes": bytes([1]), "filename": "a.eml", "mime": "message/rfc822"}) is None


@pytest.mark.asyncio
class TestLinkArrivalOutputs:
  async def test_links_each_output_once_in_order_idempotently(self, session: AsyncSession, seeded: Seeded) -> None:
    recorded = await record_arrival(session, base_input(seeded.company_id))
    assert recorded is not None
    arrival = recorded["arrival"]
    doc_id = str(uuid4())
    outputs: list[Any] = [
      {"kind": "document", "id": doc_id, "role": "attachment"},
      {"kind": "inbox_item", "id": ITEM_ID, "role": "attachment"},
      {"kind": "document", "id": doc_id, "role": "body"},
      {"kind": "document", "id": "not-a-uuid", "role": "attachment"},
    ]
    assert await link_arrival_outputs(session, arrival, outputs) is True
    assert await link_arrival_outputs(session, arrival, outputs) is True
    linked = (
      await repository.fetch(
        session,
        "SELECT company_id, output_kind, output_id::text AS output_id, role, position FROM arrival_outputs WHERE arrival_id = :a ORDER BY position",
        {"a": arrival["id"]},
      )
    ).rows
    assert linked == [
      {"company_id": seeded.company_id, "output_kind": "document", "output_id": doc_id, "role": "attachment", "position": 0},
      {"company_id": seeded.company_id, "output_kind": "inbox_item", "output_id": ITEM_ID, "role": "attachment", "position": 1},
    ]

  async def test_returns_false_on_a_database_error_and_true_for_nothing_to_link(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    arrival = {"id": str(uuid4()), "company_id": str(seeded.company_id)}
    # The arrival does not exist: the foreign key refuses the link.
    assert await link_arrival_outputs(session, arrival, [{"kind": "document", "id": str(uuid4()), "role": "attachment"}]) is False
    assert await link_arrival_outputs(session, arrival, []) is True


@pytest.mark.asyncio
class TestRecordDocumentArrival:
  async def test_points_the_arrival_at_the_archived_document_and_links_the_document_and_its_inbox_item(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    uploads: list[str] = []

    async def upload(path: str, *_: Any, **__: Any) -> None:
      uploads.append(path)

    monkeypatch.setattr(bookkeeping, "upload_documents_bucket_object", upload)
    path = f"documents/{seeded.company_id}/user-1/1_kvitto.pdf"
    doc_id = await insert_doc(
      session, seeded, storage_path=path, sha256_hash="c" * 64, mime_type="application/pdf", file_size_bytes=2048, file_name="kvitto.pdf"
    )
    result = await record_document_arrival(
      session,
      company_id=str(seeded.company_id),
      source="upload",
      document_id=str(doc_id),
      inbox_item_id=ITEM_ID,
      fetched_by={"type": "user", "user_id": "user-1"},
    )
    assert result is not None and result["created"] is True
    arrival = result["arrival"]
    assert {
      k: arrival[k] for k in ("source", "source_ref", "original_path", "original_sha256", "original_mime", "original_size", "fetched_by", "source_meta")
    } == {
      "source": "upload",
      "source_ref": str(doc_id),
      "original_path": path,
      "original_sha256": "c" * 64,
      "original_mime": "application/pdf",
      "original_size": 2048,
      "fetched_by": {"type": "user", "user_id": "user-1"},
      "source_meta": {"document_id": str(doc_id), "file_name": "kvitto.pdf"},
    }
    linked = (
      await repository.fetch(
        session, "SELECT output_kind, output_id::text AS output_id FROM arrival_outputs WHERE arrival_id = :a ORDER BY position", {"a": arrival["id"]}
      )
    ).rows
    assert [(o["output_kind"], o["output_id"]) for o in linked] == [("document", str(doc_id)), ("inbox_item", ITEM_ID)]
    assert uploads == []

  async def test_records_nothing_for_a_document_outside_the_company(self, session: AsyncSession, seeded: Seeded) -> None:
    other = await seed(session, name="Annat AB", org_number="559000-0001")
    foreign = await insert_doc(session, other)
    assert (
      await record_document_arrival(session, company_id=str(seeded.company_id), source="upload", document_id=str(foreign), fetched_by={"type": "user"}) is None
    )
    assert await arrival_rows(session, seeded.company_id) == []


@pytest.mark.asyncio
class TestReadPath:
  async def test_lists_the_arrivals_behind_an_output_with_everything_each_produced_and_signs_the_original(
    self, session: AsyncSession, seeded: Seeded, signed: list[tuple[str, int]]
  ) -> None:
    doc_id = str(uuid4())
    recorded = await record_arrival(session, base_input(seeded.company_id, original={"bytes": b"0123456789", "filename": "em_1.eml", "mime": "message/rfc822"}))
    assert recorded is not None
    arrival = recorded["arrival"]
    await link_arrival_outputs(
      session,
      arrival,
      [{"kind": "inbox_item", "id": ITEM_ID, "role": "attachment", "position": 1}, {"kind": "document", "id": doc_id, "role": "attachment", "position": 0}],
    )
    # Another company's arrival of the same output id: never listed, the read is company-scoped.
    other = await seed(session, name="Annat AB", org_number="559000-0001")
    foreign = await record_arrival(session, base_input(other.company_id))
    assert foreign is not None
    await link_arrival_outputs(session, foreign["arrival"], [{"kind": "document", "id": doc_id, "role": "attachment"}])

    listed = await list_arrivals_for_outputs(session, seeded.company_id, [{"kind": "document", "id": doc_id}])
    assert [a["id"] for a in listed] == [arrival["id"]]
    assert listed[0]["outputs"] == [{"kind": "document", "id": doc_id, "role": "attachment"}, {"kind": "inbox_item", "id": ITEM_ID, "role": "attachment"}]

    [summary] = await summarise_arrivals(session, listed)
    path = f"documents/{seeded.company_id}/arrivals/{arrival['id']}/em_1.eml"
    assert (summary["source"], summary["has_original"], summary["original_file_name"]) == ("intake_email", True, "em_1.eml")
    assert summary["original_url"] is not None and summary["original_url"].endswith("&download=em_1.eml")
    assert signed == [(path, 300)]
    # The dashboard's read: the raw signed URL, and no headers field at all.
    assert "original_url_headers" not in summary

  async def test_leaves_the_url_out_when_signing_fails_and_asks_nothing_for_no_outputs(self, session: AsyncSession, seeded: Seeded) -> None:
    # Nothing in the bucket at that key: signing a missing object fails.
    [summary] = await summarise_arrivals(session, [arrival_row(seeded.company_id, original_path=f"documents/{seeded.company_id}/arrivals/y/a.eml")])
    assert summary["original_url"] is None
    assert summary["has_original"] is True
    assert await list_arrivals_for_outputs(session, seeded.company_id, [{"kind": "document", "id": "nope"}]) == []

  async def test_hands_the_signed_url_to_to_request_and_answers_its_url_and_headers_an_empty_object_when_there_is_no_url(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    path = f"documents/{seeded.company_id}/arrivals/x/a.eml"
    await put(path)
    asked: list[str] = []

    def to_request(signed_url: str) -> dict[str, Any]:
      asked.append(signed_url)
      return {"url": f"{signed_url}/without-token", "headers": {"Authorization": "Bearer t"}}

    rows = [arrival_row(seeded.company_id, id="a-signed", original_path=path), arrival_row(seeded.company_id, id="a-none", original_path=None)]
    summaries = await summarise_arrivals(session, rows, to_request=to_request)
    assert len(asked) == 1
    assert [(s["original_url"], s.get("original_url_headers")) for s in summaries] == [
      (f"{asked[0]}/without-token", {"Authorization": "Bearer t"}),
      (None, {}),
    ]

    # A signing that fails leaves no URL and no header to send.
    async def not_found(*_: Any) -> tuple[None, str]:
      return None, "not found"

    monkeypatch.setattr(bookkeeping, "sign_documents_bucket_url", not_found)
    [failed] = await summarise_arrivals(session, [rows[0]], to_request=to_request)
    assert (failed["original_url"], failed.get("original_url_headers")) == (None, {})


@pytest.mark.asyncio
class TestOriginalBucket:
  async def test_signs_a_documents_original_only_from_the_arrivals_own_company_its_folder_or_one_of_its_documents(
    self, session: AsyncSession, seeded: Seeded, signed: list[tuple[str, int]], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    other = uuid4()
    legacy_path = "documents/user-1/1700000000000_faktura.pdf"
    await insert_doc(session, seeded, storage_path=legacy_path)
    await put(legacy_path)
    foreign_path = f"documents/{other}/user-9/1_faktura.pdf"
    await put(foreign_path)
    checked: list[Any] = []
    real = repository.fetch

    async def spy(s: Any, sql: str, params: Any = None) -> Fetched:
      if "FROM document_attachments" in sql:
        checked.append(params)
      return await real(s, sql, params)

    monkeypatch.setattr(repository, "fetch", spy)
    summaries = await summarise_arrivals(
      session,
      [arrival_row(seeded.company_id, id="a-legacy", original_path=legacy_path), arrival_row(seeded.company_id, id="a-foreign", original_path=foreign_path)],
    )
    assert [(s["has_original"], s["original_url"] is not None) for s in summaries] == [(True, True), (True, False)]
    assert summaries[0]["original_url"] is not None and summaries[0]["original_url"].endswith("&download=1700000000000_faktura.pdf")
    assert signed == [(legacy_path, 300)]
    # Another company's folder is not even looked up: no row of this company can make it signable.
    assert checked == [{"c": str(seeded.company_id), "p": [legacy_path]}]

  async def test_signs_no_original_whose_key_is_not_a_plain_key_in_the_company_folder_even_when_a_document_row_names_it(
    self, session: AsyncSession, seeded: Seeded, signed: list[tuple[str, int]]
  ) -> None:
    key = f"documents/{seeded.company_id}/../{uuid4()}/user-9/1_faktura.pdf"
    await insert_doc(session, seeded, storage_path=key)
    [summary] = await summarise_arrivals(session, [arrival_row(seeded.company_id, original_path=key)])
    assert summary["original_url"] is None
    assert signed == []

  async def test_answers_no_url_for_a_one_segment_documents_key_instead_of_throwing(
    self, session: AsyncSession, seeded: Seeded, signed: list[tuple[str, int]]
  ) -> None:
    assert bookkeeping.is_company_folder_document_key("documents", seeded.company_id) is False
    assert bookkeeping.is_document_key_of_company("documents", seeded.company_id) is False
    [summary] = await summarise_arrivals(session, [arrival_row(seeded.company_id, original_path="documents")])
    assert summary["original_url"] is None
    assert signed == []

  async def test_signs_nothing_outside_the_company_folder_when_the_documents_cannot_be_checked(
    self, session: AsyncSession, seeded: Seeded, signed: list[tuple[str, int]], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def boom(*_: Any) -> Fetched:
      return Fetched(rows=[], error={"message": "boom"})

    monkeypatch.setattr(repository, "fetch", boom)
    [summary] = await summarise_arrivals(session, [arrival_row(seeded.company_id, original_path="documents/user-1/1_faktura.pdf")])
    assert summary["original_url"] is None
    assert signed == []

  async def test_signs_an_sie_original_in_sie_files_and_only_under_the_arrivals_own_company(
    self, session: AsyncSession, seeded: Seeded, signed: list[tuple[str, int]], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.sie import service as sie

    company = seeded.company_id
    own = arrival_row(company, source="sie", original_path=f"{company}/sie-originals/a.se", source_meta={"original_bucket": "sie-files"})
    foreign = arrival_row(company, source="sie", original_path=f"{ITEM_ID}/sie-originals/a.se", source_meta={"original_bucket": "sie-files"})
    unknown = arrival_row(company, original_path=f"{company}/x/a.bin", source_meta={"original_bucket": "avatars"})
    assert arrival_original_bucket(arrival_row(company)) == "documents"
    assert arrival_original_bucket(own) == "sie-files"
    assert arrival_original_bucket(foreign) is None
    assert arrival_original_bucket(unknown) is None
    # Only a plain key: no "." or ".." part, nothing a URL reads differently.
    for key in (f"{company}/../../documents/{ITEM_ID}/u/a.pdf", f"{company}/sie-originals/./a.se", f"{company}/sie-originals/a.se?x", f"{company}//a.se"):
      assert arrival_original_bucket(arrival_row(company, source="sie", original_path=key, source_meta={"original_bucket": "sie-files"})) is None, key

    # While the sie-files archive is import_export's stub, its original is answered unsigned, never a failed read.
    if "PortStub(" in inspect.getsource(sie.sign_sie_files_url):
      [unsigned] = await summarise_arrivals(session, [own])
      assert (unsigned["has_original"], unsigned["original_url"]) == (True, None)

    sie_signed: list[tuple[str, int]] = []

    async def sign_sie(path: str, ttl: int) -> tuple[str | None, str | None]:
      sie_signed.append((path, ttl))
      return "https://example.com/signed?token=t", None

    fake_while_stubbed(monkeypatch, sie, "sign_sie_files_url", sign_sie)
    summaries = await summarise_arrivals(session, [own, foreign, unknown])
    assert sie_signed == [(f"{company}/sie-originals/a.se", 300)]
    assert signed == []
    assert [(s["has_original"], s["original_url"]) for s in summaries] == [
      (True, "https://example.com/signed?token=t&download=a.se"),
      (True, None),
      (True, None),
    ]


class TestHelpers:
  def test_builds_a_plain_storage_key_under_the_company_folder(self) -> None:
    company, arrival = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
    assert build_arrival_original_path(company, arrival, "../../Faktura maj (1).eml") == f"documents/{company}/arrivals/{arrival}/Faktura_maj_1.eml"
    assert safe_arrival_file_name("") == "original"

  def test_makes_any_value_jsonb_safe(self) -> None:
    from api.common.zod import UNDEFINED

    assert sanitise_arrival_json({"a": "x\u0000y", "b": [1, float("inf"), None], "c": UNDEFINED}) == {"a": "xy", "b": [1, None, None]}


@pytest.mark.asyncio
async def test_the_stored_row_is_read_back_as_the_record_answered(session: AsyncSession, seeded: Seeded) -> None:
  # Not in the TS file: the row the insert answers is the row in the table.
  result = await record_arrival(session, base_input(seeded.company_id))
  assert result is not None
  stored = await row(session, "SELECT id::text AS id, source_ref FROM arrivals WHERE company_id = :c", c=seeded.company_id)
  assert stored == {"id": result["arrival"]["id"], "source_ref": "em_1"}
