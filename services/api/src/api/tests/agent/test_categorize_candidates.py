"""Port of src/lib/agent/categorize/__tests__/candidates.test.ts: the proposer is faked as the TS mocked it; the last case runs
the real one over a learned counterpart."""

import json
from typing import Any

import pytest
from api.agent.categorize.candidates import gather_candidates
from api.tests.agent.conftest import Calls, insert_row
from api.tests.fixtures.pg import Seeded
from api.transactions import propose
from sqlalchemy.ext.asyncio import AsyncSession

TX: dict[str, Any] = {"id": "t1", "merchant_name": "Biltema", "description": "Kortköp", "amount": -499}


def proposal(**over: Any) -> dict[str, Any]:
  return {
    "template_id": "x",
    "source": "catalog",
    "booking": {"kind": "template", "template_id": "x", "category": "expense_other"},
    "name_sv": "x",
    "name_en": "x",
    "group": "g",
    "debit_account": "5410",
    "credit_account": "1930",
    "confidence": 0.5,
    "description_sv": "",
    "risk_level": "LOW",
    "requires_review": False,
    **over,
  }


@pytest.fixture
def proposer(monkeypatch: pytest.MonkeyPatch) -> Calls:
  calls = Calls({"proposals": {}, "assistant_reads": {}})
  monkeypatch.setattr(propose, "propose_for_transactions", calls)
  return calls


async def gathered(session: AsyncSession, proposer: Calls, *proposals: dict[str, Any], limit: int = 8) -> list[dict[str, Any]]:
  proposer.result = {"proposals": {"t1": list(proposals)}, "assistant_reads": {}}
  return await gather_candidates(session, "c1", TX, limit)


@pytest.mark.asyncio
class TestGatherCandidates:
  async def test_asks_the_one_proposer_without_the_assistants_own_reads(self, session: AsyncSession, proposer: Calls) -> None:
    assert await gather_candidates(session, "c1", TX) == []
    assert proposer.seen == [((session, "c1", [TX]), {"with_reads": False})]

  async def test_reduces_a_counterpart_to_its_account_vat_and_evidence(self, session: AsyncSession, proposer: Calls) -> None:
    out = await gathered(
      session,
      proposer,
      proposal(
        template_id="cp:abc",
        source="counterparty",
        booking={"kind": "counterparty", "counterparty_template_id": "abc"},
        name_sv="Biltema",
        vat_treatment="standard_25",
        confidence=0.9,
        description_sv="4 tidigare bokföringar",
        seen_count=4,
      ),
    )
    assert out == [
      {
        "account": "5410",
        "label": "Biltema",
        "vatTreatment": "standard_25",
        "source": "counterparty_template",
        "confidence": 0.9,
        "matchReason": "4 tidigare bokföringar",
      }
    ]

  async def test_carries_a_counterparts_unknown_moms_as_no_treatment(self, session: AsyncSession, proposer: Calls) -> None:
    (out,) = await gathered(
      session,
      proposer,
      proposal(
        template_id="cp:abc",
        source="counterparty",
        booking={"kind": "account", "account": "5010", "vat_treatment": "standard_25", "category": "expense_other"},
        name_sv="Förrådshyra",
        debit_account="5010",
        vat_treatment="standard_25",
        vat_unknown=True,
        requires_review=True,
        confidence=0.9,
      ),
    )
    assert (out["account"], out["source"], out["vatTreatment"], out["vatUnknown"]) == ("5010", "counterparty_template", None, True)

  async def test_maps_a_matched_rule_and_a_catalog_match_to_the_slates_sources(self, session: AsyncSession, proposer: Calls) -> None:
    out = await gathered(
      session,
      proposer,
      proposal(source="rule", debit_account="6570", vat_treatment="exempt", confidence=0.9),
      proposal(source="precedent", debit_account="5460", confidence=0.6),
      proposal(source="catalog", debit_account="5420", vat_treatment="standard_25", confidence=0.3),
    )
    assert [(c["account"], c["source"]) for c in out] == [("6570", "mapping_rule"), ("5460", "history"), ("5420", "pattern")]

  async def test_leaves_out_the_assistants_earlier_read_and_templates_merely_used_lately(self, session: AsyncSession, proposer: Calls) -> None:
    booking = {"kind": "account", "account": "6071", "vat_treatment": "reduced_12", "category": "expense_representation"}
    out = await gathered(
      session,
      proposer,
      proposal(source="assistant", booking=booking, debit_account="6071"),
      proposal(source="recent", debit_account="6110", confidence=0.1),
      proposal(source="catalog", debit_account="5410", confidence=0.3),
    )
    assert [c["account"] for c in out] == ["5410"]

  async def test_de_duplicates_by_account_keeping_the_highest_confidence_sorted_and_capped(self, session: AsyncSession, proposer: Calls) -> None:
    out = await gathered(
      session,
      proposer,
      proposal(source="catalog", debit_account="5410", confidence=0.3),
      proposal(source="rule", debit_account="5410", confidence=0.9),
      proposal(source="catalog", debit_account="6110", confidence=0.2),
      proposal(source="catalog", debit_account="5800", confidence=0.25),
      limit=2,
    )
    assert [(c["account"], c["source"]) for c in out] == [("5410", "mapping_rule"), ("5800", "pattern")]

  async def test_reads_a_learned_counterpart_through_the_real_proposer(self, session: AsyncSession, tenant: Seeded) -> None:
    await insert_row(session, "company_settings", company_id=tenant.company_id, user_id=tenant.user_id, entity_type="aktiebolag", vat_registered=True)
    await insert_row(
      session,
      "categorization_templates",
      company_id=tenant.company_id,
      user_id=tenant.user_id,
      counterparty_name="biltema",
      debit_account="5410",
      credit_account="1930",
      vat_treatment="standard_25",
      occurrence_count=9,
      confidence=0.9,
      source="user_approved",
    )
    row = {**TX, "date": "2026-03-01", "currency": "SEK"}
    out = await gather_candidates(session, str(tenant.company_id), row)
    assert (out[0]["account"], out[0]["source"], out[0]["vatTreatment"]) == ("5410", "counterparty_template", "standard_25")
    # Stored as jsonb with the read.
    assert json.loads(json.dumps(out)) == out
