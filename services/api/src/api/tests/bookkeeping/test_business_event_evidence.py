"""Port of the "business event evidence" cases of src/lib/posting/__tests__/evidence-and-projection.test.ts against
api.bookkeeping.business_event_evidence. The projection cases are in test_business_event_projection.py."""

import json
from decimal import Decimal

import pytest
from api.bookkeeping.business_event_evidence import MAX_BUSINESS_EVENT_EVIDENCE_BYTES, clean_business_event_evidence, jsonb_text_bytes
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DOC = "0e9c41d2-a1b0-4c6f-9a3e-5b7d8c9f0a1b"
OP = "7b3a0000-1111-4222-8333-444455556666"


class TestBusinessEventEvidence:
  def test_keeps_the_closed_fields_and_drops_unknown_or_malformed_ones_never_raising(self) -> None:
    raw = {
      "document_id": DOC,
      "inbox_item_id": "not-a-uuid",
      "template_id": "it_saas_eu",
      "link_basis": "user_created",
      "link_evidence": {"pending_operation_id": OP},
      "direction": "out",
      "supplier_name": "Telia Sverige AB",
      "personnummer": "never-stored",
      "rule_id": None,
    }
    assert clean_business_event_evidence(raw) == {
      "document_id": DOC,
      "template_id": "it_saas_eu",
      "link_basis": "user_created",
      "link_evidence": {"pending_operation_id": OP},
      "direction": "out",
    }
    assert clean_business_event_evidence(None) == {}
    assert clean_business_event_evidence({"link_basis": "made_up"}) == {}

  def test_keeps_a_numeric_score_as_the_json_number_it_is(self) -> None:
    kept = clean_business_event_evidence({"link_evidence": {"rule_id": "auto_exact", "score": Decimal("0.9")}})
    assert json.dumps(kept) == '{"link_evidence": {"rule_id": "auto_exact", "score": 0.9}}'

  def test_counts_bytes_the_way_the_database_check_does_jsonb_text_with_its_spaces(self) -> None:
    # jsonb prints {"a": 1, "b": [1, 2]}: one space after every ':' and ','.
    assert jsonb_text_bytes({"a": 1, "b": [1, 2]}) == len('{"a": 1, "b": [1, 2]}')
    assert jsonb_text_bytes({"å": "ö"}) == len('{"å": "ö"}'.encode())
    assert jsonb_text_bytes({}) == 2

  @pytest.mark.asyncio
  async def test_counts_what_postgres_counts(self, session: AsyncSession) -> None:
    value = {"document_id": DOC, "link_evidence": {"reference": 'å "1"', "score": 0.9}, "voucher_count": 4}
    counted = await session.scalar(text("SELECT octet_length(CAST(:v AS jsonb)::text)"), {"v": json.dumps(value)})
    assert jsonb_text_bytes(value) == counted

  def test_keeps_an_import_jobs_file_hash_and_voucher_count_and_nothing_that_is_not_one(self) -> None:
    kept = {"link_basis": "import_carried_over", "file_hash": "a" * 64, "voucher_count": 4}
    assert clean_business_event_evidence(kept) == kept
    assert clean_business_event_evidence({"file_hash": "paritet-2026.se", "voucher_count": -1}) == {}
    assert clean_business_event_evidence({"file_hash": "A" * 64, "voucher_count": 2.5}) == {}

  def test_stays_under_the_database_cap(self) -> None:
    big = clean_business_event_evidence(
      {
        "document_id": DOC,
        "proposal_id": "p" * 120,
        "template_id": "t" * 120,
        "link_evidence": {"reference": "r" * 200, "rule_id": "x" * 120, "source_system": "s" * 60},
      }
    )
    assert set(big) == {"document_id", "proposal_id", "template_id", "link_evidence"}
    assert jsonb_text_bytes(big) <= MAX_BUSINESS_EVENT_EVIDENCE_BYTES

  def test_over_the_cap_drops_the_link_evidence_and_keeps_the_references(self) -> None:
    link_evidence = {"reference": "\U0001f600" * 200, "rule_id": "\U0001f600" * 120, "source_system": "\U0001f600" * 60}
    proposal = {"document_id": DOC, "proposal_id": "\U0001f600" * 120}
    assert clean_business_event_evidence({**proposal, "link_evidence": link_evidence}) == proposal
