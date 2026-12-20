"""Ports of the tests of POST /documents/uploads (7) and GET /documents/{id}/arrivals (5).

The reservation is bookkeeping's create_pending_document_upload, which the TS mocked; a case answers it itself. The
arrivals read (lib/intake/arrivals.ts) reads the arrival rows the TS queued from the migrated database.
"""

import json
import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import service as bookkeeping
from api.tests.documents.conftest import anonymous, insert_doc, seed
from api.tests.fixtures.pg import Seeded
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SIGNED_URL = "https://proj.supabase.co/storage/v1/object/upload/sign/documents/x.pdf?token=t"
VALID = {"file_name": "årsredovisning.pdf", "mime_type": "application/pdf", "size_bytes": 6 * 1024 * 1024}


class Reservation:
  """bookkeeping.create_pending_document_upload, as the TS mocked it."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[tuple[Any, ...]] = []
    self.error: Exception | None = None
    monkeypatch.setattr(bookkeeping, "create_pending_document_upload", self)

  async def __call__(self, company_id: Any, user_id: Any, upload_id: str, file_name: str) -> dict[str, str]:
    self.calls.append((company_id, user_id, upload_id, file_name))
    if self.error is not None:
      raise self.error
    return {"uploadId": upload_id, "signedUrl": SIGNED_URL, "expiresAt": "2026-10-28T14:00:00.000Z"}


class TestUploads:
  async def test_returns_401_when_the_caller_is_not_authenticated(self, app: FastAPI, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    reservation = Reservation(monkeypatch)
    assert (await anonymous(app, "POST", "/documents/uploads", json=VALID)).status_code == 401
    assert reservation.calls == []

  async def test_returns_400_for_a_malformed_body(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    reservation = Reservation(monkeypatch)
    assert (await client.post("/documents/uploads", json={"file_name": "", "size_bytes": 0})).status_code == 400
    assert reservation.calls == []

  async def test_refuses_a_file_over_the_archive_ceiling_before_any_url_is_signed(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reservation = Reservation(monkeypatch)
    res = await client.post("/documents/uploads", json={**VALID, "size_bytes": 11 * 1024 * 1024})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "DOC_UPLOAD_TOO_LARGE")
    assert reservation.calls == []

  async def test_refuses_a_type_the_archive_does_not_take(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    Reservation(monkeypatch)
    res = await client.post("/documents/uploads", json={**VALID, "file_name": "run.exe", "mime_type": "application/x-msdownload"})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "DOC_UPLOAD_UNSUPPORTED_TYPE")

  async def test_takes_a_heic_with_no_declared_type_by_its_extension(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    Reservation(monkeypatch)
    res = await client.post("/documents/uploads", json={"file_name": "IMG_0001.HEIC", "mime_type": "", "size_bytes": 6 * 1024 * 1024})
    assert res.status_code == 200

  async def test_answers_the_raw_signed_url_for_a_reservation_keyed_on_the_session_company_and_user(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reservation = Reservation(monkeypatch)
    res = await client.post("/documents/uploads", json=VALID)
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["upload_url"] == SIGNED_URL
    assert re.fullmatch(r"[0-9a-f-]{36}", data["upload_id"])
    company_id, user_id, upload_id, file_name = reservation.calls[0]
    assert (str(company_id), str(user_id)) == (str(tenant.company_id), str(tenant.user_id))
    assert upload_id == data["upload_id"]
    assert file_name == "årsredovisning.pdf"

  async def test_returns_500_with_a_generic_code_when_storage_will_not_sign(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reservation = Reservation(monkeypatch)
    reservation.error = RuntimeError("Failed to create document upload URL: bucket internals")
    res = await client.post("/documents/uploads", json=VALID)
    assert (res.status_code, res.json()["error"]["code"]) == (500, "DOC_UPLOAD_STORAGE_FAILED")
    assert "bucket internals" not in res.text


# ── GET /documents/{id}/arrivals ───────────────────────────────────────────────────────────────────────────────


async def insert_arrival(session: AsyncSession, tenant: Seeded, outputs: list[tuple[str, UUID]]) -> UUID:
  arrival_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO arrivals (id, company_id, source, source_ref, received_at, sender, subject, message_text, original_path,
        original_sha256, original_mime, original_size, fetched_by, source_meta)
      VALUES (:id, :c, 'intake_email', 'em_1', '2026-10-15T08:00:00Z', CAST(:sender AS jsonb), 'Faktura 1001', 'Hej!', :path,
        :sha, 'message/rfc822', 4096, CAST(:fetched AS jsonb), '{"headers": {}}'::jsonb)
    """),
    {
      "id": arrival_id,
      "c": tenant.company_id,
      "sender": json.dumps({"from": "faktura@leverantor.example", "to": ["acme@inbox.example"]}),
      "path": f"documents/{tenant.company_id}/arrivals/{arrival_id}/em_1.eml",
      "sha": "a" * 64,
      "fetched": json.dumps({"type": "webhook", "label": "resend-inbound"}),
    },
  )
  # The original in the bucket (the TS's storage mock signed any key; a missing object is never signed).
  assert (
    await bookkeeping.upload_documents_bucket_object(
      f"documents/{tenant.company_id}/arrivals/{arrival_id}/em_1.eml", b"From: a@b", "message/rfc822", upsert=False
    )
    is None
  )
  for kind, output_id in outputs:
    await session.execute(
      text("INSERT INTO arrival_outputs (arrival_id, company_id, output_kind, output_id, role, position) VALUES (:a, :c, :k, :o, 'attachment', 0)"),
      {"a": arrival_id, "c": tenant.company_id, "k": kind, "o": output_id},
    )
  return arrival_id


