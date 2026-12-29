"""The underlag import's routes (ports of src/app/api/import/documents/{attach,preview}/__tests__/route.test.ts). The
migrated verifikat are real posted entries and the file is archived for real, over the in-memory documents bucket."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping import service as bookkeeping
from api.bookkeeping.documents_bucket import StoredBlob
from api.models.user import User
from api.tests.bookkeeping.documents_fakes import FakeBucket, bucket_fixture  # noqa: F401
from api.tests.documents.test_underlag_import import Ledger
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_fiscal_period, insert_posted_journal_entry, seed_company
from api.tests.parties.conftest import anonymous, as_viewer
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ATTACH, PREVIEW = "/import/documents/attach", "/import/documents/preview"
PDF = b"%PDF-1.4\nunderlag\n%%EOF\n"
UPLOAD_ID = "33333333-3333-4333-8333-333333333333"


@pytest_asyncio.fixture
async def ledger(session: AsyncSession, company: UUID, user: User) -> Ledger:
  """The company's open 2024 and 2023, without any verifikat yet."""
  open_period = await insert_fiscal_period(session, user.id, company, period_start=date(2024, 1, 1), period_end=date(2024, 12, 31), name="2024")
  other_period = await insert_fiscal_period(session, user.id, company, period_start=date(2023, 1, 1), period_end=date(2023, 12, 31), name="2023")
  return Ledger(session, Seeded(user_id=user.id, company_id=company, fiscal_period_id=open_period), str(open_period), str(other_period))


async def _refusal(response: httpx.Response) -> tuple[int, str]:
  return response.status_code, response.json()["error"]["code"]


