"""What a company can give its agents to know (agent.api.03): port of src/lib/agent-skills/__tests__/knowledge-choices.test.ts.
`generalFolders` of the TS groups the same options by tier (groupKnowledge, agent.api.16); here the general packs are the
options of tier horizontal."""

from pathlib import Path
from typing import Any, Final, get_args
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent.skills.agents import AGENTS, OWN_AGENT_KNOWLEDGE
from api.agent.skills.knowledge_choices import (
  PACK_LEGAL_FORMS,
  PACK_WRITTEN_FOR,
  KnowledgeOption,
  agent_defaults,
  apply_knowledge_choice,
  load_knowledge_options,
  own_knowledge_id,
  pack_fits_form,
)
from api.common.shared_types import EntityType
from api.companies.entity_type import UnknownEntityTypeError
from api.tests.agent.conftest import scalars
from api.tests.fixtures.pg import Seeded
from api.tests.integrity.knowledge_rows import insert_atom, insert_skill
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SKILLS: Final = Path(__file__).resolve().parents[6] / ".claude/skills"
FORMS: Final[tuple[EntityType, ...]] = get_args(EntityType.__value__)
ASSOCIATIONS: Final[tuple[EntityType, ...]] = ("ideell_forening", "ekonomisk_forening", "bostadsrattsforening")
ACCOUNTING_LAW = "horizontal/swedish-accounting-compliance"
VAT = "horizontal/swedish-vat"
EF_PACK = "horizontal/swedish-ef-skatteplanering"
AB_PACK = "horizontal/swedish-tax-planning"
SRU_PACK = "horizontal/swedish-sru-filing"
HOLDING = "modifier/holding-ab"
FMB = "modifier/single-shareholder-ab-fmb"
# Every general pack the product ships, by name.
GENERAL = [
  ACCOUNTING_LAW,
  "horizontal/swedish-asset-accounting",
  "horizontal/swedish-cash-register",
  "horizontal/swedish-daily-bookkeeping",
  "horizontal/swedish-e-invoicing",
  EF_PACK,
  "horizontal/swedish-financial-reporting",
  "horizontal/swedish-inventory",
  "horizontal/swedish-invoice-compliance",
  "horizontal/swedish-k3-k4-judgment",
  "horizontal/swedish-payroll",
  "horizontal/swedish-project-accounting",
  "horizontal/swedish-sie-import-export",
  SRU_PACK,
  AB_PACK,
  "horizontal/swedish-travel-expenses",
  VAT,
  "horizontal/swedish-year-end-closing",
]
ALL = [*GENERAL, HOLDING, "modifier/mixed-verksamhet", FMB, "vertical/konsult-it"]


def without(ids: list[str], *left: str) -> list[str]:
  return [id_ for id_ in ids if id_ not in left]


def skill_text(pack: str) -> str:
  return (SKILLS / pack.removeprefix("horizontal/") / "SKILL.md").read_text()


async def own(session: AsyncSession, tenant: Seeded, **over: Any) -> UUID:
  return await insert_skill(session, **{"company_id": tenant.company_id, "created_by": tenant.user_id, "name": "Own", "description": "D", "body": "B", **over})


