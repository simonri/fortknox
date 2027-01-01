"""What a company saved for its agents and the switch of their page (agent.api.02): ports of src/lib/agent-skills/__tests__/
{company-skills,flag}.test.ts and of the two cases of instruction-labels.test.ts that compare the page's texts with what the API
ships; the rest of both are in apps/web/src/lib/agent-skills."""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from api.agent.skills.atoms import load_atoms_as_skills, load_reference_by_id
from api.agent.skills.company_skills import CompanySkillRow, load_company_skill_rows, own_skill, resolve_own_skill
from api.agent.skills.creator_chat import clean_text
from api.agent.skills.flag import is_agents_page_enabled
from api.agent.skills.workflows import analysis_skills
from api.companies.attribution import Creator
from api.settings import Environment, settings
from api.tests.agent.conftest import insert_row, second_company
from api.tests.fixtures.pg import Seeded, scalar
from api.tests.integrity.knowledge_rows import insert_atom
from api.web_shell.nav_rollouts import nav_rollouts
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

REPOSITORY = Path(__file__).resolve().parents[6]
OWN: CompanySkillRow = {
  "id": "own-id",
  "company_id": "company-a",
  "team_id": None,
  "atom_id": None,
  "name": "Own",
  "description": "D",
  "body": "B",
  "share_status": "private",
  "created_by": "user",
  "updated_at": "",
  "reviewed_at": None,
  "published_atom_id": None,
  "draft": False,
  "kind": "workflow",
  "review_url": None,
  "review_note": None,
}


async def saved(session: AsyncSession, tenant: Seeded, **over: Any) -> str:
  values = {"company_id": tenant.company_id, "created_by": tenant.user_id, "name": "Egen", "description": "D", "body": "B", **over}
  return await insert_row(session, "company_skills", **values)


async def firm(session: AsyncSession, tenant: Seeded) -> Any:
  return await scalar(session, "INSERT INTO teams (name, created_by, kind) VALUES ('Byrå', :u, 'byra') RETURNING id", u=tenant.user_id)


@pytest.mark.asyncio
class TestTenantScopedSkillResolution:
  async def test_unions_only_the_selected_company_and_its_attached_firm(self, session: AsyncSession, tenant: Seeded) -> None:
    attached, other_firm = await firm(session, tenant), await firm(session, tenant)
    await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": attached, "c": tenant.company_id})
    own = await saved(session, tenant)
    team_skill = await saved(session, tenant, company_id=None, team_id=attached)
    await saved(session, tenant, company_id=None, team_id=other_firm)
    other_company = await second_company(session, tenant)
    others = await saved(session, tenant, company_id=other_company)
    assert [row["id"] for row in await load_company_skill_rows(session, tenant.company_id)] == [team_skill, own]
    assert [row["id"] for row in await load_company_skill_rows(session, other_company)] == [others]

  async def test_does_not_resolve_a_guessed_private_slug_from_another_tenant(self, session: AsyncSession, tenant: Seeded) -> None:
    own = await saved(session, tenant)
    foreign = await saved(session, tenant, company_id=await second_company(session, tenant))
    resolved = await resolve_own_skill(session, tenant.company_id, f"own/{own}")
    assert resolved is not None
    assert resolved["body"] == "B"
    for slug in (f"own/{foreign}", f"own/{uuid4()}", "own/other-tenant", own):
      assert await resolve_own_skill(session, tenant.company_id, slug) is None

  async def test_keeps_ai_saved_drafts_from_ais_and_a_shared_item_usable_to_its_own_author(self) -> None:
    assert own_skill({**OWN, "draft": True}) is None
    plain = own_skill(OWN)
    assert plain is not None
    assert plain["slug"] == "own/own-id"
    assert "createdBy" not in plain
    named = own_skill(OWN, {"user": Creator(name="Anna Andersson", deleted=False)})
    assert named is not None
    assert named["createdBy"] == {"name": "Anna Andersson", "deleted": False}
    unread = own_skill(OWN, {})
    assert unread is not None
    assert unread["createdBy"] == {"name": None, "deleted": False}
    for status in ("submitted", "published"):
      shared = own_skill({**OWN, "share_status": status})
      assert shared is not None
      assert shared["slug"] == "own/own-id"