class TestAttach:
  async def _attach(
    self, client: httpx.AsyncClient, entry: str, period: str, name: str = "A31_8c2db060.pdf", *, data: bytes = PDF, **form: str
  ) -> httpx.Response:
    fields = {"journal_entry_id": entry, "fiscal_period_id": period, **form}
    return await client.post(ATTACH, files={"file": (name, data, "application/pdf")}, data=fields)

  async def _documents(self, session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
    found = await session.execute(
      text(
        "SELECT id::text AS id, file_name, journal_entry_id::text AS journal_entry_id, link_basis, link_evidence "
        + "FROM document_attachments WHERE company_id = :c ORDER BY file_name"
      ),
      {"c": company},
    )
    return [dict(document) for document in found.mappings()]

  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", ATTACH, files={"file": ("A31.pdf", PDF)})).status_code == 401

  async def test_refuses_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, ledger: Ledger) -> None:
    entry = await ledger.voucher()
    await as_viewer(session, company, user)
    assert (await self._attach(client, entry, ledger.open)).status_code == 403

  async def test_refuses_a_missing_file_and_a_missing_or_malformed_id(self, client: httpx.AsyncClient, session: AsyncSession, ledger: Ledger) -> None:
    entry = await ledger.voucher()
    file = {"file": ("A31.pdf", PDF, "application/pdf")}
    assert await _refusal(await client.post(ATTACH, data={"journal_entry_id": entry})) == (400, "DOC_UPLOAD_NO_FILE")
    for form in ({"fiscal_period_id": ledger.open}, {"journal_entry_id": "A31", "fiscal_period_id": ledger.open}):
      response = await client.post(ATTACH, files=file, data=form)
      assert await _refusal(response) == (400, "VALIDATION_ERROR")
      assert [issue["field"] for issue in response.json()["error"]["details"]["issues"]] == ["journal_entry_id"]
    for form in ({"journal_entry_id": entry}, {"journal_entry_id": entry, "fiscal_period_id": "2024"}):
      response = await client.post(ATTACH, files=file, data=form)
      assert await _refusal(response) == (400, "VALIDATION_ERROR")
      assert [issue["field"] for issue in response.json()["error"]["details"]["issues"]] == ["fiscal_period_id"]
    assert await self._documents(session, ledger.seeded.company_id) == []

  async def test_refuses_a_file_the_archive_does_not_take(self, client: httpx.AsyncClient, ledger: Ledger, bucket: FakeBucket) -> None:
    entry = await ledger.voucher()
    form = {"journal_entry_id": entry, "fiscal_period_id": ledger.open}
    response = await client.post(ATTACH, files={"file": ("A31.exe", b"MZ", "application/x-msdownload")}, data=form)
    assert await _refusal(response) == (400, "DOC_UPLOAD_UNSUPPORTED_TYPE")
    assert await _refusal(await self._attach(client, entry, ledger.open, data=b"no pdf at all")) == (400, "DOC_UPLOAD_INVALID_CONTENT")

  async def test_archives_the_file_on_the_verifikat_its_name_points_to(
    self, client: httpx.AsyncClient, session: AsyncSession, ledger: Ledger, bucket: FakeBucket
  ) -> None:
    entry = await ledger.voucher()
    response = await self._attach(client, entry, ledger.open)
    assert response.status_code == 200, response.text
    [document] = await self._documents(session, ledger.seeded.company_id)
    assert response.json()["data"]["id"] == document["id"]
    assert document == {
      "id": document["id"],
      "file_name": "A31_8c2db060.pdf",
      "journal_entry_id": entry,
      "link_basis": "import_carried_over",
      "link_evidence": {"rule_id": "underlag_filename_reference", "reference": "A31_8c2db060.pdf"},
    }
    # The same file again is the same document.
    assert (await self._attach(client, entry, ledger.open)).json()["data"]["id"] == document["id"]
    assert len(await self._documents(session, ledger.seeded.company_id)) == 1

  async def test_reads_no_file_with_a_model(self, client: httpx.AsyncClient, ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def upload(_session: Any, _user: Any, _company: Any, _file: Any, options: dict[str, Any]) -> dict[str, Any]:
      calls.append(options)
      return {"id": "doc-1"}

    monkeypatch.setattr(bookkeeping, "upload_document", upload)
    entry = await ledger.voucher()
    assert (await self._attach(client, entry, ledger.open)).status_code == 200
    assert [(call["extractionOwner"], call["idempotency_key"], call["upload_source"]) for call in calls] == [("none", entry, "file_upload")]

  async def test_attaches_several_files_to_one_verifikat(self, client: httpx.AsyncClient, session: AsyncSession, ledger: Ledger, bucket: FakeBucket) -> None:
    entry = await ledger.voucher()
    names = ["A31_90470_1_faktura.pdf", "A31_90470_2_kvitto.pdf"]
    for name in names:
      assert (await self._attach(client, entry, ledger.open, name, data=PDF + name.encode())).status_code == 200
    documents = await self._documents(session, ledger.seeded.company_id)
    assert [(d["file_name"], d["journal_entry_id"]) for d in documents] == [(name, entry) for name in names]

  async def test_attaches_a_file_staged_in_storage(self, client: httpx.AsyncClient, session: AsyncSession, ledger: Ledger, bucket: FakeBucket) -> None:
    entry = await ledger.voucher()
    company, user = ledger.seeded.company_id, ledger.seeded.user_id
    staged = {"upload_id": UPLOAD_ID, "file_name": "A31_8c2db060.pdf", "mime_type": "application/pdf"}
    form = {**staged, "journal_entry_id": entry, "fiscal_period_id": ledger.open}
    assert (await client.post(ATTACH, data=form)).status_code == 404

    bucket.objects[f"documents/{company}/{user}/pending/{UPLOAD_ID}_A31_8c2db060.pdf"] = StoredBlob(PDF, "application/pdf")
    assert (await client.post(ATTACH, data=form)).status_code == 200
    assert [d["file_name"] for d in await self._documents(session, company)] == ["A31_8c2db060.pdf"]

  async def test_reads_the_plain_name_of_a_folder_upload(self, client: httpx.AsyncClient, session: AsyncSession, ledger: Ledger, bucket: FakeBucket) -> None:
    entry, other = await ledger.voucher(), await ledger.voucher(source_number=32)
    name = "A31_90493_62864442_Hetzner_2026-05-13_089000921156.pdf"
    assert (await self._attach(client, entry, ledger.open, f"2026/06/Leverantörsfakturor/{name}")).status_code == 200
    assert [d["file_name"] for d in await self._documents(session, ledger.seeded.company_id)] == [name]
    elsewhere = await self._attach(client, other, ledger.open, "2026/06/Leverantörsfakturor/A31_kvitto.pdf")
    assert await _refusal(elsewhere) == (409, "UNDERLAG_REF_MISMATCH")

  async def test_refuses_another_companys_verifikat(self, client: httpx.AsyncClient, ledger: Ledger) -> None:
    foreign = await seed_company(ledger.session)
    entry = await insert_posted_journal_entry(ledger.session, foreign, voucher_number=1)
    assert await _refusal(await self._attach(client, str(entry), ledger.open)) == (404, "DOC_LINK_ENTRY_NOT_FOUND")
    assert await _refusal(await self._attach(client, str(uuid4()), ledger.open)) == (404, "DOC_LINK_ENTRY_NOT_FOUND")

  async def test_refuses_a_verifikat_the_name_does_not_point_to_even_by_hand(self, client: httpx.AsyncClient, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher()
    other = await ledger.voucher(source_number=32)
    assert await _refusal(await self._attach(client, other, ledger.open)) == (409, "UNDERLAG_REF_MISMATCH")
    assert await _refusal(await self._attach(client, other, ledger.open, override="true")) == (409, "UNDERLAG_REF_MISMATCH")
    assert await self._documents(session, ledger.seeded.company_id) == []

  async def test_refuses_a_verifikat_outside_the_reviewed_year_even_by_hand(self, client: httpx.AsyncClient, ledger: Ledger) -> None:
    entry = await ledger.voucher()
    assert await _refusal(await self._attach(client, entry, ledger.locked)) == (409, "UNDERLAG_PERIOD_MISMATCH")
    assert await _refusal(await self._attach(client, entry, ledger.locked, "kvitto.pdf", override="true")) == (409, "UNDERLAG_PERIOD_MISMATCH")

  async def test_attaches_to_a_verifikat_of_ours_only_by_hand(
    self, client: httpx.AsyncClient, session: AsyncSession, ledger: Ledger, bucket: FakeBucket
  ) -> None:
    entry = str(await insert_posted_journal_entry(session, ledger.seeded, voucher_number=1, entry_date=date(2024, 3, 14)))
    assert await _refusal(await self._attach(client, entry, ledger.open)) == (400, "UNDERLAG_ENTRY_NOT_MIGRATED")
    assert (await self._attach(client, entry, ledger.open, "kvitto ica.pdf", override="true")).status_code == 200
    [document] = await self._documents(session, ledger.seeded.company_id)
    assert (document["file_name"], document["link_basis"]) == ("kvitto ica.pdf", "user_confirmed")

  async def test_refuses_a_draft_even_by_hand(self, client: httpx.AsyncClient, session: AsyncSession, ledger: Ledger) -> None:
    draft = str(await insert_draft_journal_entry(session, ledger.seeded, entry_date=date(2024, 3, 14)))
    assert await _refusal(await self._attach(client, draft, ledger.open)) == (409, "UNDERLAG_ENTRY_NOT_POSTED")
    assert await _refusal(await self._attach(client, draft, ledger.open, "kvitto ica.pdf", override="true")) == (409, "UNDERLAG_ENTRY_NOT_POSTED")

  async def test_takes_a_reversed_verifikat(self, client: httpx.AsyncClient, session: AsyncSession, ledger: Ledger, bucket: FakeBucket) -> None:
    entry = await ledger.voucher()
    storno = await insert_posted_journal_entry(session, ledger.seeded, voucher_number=1, entry_date=date(2024, 3, 14))
    await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = CAST(:e AS uuid)"), {"s": storno, "e": entry})
    assert (await self._attach(client, entry, ledger.open)).status_code == 200

  async def test_says_the_year_is_locked(self, client: httpx.AsyncClient, session: AsyncSession, ledger: Ledger, bucket: FakeBucket) -> None:
    entry = await ledger.voucher()
    await ledger.lock(ledger.open)
    assert await _refusal(await self._attach(client, entry, ledger.open)) == (400, "DOC_UPLOAD_PERIOD_LOCKED")
    assert await self._documents(session, ledger.seeded.company_id) == []

  async def test_keeps_what_storage_said_to_itself(self, client: httpx.AsyncClient, ledger: Ledger, bucket: FakeBucket) -> None:
    entry = await ledger.voucher()
    bucket.on_upload = lambda *_: "bucket s3://internal-prod-bucket exploded"
    response = await self._attach(client, entry, ledger.open)
    assert await _refusal(response) == (500, "DOC_UPLOAD_STORAGE_FAILED")
    assert "internal-prod-bucket" not in response.text


class TestPreview:
  async def _preview(self, client: httpx.AsyncClient, period: str, names: list[str]) -> httpx.Response:
    return await client.post(PREVIEW, json={"fiscal_period_id": period, "file_names": names})

  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", PREVIEW, json={"file_names": ["A31.pdf"]})).status_code == 401

  async def test_refuses_missing_names_a_missing_year_and_more_than_2000_files(self, client: httpx.AsyncClient, ledger: Ledger) -> None:
    for body in (
      {"fiscal_period_id": ledger.open},
      {"fiscal_period_id": ledger.open, "file_names": []},
      {"file_names": ["A31.pdf"]},
      {"fiscal_period_id": "not-a-uuid", "file_names": ["A31.pdf"]},
      {"fiscal_period_id": ledger.open, "file_names": [f"A{i + 1}.pdf" for i in range(2001)]},
    ):
      assert (await client.post(PREVIEW, json=body)).status_code == 400

  async def test_answers_404_for_another_companys_year(self, client: httpx.AsyncClient, session: AsyncSession, ledger: Ledger) -> None:
    foreign = await seed_company(session)
    assert await _refusal(await self._preview(client, str(foreign.fiscal_period_id), ["A31.pdf"])) == (404, "FISCAL_PERIOD_NOT_FOUND")

  async def test_plans_each_file_and_writes_nothing(self, client: httpx.AsyncClient, session: AsyncSession, ledger: Ledger) -> None:
    entry = await ledger.voucher()
    response = await self._preview(client, ledger.open, ["A31_8c2db060.pdf", "kvitto.pdf", "A99.pdf"])
    assert response.status_code == 200
    data = response.json()["data"]
    assert [(row["status"], row["journal_entry_id"]) for row in data["rows"]] == [("matched", entry), ("unparsed", None), ("no_match", None)]
    assert data["summary"] == {**data["summary"], "total": 3, "matched": 1, "unparsed": 1}
    assert await session.scalar(text("SELECT count(*) FROM document_attachments WHERE company_id = :c"), {"c": ledger.seeded.company_id}) == 0
