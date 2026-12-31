"""Ports of src/app/api/arkiv/documents/__tests__/{route,route-many-documents}.test.ts, documents/[id]/__tests__/route.test.ts and
documents/folders/__tests__/route.test.ts."""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.arkiv import repository
from api.tests.arkiv.conftest import break_table, insert, insert_agreement, insert_extraction, insert_fact, insert_obligation, insert_party, post_entry
from api.tests.documents.conftest import anonymous, insert_classification, insert_doc, insert_page
from api.tests.fixtures.pg import Seeded, insert_transaction, scalar, seed_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def at(day: str) -> str:
  return f"2026-09-{day}T10:00:00Z"


async def listed(client: httpx.AsyncClient, query: str = "") -> list[dict[str, Any]]:
  res = await client.get(f"/arkiv/documents{query}")
  assert res.status_code == 200, res.text
  return res.json()["data"]


class TestList:
  async def test_rejects_a_year_out_of_range(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    assert (await client.get("/arkiv/documents?year=1999")).status_code == 400

  async def test_lists_documents_with_their_counterparty_amount_and_links_an_agreement_row_pointing_at_its_page(
    self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession
  ) -> None:
    loan = await insert_doc(session, brain, created_at=at("15"), file_name="lan.pdf", doc_type="agreement.loan", admission_state="admitted")
    entry = await post_entry(session, brain, 5, date(2026, 9, 14))
    receipt = await insert_doc(
      session, brain, created_at=at("14"), file_name="kvitto.jpg", doc_type="receipt", admission_state="admitted", journal_entry_id=entry
    )
    held = await insert_doc(session, brain, created_at=at("13"), file_name="foto.heic", admission_state="held")
    # Bank responses and XML payloads are archives, never documents to type.
    await insert_doc(session, brain, mime_type="application/json", file_name="psd2.json", admission_state="admitted")
    await insert_doc(session, await seed_company(session), admission_state="admitted")
    payload = {"counterparty_name": {"normalized": "APO AB"}, "total_amount": {"normalized": 673}, "currency": {"normalized": "SEK"}}
    await insert_extraction(session, brain, receipt, "receipt", payload)
    agreement = await insert_agreement(
      session, brain, loan, kind="loan", title="Lån 4711", counterparty_name="Almi Stockholm AB", amount=10417, period="monthly"
    )
    await insert_obligation(session, brain, agreement, "2026-10-01", "expected")
    await insert_obligation(session, brain, agreement, "2026-08-01", "missed")

    rows = await listed(client)
    assert [r["document_id"] for r in rows] == [str(loan), str(receipt), str(held)]
    assert {k: rows[0][k] for k in ("title", "counterparty", "amount", "currency", "period", "href", "linked")} == {
      "title": "Lån 4711",
      "counterparty": "Almi Stockholm AB",
      "amount": 10417,
      "currency": "SEK",
      "period": "monthly",
      "href": f"/arkiv/avtal/{agreement}",
      "linked": {
        "journal_entry_id": None,
        "voucher": None,
        "agreement_id": str(agreement),
        "expected": 1,
        "held": False,
        "unclassified": False,
        "reading": False,
      },
    }
    assert (rows[1]["counterparty"], rows[1]["amount"], rows[1]["href"]) == ("APO AB", 673, f"/arkiv/dokument/{receipt}")
    assert (rows[1]["linked"]["journal_entry_id"], rows[1]["linked"]["voucher"]) == (str(entry), "A5")
    assert (rows[2]["linked"]["held"], rows[2]["amount"], rows[2]["currency"]) == (True, None, None)

  async def test_outside_the_brain_the_row_is_the_file_its_type_and_its_verifikat(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    loan = await insert_doc(session, tenant, created_at=at("15"), file_name="Almilånedokument.pdf", doc_type="agreement.loan", admission_state="admitted")
    await insert_agreement(session, tenant, loan, counterparty_name="Almi", amount=1)
    receipt = await insert_doc(
      session,
      tenant,
      created_at=at("14"),
      file_name="kvitto.jpg",
      doc_type="receipt",
      admission_state="admitted",
      journal_entry_id=await post_entry(session, tenant, 5),
      extracted_data={"supplier": {"name": "Systembolaget"}, "invoice": {"invoiceDate": "2026-09-11", "currency": "SEK"}, "totals": {"total": 2388.8}},
    )
    # Minutes the inbox once read as an invoice: the counterparty carries over, the "total" (a prominent figure) does not.
    minutes = await insert_doc(
      session,
      tenant,
      created_at=at("13"),
      file_name="Stamma.pdf",
      doc_type="minutes.agm",
      admission_state="admitted",
      extracted_data={"supplier": {"name": "Arcim Technology AB"}, "invoice": {"invoiceDate": "2026-06-01", "currency": "SEK"}, "totals": {"total": 20.83}},
    )
    rows = {r["document_id"]: r for r in await listed(client)}
    # The receipt is sorted by the date the inbox read on it.
    assert list(rows) == [str(loan), str(minutes), str(receipt)]
    # An agreement with no reading is titled by its type: the file name stays in the row's title attribute.
    row = rows[str(loan)]
    assert (row["title"], row["file_name"], row["counterparty"], row["amount"]) == ("Låneavtal", "Almilånedokument.pdf", None, None)
    assert (row["href"], row["linked"]["agreement_id"]) == (f"/arkiv/dokument/{loan}", None)
    row = rows[str(receipt)]
    assert (row["title"], row["counterparty"], row["amount"], row["currency"]) == ("Kvitto Systembolaget", "Systembolaget", 2388.8, "SEK")
    assert (row["document_date"], row["linked"]["voucher"]) == ("2026-09-11", "A5")
    row = rows[str(minutes)]
    assert (row["title"], row["counterparty"], row["amount"], row["currency"]) == ("Bolagsstämma", "Arcim Technology AB", None, None)

  async def test_gives_each_row_the_stored_type_and_size_null_when_the_record_has_none(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    await insert_doc(session, tenant, created_at=at("15"), file_size_bytes=48213, admission_state="admitted")
    await insert_doc(session, tenant, created_at=at("14"), mime_type=None, file_size_bytes=None, admission_state="admitted")
    assert [(r["mime_type"], r["file_size_bytes"]) for r in await listed(client)] == [("application/pdf", 48213), (None, None)]

  async def test_asks_a_person_only_about_what_the_model_read_and_could_not_name(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    await insert_doc(session, tenant, created_at=at("15"), file_name="scan.pdf", admission_state="admitted")
    await insert_doc(session, tenant, created_at=at("14"), file_name="okänd.pdf", doc_type="other", admission_state="admitted")
    # Booked: the verifikat already says what it is, so nobody is asked.
    entry = await post_entry(session, tenant, 9, date(2026, 9, 13))
    await insert_doc(session, tenant, created_at=at("13"), file_name="kvitto.pdf", doc_type="other", admission_state="admitted", journal_entry_id=entry)
    asked = [(r["file_name"], r["linked"]["unclassified"], r["linked"]["reading"], r["linked"]["voucher"]) for r in await listed(client)]
    assert asked == [("scan.pdf", False, True, None), ("okänd.pdf", True, False, None), ("kvitto.pdf", False, False, "A9")]

  async def test_dates_a_booked_document_by_its_verifikat_not_by_the_upload_day(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    entry = await post_entry(session, tenant, 17, date(2026, 3, 15))
    booked = await insert_doc(session, tenant, created_at="2027-05-20T10:00:00Z", file_name="kvitto.pdf", admission_state="admitted", journal_entry_id=entry)
    await insert_classification(session, tenant, booked, doc_type="receipt")
    await insert_doc(session, tenant, created_at="2027-05-21T10:00:00Z", doc_type="other", admission_state="admitted")
    [row] = await listed(client, "?year=2026")
    assert (row["document_id"], row["doc_type"], row["document_date"], row["linked"]["voucher"]) == (str(booked), "receipt", "2026-03-15", "A17")

  async def test_searches_page_text_and_file_names_and_answers_empty_when_nothing_matches(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    by_page = await insert_doc(session, tenant, created_at=at("15"), file_name="IMG_1.jpg", admission_state="admitted")
    await insert_page(session, tenant, by_page, 1, "Månadens hyra betalas i förskott")
    by_name = await insert_doc(session, tenant, created_at=at("14"), file_name="Hyra-q3.pdf", admission_state="admitted")
    await insert_doc(session, tenant, file_name="telia.pdf", admission_state="admitted")
    assert [r["document_id"] for r in await listed(client, "?q=hyra")] == [str(by_page), str(by_name)]
    res = await client.get("/arkiv/documents?q=saknas")
    assert (res.status_code, res.json()) == (200, {"data": []})

  @pytest.mark.parametrize("table", ["document_attachments", "journal_entries", "document_extractions", "agreements"])
  async def test_answers_500_without_internals_when_a_read_fails(self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession, table: str) -> None:
    await insert_doc(session, brain, admission_state="admitted", journal_entry_id=await post_entry(session, brain, 1))
    await break_table(session, table)
    res = await client.get("/arkiv/documents")
    assert res.status_code == 500
    assert table not in res.text


class TestFolderPage:
  async def test_rejects_an_unknown_folder(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    res = await client.get("/arkiv/documents?folder=attic")
    assert (res.status_code, res.json()) == (400, {"error": "Okänd mapp."})

  async def test_pages_one_folder_over_the_whole_archive_in_the_database_order_with_where_the_next_page_starts(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    ids = []
    for day in ("20", "19", "18", "17"):
      ids.append(await insert_doc(session, tenant, created_at=f"2025-09-{day}T10:00:00Z", doc_type="receipt", admission_state="admitted"))
    await insert_doc(session, tenant, created_at=at("20"), doc_type="receipt", admission_state="admitted")
    await insert_doc(session, tenant, created_at="2025-09-21T10:00:00Z", doc_type="supplier_invoice", admission_state="admitted")
    body = (await client.get("/arkiv/documents?folder=receipts&limit=2&offset=1&year=2025")).json()
    assert ([r["document_id"] for r in body["data"]], body["next_offset"]) == ([str(ids[1]), str(ids[2])], 3)
    body = (await client.get("/arkiv/documents?folder=receipts&limit=2&offset=3&year=2025")).json()
    assert ([r["document_id"] for r in body["data"]], body["next_offset"]) == ([str(ids[3])], None)

  async def test_keeps_the_order_of_the_document_dates_not_of_the_uploads(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    january, june = await post_entry(session, tenant, 1, date(2026, 1, 10)), await post_entry(session, tenant, 2, date(2026, 6, 1))
    receipt = {"doc_type": "receipt", "admission_state": "admitted"}
    uploaded_last = await insert_doc(session, tenant, created_at=at("20"), journal_entry_id=january, **receipt)
    uploaded_first = await insert_doc(session, tenant, created_at=at("10"), journal_entry_id=june, **receipt)
    assert [r["document_id"] for r in await listed(client, "?folder=receipts")] == [str(uploaded_first), str(uploaded_last)]

  async def test_pages_the_other_folder_as_every_type_no_folder_names(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    asked: list[Any] = []
    real = repository.arkiv_document_page

    async def spy(_session: Any, _company: Any, mode: str, types: list[str], *rest: Any) -> Any:
      asked.append((mode, types))
      return await real(_session, _company, mode, types, *rest)

    monkeypatch.setattr(repository, "arkiv_document_page", spy)
    other = await insert_doc(session, tenant, doc_type="other", admission_state="admitted")
    await insert_doc(session, tenant, doc_type="receipt", admission_state="admitted")
    body = (await client.get("/arkiv/documents?folder=other")).json()
    assert ([r["document_id"] for r in body["data"]], body["next_offset"]) == ([str(other)], None)
    [(mode, types)] = asked
    assert mode == "not_in"
    assert {"receipt", "agreement.loan", "supplier_invoice"} <= set(types)
    assert "other" not in types

  async def test_answers_an_empty_folder_page_without_reading_documents(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.delattr(repository, "archive_documents")
    assert (await client.get("/arkiv/documents?folder=untyped")).json() == {"data": [], "next_offset": None}


async def fill(session: AsyncSession, tenant: Seeded, count: int, *, first: int = 1, name: str = "kvitto", booked: bool = False) -> list[UUID]:
  """`count` admitted receipts, a minute apart, the last the newest; booked ones carry no type and a verifikat each."""
  start = datetime(2026, 10, 1, 8, tzinfo=UTC)
  rows = [
    {
      "id": uuid4(),
      "c": tenant.company_id,
      "u": tenant.user_id,
      "name": f"{name}-{n}.pdf",
      "sha": f"{n:064x}",
      "at": start + timedelta(minutes=n),
      "type": None if booked else "receipt",
      "entry": await post_entry(session, tenant, n) if booked else None,
    }
    for n in range(first, first + count)
  ]
  await session.execute(
    text("""
      INSERT INTO document_attachments
        (id, company_id, user_id, storage_path, file_name, mime_type, file_size_bytes, sha256_hash, created_at, doc_type, admission_state, journal_entry_id)
      VALUES (:id, :c, :u, :name, :name, 'application/pdf', 1000, :sha, :at, :type, 'admitted', :entry)
    """),
    rows,
  )
  return [r["id"] for r in rows]


class TestManyDocuments:
  @pytest.mark.parametrize(("by_page", "by_name"), [(100, 100), (100, 0), (100, 1)])
  async def test_answers_a_pickers_search_the_newest_100_first(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, by_page: int, by_name: int
  ) -> None:
    ids = await fill(session, tenant, by_page)
    await session.execute(
      text("INSERT INTO document_pages (company_id, document_id, page_no, text, reader, has_text_layer) VALUES (:c, :d, 1, 'En faktura', 'pdf_text', true)"),
      [{"c": tenant.company_id, "d": d} for d in ids],
    )
    if by_name:
      ids += await fill(session, tenant, by_name, first=by_page + 1, name="faktura")
    rows = await listed(client, "?q=faktura&limit=100")
    assert [r["document_id"] for r in rows] == [str(d) for d in ids[::-1][:100]]

  async def test_answers_a_page_of_500_documents_with_their_types_verifikat_and_agreements(
    self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession
  ) -> None:
    ids = await fill(session, brain, 100, booked=True)
    for document_id in ids:
      await insert_classification(session, brain, document_id, doc_type="receipt")
    loose = await fill(session, brain, 400, first=101)
    agreement = await insert_agreement(session, brain, ids[0], amount=12000, period="monthly")
    for month in range(1, 13):
      await insert_obligation(session, brain, agreement, f"2027-{month:02}-01", "expected")
    rows = {r["document_id"]: r for r in await listed(client, "?limit=500")}
    assert set(rows) == {str(d) for d in ids + loose}
    assert {r["doc_type"] for r in rows.values()} == {"receipt"}
    assert [rows[str(d)]["linked"]["voucher"] for d in ids] == [f"A{n}" for n in range(1, 101)]
    assert rows[str(ids[0])]["linked"]["expected"] == 12

  async def test_answers_a_folder_page_of_200_in_the_order_the_database_gave_it(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    ids = [str(d) for d in (await fill(session, tenant, 201))[::-1]]
    body = (await client.get("/arkiv/documents?folder=receipts&limit=199")).json()
    assert ([r["document_id"] for r in body["data"]], body["next_offset"]) == (ids[:199], 199)
    # At the maximum there is never a next page: arkiv_document_page clamps the one-more-than-asked to 200 (as in Accounted).
    body = (await client.get("/arkiv/documents?folder=receipts&limit=500")).json()
    assert ([r["document_id"] for r in body["data"]], body["next_offset"]) == (ids[:200], None)


class TestFolders:
  async def test_answers_401_without_a_session(self, app: FastAPI, tenant: Seeded) -> None:
    assert (await anonymous(app, "GET", "/arkiv/documents/folders")).status_code == 401

  async def test_rejects_an_out_of_range_year(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    assert (await client.get("/arkiv/documents/folders?year=1999")).status_code == 400

  async def test_counts_every_folder_over_the_whole_archive_in_the_year(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    counts = {"receipt": 4, "credit_note": 1, "supplier_invoice": 3, "agreement.loan": 2, "agreement.rental": 1, None: 2, "other": 1}
    for doc_type, count in counts.items():
      for _ in range(count):
        await insert_doc(session, tenant, doc_type=doc_type, admission_state="admitted", created_at="2025-03-01T10:00:00Z")
    await insert_doc(session, tenant, doc_type="receipt", admission_state="admitted", created_at=at("01"))
    data = (await client.get("/arkiv/documents/folders?year=2025")).json()["data"]
    assert data["total"] == 14
    assert [(f["key"], f["count"]) for f in data["folders"]] == [("agreements", 3), ("receipts", 4), ("supplier_invoices", 4), ("other", 1), ("untyped", 2)]
    assert data["folders"][2]["types"] == [{"doc_type": "supplier_invoice", "count": 3}, {"doc_type": "credit_note", "count": 1}]

  async def test_tells_a_booked_document_with_no_type_apart_from_a_loose_one(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    for n in range(1, 4):
      await insert_doc(session, tenant, admission_state="admitted", journal_entry_id=await post_entry(session, tenant, n))
    await insert_doc(session, tenant, admission_state="admitted")
    await insert_doc(session, tenant, doc_type="receipt", admission_state="admitted", journal_entry_id=await post_entry(session, tenant, 4))
    data = (await client.get("/arkiv/documents/folders")).json()["data"]
    assert (data["total"], [(f["key"], f["count"]) for f in data["folders"]]) == (5, [("receipts", 1), ("booked", 3), ("untyped", 1)])


class TestDocument:
  async def test_is_404_for_a_document_that_is_not_the_companys(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    foreign = await insert_doc(session, await seed_company(session))
    res = await client.get(f"/arkiv/documents/{foreign}")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "NOT_FOUND")

  async def test_answers_a_failed_document_read_in_the_canonical_envelope(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    doc = await insert_doc(session, tenant)
    await session.execute(text("ALTER TABLE document_attachments RENAME COLUMN page_count TO page_count_gone"))
    res = await client.get(f"/arkiv/documents/{doc}")
    assert res.status_code == 500
    error = res.json()["error"]
    assert isinstance(error["code"], str) and isinstance(error["message"], str)
    assert error["requestId"].startswith("req_")

  async def test_returns_the_record_with_fields_facts_links_and_the_verifikat(self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession) -> None:
    entry = await post_entry(session, brain, 7)
    doc = await insert_doc(
      session,
      brain,
      file_name="Registreringsbevis.pdf",
      page_count=3,
      doc_type="registration.bolagsverket",
      admission_state="admitted",
      journal_entry_id=entry,
      extracted_data={"lineItems": [{"description": "Avgift", "quantity": 1, "unitPrice": 250, "lineTotal": 250, "vatRate": 0}, {"lineTotal": 5}]},
    )
    summary = "Registreringsbevis för Arcim Technology AB."
    await insert_classification(session, brain, doc, doc_type="registration.bolagsverket", confidence=0.98, summary=summary)
    field = {"value": "559538-6219", "normalized": "5595386219", "page": 2, "quote": "Organisationsnummer 559538-6219", "confidence": 1}
    extraction = await insert_extraction(session, brain, doc, "registration.bolagsverket", {"org_number": field}, review_fields=["org_number"])
    fact = await insert_fact(session, brain, "org_number", "5595386219", sys_from="2026-09-15T00:00:00Z", source_document_id=doc)
    await insert_fact(session, brain, "org_number", "fel", source_document_id=doc, rank="deprecated", deprecation_reason="fel")
    party = await insert_party(session, brain, "Bolagsverket")
    link = await insert(
      session, "document_links", company_id=brain.company_id, document_id=doc, target_kind="party", party_id=party, basis="proven", method="org_number"
    )
    res = await client.get(f"/arkiv/documents/{doc}")
    assert res.status_code == 200
    view = res.json()["data"]
    assert (view["file_name"], view["journal_entry"], view["deletable"]) == ("Registreringsbevis.pdf", {"id": str(entry), "voucher": "A7"}, False)
    assert (view["classification"]["summary"], view["agreement"]) == (summary, None)
    assert view["record"] == {
      "extraction_id": str(extraction),
      "schema_type": "registration.bolagsverket",
      "pass": "consensus",
      "review_fields": ["org_number"],
      "fields": [
        {
          "field": "org_number",
          "label": "org_number",
          "value": "5595386219",
          "page": 2,
          "quote": "Organisationsnummer 559538-6219",
          "confidence": 1,
          "under_review": True,
        }
      ],
    }
    [shown] = view["facts"]
    assert shown.pop("sys_from").startswith("2026-09-15")
    assert shown == {
      "fact_id": str(fact),
      "predicate": "org_number",
      "label": "Organisationsnummer",
      "value_text": "5595386219",
      "valid_from": None,
      "source_kind": "extraction",
      "superseded_by": False,
    }
    assert view["links"] == [
      {
        "link_id": str(link),
        "target_kind": "party",
        "target_id": str(party),
        "basis": "proven",
        "method": "org_number",
        "label": "Bolagsverket",
        "href": f"/parties?party={party}",
      }
    ]
    assert view["line_items"] == [
      {"description": "Avgift", "quantity": 1, "unit_price": 250, "line_total": 250, "vat_rate": 0},
      {"description": "", "quantity": None, "unit_price": None, "line_total": 5, "vat_rate": None},
    ]

  async def test_outside_the_brain_the_record_is_the_document_what_it_is_and_its_verifikat(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    entry = await post_entry(session, tenant, 7)
    # A document of a booked entry keeps its type on the classification (a locked period).
    doc = await insert_doc(session, tenant, file_name="Bevis.pdf", admission_state="admitted", journal_entry_id=entry, pages_read_at=at("15"))
    await insert_classification(session, tenant, doc, doc_type="registration.bolagsverket", summary="Registreringsbevis.")
    await insert_extraction(session, tenant, doc, "registration.bolagsverket", {"org_number": {"value": "1"}})
    await insert_fact(session, tenant, "org_number", "1", source_document_id=doc)
    await insert_agreement(session, tenant, doc)
    view = (await client.get(f"/arkiv/documents/{doc}")).json()["data"]
    assert (view["title"], view["doc_type"], view["read"]["state"]) == ("Registreringsbevis", "registration.bolagsverket", "read")
    assert (view["journal_entry"], view["classification"]["summary"]) == ({"id": str(entry), "voucher": "A7"}, "Registreringsbevis.")
    assert (view["record"], view["facts"], view["links"], view["agreement"], view["line_items"]) == (None, [], [], None, [])

  @pytest.mark.parametrize(
    ("columns", "pages", "state"),
    [
      ({}, 0, "unread"),
      ({}, 1, "read"),
      ({"pages_read_at": at("15")}, 0, "read"),
      ({"pages_read_at": at("15"), "read_error": "partial: 3 of 5"}, 0, "partial"),
      ({"pages_read_at": at("15"), "read_error": "encrypted"}, 0, "skipped"),
    ],
  )
  async def test_says_how_far_the_reading_got(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, columns: dict[str, Any], pages: int, state: str
  ) -> None:
    doc = await insert_doc(session, tenant, **columns)
    if pages:
      await insert_page(session, tenant, doc, 1, "text")
    assert (await client.get(f"/arkiv/documents/{doc}")).json()["data"]["read"]["state"] == state


class TestDeletable:
  """The record offers a delete only where DELETE /documents/{id} would take it."""

  async def _offered(self, client: httpx.AsyncClient, doc: UUID) -> bool:
    res = await client.get(f"/arkiv/documents/{doc}")
    assert res.status_code == 200, res.text
    return res.json()["data"]["deletable"]

  async def test_says_an_unlinked_document_is_deletable(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    assert await self._offered(client, await insert_doc(session, tenant, doc_type="receipt"))

  async def test_says_a_document_linked_only_at_a_verifikat_line_is_not_deletable(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    entry = await post_entry(session, tenant, 1)
    line = await scalar(session, "SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e LIMIT 1", e=entry)
    assert not await self._offered(client, await insert_doc(session, tenant, journal_entry_line_id=line))

  async def test_does_not_offer_the_delete_for_the_underlag_of_a_supplier_invoice(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    doc = await insert_doc(session, tenant)
    await insert_supplier_invoice(session, tenant, doc)
    assert not await self._offered(client, doc)

  async def test_does_not_offer_the_delete_for_the_underlag_of_an_utlagg(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    doc = await insert_doc(session, tenant)
    claim = {"claimant_name": "Anna", "description": "Lunch", "expense_date": date(2026, 6, 1), "amount_sek": 100, "expense_account": "5810"}
    await insert(session, "expense_claims", company_id=tenant.company_id, user_id=tenant.user_id, document_id=doc, **claim)
    assert not await self._offered(client, doc)

  async def test_does_not_offer_the_delete_for_the_received_peppol_xml_of_a_booked_e_invoice(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    doc = await insert_doc(session, tenant, file_name="peppol-faktura-1.xml", mime_type="application/xml")
    await insert_inbox_item(
      session, tenant, channel_context={"peppol_xml_document_id": str(doc)}, created_journal_entry_id=await post_entry(session, tenant, 1)
    )
    assert not await self._offered(client, doc)

  async def test_offers_the_delete_for_a_document_whose_inbox_item_was_never_booked(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    doc = await insert_doc(session, tenant)
    await insert_inbox_item(session, tenant, document_id=doc)
    assert await self._offered(client, doc)

  async def test_does_not_offer_the_delete_for_the_file_of_an_inbox_item_turned_into_a_supplier_invoice(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    doc = await insert_doc(session, tenant)
    invoice = await insert_supplier_invoice(session, tenant, None)
    await insert_inbox_item(session, tenant, document_id=doc, created_supplier_invoice_id=invoice)
    assert not await self._offered(client, doc)

  async def test_does_not_offer_the_delete_for_the_underlag_of_a_bank_transaction(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    doc = await insert_doc(session, tenant)
    transaction = await insert_transaction(session, tenant.company_id, tenant.user_id)
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": doc, "t": transaction})
    assert not await self._offered(client, doc)

  async def test_is_500_in_the_canonical_envelope_when_a_pin_lookup_fails(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    doc = await insert_doc(session, tenant)
    await session.execute(text("ALTER TABLE expense_claims RENAME COLUMN document_id TO document_id_gone"))
    res = await client.get(f"/arkiv/documents/{doc}")
    assert res.status_code == 500
    error = res.json()["error"]
    assert isinstance(error["message"], str) and isinstance(error["message_en"], str)
    assert res.headers["X-Request-Id"] == error["requestId"]

  async def test_reads_no_pins_for_a_document_linked_to_a_verifikat(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    doc = await insert_doc(session, tenant, journal_entry_id=await post_entry(session, tenant, 7))
    await break_table(session, "expense_claims")
    assert not await self._offered(client, doc)


async def insert_supplier_invoice(session: AsyncSession, tenant: Seeded, document_id: UUID | None) -> UUID:
  owner = {"company_id": tenant.company_id, "user_id": tenant.user_id}
  supplier = await insert(session, "suppliers", **owner, name="Lev AB")
  return await insert(
    session,
    "supplier_invoices",
    **owner,
    supplier_id=supplier,
    arrival_number=1,
    supplier_invoice_number="F-1",
    invoice_date=date(2026, 6, 1),
    due_date="2026-06-30",
    document_id=document_id,
  )


async def insert_inbox_item(session: AsyncSession, tenant: Seeded, **columns: Any) -> UUID:
  base = {"company_id": tenant.company_id, "user_id": tenant.user_id, "status": "received", "source": "upload"}
  return await insert(session, "invoice_inbox_items", **base, **columns)
