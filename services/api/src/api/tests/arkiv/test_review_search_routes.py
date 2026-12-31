"""Ports of src/app/api/arkiv/{review,search}/__tests__/route.test.ts."""

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from api.agent.service import review_since
from api.arkiv import search
from api.settings import settings
from api.tests.arkiv.conftest import insert_agreement, insert_extraction, insert_fact, post_entry
from api.tests.documents.conftest import insert_classification, insert_doc, insert_page
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestReview:
  async def test_is_not_there_where_neither_the_brain_nor_the_dokument_section_is_on(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    assert (await client.get("/arkiv/review")).status_code == 404

  async def test_asks_the_document_questions_wherever_dokument_is_open_without_field_questions_and_never_about_a_booked_document(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", str(tenant.company_id))
    loose = await insert_doc(session, tenant, file_name="intyg.pdf", doc_type="other", admission_state="admitted")
    booked = await insert_doc(session, tenant, doc_type="other", admission_state="admitted", journal_entry_id=await post_entry(session, tenant, 1))
    old = await insert_doc(session, tenant, doc_type="other", admission_state="admitted", created_at="2025-01-01T00:00:00Z")
    sure, by_person = [await insert_doc(session, tenant, doc_type="receipt", admission_state="admitted") for _ in range(2)]
    for doc in (loose, booked, old):
      await insert_classification(session, tenant, doc, doc_type="other", confidence=0.5, suggested_type="intyg")
    await insert_classification(session, tenant, sure, doc_type="receipt", confidence=0.6)
    await insert_classification(session, tenant, by_person, doc_type="other", decided_by="human")
    await insert_extraction(session, tenant, sure, "receipt", {}, review_fields=["total_amount"])
    data = (await client.get("/arkiv/review")).json()["data"]
    assert ([d["document_id"] for d in data["unclassified"]], data["held"], data["fields"]) == ([str(loose)], [], [])

  async def test_returns_the_held_documents_with_their_reason_and_the_admitted_ones_the_model_could_not_type(
    self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession
  ) -> None:
    held = await insert_doc(session, brain, file_name="semester.jpg", page_count=1, doc_type="other", admission_state="held")
    loose = await insert_doc(session, brain, file_name="intyg.pdf", page_count=2, doc_type="other", admission_state="admitted")
    asked = {"relevance_reason": "Ingen koppling till bolaget.", "summary": "Ett foto.", "suggested_type": "foto"}
    await insert_classification(session, brain, held, doc_type="other", confidence=0.4, relevance="ask", **asked)
    await insert_classification(session, brain, loose, doc_type="other", confidence=0.5, addressed_to="Exempelbolaget AB", suggested_type="intyg")
    data = (await client.get("/arkiv/review")).json()["data"]
    [first] = data["held"]
    assert isinstance(first.pop("created_at"), str)
    assert first == {
      "document_id": str(held),
      "file_name": "semester.jpg",
      "title": "semester",
      "page_count": 1,
      "doc_type": "other",
      "confidence": 0.4,
      "relevance": "ask",
      "addressed_to": None,
      **asked,
    }
    [second] = data["unclassified"]
    assert (second["document_id"], second["suggested_type"], second["addressed_to"]) == (str(loose), "intyg", "Exempelbolaget AB")

  async def test_returns_the_fields_to_confirm_with_the_readings_to_choose_between_and_the_check_that_failed(
    self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession
  ) -> None:
    doc = await insert_doc(session, brain, file_name="IMG_7485.jpg", page_count=4, doc_type="agreement.rental", admission_state="admitted")
    readings = [{"value": 12500, "page": 2, "quote": "Hyran"}, {"value": 15000, "page": 2, "quote": "moms"}]
    payload = {
      "monthly_rent": {"value": 12500, "normalized": 12500, "readings": readings},
      "landlord_name": {"value": "Kvarnen AB", "normalized": "Kvarnen AB", "readings": []},
    }
    await insert_extraction(
      session, brain, doc, "agreement.rental", payload, review_fields=["monthly_rent", "ends_on"], validation=[{"check": "date_order", "field": "ends_on"}]
    )
    settled = await insert_doc(session, brain)
    await insert_extraction(session, brain, settled, "agreement.rental", payload)
    [field_review] = (await client.get("/arkiv/review")).json()["data"]["fields"]
    assert isinstance(field_review.pop("created_at"), str)
    assert field_review == {
      "document_id": str(doc),
      "file_name": "IMG_7485.jpg",
      "title": "Hyresavtal Kvarnen AB",
      "page_count": 4,
      "doc_type": "agreement.rental",
      "schema_type": "agreement.rental",
      "review_fields": ["monthly_rent", "ends_on"],
      "questions": [
        {"field": "monthly_rent", "check": None, "readings": readings},
        {"field": "ends_on", "check": "date_order", "readings": []},
      ],
    }

  async def test_review_since_is_sixty_days_back(self) -> None:
    now = datetime(2026, 9, 15, 10, tzinfo=UTC)
    assert datetime.fromisoformat(review_since(now)) == now - timedelta(days=60)


class TestSearch:
  @pytest.mark.parametrize("query", ["?q=h", "", "?q=hyra&kinds=party", "?q=hyra&limit=51"])
  async def test_is_400_for_a_query_too_short_or_a_kind_it_does_not_know(
    self, client: httpx.AsyncClient, brain: Seeded, monkeypatch: pytest.MonkeyPatch, query: str
  ) -> None:
    monkeypatch.delattr(search, "search_document_pages")
    assert (await client.get(f"/arkiv/search{query}")).status_code == 400

  async def test_titles_a_page_hit_like_the_table_does_and_points_every_hit_at_its_record_and_its_page(
    self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession, events: list[Any]
  ) -> None:
    doc = await insert_doc(session, brain, file_name="IMG_7485.jpg", doc_type="agreement.rental", admission_state="admitted")
    await insert_page(session, brain, doc, 2, "# Hyra\n\n**Hyran** uppgår till 12 500")
    await insert_extraction(session, brain, doc, "agreement.rental", {"landlord_name": {"value": "Kvarnen AB", "normalized": "Kvarnen AB"}})
    agreement = await insert_agreement(session, brain, doc, title="Hyra Vasagatan 12", counterparty_name="Kvarnen AB")
    fact = await insert_fact(session, brain, "vat_period", "hyra per kvartal")
    res = await client.get("/arkiv/search?q=hyra")
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["query"], data["count"]) == ("hyra", 3)
    assert data["hits"] == [
      {
        "record_ref": f"document:{doc}",
        "kind": "document",
        "title": "Hyra Vasagatan 12",
        "subtitle": "IMG_7485.jpg",
        "snippet": "<b>Hyra</b> Hyran uppgår till",
        "page": 2,
        "href": f"/arkiv/dokument/{doc}?page=2",
        "source_href": f"/api/documents/{doc}/inline#page=2",
      },
      {
        "record_ref": f"agreement:{agreement}",
        "kind": "agreement",
        "title": "Hyra Vasagatan 12",
        "subtitle": None,
        "snippet": "rental · Kvarnen AB",
        "page": None,
        "href": f"/arkiv/avtal/{agreement}",
        "source_href": None,
      },
      # A fact read off the ledger or the registers has no page of its own: the hit is the answer.
      {
        "record_ref": f"fact:{fact}",
        "kind": "fact",
        "title": "Momsperiod: hyra per kvartal",
        "subtitle": None,
        "snippet": None,
        "page": None,
        "href": None,
        "source_href": None,
      },
    ]
    assert events == [("arkiv_searched", {"companyId": str(brain.company_id), "userId": str(brain.user_id), "kinds": "all", "query_length": 4, "hits": 3})]

  async def test_outside_the_brain_searches_the_documents_only_whatever_kinds_were_asked_for(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, events: list[Any]
  ) -> None:
    doc = await insert_doc(session, tenant, file_name="Lånedokument.pdf", doc_type="agreement.loan", admission_state="admitted")
    await insert_page(session, tenant, doc, 1, "Kredit från Almi")
    await insert_agreement(session, tenant, doc, title="Lån hos Almi")
    await insert_fact(session, tenant, "amount", "Almi", source_document_id=doc)
    data = (await client.get("/arkiv/search?q=almi&kinds=fact,agreement,document")).json()["data"]
    assert [(h["record_ref"], h["title"], h["subtitle"], h["snippet"]) for h in data["hits"]] == [
      (f"document:{doc}", "Låneavtal", "Lånedokument.pdf", "Kredit från <b>Almi</b>")
    ]
    assert events[0][1]["kinds"] == ["fact", "agreement", "document"]

  async def test_shows_a_document_found_by_its_file_name_alone_titled_like_the_table_no_page_and_no_passage(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    doc = await insert_doc(session, tenant, file_name="Telia_2026-10.pdf", admission_state="admitted")
    other = await seed_company(session)
    await insert_doc(session, other, file_name="Telia.pdf", admission_state="admitted")
    data = (await client.get("/arkiv/search?q=teli")).json()["data"]
    assert data == {
      "query": "teli",
      "count": 1,
      "hits": [
        {
          "record_ref": f"document:{doc}",
          "kind": "document",
          "title": "Telia_2026-10",
          "subtitle": None,
          "snippet": None,
          "page": None,
          "href": f"/arkiv/dokument/{doc}",
          "source_href": f"/api/documents/{doc}/inline",
        }
      ],
    }

  async def test_passes_the_kinds_and_the_limit_through_and_opens_a_fact_where_it_was_read_from(
    self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.delattr(search, "search_document_pages")
    doc = await insert_doc(session, brain)
    for n in range(4):
      await insert_fact(session, brain, "org_number", f"559000-000{n}", single_valued=False, source_document_id=doc)
    data = (await client.get("/arkiv/search?q=5590&kinds=fact&limit=3")).json()["data"]
    assert data["count"] == 3
    hit = data["hits"][0]
    assert hit["title"].startswith("Organisationsnummer: 559000-000")
    assert (hit["snippet"], hit["href"], hit["source_href"]) == (None, f"/arkiv/dokument/{doc}", f"/api/documents/{doc}/inline")
