"""Port of tests/pg/arkiv-folder-pages.pg.test.ts, against the Python ports of arkiv_document_type_counts and arkiv_document_page
(api.documents.archive_folders).

The Dokument tree counts and pages its folders over the whole archive, with the list's filters (no structured archives, admitted
or held) and its date (the date the inbox read off a receipt or invoice, the upload day otherwise). A booked document with no type
is a verifikat's underlag, apart from a loose one that awaits its type, and a type set on a document in a closed period counts
under that type although the period lock keeps it off the row. A booked document is dated by its verifikat, not by the upload day.
That date is read by key, or, for a large archive, from the company's own entries in one range scan; never from a scan of every
company's journal entries.

Accounted's functions ran under the caller's RLS. Here the statements take the company they are called for, which the routes read
from RequestContext, so "shows a stranger nothing" is a user of another company asking for their own.
"""

import re
from collections.abc import Awaitable
from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.documents.archive_folders import arkiv_document_page, arkiv_document_type_counts
from api.tests.documents.conftest import insert_classification, insert_doc, rows
from api.tests.fixtures.nested_plans import PlanNode, statement_plans
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Ids = dict[str, UUID]


async def upload(session: AsyncSession, s: Seeded, doc_type: str | None, created_at: str, *, invoice_date: str | None = None, **columns: Any) -> UUID:
  row = {"mime_type": "application/pdf", "admission_state": "admitted", **columns}
  if invoice_date is not None:
    row["extracted_data"] = {"invoice": {"invoiceDate": invoice_date}}
  return await insert_doc(session, s, doc_type=doc_type, created_at=created_at, **row)


async def year_entry(session: AsyncSession, s: Seeded, entry_date: date, *, fiscal_period_id: UUID | None = None) -> UUID:
  """A posted verifikat on the date, in a period of its own unless one is given."""
  year = entry_date.year
  period = fiscal_period_id or await insert_fiscal_period(
    session, s.user_id, s.company_id, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year)
  )
  return await insert_posted_journal_entry(session, s, voucher_number=1, entry_date=entry_date, fiscal_period_id=period)


@pytest.fixture
def s(tenant: Seeded) -> Seeded:
  return tenant


@pytest_asyncio.fixture
async def ids(session: AsyncSession, s: Seeded) -> Ids:
  return {
    # A receipt uploaded in 2026 but dated 2025: it counts in 2025.
    "receipt2025": await upload(session, s, "receipt", "2026-02-01T10:00:00Z", invoice_date="2025-12-30"),
    "receipt2026": await upload(session, s, "receipt", "2026-03-01T10:00:00Z", invoice_date="2026-02-28"),
    "loan": await upload(session, s, "agreement.loan", "2026-01-15T10:00:00Z", invoice_date="2024-01-01"),
    "untyped": await upload(session, s, None, "2026-04-01T10:00:00Z"),
    "odd_type": await upload(session, s, "something_new", "2026-05-01T10:00:00Z"),
    "held": await upload(session, s, "receipt", "2026-06-01T10:00:00Z", admission_state="held"),
    "bank_json": await upload(session, s, None, "2026-07-01T10:00:00Z", mime_type="application/json"),
  }


async def counts(session: AsyncSession, s: Seeded, year: int | None) -> dict[str, int]:
  """Keyed as the tree folds it: a type whether booked or not, the untyped by whether a verifikat holds them."""
  out: dict[str, int] = {}
  for r in await arkiv_document_type_counts(session, s.company_id, year):
    key = r["doc_type"] or ("booked" if r["booked"] else "untyped")
    out[key] = out.get(key, 0) + r["n"]
  return out


async def page(session: AsyncSession, s: Seeded, mode: str, types: list[str] | None, year: int | None, offset: int = 0, limit: int = 25) -> list[UUID]:
  return [r["id"] for r in await arkiv_document_page(session, s.company_id, mode, types, year, offset, limit)]


async def days(session: AsyncSession, s: Seeded, mode: str, types: list[str] | None, year: int | None = None) -> list[str]:
  return [r["doc_day"] for r in await arkiv_document_page(session, s.company_id, mode, types, year)]