@pytest.mark.asyncio
class TestRegistryKillSwitch:
  async def test_checks_current_active_state_on_every_load(self, session: AsyncSession) -> None:
    await insert_atom(session, "community/test", "community", "T", "D")
    assert "community/test" in [atom["slug"] for atom in await load_atoms_as_skills(session)]
    await session.execute(text("UPDATE agent_atom_registry SET is_active = false WHERE id = 'community/test'"))
    assert "community/test" not in [atom["slug"] for atom in await load_atoms_as_skills(session)]

  async def test_does_not_allow_a_reference_to_bypass_a_disabled_parent(self, session: AsyncSession) -> None:
    await insert_atom(session, "horizontal/test", "horizontal", "T", "D")
    await insert_atom(session, "horizontal/test/ref", "horizontal", "Ref", "D", parent_atom_id="horizontal/test")
    assert await load_reference_by_id(session, "horizontal/test/ref") is not None
    await session.execute(text("UPDATE agent_atom_registry SET is_active = false WHERE id = 'horizontal/test'"))
    assert await load_reference_by_id(session, "horizontal/test/ref") is None


class TestIsAgentsPageEnabled:
  @pytest.fixture(autouse=True)
  def hosted_production(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENV", Environment.production)
    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    monkeypatch.setattr(settings, "AGENTS_PAGE_COMPANY_IDS", "")

  def test_hides_the_page_in_hosted_production_when_no_companies_are_listed(self, monkeypatch: pytest.MonkeyPatch) -> None:
    for unset in ("", "  "):
      monkeypatch.setattr(settings, "AGENTS_PAGE_COMPANY_IDS", unset)
      assert is_agents_page_enabled("company-a") is False

  def test_shows_it_outside_production_and_self_hosted_when_no_companies_are_listed(self, monkeypatch: pytest.MonkeyPatch) -> None:
    for elsewhere in (Environment.testing, Environment.development):
      monkeypatch.setattr(settings, "ENV", elsewhere)
      assert is_agents_page_enabled("company-a") is True
    monkeypatch.setattr(settings, "ENV", Environment.production)
    monkeypatch.setattr(settings, "SELF_HOSTED", "true")
    assert is_agents_page_enabled("company-a") is True

  def test_shows_it_to_listed_companies_only_or_to_everyone_with_star(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AGENTS_PAGE_COMPANY_IDS", "company-a, company-b")
    assert is_agents_page_enabled("company-b") is True
    assert is_agents_page_enabled("company-c") is False
    assert is_agents_page_enabled(None) is False
    monkeypatch.setattr(settings, "AGENTS_PAGE_COMPANY_IDS", "*")
    assert is_agents_page_enabled("company-c") is True

  def test_reaches_the_web_app_per_company(self, monkeypatch: pytest.MonkeyPatch) -> None:
    """The half of isAgentItemPageEnabled's cases that is the switches' own: the page gets their answers for its company."""
    monkeypatch.setattr(settings, "AGENTS_PAGE_COMPANY_IDS", "company-a")
    monkeypatch.setattr(settings, "AGENT_PICTURE_COMPANY_IDS", "company-b")
    answers = {id_: nav_rollouts(id_) for id_ in ("company-a", "company-b", "company-c", None)}
    assert {id_: (flags["agentsEnabled"], flags["agentPictureEnabled"]) for id_, flags in answers.items()} == {
      "company-a": (True, False),
      "company-b": (False, True),
      "company-c": (False, False),
      None: (False, False),
    }

  def test_no_api_route_reads_the_switch_itself(self) -> None:
    """An own item is listed, saved, changed, shared and removed whatever it says."""
    routes = [file for file in (REPOSITORY / "services/api/src/api").rglob("*endpoints.py") if "tests" not in file.parts]
    assert len(routes) > 100
    assert [file.name for file in routes if "is_agents_page_enabled" in file.read_text()] == []


@pytest.mark.parametrize(
  ("written", "max_length", "kept"),
  [
    ("  # {Steg}\n\n1. <b>Läs</b>\t`saldot`.\u00a0 ", 100, "# Steg 1. bLäs/b saldot."),
    ("ett två tre", 4, "ett"),
    ("\ufeffab\u0085c", 9, "ab\u0085c"),
    ("a\U0001f600b", 3, "a\U0001f600"),
    ("``", 5, ""),
  ],
)
def test_clean_text_strips_what_the_validator_rejects_and_collapses_whitespace(written: str, max_length: int, kept: str) -> None:
  """Fortknox's own case: the TS only reaches cleanText through buildOwnSkill. Expected values from the TS function."""
  assert clean_text(written, max_length) == kept


class TestInstruktionerLabels:
  def test_gives_every_analysis_a_name_and_summary_in_both_languages_the_swedish_ones_equal_to_what_the_ai_is_served(self) -> None:
    sv, en = (json.loads((REPOSITORY / f"apps/web/src/messages/{language}.json").read_text())["skills_registry"]["analyses"] for language in ("sv", "en"))
    assert analysis_skills
    for skill in analysis_skills:
      assert sv[skill["slug"]] == {"name": skill["name"], "summary": skill["summary"]}
      assert en[skill["slug"]]["name"]
      assert en[skill["slug"]]["summary"]
