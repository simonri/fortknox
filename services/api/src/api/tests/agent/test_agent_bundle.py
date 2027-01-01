"""The agents with what they know about the company (agent.api.02): port of src/lib/agent-skills/__tests__/agent-bundle.test.ts,
against the seeded registry."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.agent.skills import agent_bundle
from api.agent.skills.agent_bundle import (
  AgentBundle,
  AgentOverview,
  AgentsOverview,
  KnowledgeChoice,
  KnowledgeItem,
  effective_knowledge,
  load_agent_bundle,
  load_agents_overview,
)
from api.arkiv.map import ArkivMap
from api.reconciliation import db
from api.tests.agent.conftest import insert_row, second_company
from api.tests.fixtures.pg import Seeded, insert_user
from api.tests.integrity.knowledge_rows import insert_atom
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VAT = "horizontal/swedish-vat"
COMPLIANCE = "horizontal/swedish-accounting-compliance"
INVOICE = "horizontal/swedish-invoice-compliance"
E_INVOICING = "horizontal/swedish-e-invoicing"
PAYROLL = "horizontal/swedish-payroll"
YEAR_END = "horizontal/swedish-year-end-closing"
PACK = "vertical/testbransch"


def agent(overview: AgentsOverview, id_: str) -> AgentOverview:
  return next(agent for agent in overview["agents"] if agent["id"] == id_)


async def bodies(session: AsyncSession, **by_id: str) -> None:
  """The text of seeded packs; the names are the part after horizontal/swedish-."""
  for name, body in by_id.items():
    id_ = f"horizontal/swedish-{name.replace('_', '-')}"
    await session.execute(text("UPDATE agent_atom_registry SET body = :body WHERE id = :id"), {"id": id_, "body": body})


async def profile(session: AsyncSession, tenant: Seeded, *verticals: str) -> None:
  await insert_row(session, "agent_profiles", company_id=tenant.company_id, vertical_atoms=list(verticals))


async def choose(session: AsyncSession, tenant: Seeded, agent_id: str, atom_id: str, place: int = 0, *, included: bool = True) -> None:
  await insert_row(
    session,
    "company_agent_knowledge",
    company_id=tenant.company_id,
    agent_id=agent_id,
    included=included,
    created_at=datetime(2026, 9, 1, tzinfo=UTC) + timedelta(hours=place),
    **({"own_skill_id": atom_id.removeprefix("own/")} if atom_id.startswith("own/") else {"atom_id": atom_id}),
  )


async def own_item(session: AsyncSession, tenant: Seeded, **values: Any) -> str:
  row = {"name": "Påminnelse", "description": "Mejlar listan", "body": "# Steg", **values}
  return f"own/{await insert_row(session, 'company_skills', company_id=tenant.company_id, created_by=tenant.user_id, **row)}"


async def section(session: AsyncSession, slug: str, areas: list[str] | None, body: str = "# Text", *, is_active: bool = True) -> None:
  signals = {"areas": areas} if areas else {}
  await insert_atom(session, f"{PACK}/{slug}", "vertical", slug, "D", body=body, parent_atom_id=PACK, is_active=is_active, trigger_signals=signals)


async def bundle(session: AsyncSession, tenant: Seeded, id_: str) -> AgentBundle:
  found = await load_agent_bundle(session, tenant.company_id, id_)
  assert found is not None
  return found


class TestLoadAgentsOverview:
  async def test_attaches_knowledge_company_atoms_and_connection_states_to_every_agent(self, session: AsyncSession, tenant: Seeded) -> None:
    owner = {"company_id": tenant.company_id, "user_id": tenant.user_id}
    await insert_atom(session, PACK, "vertical", "Testbransch", "D")
    await profile(session, tenant, PACK, "vertical/finns-inte")
    await session.execute(text("UPDATE agent_atom_registry SET is_active = false WHERE id = :id"), {"id": PAYROLL})
    await insert_row(session, "bank_connections", **owner, bank_name="SEB", status="active")
    for predicate in ("vat_period", "vat_method", "board"):
      fact = {"subject_kind": "company", "subject_id": tenant.company_id, "value": {"v": 1}, "value_text": "x", "source_kind": "registry"}
      await insert_row(session, "company_facts", company_id=tenant.company_id, predicate=predicate, **fact)
    await insert_row(session, "agreements", company_id=tenant.company_id, kind="loan", title="Lån Almi", origin="manual")
    for content in ("Ett.", "Två."):
      await insert_row(session, "agent_memory", company_id=tenant.company_id, kind="fact", content=content, source="user_taught")
    await insert_row(session, "document_attachments", **owner, storage_path="a", file_name="a.pdf", sha256_hash="0" * 64)

    overview = await load_agents_overview(session, tenant.company_id)

    assert [overview[key] for key in ("facts", "agreements", "remembered", "documents")] == [3, 1, 2, 1]
    vat = agent(overview, "quarterly-vat-review")
    row = await db.one(session, "SELECT title, version, reviewed_at FROM agent_atom_registry WHERE id = :id", {"id": VAT})
    assert row is not None
    assert [item["id"] for item in vat["knowledge"]] == [VAT, COMPLIANCE]
    first = vat["knowledge"][0]
    assert {key: first[key] for key in ("title", "version", "reviewed_at")} == row
    assert first["summary"].startswith("Swedish VAT")
    assert len(first["summary"]) <= 161
    assert [item["id"] for item in vat["references"]] == [f"{VAT}/vat-compliance-reference", f"{COMPLIANCE}/skatteverket"]
    assert vat["company"] == [{"id": PACK, "title": "Testbransch", "tier": "vertical"}]
    assert vat["connections"] == [{"kind": "skatteverket", "status": "missing", "settings_href": "/settings/tax"}]
    # The VAT agent reads vat_period and vat_method, not the board.
    assert vat["facts_known"] == 2
    assert vat["workflow"]["slug"] == "quarterly-vat-review"
    # A switched-off pack never shows as the agent's knowledge.
    assert agent(overview, "payroll-monthly")["knowledge"] == []
    assert agent(overview, "bookkeep")["connections"] == [{"kind": "bank", "status": "connected"}, {"kind": "mail", "status": "in_ai"}]
    assert [item["id"] for item in overview["own_default"]] == [COMPLIANCE]

  async def test_reports_a_failed_connection_read_as_unknown_never_as_missing(self, session: AsyncSession, tenant: Seeded) -> None:
    await insert_row(
      session, "skatteverket_tokens", company_id=tenant.company_id, user_id=tenant.user_id, access_token="t", expires_at=datetime(2027, 1, 1, tzinfo=UTC)
    )
    for table in ("bank_connections", "company_facts", "agreements"):
      await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_gone"))
    overview = await load_agents_overview(session, tenant.company_id)
    assert agent(overview, "month-end-close")["connections"] == [{"kind": "bank", "status": "unknown"}, {"kind": "skatteverket", "status": "connected"}]
    assert (overview["facts"], overview["agreements"]) == (0, 0)
    # No agent waits on Peppol: invoices go out by e-mail.
    assert agent(overview, "kreditfaktura-process")["connections"] == []

  async def test_says_what_the_company_chose_and_took_away(self, session: AsyncSession, tenant: Seeded) -> None:
    """Fortknox's own case: the page offers back what was removed."""
    own = await own_item(session, tenant)
    await choose(session, tenant, "quarterly-vat-review", COMPLIANCE, included=False)
    await choose(session, tenant, "quarterly-vat-review", PAYROLL, 1)
    await choose(session, tenant, own, VAT)
    overview = await load_agents_overview(session, tenant.company_id)
    vat = agent(overview, "quarterly-vat-review")
    assert [(item["id"], item["source"]) for item in vat["knowledge"]] == [(VAT, "default"), (PAYROLL, "added")]
    assert vat["removed"] == [COMPLIANCE]
    # A reference goes with its pack.
    assert [item["id"] for item in vat["references"]] == [f"{VAT}/vat-compliance-reference"]
    assert {id_: [item["id"] for item in items] for id_, items in overview["own_knowledge"].items()} == {own: [COMPLIANCE, VAT]}