@pytest.mark.asyncio
class TestAgentDefaults:
  async def test_gives_a_curated_agent_its_declared_knowledge(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await agent_defaults(session, tenant.company_id, "bookkeep") == AGENTS["bookkeep"].knowledge

  async def test_gives_an_own_agent_the_accounting_law(self, session: AsyncSession, tenant: Seeded) -> None:
    flow = await own(session, tenant)
    assert await agent_defaults(session, tenant.company_id, f"own/{flow}") == OWN_AGENT_KNOWLEDGE == (ACCOUNTING_LAW,)

  async def test_knows_no_draft_or_unknown_agent(self, session: AsyncSession, tenant: Seeded) -> None:
    draft = await own(session, tenant, draft=True)
    for agent in (f"own/{draft}", f"own/{uuid4()}", "nope"):
      assert await agent_defaults(session, tenant.company_id, agent) is None


@pytest.mark.asyncio
class TestOwnKnowledge:
  async def test_lists_the_companys_added_knowledge_after_the_packs_never_its_flows_or_drafts(self, session: AsyncSession, tenant: Seeded) -> None:
    rules = await own(session, tenant, name="Våra regler", description="Hur vi gör.", kind="rules")
    await own(session, tenant, kind="workflow")
    await own(session, tenant, kind="rules", draft=True)
    options = await load_knowledge_options(session, tenant.company_id)
    assert {"horizontal", "vertical", "modifier"} >= {option["tier"] for option in options[:-1]}
    assert options[-1] == {"id": f"own/{rules}", "tier": "own", "title": "Våra regler", "summary": "Hur vi gör.", "version": None, "reviewed_at": None}

  async def test_reads_own_uuid_as_own_knowledge_and_nothing_else(self) -> None:
    rules = str(uuid4())
    assert own_knowledge_id(f"own/{rules}") == rules
    assert own_knowledge_id(VAT) is None
    assert own_knowledge_id("own/not-a-uuid") is None

  async def test_adds_own_knowledge_as_its_own_row_and_takes_it_away_by_deleting_it(self, session: AsyncSession, tenant: Seeded) -> None:
    rules, flow = await own(session, tenant, kind="rules"), await own(session, tenant)
    for agent in (f"own/{flow}", "bookkeep"):
      await apply_knowledge_choice(session, tenant.company_id, agent, OWN_AGENT_KNOWLEDGE, "add", f"own/{rules}")
      rows = await session.execute(text("SELECT company_id, agent_id, atom_id, own_skill_id, included FROM company_agent_knowledge"))
      assert [tuple(row) for row in rows] == [(tenant.company_id, agent, None, rules, True)]
      await apply_knowledge_choice(session, tenant.company_id, agent, OWN_AGENT_KNOWLEDGE, "remove", f"own/{rules}")
      assert await scalars(session, "SELECT agent_id FROM company_agent_knowledge") == []


@pytest.mark.asyncio
class TestPacksByLegalForm:
  @pytest_asyncio.fixture(autouse=True)
  async def _packs(self, session: AsyncSession) -> None:
    """The registry holds the packs of ALL, one that is off, one that is not offered and a reference."""
    await session.execute(text("UPDATE agent_atom_registry SET is_active = false"))
    for atom_id in ALL:
      await session.execute(text("DELETE FROM agent_atom_registry WHERE parent_atom_id = :id OR id = :id"), {"id": atom_id})
    for atom_id in reversed(ALL):
      await insert_atom(session, atom_id, atom_id.split("/")[0], atom_id, "D.")
    await insert_atom(session, "vertical/t-off", "vertical", "Av", "D.", is_active=False)
    await insert_atom(session, "vertical/t-hidden", "vertical", "Dold", "D.", mcp_exposed=False)
    await insert_atom(session, f"{VAT}/t-reference", "horizontal", "Referens", "D.", parent_atom_id=VAT)

  async def options_for(self, session: AsyncSession, tenant: Seeded, form: EntityType) -> list[KnowledgeOption]:
    await session.execute(text("UPDATE companies SET entity_type = :form WHERE id = :c"), {"form": form, "c": tenant.company_id})
    return await load_knowledge_options(session, tenant.company_id)

  async def ids_for(self, session: AsyncSession, tenant: Seeded, form: EntityType) -> list[str]:
    """By name within their tier: the database's collation decides where a hyphen sorts."""
    return [option["id"] for option in sorted(await self.options_for(session, tenant, form), key=lambda option: option["id"])]

  async def general_for(self, session: AsyncSession, tenant: Seeded, form: EntityType) -> list[str]:
    return sorted(option["id"] for option in await self.options_for(session, tenant, form) if option["tier"] == "horizontal")

  async def test_never_offers_an_enskild_firma_or_a_forening_the_aktiebolag_only_packs(self, session: AsyncSession, tenant: Seeded) -> None:
    for form in ("enskild_firma", "ideell_forening"):
      assert without(await self.ids_for(session, tenant, form), *GENERAL) == ["modifier/mixed-verksamhet", "vertical/konsult-it"]

  async def test_offers_an_aktiebolag_every_pack_but_the_one_for_enskild_firma(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await self.ids_for(session, tenant, "aktiebolag") == without(ALL, EF_PACK)
    assert await self.general_for(session, tenant, "aktiebolag") == without(GENERAL, EF_PACK)
    tiers = [option["tier"] for option in await load_knowledge_options(session, tenant.company_id)]
    assert tiers == sorted(tiers)

  async def test_offers_an_enskild_firma_the_pack_written_for_it_and_none_written_for_aktiebolag(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await self.ids_for(session, tenant, "enskild_firma") == without(ALL, AB_PACK, SRU_PACK, HOLDING, FMB)
    assert await self.general_for(session, tenant, "enskild_firma") == without(GENERAL, AB_PACK, SRU_PACK)

  async def test_offers_a_form_no_text_names_every_general_pack(self, session: AsyncSession, tenant: Seeded) -> None:
    for form in ASSOCIATIONS:
      assert await self.ids_for(session, tenant, form) == without(ALL, HOLDING, FMB)
      assert await self.general_for(session, tenant, form) == GENERAL

  async def test_fails_instead_of_guessing_when_the_legal_form_is_unknown(self, session: AsyncSession) -> None:
    with pytest.raises(UnknownEntityTypeError):
      await load_knowledge_options(session, uuid4())

  async def test_a_pack_without_a_title_goes_by_its_id_and_a_long_description_is_cut(self, session: AsyncSession, tenant: Seeded) -> None:
    await session.execute(text("UPDATE agent_atom_registry SET description = :d, version = 3 WHERE id = :id"), {"d": "ord " * 60, "id": VAT})
    vat = next(option for option in await self.options_for(session, tenant, "aktiebolag") if option["id"] == VAT)
    assert (vat["tier"], vat["title"], vat["version"]) == ("horizontal", VAT, 3)
    assert vat["summary"].endswith("ord…")
    assert len(vat["summary"]) <= 160


class TestPackFitsForm:
  def test_a_pack_without_a_legal_form_tag_fits_every_form(self) -> None:
    assert pack_fits_form("vertical/bygg-hantverk", "enskild_firma")
    assert not pack_fits_form(HOLDING, "enskild_firma")
    assert pack_fits_form(HOLDING, "aktiebolag")

  @pytest.mark.parametrize(("pack", "own_form", "other_form"), [
    (EF_PACK, "enskild_firma", "aktiebolag"), (AB_PACK, "aktiebolag", "enskild_firma"), (SRU_PACK, "aktiebolag", "enskild_firma"),
  ])  # fmt: skip
  def test_answers_pack_by_pack(self, pack: str, own_form: EntityType, other_form: EntityType) -> None:
    assert pack_fits_form(pack, own_form)
    assert not pack_fits_form(pack, other_form)
    assert all(pack_fits_form(pack, form) for form in ASSOCIATIONS)

  def test_every_other_pack_fits_as_its_company_form_says(self) -> None:
    for pack in without(ALL, EF_PACK, AB_PACK, SRU_PACK):
      for form in FORMS:
        assert pack_fits_form(pack, form) == (form in PACK_LEGAL_FORMS.get(pack, FORMS)), (pack, form)

  def test_lists_the_products_general_packs(self) -> None:
    assert [pack.removeprefix("horizontal/") for pack in GENERAL] == sorted(path.name for path in SKILLS.glob("swedish-*"))

  @pytest.mark.asyncio
  async def test_ties_a_pack_to_a_form_only_where_its_own_text_names_that_form(self, session: AsyncSession) -> None:
    """The sentences each tie rests on. A pack whose text changes its scope fails here, so the tie is looked at again."""
    assert PACK_WRITTEN_FOR == {EF_PACK: ("enskild_firma",), SRU_PACK: ("aktiebolag",), AB_PACK: ("aktiebolag",)}
    assert await scalars(session, "SELECT id FROM agent_atom_registry WHERE id = ANY(:ids) ORDER BY id", ids=list(PACK_WRITTEN_FOR)) == [
      EF_PACK,
      SRU_PACK,
      AB_PACK,
    ]
    assert "Swedish tax planning for enskild firma (sole proprietorship)." in skill_text(EF_PACK)
    assert "# Swedish Tax Planning for Enskild Firma" in skill_text(EF_PACK)
    assert "for AB planning use `swedish-tax-planning`" in skill_text(EF_PACK)
    assert "Scope: AB only; for enskild firma tax planning use swedish-ef-skatteplanering." in skill_text(AB_PACK)
    assert "this skill is **AB-only**" in skill_text(AB_PACK)
    assert "use the sister skill `swedish-ef-skatteplanering`" in skill_text(AB_PACK)
    assert "Swedish SRU file generation for Skatteverket digital tax filing (INK2, INK2R, INK2S declarations for aktiebolag)." in skill_text(SRU_PACK)
