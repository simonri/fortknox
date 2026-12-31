"""Port of src/lib/arkiv/facts/__tests__/store.test.ts, against company_facts."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.arkiv.facts.store import RecordFactInput, fact_history, list_live_facts, record_fact, record_facts_for_document, revert_fact
from api.tests.arkiv.conftest import break_table, insert_agreement, insert_extraction, insert_fact
from api.tests.arkiv.test_facts_derive import payload
from api.tests.documents.conftest import insert_doc, row, rows
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def fact(session: AsyncSession, fact_id: UUID) -> dict[str, Any]:
  found = await row(session, "SELECT *, valid_from::text AS starts, valid_to::text AS ends FROM company_facts WHERE id = :id", id=fact_id)
  assert found is not None
  return found


async def read_document(session: AsyncSession, tenant: Seeded, schema_type: str, fields: dict[str, Any], **document: Any) -> UUID:
  """An admitted document with a current record of these fields."""
  document_id = await insert_doc(session, tenant, **{"admission_state": "admitted", **document})
  await insert_extraction(session, tenant, document_id, schema_type, payload(fields), review_fields=[], is_current=True)
  return document_id


class TestRecordFact:
  async def test_writes_every_column_and_returns_the_id(self, session: AsyncSession, tenant: Seeded) -> None:
    fact_id = await record_fact(
      session,
      RecordFactInput(
        company_id=tenant.company_id,
        subject_kind="company",
        subject_id=tenant.company_id,
        predicate="vat_period",
        value="kvartal",
        valid_from="2026-01-01",
        source_kind="person",
        rationale="Enligt beslutet",
        approved_by_user_id=tenant.user_id,
      ),
    )
    found = await fact(session, fact_id)
    assert (found["company_id"], found["subject_kind"], found["subject_id"], found["predicate"]) == (
      tenant.company_id,
      "company",
      tenant.company_id,
      "vat_period",
    )
    assert (found["value"], found["value_text"], found["single_valued"], found["starts"], found["ends"]) == ("kvartal", "kvartal", True, "2026-01-01", None)
    assert (found["source_kind"], found["approved_by_user_id"], found["confidence"], found["rationale"], found["status"]) == (
      "person",
      tenant.user_id,
      1,
      "Enligt beslutet",
      "confirmed",
    )

  async def test_a_number_is_stored_and_spelled_as_json_does(self, session: AsyncSession, tenant: Seeded) -> None:
    fact_id = await record_fact(
      session,
      RecordFactInput(
        company_id=tenant.company_id,
        subject_kind="company",
        subject_id=tenant.company_id,
        predicate="share_capital",
        value=25000.0,
        source_kind="person",
      ),
    )
    assert await rows(session, "SELECT value::text AS value, value_text FROM company_facts WHERE id = :id", id=fact_id) == [
      {"value": "25000", "value_text": "25000"}
    ]

  async def test_raises_when_the_write_fails_and_leaves_the_transaction_usable(self, session: AsyncSession, tenant: Seeded) -> None:
    await session.execute(text("ALTER TABLE company_facts ADD CONSTRAINT test_denied CHECK (predicate <> 'denied')"))
    denied = RecordFactInput(
      company_id=tenant.company_id, subject_kind="company", subject_id=tenant.company_id, predicate="denied", value=1, source_kind="person"
    )
    with pytest.raises(RuntimeError, match='^fact record failed: new row for relation "company_facts" violates check constraint'):
      await record_fact(session, denied)
    assert await list_live_facts(session, tenant.company_id, "company", str(tenant.company_id)) == []


class TestRecordFactsForDocument:
  async def test_skips_what_is_missing_held_unread_or_without_predicates(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await record_facts_for_document(session, uuid4()) == {"status": "skipped", "reason": "not_found"}
    held = await read_document(session, tenant, "registration.bolagsverket", {"company_name": "A"}, admission_state="held")
    assert await record_facts_for_document(session, held) == {"status": "skipped", "reason": "not_admitted"}
    unread = await insert_doc(session, tenant, admission_state="admitted")
    assert await record_facts_for_document(session, unread) == {"status": "skipped", "reason": "no_extraction"}
    generic = await read_document(session, tenant, "generic", {})
    assert await record_facts_for_document(session, generic) == {"status": "skipped", "reason": "no_predicates"}
    assert await rows(session, "SELECT id FROM company_facts") == []

  async def test_records_company_facts_from_a_registreringsbevis_with_the_document_as_evidence(self, session: AsyncSession, tenant: Seeded) -> None:
    document = await read_document(session, tenant, "registration.bolagsverket", {"company_name": "Exempelbolaget AB", "share_capital": 25000})
    assert await record_facts_for_document(session, str(document)) == {"status": "recorded", "facts": 2, "subjectKind": "company"}
    name, capital = [
      f for predicate in ("legal_name", "share_capital") for f in await rows(session, "SELECT * FROM company_facts WHERE predicate = :p", p=predicate)
    ]
    extraction = await row(session, "SELECT id FROM document_extractions WHERE document_id = :d", d=document)
    assert extraction is not None
    assert (name["subject_kind"], name["subject_id"], name["value"], name["source_kind"]) == (
      "company",
      tenant.company_id,
      "Exempelbolaget AB",
      "extraction",
    )
    assert (name["source_document_id"], name["source_extraction_id"], capital["value"]) == (document, extraction["id"], 25000)
    evidence = name["sources"][0]
    assert evidence.pop("at").endswith("Z")
    assert evidence == {"document_id": str(document), "page": 1, "quote": "q company_name", "field": "company_name", "extraction_id": str(extraction["id"])}

  async def test_records_agreement_facts_on_the_agreement_the_document_made_and_waits_when_there_is_none_yet(
    self, session: AsyncSession, tenant: Seeded
  ) -> None:
    document = await read_document(session, tenant, "agreement.loan", {"principal": 500000})
    assert await record_facts_for_document(session, document) == {"status": "skipped", "reason": "no_agreement"}
    agreement = await insert_agreement(session, tenant, document, kind="loan")
    assert await record_facts_for_document(session, document) == {"status": "recorded", "facts": 1, "subjectKind": "agreement"}
    assert await rows(session, "SELECT subject_kind, subject_id, predicate, value FROM company_facts") == [
      {"subject_kind": "agreement", "subject_id": agreement, "predicate": "principal", "value": 500000}
    ]

  async def test_a_failed_read_or_write_is_the_answer_not_an_exception(self, session: AsyncSession, tenant: Seeded) -> None:
    document = await read_document(session, tenant, "registration.bolagsverket", {"company_name": "Exempelbolaget AB", "share_capital": 25000})
    await session.execute(text("ALTER TABLE company_facts ADD CONSTRAINT test_denied CHECK (predicate <> 'share_capital')"))
    out = await record_facts_for_document(session, document)
    assert out["status"] == "error"
    assert out["reason"].startswith("fact record failed: ")
    # The facts before the one that failed stay, as each was a call of its own.
    assert [r["predicate"] for r in await rows(session, "SELECT predicate FROM company_facts")] == ["legal_name"]
    await break_table(session, "document_extractions")
    out = await record_facts_for_document(session, document)
    assert (out["status"], out["reason"].split(":")[0]) == ("error", "extraction fetch failed")


class TestReadsAndRevert:
  async def test_lists_live_facts_filters_validity_as_of_a_date_and_reads_history(self, session: AsyncSession, tenant: Seeded) -> None:
    current = await insert_fact(session, tenant, "vat_period", "kvartal", valid_from="2025-01-01")
    await insert_fact(session, tenant, "board", "A", valid_from="2026-02-01")
    await insert_fact(session, tenant, "auditor", "B", valid_to="2025-12-31")
    await insert_fact(session, tenant, "legal_name", "C", rank="deprecated", deprecation_reason="fel")
    await insert_fact(session, tenant, "org_number", "D", status="proposed")
    company = ("company", str(tenant.company_id))
    assert [f["id"] for f in await list_live_facts(session, tenant.company_id, *company, "2026-01-01")] == [current]
    assert [f["predicate"] for f in await list_live_facts(session, tenant.company_id, *company)] == ["auditor", "board", "vat_period"]

    superseded = await insert_fact(session, tenant, "vat_period", "helår", sys_from="2024-01-01T00:00:00Z", sys_to="2025-01-01T00:00:00Z")
    assert [f["id"] for f in await fact_history(session, tenant.company_id, *company, "vat_period")] == [current, superseded]
    assert len(await fact_history(session, tenant.company_id, *company)) == 6
    assert await fact_history(session, uuid4(), *company) == []

  async def test_reverts_through_revert_company_fact(self, session: AsyncSession, tenant: Seeded) -> None:
    def reading(value: str) -> RecordFactInput:
      return RecordFactInput(
        company_id=tenant.company_id, subject_kind="company", subject_id=tenant.company_id, predicate="vat_period", value=value, source_kind="person"
      )

    await record_fact(session, reading("helår"))
    wrong = await record_fact(session, reading("kvartal"))
    reinstated = await revert_fact(session, wrong, "fel sida")
    assert reinstated is not None
    assert (await fact(session, reinstated))["value"] == "helår"
    reverted = await fact(session, wrong)
    assert (reverted["rank"], reverted["deprecation_reason"]) == ("deprecated", "fel sida")
