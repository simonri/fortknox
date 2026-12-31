"""Ports of src/lib/arkiv/__tests__/list-records.test.ts and list-records-originals.test.ts over real documents. The texts and
files are matched in one statement, so nothing is sliced for a gateway: the slice cases keep their counts."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.arkiv.list_records import LIST_LIMIT_MAX, list_records, originals_of, types_for
from api.tests.arkiv.conftest import break_table, post_entry
from api.tests.documents.conftest import insert_classification, insert_doc, rows
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

READ = "2026-09-03T10:00:00Z"


def test_types_for_takes_a_doc_type_a_folder_or_untyped_and_refuses_anything_else() -> None:
  assert types_for(None) is None
  assert types_for("untyped") is None
  assert types_for("receipt") == ["receipt"]
  assert types_for("authority") == ["registration.bolagsverket", "filing.bolagsverket", "decision.skatteverket"]
  assert "agreement.loan" in (types_for("agreements") or [])
  with pytest.raises(ValueError, match="Unknown type"):
    types_for("spaceship")


async def receipt(session: AsyncSession, tenant: Seeded, file_name: str, created_at: str, content: str | None = None, **columns: Any) -> UUID:
  base = {"doc_type": "receipt", "admission_state": "admitted", "page_count": 1, "pages_read_at": READ, "created_at": created_at}
  document = await insert_doc(session, tenant, file_name=file_name, **{**base, **columns})
  if content is not None:
    await insert_classification(session, tenant, document, content_sha256=content)
  return document


@pytest.mark.asyncio
class TestListRecords:
  async def test_lists_every_document_of_a_type_with_the_verifikat_the_earliest_copy_and_the_next_page(self, session: AsyncSession, tenant: Seeded) -> None:
    entry = await post_entry(session, tenant, 361)
    twice = await receipt(session, tenant, "IMG_4417 (2).jpeg", "2026-09-03T10:00:00Z", "h1")
    booked = await receipt(session, tenant, "OpenAI-14-juli.pdf", "2026-07-14T10:00:00Z", "h2", journal_entry_id=entry)
    await receipt(session, tenant, "senare.pdf", "2026-07-01T10:00:00Z")
    await receipt(session, tenant, "2025.pdf", "2025-07-01T10:00:00Z")
    # The first copy was archived as something else; the bank's JSON archives are files, not documents.
    first = await receipt(session, tenant, "IMG_4417.jpeg", "2026-08-13T10:00:00Z", "h1", doc_type="supplier_invoice")
    await receipt(session, tenant, "svar.json", "2026-09-01T10:00:00Z", mime_type="application/json")

    out = await list_records(session, tenant.company_id, type_="receipts", uploaded_from="2026-01-01", offset=0, limit=2)
    shared = {"doc_type": "receipt", "page_count": 1, "read": True}
    assert out == {
      "total": 3,
      "next_offset": 2,
      "items": [
        {
          "record_ref": f"document:{twice}",
          "file_name": "IMG_4417 (2).jpeg",
          "uploaded_at": "2026-09-03T10:00:00+00:00",
          "voucher": None,
          "duplicate_of": f"document:{first}",
          **shared,
        },
        {
          "record_ref": f"document:{booked}",
          "file_name": "OpenAI-14-juli.pdf",
          "uploaded_at": "2026-07-14T10:00:00+00:00",
          "voucher": "A361",
          "duplicate_of": None,
          **shared,
        },
      ],
    }
    last = await list_records(session, tenant.company_id, type_="receipts", uploaded_from="2026-01-01", offset=2, limit=2)
    assert ([i["file_name"] for i in last["items"]], last["next_offset"]) == (["senare.pdf"], None)

  async def test_filters_by_the_day_and_the_file_name_as_written(self, session: AsyncSession, tenant: Seeded) -> None:
    await receipt(session, tenant, "100%_moms.pdf", "2026-08-31T23:59:59Z")
    await receipt(session, tenant, "100 kr moms.pdf", "2026-09-01T00:00:00Z", read_error="trasig")

    async def names(**filters: Any) -> list[tuple[str, bool]]:
      return [(i["file_name"], i["read"]) for i in (await list_records(session, tenant.company_id, **filters))["items"]]

    assert await names(uploaded_to="2026-08-31") == [("100%_moms.pdf", True)]
    assert await names(uploaded_from="2026-09-01") == [("100 kr moms.pdf", False)]
    assert await names(file_name_contains="100%_") == [("100%_moms.pdf", True)]
    assert await names(file_name_contains="MOMS") == [("100 kr moms.pdf", False), ("100%_moms.pdf", True)]
    assert len(await names(limit=0)) == 1

  async def test_marks_a_later_copy_of_the_same_file_even_when_the_reader_made_different_text_of_it(self, session: AsyncSession, tenant: Seeded) -> None:
    second = await receipt(session, tenant, "IMG_4417.jpeg", "2026-08-10T08:00:00Z", "text-b", sha256_hash="bytes-1")
    first = await receipt(session, tenant, "IMG_4417.jpeg", "2026-05-20T13:40:00Z", "text-a", sha256_hash="bytes-1")
    out = await list_records(session, tenant.company_id, type_="receipt")
    assert [(i["record_ref"], i["duplicate_of"]) for i in out["items"]] == [(f"document:{second}", f"document:{first}"), (f"document:{first}", None)]

  async def test_ends_with_no_next_page_when_the_list_is_empty_and_refuses_one_past_the_end(self, session: AsyncSession, tenant: Seeded) -> None:
    await receipt(session, tenant, "kvitto.pdf", READ)
    assert await list_records(session, tenant.company_id, type_="untyped") == {"items": [], "total": 0, "next_offset": None}
    assert await list_records(session, tenant.company_id, offset=1) == {"items": [], "total": 1, "next_offset": None}
    with pytest.raises(Exception, match="list failed: Requested range not satisfiable"):
      await list_records(session, tenant.company_id, offset=2)
    with pytest.raises(Exception, match="list failed: "):
      await list_records(session, tenant.company_id, uploaded_from="igår")


def at(year: int, month: int, n: int) -> datetime:
  return datetime(year, month, 1, tzinfo=UTC) + timedelta(seconds=n)


async def archive(session: AsyncSession, tenant: Seeded, documents: list[tuple[str, datetime, str, str | None]]) -> None:
  """Documents (`id, created_at, file hash, text hash`) inserted at once."""
  ids = {"c": tenant.company_id, "u": tenant.user_id}
  await session.execute(
    text("""
      INSERT INTO document_attachments (id, company_id, user_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash, created_at)
      VALUES (:id, :c, :u, :path, 'fil.pdf', 1, 'application/pdf', :sha, :at)
    """),
    [{"id": i, "path": i, "at": created_at, "sha": sha, **ids} for i, created_at, sha, _ in documents],
  )
  await session.execute(
    text("""
      INSERT INTO document_classifications (company_id, document_id, doc_type, confidence, relevance, decided_by, is_current, content_sha256)
      VALUES (:c, :id, 'receipt', 0.9, 'relevant', 'model', true, :text)
    """),
    [{"id": i, "text": content, "c": tenant.company_id} for i, _, _, content in documents if content],
  )


def uuid(n: int, prefix: str) -> str:
  return f"{prefix}-0000-4000-8000-{n:012d}"


@pytest.mark.asyncio
class TestOriginalsOf:
  @pytest.mark.parametrize("count", [100, 101, LIST_LIMIT_MAX])
  async def test_finds_the_earliest_copy_of_every_document_by_text_and_by_file(self, session: AsyncSession, tenant: Seeded, count: int) -> None:
    """Each document has two later-read copies of its text, from March and April, and a copy of its file, from January for an even
    number (the earliest copy) and from May for an odd one."""
    documents: list[tuple[str, datetime, str, str | None]] = []
    for n in range(1, count + 1):
      documents += [
        (uuid(n, "d0000000"), at(2026, 9, n), f"file-{n}", f"text-{n}"),
        (uuid(n, "d1000000"), at(2026, 3, n), f"other-{n}", f"text-{n}"),
        (uuid(n, "d3000000"), at(2026, 4, n), f"third-{n}", f"text-{n}"),
        (uuid(n, "d2000000"), at(2026, 1, n) if n % 2 == 0 else at(2026, 5, n), f"file-{n}", None),
      ]
    await archive(session, tenant, documents)
    page = [uuid(n, "d0000000") for n in range(1, count + 1)]
    expected = {uuid(n, "d0000000"): uuid(n, "d2000000" if n % 2 == 0 else "d1000000") for n in range(1, count + 1)}
    assert await originals_of(session, tenant.company_id, page) == expected

  async def test_finds_the_earliest_copy_of_a_text_archived_more_times_over_than_one_page_of_rows_holds(self, session: AsyncSession, tenant: Seeded) -> None:
    document, earliest = uuid(1, "d0000000"), uuid(9999, "d1000000")
    copies = [(uuid(n, "d1000000"), at(2026, 3, n), f"copy-{n}", "text") for n in range(1, 1201)]
    await archive(session, tenant, [(document, at(2026, 9, 0), "file", "text"), *copies, (earliest, at(2026, 1, 0), "first", "text")])
    assert await originals_of(session, tenant.company_id, [document, earliest]) == {document: earliest}

  async def test_two_copies_of_one_instant_name_the_lower_id_and_another_company_is_never_an_original(self, session: AsyncSession, tenant: Seeded) -> None:
    low, high, theirs = uuid(1, "d0000000"), uuid(2, "d0000000"), uuid(3, "d0000000")
    await archive(session, await seed_company(session), [(theirs, at(2025, 1, 0), "file", "text")])
    await archive(session, tenant, [(high, at(2026, 9, 0), "file", "text"), (low, at(2026, 9, 0), "file", "text")])
    assert await originals_of(session, tenant.company_id, [high, low]) == {high: low}
    assert len(await rows(session, "SELECT id FROM document_attachments")) == 3

  @pytest.mark.parametrize("table", ["document_classifications", "document_attachments"])
  async def test_fails_when_the_texts_or_the_files_cannot_be_read(self, session: AsyncSession, tenant: Seeded, table: str) -> None:
    await break_table(session, table)
    with pytest.raises(Exception, match=f'duplicates failed: relation "{table}" does not exist'):
      await originals_of(session, tenant.company_id, [uuid(1, "d0000000")])
