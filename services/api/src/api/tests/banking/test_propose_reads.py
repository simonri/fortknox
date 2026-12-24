"""Port of src/lib/transactions/__tests__/propose-reads.test.ts (7): propose_for_transactions and the assistant's stored
reads: which reads it asks for, which it keeps, where a kept read's proposal lands among the row's others, and that a
failed read never takes the list down. The reads are transaction_assistant_reads rows; the catalog offers one template, as
the TS mocked it."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest
import pytest_asyncio
from api.agent import service as agent
from api.bookkeeping.booking_templates import get_template_by_id
from api.bookkeeping.proposal import proposal_from_template
from api.bookkeeping.service import CounterpartyTemplateMatch
from api.tests.banking.propose_world import ProposeWorld, world
from api.tests.fixtures.accounted_rows import make_categorization_template
from api.transactions import propose
from api.transactions.propose import merge_assistant_suggestion
from sqlalchemy import text

__all__ = ["world"]


@dataclass
class Reads:
  world: ProposeWorld
  fresh: dict[str, Any]
  stale: dict[str, Any]
  unread: dict[str, Any]
  # The company and the transaction ids of each read of the table.
  asked: list[tuple[Any, list[str]]] = field(default_factory=list)

  async def read(self, tx: Mapping[str, Any], underlag_key: Any, *, confidence: float = 0.7, candidates: str = "[]") -> None:
    await self.world.session.execute(
      text("""
        INSERT INTO transaction_assistant_reads
          (company_id, transaction_id, underlag_key, has_underlag, account, category, vat_treatment, confidence, model_confidence, agreement, reasoning,
           candidates, model)
        VALUES (:c, CAST(:t AS uuid), :key, true, '5410', 'expense_office', 'standard_25', :confidence, 'medium', 1,
                'Förbrukningsinventarier. Kontorsstol.', CAST(:candidates AS jsonb), 'm')
      """),
      {"c": self.world.company, "t": tx["id"], "key": underlag_key, "confidence": confidence, "candidates": candidates},
    )


def sources(proposals: Sequence[Mapping[str, Any]]) -> list[str]:
  return [p["source"] for p in proposals]


@pytest_asyncio.fixture
async def reads(world: ProposeWorld, monkeypatch: pytest.MonkeyPatch) -> Reads:
  r = Reads(
    world,
    fresh=await world.row("Kontorsbolaget", document_id=await world.document()),
    stale=await world.row("Kontorsbolaget", -200, document_id=await world.document()),
    unread=await world.row("Kontorsbolaget", -100),
  )
  load = agent.load_reads

  async def recorded(session: Any, company_id: Any, transaction_ids: list[str]) -> Any:
    r.asked.append((company_id, transaction_ids))
    return await load(session, company_id, transaction_ids)

  async def catalog(*_args: Any) -> list[dict[str, Any]]:
    template = get_template_by_id("financial_tax_account")
    assert template is not None
    return [proposal_from_template(template, "catalog", 0.3)]

  monkeypatch.setattr(agent, "load_reads", recorded)
  monkeypatch.setattr(propose, "get_suggested_templates", catalog)
  return r


@pytest.mark.asyncio
class TestProposeForTransactionsTheAssistantsStoredReads:
  async def test_asks_for_the_rows_reads_keeps_the_fresh_ones_and_puts_a_likely_reads_proposal_ahead_of_the_catalog(self, reads: Reads) -> None:
    fresh, stale, unread = reads.fresh, reads.stale, reads.unread
    await reads.read(fresh, fresh["document_id"])
    await reads.read(stale, "doc-old")

    out = await reads.world.propose(fresh, stale, unread)

    assert reads.asked == [(reads.world.company, [fresh["id"], stale["id"], unread["id"]])]
    assert list(out["assistant_reads"]) == [fresh["id"]]
    kept = out["assistant_reads"][fresh["id"]]
    assert (kept["transaction_id"], kept["confidence"], kept["candidates"]) == (fresh["id"], 0.7, [])

    assert sources(out["proposals"][fresh["id"]]) == ["assistant", "catalog"]
    assert out["proposals"][fresh["id"]][0] == {
      "template_id": f"assistant:{fresh['id']}",
      "source": "assistant",
      "group": "account",
      "booking": {"kind": "account", "account": "5410", "category": "expense_office", "vat_treatment": "standard_25"},
      "name_sv": "Förbrukningsinventarier",
      "name_en": "Förbrukningsinventarier",
      "description_sv": "Förbrukningsinventarier.",
      "debit_account": "5410",
      "credit_account": "1930",
      "vat_treatment": "standard_25",
      "risk_level": "LOW",
      "requires_review": False,
      "confidence": 0.7,
      "has_underlag": True,
    }
    assert sources(out["proposals"][stale["id"]]) == ["catalog"]
    assert sources(out["proposals"][unread["id"]]) == ["catalog"]

  async def test_puts_an_unsure_reads_proposal_last_and_contests_a_weak_counterpart_the_read_saw_and_booked_elsewhere(self, reads: Reads) -> None:
    fresh = reads.fresh
    template = make_categorization_template(id="cp-1", counterparty_name="kontorsbolaget", debit_account="6110", occurrence_count=1)
    reads.world.matches[fresh["id"]] = CounterpartyTemplateMatch(template=template, match_method="fuzzy", confidence=0.4)
    await reads.read(
      fresh, fresh["document_id"], confidence=0.2, candidates='[{"account": "6110", "label": "Kontorsmateriel", "source": "counterparty_template"}]'
    )

    proposals = await reads.world.of(fresh)

    assert [(p["source"], p.get("contested", False)) for p in proposals] == [("counterparty", True), ("catalog", False), ("assistant", False)]

  async def test_reads_nothing_with_with_reads_false(self, reads: Reads) -> None:
    fresh = reads.fresh
    await reads.read(fresh, fresh["document_id"])

    out = await propose.propose_for_transactions(reads.world.session, reads.world.company, [fresh], with_reads=False)

    assert reads.asked == []
    assert out["assistant_reads"] == {}
    assert sources(out["proposals"][fresh["id"]]) == ["catalog"]

  async def test_answers_without_reads_when_the_read_throws(self, reads: Reads, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failed(*_args: Any) -> Any:
      raise RuntimeError("connection reset")

    monkeypatch.setattr(agent, "load_reads", failed)

    out = await reads.world.propose(reads.fresh)

    assert out["assistant_reads"] == {}
    assert sources(out["proposals"][reads.fresh["id"]]) == ["catalog"]


def suggestion(source: str, confidence: float = 0.9) -> dict[str, Any]:
  return {
    "template_id": f"{source}-x",
    "source": source,
    "booking": {"kind": "template", "template_id": "x", "category": "expense_other"},
    "name_sv": "x",
    "name_en": "x",
    "group": "g",
    "debit_account": "5410",
    "credit_account": "1930",
    "confidence": confidence,
    "description_sv": "",
    "risk_level": "LOW",
    "requires_review": False,
  }


class TestMergeAssistantSuggestion:
  def test_sits_behind_a_rule_and_a_counterpart_but_ahead_of_the_catalog_when_likely(self) -> None:
    out = merge_assistant_suggestion([suggestion("rule"), suggestion("counterparty"), suggestion("catalog")], suggestion("assistant", 0.6))
    assert sources(out) == ["rule", "counterparty", "assistant", "catalog"]

  def test_goes_last_when_unsure(self) -> None:
    assert sources(merge_assistant_suggestion([suggestion("catalog")], suggestion("assistant", 0.2))) == ["catalog", "assistant"]

  def test_replaces_an_earlier_assistant_suggestion_instead_of_stacking(self) -> None:
    out = merge_assistant_suggestion([suggestion("assistant", 0.9), suggestion("catalog")], suggestion("assistant", 0.6))
    assert [p["confidence"] for p in out if p["source"] == "assistant"] == [0.6]
