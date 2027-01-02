"""agent-competence.ts and ledger-deep.ts, which have no tests of their own in Accounted, and GET /worklist/counts, whose counts are
agent.api.13's (faked); and GET /worklist/badges (port of src/app/api/worklist/badges/__tests__/route.test.ts, over real rows)."""

from typing import Any

import httpx
import pytest
from api.agent import hem_inputs, ledger_context, repository, worklist_endpoints
from api.agent.context.agent_competence import build_agent_competence
from api.agent.context.ledger_deep import build_deep_entities
from api.tests.agent.conftest import Calls, insert_row, leave_company, pending_operation, scalars, second_company
from api.tests.fixtures.pg import Seeded, insert_document
from api.tests.integrity.knowledge_rows import insert_atom
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestBuildAgentCompetence:
  async def test_the_atoms_the_composer_chose_are_active_and_the_first_twelve_facts_are_listed(self, session: AsyncSession, tenant: Seeded) -> None:
    await session.execute(text("UPDATE agent_atom_registry SET is_active = false"))
    for atom_id, tier in (("horizontal/t-vat", "horizontal"), ("vertical/t-bygg", "vertical"), ("vertical/t-it", "vertical"), ("modifier/t-eu", "modifier")):
      await insert_atom(session, atom_id, tier, atom_id, f"Om {atom_id}")
    await insert_row(session, "agent_profiles", company_id=tenant.company_id, vertical_atoms=["vertical/t-bygg"])
    for i in range(13):
      fact = {"kind": "fact", "content": f"Fakta {i}", "source": "user_taught", "relevance_score": i / 20, "is_pinned": i == 3}
      await insert_row(session, "agent_memory", company_id=tenant.company_id, **fact)
    await insert_row(session, "agent_memory", company_id=tenant.company_id, kind="fact", content="Dold", source="user_taught", is_active=False)

    competence = await build_agent_competence(session, tenant.company_id)
    assert {atom["id"]: atom["active"] for atom in competence["atoms"]} == {
      "horizontal/t-vat": True,
      "modifier/t-eu": False,
      "vertical/t-bygg": True,
      "vertical/t-it": False,
    }
    assert set(competence["atoms"][0]) == {"id", "tier", "title", "description", "active"}
    assert [fact["content"] for fact in competence["facts"]] == ["Fakta 3", *(f"Fakta {i}" for i in range(12, 1, -1) if i != 3), "Fakta 1"]
    assert set(competence["facts"][0]) == {"id", "kind", "content", "source", "is_pinned"}
    assert competence["factsActiveTotal"] == 13

  async def test_a_failed_count_answers_the_number_of_facts_listed(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    for content in ("Ett", "Två"):
      await insert_row(session, "agent_memory", company_id=tenant.company_id, kind="fact", content=content, source="user_taught")
    monkeypatch.setattr(repository, "count_active_memory", Calls(OperationalError("SELECT", {}, Exception("boom"))))
    competence = await build_agent_competence(session, tenant.company_id)
    assert (len(competence["facts"]), competence["factsActiveTotal"]) == (2, 2)

  async def test_raises_when_the_facts_cannot_be_read(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repository, "list_memory", Calls(OperationalError("SELECT", {}, Exception("boom"))))
    with pytest.raises(RuntimeError, match=r"agent memory failed: .*boom"):
      await build_agent_competence(session, tenant.company_id)


class TestBuildDeepEntities:
  async def test_says_which_kind_each_entity_is(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    found = Calls({"counterparty_entities": [{"name": "KLARNA AB"}], "supplier_entities": [{"name": "Telia"}]})
    monkeypatch.setattr(ledger_context, "get_ledger_deep_context", found)
    assert await build_deep_entities(session, tenant.company_id) == {
      "counterparty_entities": [{"name": "KLARNA AB", "kind": "counterparty"}],
      "supplier_entities": [{"name": "Telia", "kind": "supplier"}],
    }
    assert found.seen[0][0][1:] == (tenant.company_id, None)

  async def test_raises_when_the_read_fails(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledger_context, "get_ledger_deep_context", Calls(OperationalError("SELECT", {}, Exception("boom"))))
    with pytest.raises(RuntimeError, match=r"ledger deep context failed: .*boom"):
      await build_deep_entities(session, tenant.company_id)


class TestWorklistCounts:
  COUNTS: dict[str, Any] = {"counts": {"book_transaction": 3}, "total": 3, "overdueInvoices": None}

  @pytest.fixture
  def counts(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    fake = Calls(self.COUNTS)
    monkeypatch.setattr(hem_inputs, "get_worklist_counts", fake)
    return fake

  async def test_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, tenant: Seeded, counts: Calls) -> None:
    assert (await anonymous.get("/worklist/counts")).status_code == 401
    assert counts.seen == []

  async def test_400_without_an_active_company(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, counts: Calls) -> None:
    await leave_company(session, tenant)
    assert (await client.get("/worklist/counts")).status_code == 400

  async def test_counts_the_active_company_for_the_caller(self, client: httpx.AsyncClient, tenant: Seeded, counts: Calls) -> None:
    response = await client.get("/worklist/counts")
    assert (response.status_code, response.json()) == (200, {"data": self.COUNTS})
    [(args, kwargs)] = counts.seen
    assert (args[1], kwargs) == (tenant.company_id, {"user_id": tenant.user_id})


class TestWorklistBadges:
  async def test_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get("/worklist/badges")).status_code == 401

  async def test_counts_the_proposals_and_the_inbox_by_the_att_gora_predicates(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    other = await second_company(session, tenant)
    for company_id, documents in ((tenant.company_id, 3), (other, 1)):
      for _ in range(documents):
        document = await insert_document(session, Seeded(tenant.user_id, company_id, tenant.fiscal_period_id), None)
        last = await insert_row(session, "invoice_inbox_items", company_id=company_id, user_id=tenant.user_id, document_id=document)
      await pending_operation(session, tenant, None, company_id=company_id)
    await pending_operation(session, tenant, None, status="rejected")
    mine = await scalars(session, "SELECT CAST(id AS text) FROM invoice_inbox_items WHERE company_id = :c", c=tenant.company_id)
    assert last not in mine
    companions = Calls(frozenset(mine[:1]))
    asked: list[Any] = []

    def pairing(_session: AsyncSession, company_id: Any) -> Calls:
      asked.append(company_id)
      return companions

    monkeypatch.setattr(worklist_endpoints, "inbox_companion_ids", pairing)
    response = await client.get("/worklist/badges")
    assert (response.status_code, response.json()) == (200, {"data": {"pending_operations": 1, "inbox": 2}})
    # The items that ride on another are decided over the company's own open items.
    assert asked == [tenant.company_id]
    assert {row["id"] for row in companions.seen[0][0][0]} == set(mine)

  async def test_a_failing_read_answers_an_error_not_a_zero(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, tenant: Seeded) -> None:
    monkeypatch.setattr(worklist_endpoints, "count_pending_operations", Calls(OperationalError("SELECT", {}, Exception("boom"))))
    assert (await client.get("/worklist/badges")).status_code == 500
