"""Port of src/lib/arkiv/__tests__/search.test.ts, over the real page search and tables (searchRecords; searchArchive's are arkiv.api.02's)."""

import pytest
from api.arkiv.repository import ilike_pattern
from api.arkiv.search import search_records
from api.common.db_error import DatabaseError
from api.tests.arkiv.conftest import insert_agreement, insert_fact
from api.tests.documents.conftest import insert_doc, insert_page
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def test_refuses_a_query_shorter_than_two_characters(session: AsyncSession, tenant: Seeded) -> None:
  with pytest.raises(ValueError, match="at least 2"):
    await search_records(session, tenant.company_id, " h ")


async def test_finds_pages_agreements_and_facts_in_that_order_as_record_refs_with_the_page(session: AsyncSession, tenant: Seeded) -> None:
  doc = await insert_doc(session, tenant, admission_state="admitted")
  await insert_page(session, tenant, doc, 2, "Kontorets hyra uppgår till 12 500")
  agreement = await insert_agreement(session, tenant, doc, counterparty_name="Kvarnen AB", ends_on="2028-12-31")
  fact = await insert_fact(session, tenant, "vat_period", "hyrans period", source_document_id=doc)
  # Another company's, and one registered by hand, are not this archive's.
  other = await seed_company(session)
  await insert_agreement(session, other, await insert_doc(session, other, file_name="hyra.pdf", admission_state="admitted"))
  await insert_fact(session, other, "vat_period", "hyra")
  await insert_agreement(session, tenant, None, origin="manual", title="Hyra för hand")
  items = await search_records(session, tenant.company_id, " hyra ")
  assert [(i["record_ref"], i["kind"], i["title"], i["document_id"], i["page"]) for i in items] == [
    (f"document:{doc}", "document", "hyresavtal.pdf", str(doc), 2),
    (f"fact:{fact}", "fact", "Momsperiod: hyrans period", str(doc), None),
  ]
  assert items[0]["snippet"] and "<b>hyra</b>" in items[0]["snippet"]
  assert items[1]["snippet"] == f"company:{tenant.company_id}"
  items = await search_records(session, tenant.company_id, "kvarnen")
  assert items == [
    {
      "record_ref": f"agreement:{agreement}",
      "kind": "agreement",
      "title": "Hyresavtal Vasagatan 12",
      "snippet": "rental · Kvarnen AB · till 2028-12-31",
      "document_id": None,
      "page": None,
    }
  ]


async def test_finds_a_document_by_any_part_of_its_file_name_among_the_documents_the_archive_lists_after_the_page_hits_and_once_each(
  session: AsyncSession, tenant: Seeded
) -> None:
  read = await insert_doc(session, tenant, file_name="telia-faktura.pdf", admission_state="admitted", created_at="2026-10-01T10:00:00Z")
  await insert_page(session, tenant, read, 1, "Teli Sverige AB")
  named = await insert_doc(session, tenant, file_name="Telia_2026-10.pdf", admission_state="held", created_at="2026-10-02T10:00:00Z")
  older = await insert_doc(session, tenant, file_name="MITTELIAS.pdf", admission_state="admitted", created_at="2026-09-02T10:00:00Z")
  await insert_doc(session, tenant, file_name="telia.xml", mime_type="application/xml", admission_state="admitted")
  items = await search_records(session, tenant.company_id, "teli", kinds=["document"], limit=5)
  assert [(i["document_id"], i["page"], i["snippet"] is not None) for i in items] == [
    (str(read), 1, True),
    (str(named), None, False),
    (str(older), None, False),
  ]
  assert len(await search_records(session, tenant.company_id, "teli", kinds=["document"], limit=1)) == 2


async def test_finds_a_document_by_its_file_name_when_no_page_says_the_word_and_raises_when_the_name_lookup_fails(
  session: AsyncSession, tenant: Seeded
) -> None:
  doc = await insert_doc(session, tenant, file_name="IMG 7485.jpg", admission_state="admitted")
  assert await search_records(session, tenant.company_id, "img_74", kinds=["document"]) == [
    {"record_ref": f"document:{doc}", "kind": "document", "title": "IMG 7485.jpg", "snippet": None, "document_id": str(doc), "page": None}
  ]
  await session.execute(text("ALTER TABLE document_attachments RENAME COLUMN admission_state TO admission_state_gone"))
  with pytest.raises(DatabaseError):
    await search_records(session, tenant.company_id, "img", kinds=["document"])


async def test_searches_only_the_kinds_asked_for_with_the_limit_and_treats_wildcards_as_plain_spaces(session: AsyncSession, tenant: Seeded) -> None:
  for n in range(4):
    await insert_agreement(session, tenant, await insert_doc(session, tenant), title=f"Avtal 50  x {n}")
  await insert_agreement(session, tenant, await insert_doc(session, tenant), title="Avtal 50 procent, max")
  await insert_fact(session, tenant, "amount", "50  x")
  items = await search_records(session, tenant.company_id, "50%_x", kinds=["agreement"], limit=3)
  assert [i["kind"] for i in items] == ["agreement"] * 3
  assert len(await search_records(session, tenant.company_id, "50%_x", kinds=["agreement"], limit=50)) == 4
  assert ilike_pattern("a%b_c") == "%a b c%"


async def test_finds_facts_by_the_swedish_name_of_the_predicate(session: AsyncSession, tenant: Seeded) -> None:
  live = await insert_fact(session, tenant, "vat_period", "kvartal")
  await insert_fact(session, tenant, "vat_period", "helår", sys_from="2026-01-01T00:00:00Z", sys_to="2026-02-01T00:00:00Z")
  await insert_fact(session, tenant, "vat_period", "månad", rank="deprecated", deprecation_reason="fel")
  await insert_fact(session, tenant, "f_skatt", "approved")
  assert [i["record_ref"] for i in await search_records(session, tenant.company_id, "Momsperiod", kinds=["fact"])] == [f"fact:{live}"]