class TestArrivals:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded) -> None:
    assert (await anonymous(app, "GET", f"/documents/{uuid4()}/arrivals")).status_code == 401

  async def test_returns_400_for_an_id_that_is_not_a_uuid(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    res = await client.get("/documents/doc-1/arrivals")
    assert (res.status_code, res.json()["error"]["code"]) == (400, "VALIDATION_ERROR")
    assert res.json()["error"]["details"] == {"field": "id", "message": "must be a UUID"}

  async def test_returns_404_when_the_document_is_not_in_the_company(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    other = await seed(session, name="Annat AB", org_number="559000-0001")
    foreign = await insert_doc(session, other)
    for document_id in (foreign, uuid4()):
      res = await client.get(f"/documents/{document_id}/arrivals")
      assert (res.status_code, res.json()["error"]["code"]) == (404, "NOT_FOUND")

  async def test_returns_the_arrivals_behind_the_document_with_a_signed_original_including_those_of_its_first_version(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    first_version = await insert_doc(session, tenant)
    document_id = await insert_doc(session, tenant, original_id=first_version)
    item_id = uuid4()
    arrival_id = await insert_arrival(session, tenant, [("document", first_version), ("inbox_item", item_id)])
    res = await client.get(f"/documents/{document_id}/arrivals")
    # Signed URLs and sender addresses: never kept by a cache.
    assert res.headers["cache-control"] == "private, no-store"
    assert res.status_code == 200
    [arrival] = res.json()["data"]
    original_url = arrival.pop("original_url")
    assert isinstance(original_url, str) and original_url
    assert datetime.fromisoformat(arrival.pop("received_at")) == datetime(2026, 10, 15, 8, 0, tzinfo=UTC)
    assert arrival == {
      "id": str(arrival_id),
      "source": "intake_email",
      "sender": {"from": "faktura@leverantor.example", "to": ["acme@inbox.example"]},
      "subject": "Faktura 1001",
      "message_text": "Hej!",
      "fetched_by": {"type": "webhook", "label": "resend-inbound"},
      "has_original": True,
      "original_mime": "message/rfc822",
      "original_size": 4096,
      "original_file_name": "em_1.eml",
      "outputs": [{"kind": "document", "id": str(first_version), "role": "attachment"}, {"kind": "inbox_item", "id": str(item_id), "role": "attachment"}],
    }

  async def test_returns_an_empty_list_for_a_document_with_no_recorded_arrival(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    document_id = await insert_doc(session, tenant)
    res = await client.get(f"/documents/{document_id}/arrivals")
    assert (res.status_code, res.json()["data"]) == (200, [])