def entry_scans_across_companies(node: PlanNode, company_id: UUID, in_sub_plan: bool = False) -> list[str]:
  """Scans of journal_entries that could read another company's rows: outside a SubPlan (a lookup by key per document) the scan
  must be held to the one company the statement was run for."""
  lookup = in_sub_plan or node.get("Parent Relationship") == "SubPlan"
  conditions = f"{node.get('Index Cond', '')} {node.get('Recheck Cond', '')} {node.get('Filter', '')}"
  own_company_only = re.search(rf"company_id = (\(?\$\d+|'{company_id}')", conditions) is not None
  own = [f"{node['Node Type']} on journal_entries"] if node.get("Relation Name") == "journal_entries" and not lookup and not own_company_only else []
  return own + [scan for child in node.get("Plans", []) for scan in entry_scans_across_companies(child, company_id, lookup)]


class TestArkivDocumentTypeCountsAndArkivDocumentPage:
  async def test_counts_every_type_over_the_whole_archive_held_included_structured_archives_left_out(self, session: AsyncSession, s: Seeded, ids: Ids) -> None:
    assert await counts(session, s, None) == {"receipt": 3, "agreement.loan": 1, "untyped": 1, "something_new": 1}

  async def test_counts_a_year_by_the_date_on_the_document_the_upload_day_when_it_has_none(self, session: AsyncSession, s: Seeded, ids: Ids) -> None:
    assert await counts(session, s, 2025) == {"receipt": 1}
    # The loan agreement's invoice date is ignored: only receipts and invoices take the inbox's date.
    assert await counts(session, s, 2026) == {"receipt": 2, "agreement.loan": 1, "untyped": 1, "something_new": 1}

  async def test_pages_a_folder_newest_date_first_and_the_other_folder_holds_any_type_no_folder_names(self, session: AsyncSession, s: Seeded, ids: Ids) -> None:
    assert await page(session, s, "in", ["receipt"], None) == [ids["held"], ids["receipt2026"], ids["receipt2025"]]
    assert await days(session, s, "in", ["receipt"]) == ["2026-06-01", "2026-02-28", "2025-12-30"]
    assert await page(session, s, "in", ["receipt"], None, 1, 1) == [ids["receipt2026"]]
    assert await page(session, s, "not_in", ["receipt", "agreement.loan"], None) == [ids["odd_type"]]
    assert await page(session, s, "untyped", None, None) == [ids["untyped"]]
    assert await page(session, s, "in", ["receipt"], 2025) == [ids["receipt2025"]]

  async def test_tells_a_booked_document_with_no_type_apart_from_a_loose_one_and_counts_a_type_the_period_lock_kept_off_the_row(
    self, session: AsyncSession, s: Seeded, ids: Ids
  ) -> None:
    open_entry = await year_entry(session, s, date(2026, 6, 1), fiscal_period_id=s.fiscal_period_id)
    booked = await upload(session, s, None, "2026-06-02T10:00:00Z", journal_entry_id=open_entry)
    # A document linked while its period was open, then the period closed: the row refuses the type, the classification carries it.
    old_entry = await year_entry(session, s, date(2025, 6, 1))
    locked = await upload(session, s, None, "2025-06-02T10:00:00Z", journal_entry_id=old_entry)
    await session.execute(
      text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE company_id = :c AND period_start = '2025-01-01'"), {"c": s.company_id}
    )
    async with refused(session, "locked/closed fiscal period"):
      await session.execute(text("UPDATE document_attachments SET doc_type = 'receipt' WHERE id = :d"), {"d": locked})
    await insert_classification(session, s, locked, doc_type="receipt", confidence=1, relevance_reason="", decided_by="human")

    # Uploaded in 2026 as the underlag for a 2024 verifikat: it belongs to 2024, not to the upload year.
    entry_2024 = await year_entry(session, s, date(2024, 3, 15))
    booked_2024 = await upload(session, s, None, "2026-05-20T10:00:00Z", journal_entry_id=entry_2024)

    assert await counts(session, s, None) == {"receipt": 4, "agreement.loan": 1, "untyped": 1, "something_new": 1, "booked": 2}
    assert await counts(session, s, 2024) == {"booked": 1}
    assert await page(session, s, "booked", None, None) == [booked, booked_2024]
    assert await days(session, s, "booked", None) == ["2026-06-01", "2024-03-15"]
    assert await page(session, s, "untyped", None, None) == [ids["untyped"]]
    assert await page(session, s, "in", ["receipt"], 2025) == [ids["receipt2025"], locked]

  async def test_shows_a_stranger_nothing_of_another_company(self, session: AsyncSession, client: httpx.AsyncClient, s: Seeded) -> None:
    other = await seed_company(session)
    await upload(session, other, "receipt", "2026-06-01T10:00:00Z")
    assert await page(session, other, "in", ["receipt"], None) != []
    assert await page(session, s, "in", ["receipt"], None) == []
    assert await counts(session, s, None) == {}
    folders = await client.get("/arkiv/documents/folders")
    assert folders.status_code == 200
    assert [f["count"] for f in folders.json()["data"]["folders"] if f["count"]] == []

  async def test_dates_a_document_that_names_a_verifikat_line_by_that_verifikat(self, session: AsyncSession, s: Seeded, ids: Ids) -> None:
    entry = await year_entry(session, s, date(2023, 9, 14))
    line = await scalar(session, "SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e LIMIT 1", e=entry)
    line_linked = await upload(session, s, None, "2026-08-01T10:00:00Z", journal_entry_line_id=line)
    assert await counts(session, s, 2023) == {"booked": 1}
    assert await arkiv_document_page(session, s.company_id, "booked", None, 2023) == [{"id": line_linked, "doc_day": "2023-09-14"}]

  async def test_finds_the_verifikat_by_key_or_inside_the_company_never_by_a_join_over_every_companys_journal_entries(
    self, session: AsyncSession, s: Seeded, ids: Ids
  ) -> None:
    """The functions ran on a generic plan; a plain join there hash-joined a scan of the whole journal_entries table (13 s at 2.27
    million rows). A lookup by key is a SubPlan per document; the range scan for a large archive carries the company."""

    async def generic(call: Awaitable[Any]) -> None:
      await session.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
      await call

    for call in (
      lambda: generic(arkiv_document_type_counts(session, s.company_id, 2024)),
      lambda: generic(arkiv_document_page(session, s.company_id, "booked", None)),
    ):
      own = [p for p in await statement_plans(session, call) if "FROM document_attachments" in p["query"]]
      assert len(own) == 1
      assert "journal_entries" in str(own[0]["plan"])
      assert entry_scans_across_companies(own[0]["plan"], s.company_id) == []

  async def test_dates_a_large_archive_from_one_read_of_the_companys_entries_with_the_same_answer_as_the_lookup_by_key(
    self, session: AsyncSession, s: Seeded
  ) -> None:
    """From 2 000 booked documents the verifikat dates come from one range scan of the company's entries instead of a probe per
    document."""
    entries = [
      await year_entry(session, s, date(2024, 3, 15)),
      await year_entry(session, s, date(2025, 7, 1)),
      await year_entry(session, s, date(2026, 2, 10), fiscal_period_id=s.fiscal_period_id),
    ]
    await session.execute(
      text("""
        INSERT INTO document_attachments
          (id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source, doc_type, admission_state,
           created_at, journal_entry_id)
        SELECT gen_random_uuid(), :u, :c, 'f.pdf', 'application/pdf', 1024, 'documents/' || CAST(:c AS uuid) || '/' || g || '.pdf',
               md5(CAST(g AS text)) || md5(CAST(g + 1 AS text)), 'file_upload', NULL, 'admitted',
               CAST('2026-08-01T00:00:00Z' AS timestamptz) + make_interval(secs => g), (CAST(:entries AS uuid[]))[1 + g % 3]
        FROM generate_series(1, 2001) g
      """),
      {"u": s.user_id, "c": s.company_id, "entries": entries},
    )
    assert await arkiv_document_type_counts(session, s.company_id) == [{"doc_type": None, "booked": True, "n": 2001}]
    assert [r["n"] for r in await arkiv_document_type_counts(session, s.company_id, 2024)] == [667]

    # Every document's day is its verifikat's.
    dated = {
      r["id"]: r["doc_day"] for offset in range(0, 2001, 200) for r in await arkiv_document_page(session, s.company_id, "booked", None, None, offset, 200)
    }
    entry_days = await rows(
      session,
      """
        SELECT d.id, to_char(e.entry_date, 'YYYY-MM-DD') AS day FROM document_attachments d JOIN journal_entries e ON e.id = d.journal_entry_id
        WHERE d.company_id = :c
      """,
      c=s.company_id,
    )
    assert len(entry_days) == 2001
    assert dated == {r["id"]: r["day"] for r in entry_days}

    assert (await days(session, s, "booked", None))[:2] == ["2026-02-10", "2026-02-10"]
    # 667 documents belong to 2024: the page from offset 666 holds the last one only.
    last = await arkiv_document_page(session, s.company_id, "booked", None, 2024, 666, 5)
    assert [r["doc_day"] for r in last] == ["2024-03-15"]