@pytest.fixture
def arkiv(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  """What the archive's map answers: {"map": ...}, or raises {"error": ...}."""
  answer: dict[str, Any] = {"map": None}

  async def build(_session: AsyncSession, _company_id: Any) -> ArkivMap | None:
    if "error" in answer:
      raise answer["error"]
    return answer["map"]

  monkeypatch.setattr(agent_bundle, "build_arkiv_map", build)
  return answer


class TestLoadAgentBundle:
  async def test_inlines_knowledge_bodies_and_uses_the_client_specific_kvittojakten_workflow(
    self, session: AsyncSession, tenant: Seeded, arkiv: dict[str, Any]
  ) -> None:
    arkiv["error"] = RuntimeError("archive down")
    await bodies(session, accounting_compliance="# BFL", invoice_compliance="# Faktura")
    found = await load_agent_bundle(session, tenant.company_id, "kvittojakten", "chatgpt")
    assert found is not None
    assert found["workflow"]["slug"] == "kvittojakten-chatgpt"
    assert "## Your harness: ChatGPT" in found["workflow"]["body"]
    assert [(item["id"], item["body"]) for item in found["knowledge"]] == [(COMPLIANCE, "# BFL"), (INVOICE, "# Faktura")]
    assert [item["id"] for item in found["references"]] == [f"{COMPLIANCE}/bfl-bfnar", f"{INVOICE}/invoice-rules"]
    assert found["connections"] == [{"kind": "mail", "status": "in_ai"}, {"kind": "browser", "status": "in_ai"}]
    assert found["industry_sections"] == []
    knowledge = found["company_knowledge"]
    assert (knowledge["name"], knowledge["facts"], knowledge["documents"]) == (None, [], {"total": 0, "look_up": []})

  async def test_inlines_the_facts_this_agent_acts_on_in_its_order_with_agreements_only_when_it_reads_them(
    self, session: AsyncSession, tenant: Seeded, arkiv: dict[str, Any]
  ) -> None:
    agreement = {"record_ref": "agreement:1", "title": "Lån Almi", "kind": "loan", "counterparty": "Almi", "amount": 10417, "period": "monthly"}
    arkiv["map"] = {
      "company": {"name": "Arcim Technology AB", "org_number": "5595386219", "record_ref": "company:x"},
      "documents": {"total": 300, "by_group": {}, "latest": []},
      "agreements": [agreement],
      "company_facts": [
        {"predicate": "board", "label": "Styrelse", "value": "A, B", "valid_from": None},
        {"predicate": "accounting_method", "label": "Bokföringsmetod", "value": "Faktureringsmetoden", "valid_from": None},
        {"predicate": "vat_method", "label": "Redovisningsmetod", "value": "Kontantmetoden", "valid_from": "2025-10-09"},
      ],
      "waiting": {"questions": 0, "findings": 0},
      "how_to": ["Find: accounted_search_records"],
    }
    vat = (await bundle(session, tenant, "quarterly-vat-review"))["company_knowledge"]
    assert vat == {
      "name": "Arcim Technology AB",
      "org_number": "5595386219",
      "facts": [
        {"label": "Redovisningsmetod", "value": "Kontantmetoden", "valid_from": "2025-10-09"},
        {"label": "Bokföringsmetod", "value": "Faktureringsmetoden", "valid_from": None},
      ],
      "remembered": [],
      "documents": {"total": 300, "look_up": ["Find: accounted_search_records"]},
    }
    year_end = (await bundle(session, tenant, "year-end-close"))["company_knowledge"]
    assert [fact["label"] for fact in year_end["facts"]] == ["Bokföringsmetod", "Styrelse"]
    assert year_end["agreements"] == [agreement]
    # An own agent names no facts, and gets them all.
    own = (await bundle(session, tenant, await own_item(session, tenant)))["company_knowledge"]
    assert [fact["label"] for fact in own["facts"]] == ["Styrelse", "Bokföringsmetod", "Redovisningsmetod"]
    assert own["agreements"] == [agreement]

  async def test_reads_the_companys_own_archive(self, session: AsyncSession, tenant: Seeded) -> None:
    """Fortknox's own case: the map is not a stand-in."""
    company = await db.one(session, "SELECT name FROM companies WHERE id = :id", {"id": tenant.company_id})
    assert company is not None
    knowledge = (await bundle(session, tenant, "bookkeep"))["company_knowledge"]
    assert knowledge["name"] == company["name"]
    assert knowledge["documents"]["look_up"]

  async def test_returns_none_for_an_unknown_agent(self, session: AsyncSession, tenant: Seeded) -> None:
    theirs = await own_item(session, Seeded(tenant.user_id, await second_company(session, tenant), tenant.fiscal_period_id))
    for id_ in ("nope", "own/nope", f"own/{uuid4()}", theirs, await own_item(session, tenant, draft=True)):
      assert await load_agent_bundle(session, tenant.company_id, id_) is None


@pytest.mark.usefixtures("arkiv")
class TestRememberedFacts:
  async def remember(self, session: AsyncSession, tenant: Seeded, content: str, at: datetime | None, **over: Any) -> str:
    row = {"company_id": tenant.company_id, "kind": "fact", "content": content, "source": "user_taught", "created_at": at, **over}
    return await insert_row(session, "agent_memory", **row)

  async def test_dates_them_newest_first_and_leaves_out_those_a_newer_memory_replaced(self, session: AsyncSession, tenant: Seeded) -> None:
    first = await self.remember(session, tenant, "K2 vs K3-valet är ej beslutat.", datetime(2026, 6, 2, 8, tzinfo=UTC))
    newer = await self.remember(session, tenant, "Bolaget tillämpar K3.", datetime(2026, 9, 10, 8, tzinfo=UTC))
    await self.remember(session, tenant, "Ersatt.", datetime(2026, 12, 1, tzinfo=UTC), superseded_by=newer)
    remembered = (await bundle(session, tenant, "year-end-close"))["company_knowledge"]["remembered"]
    assert [(fact["fact_id"], fact["text"], (fact["saved_at"] or "")[:16]) for fact in remembered] == [
      (newer, "Bolaget tillämpar K3.", "2026-09-10T08:00"),
      (first, "K2 vs K3-valet är ej beslutat.", "2026-06-02T08:00"),
    ]
    assert all(fact.keys() == {"fact_id", "text", "saved_at"} for fact in remembered)

  async def test_says_who_saved_each_fact_by_name_or_that_the_account_is_gone_never_by_e_mail(self, session: AsyncSession, tenant: Seeded) -> None:
    gone = await insert_user(session)
    await session.execute(text("UPDATE profiles SET full_name = 'Anna Andersson' WHERE id = :u"), {"u": tenant.user_id})
    await session.execute(
      text("INSERT INTO profiles (id, email, deleted_at, anonymized_at) VALUES (:u, 'x@test.invalid', now(), now())"),
      {"u": gone},
    )
    await self.remember(session, tenant, "Bolaget tillämpar K3.", datetime(2026, 9, 10, tzinfo=UTC), created_by_user_id=tenant.user_id)
    await self.remember(session, tenant, "Hyran är 14 000 kr.", datetime(2026, 6, 2, tzinfo=UTC), created_by_user_id=gone)
    remembered = (await bundle(session, tenant, "year-end-close"))["company_knowledge"]["remembered"]
    who = [{key: value for key, value in fact.items() if key.startswith("created_by")} for fact in remembered]
    assert who == [{"created_by": "Anna Andersson"}, {"created_by_deleted": True}]

  async def test_still_starts_the_workflow_with_nothing_remembered_when_the_memory_read_fails(self, session: AsyncSession, tenant: Seeded) -> None:
    await session.execute(text("ALTER TABLE agent_memory RENAME TO agent_memory_gone"))
    found = await bundle(session, tenant, "year-end-close")
    assert found["company_knowledge"]["remembered"] == []
    assert found["workflow"]["body"]


class TestEffectiveKnowledge:
  async def test_keeps_defaults_in_order_drops_what_the_company_took_away_and_appends_what_it_added(self) -> None:
    choice = KnowledgeChoice(added=["vertical/bygg-hantverk", VAT], removed={COMPLIANCE})
    assert effective_knowledge([VAT, COMPLIANCE], choice) == [KnowledgeItem(VAT, "default"), KnowledgeItem("vertical/bygg-hantverk", "added")]
    assert effective_knowledge([VAT], None) == [KnowledgeItem(VAT, "default")]


@pytest.mark.usefixtures("arkiv")
class TestTheCompanyChoosesTheKnowledge:
  async def test_inlines_added_packs_within_the_budget_and_lists_what_does_not_fit_as_a_reference(self, session: AsyncSession, tenant: Seeded) -> None:
    await choose(session, tenant, "quarterly-vat-review", COMPLIANCE, included=False)
    await choose(session, tenant, "quarterly-vat-review", E_INVOICING, 1)
    await choose(session, tenant, "quarterly-vat-review", PAYROLL, 2)
    await bodies(session, vat="v" * 18_000, e_invoicing="e" * 9_000, payroll="p" * 9_000)
    found = await bundle(session, tenant, "quarterly-vat-review")
    assert [(item["id"], item["source"]) for item in found["knowledge"]] == [(VAT, "default"), (E_INVOICING, "added")]
    assert found["references"][0]["id"] == PAYROLL

  async def test_lists_a_whole_industry_pack_added_by_hand_as_a_reference_however_small(self, session: AsyncSession, tenant: Seeded) -> None:
    await bodies(session, vat="# Moms", accounting_compliance="# BFL")
    await insert_atom(session, PACK, "vertical", "Testbransch", "D", body="# Bransch")
    await insert_atom(session, "modifier/test", "modifier", "Testform", "D", body="# Form")
    await choose(session, tenant, "quarterly-vat-review", PACK)
    await choose(session, tenant, "quarterly-vat-review", "modifier/test", 1)
    found = await bundle(session, tenant, "quarterly-vat-review")
    assert [item["id"] for item in found["knowledge"]] == [VAT, COMPLIANCE]
    assert found["references"][:2] == [{"id": PACK, "title": "Testbransch"}, {"id": "modifier/test", "title": "Testform"}]

  async def test_inlines_knowledge_without_its_frontmatter_and_counts_only_the_text_against_the_budget(self, session: AsyncSession, tenant: Seeded) -> None:
    frontmatter = f"---\nname: swedish-vat\ndescription: {'x' * 4_000}\n---\n\n"
    await bodies(session, vat=f"{frontmatter}# Moms\n\n{'v' * 14_000}", accounting_compliance=f"{frontmatter}{'c' * 15_990}")
    found = await bundle(session, tenant, "quarterly-vat-review")
    assert [item["id"] for item in found["knowledge"]] == [VAT, COMPLIANCE]
    assert found["knowledge"][0]["body"].startswith("# Moms")
    assert not any("description:" in item["body"] for item in found["knowledge"])

  async def test_runs_an_own_agent_with_its_own_instruction_the_law_by_default_and_the_knowledge_chosen_for_it(
    self, session: AsyncSession, tenant: Seeded
  ) -> None:
    await bodies(session, vat="# Moms", accounting_compliance="# BFL")
    own = await own_item(session, tenant)
    await choose(session, tenant, own, VAT)
    found = await bundle(session, tenant, own)
    assert found["agent"] == {"id": own, "name": "Påminnelse"}
    assert found["workflow"] == {"slug": own, "version": None, "body": "# Steg"}
    assert [(item["id"], item["source"]) for item in found["knowledge"]] == [(COMPLIANCE, "default"), (VAT, "added")]
    assert found["connections"] == []

  async def test_inlines_the_companys_own_knowledge_given_to_a_flow_as_it_does_a_pack(self, session: AsyncSession, tenant: Seeded) -> None:
    await bodies(session, accounting_compliance="# BFL")
    own = await own_item(session, tenant)
    rules = await own_item(session, tenant, name="Våra SaaS-leverantörer", body="# Våra regler\n\n6540.", kind="rules")
    await choose(session, tenant, own, rules)
    found = await bundle(session, tenant, own)
    assert [(item["id"], item["tier"], item["source"]) for item in found["knowledge"]] == [(COMPLIANCE, "horizontal", "default"), (rules, "own", "added")]
    assert found["knowledge"][1]["title"] == "Våra SaaS-leverantörer"
    assert "6540" in found["knowledge"][1]["body"]


@pytest.mark.usefixtures("arkiv")
class TestIndustrySections:
  @pytest_asyncio.fixture(autouse=True)
  async def pack(self, session: AsyncSession, tenant: Seeded) -> None:
    await insert_atom(session, PACK, "vertical", "Testbransch", "D")

  async def test_inlines_only_the_sections_whose_areas_meet_the_flow_without_their_frontmatter(self, session: AsyncSession, tenant: Seeded) -> None:
    await profile(session, tenant, PACK)
    await bodies(session, invoice_compliance="# Faktura", vat="# Moms")
    await section(session, "fakturatexter", ["fakturering"], "---\nareas: [fakturering]\n---\n\n# Invoice text library")
    await section(session, "3-12", ["bokslut"])
    await section(session, "otaggad", None)
    await section(session, "avslagen", ["fakturering"], is_active=False)
    found = await bundle(session, tenant, "invoicing-rules")
    assert found["industry_sections"] == [{"id": f"{PACK}/fakturatexter", "title": "fakturatexter", "parent_id": PACK, "body": "# Invoice text library"}]
    assert f"{PACK}/3-12" not in [item["id"] for item in found["references"]]
    assert found["company"] == [{"id": PACK, "title": "Testbransch", "tier": "vertical"}]

  async def test_shares_the_budget_with_the_knowledge_and_lists_the_sections_that_do_not_fit_as_references(self, session: AsyncSession, tenant: Seeded) -> None:
    await profile(session, tenant, PACK)
    await bodies(session, year_end_closing="y" * 20_000, asset_accounting="", financial_reporting="")
    await section(session, "3-12", ["bokslut"], "a" * 6_000)
    await section(session, "aktivering", ["bokslut"], "b" * 6_000)
    found = await bundle(session, tenant, "year-end-close")
    assert [item["id"] for item in found["industry_sections"]] == [f"{PACK}/3-12"]
    assert found["references"][0] == {"id": f"{PACK}/aktivering", "title": "aktivering"}

  async def test_skips_the_sections_of_a_pack_that_is_switched_off(self, session: AsyncSession, tenant: Seeded) -> None:
    await profile(session, tenant, PACK)
    await section(session, "fakturatexter", ["fakturering"])
    assert len((await bundle(session, tenant, "invoicing-rules"))["industry_sections"]) == 1
    await session.execute(text("UPDATE agent_atom_registry SET is_active = false WHERE id = :id"), {"id": PACK})
    assert (await bundle(session, tenant, "invoicing-rules"))["industry_sections"] == []

  async def test_does_not_query_sections_without_profile_atoms_or_for_an_own_agent(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    statements: list[str] = []
    rows = db.rows

    async def recorded(session: AsyncSession, sql: str, params: Any = None) -> list[dict[str, Any]]:
      statements.append(sql)
      return await rows(session, sql, params)

    monkeypatch.setattr(db, "rows", recorded)
    await section(session, "fakturatexter", ["fakturering"])
    assert (await bundle(session, tenant, "invoicing-rules"))["industry_sections"] == []
    await profile(session, tenant, PACK)
    found = await bundle(session, tenant, await own_item(session, tenant))
    # An own agent has the company's packs to load, and no sections.
    assert (found["industry_sections"], [item["id"] for item in found["company"]]) == ([], [PACK])
    assert statements
    assert not any("parent_atom_id = ANY" in sql for sql in statements)

  async def test_names_each_agents_sections_in_the_overview_without_bodies(self, session: AsyncSession, tenant: Seeded) -> None:
    await profile(session, tenant, PACK)
    await section(session, "fakturatexter", ["fakturering"])
    await section(session, "e-tjanster", ["moms"])
    await section(session, "3-12", ["bokslut"])
    await section(session, "otaggad", None)
    overview = await load_agents_overview(session, tenant.company_id)
    assert agent(overview, "invoicing-rules")["industry_sections"] == [{"id": f"{PACK}/fakturatexter", "title": "fakturatexter", "parent_id": PACK}]
    sections = {a["id"]: [item["title"] for item in a["industry_sections"]] for a in overview["agents"]}
    assert sections["quarterly-vat-review"] == sections["month-end-close"] == ["e-tjanster"]
    assert sections["tax-planning"] == ["3-12"]
    assert sections["payroll-monthly"] == []
