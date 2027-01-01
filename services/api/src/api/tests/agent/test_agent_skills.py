"""The instructions a company's agents load (agent.api.02): ports of src/lib/agent-skills/__tests__/{agents,analyses,applicability,
catalog,registry}.test.ts and of the tests of single workflow texts. Every body is compared whole with Accounted's in
tests/parity/agent."""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.agent.context.wiki_views import MEMORY_PLACE_IN_APP
from api.agent.skills.agents import AGENTS, CONNECTION_SETTINGS, is_checkable
from api.agent.skills.applicability import SkillCompanyContext, skill_applies_to_company
from api.agent.skills.areas import AREAS
from api.agent.skills.atoms import load_atoms_as_skills, load_reference_by_id
from api.agent.skills.catalog import load_catalog_skill, load_skill_catalog
from api.agent.skills.registry import REGISTRY_SKILLS, has_todo_signal, skills_to_do_now
from api.agent.skills.types import Skill, SkillApplicability, skill_slug_from_uri, skill_uri
from api.agent.skills.workflows import analysis_skills, workflow_skills
from api.arkiv.predicates import predicate_def
from api.bookkeeping.mapping_engine import CAPITALIZATION_THRESHOLD_YEARS, get_capitalization_threshold
from api.closing.accruals.materiality import ACCRUAL_LIMIT_FROM_BFNAR_2025_2_SEK, ACCRUAL_LIMIT_SEK
from api.companies.entity_type import ENTITY_TYPES
from api.reconciliation import db
from api.tests.agent.conftest import insert_row, second_company
from api.tests.fixtures.pg import Seeded, scalar
from api.tests.integrity.knowledge_rows import insert_atom
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def workflow(slug: str) -> Skill:
  return next(skill for skill in workflow_skills if skill["slug"] == slug)


class TestAgentsManifest:
  def test_defines_every_curated_agent_and_nothing_else(self) -> None:
    assert sorted(AGENTS) == sorted(REGISTRY_SKILLS)

  @pytest.mark.asyncio
  async def test_points_only_at_atoms_that_exist_cores_at_top_level_and_references_below(self, session: AsyncSession) -> None:
    """Against the seeded registry, which holds only what an agent may read."""
    rows = await db.rows(session, "SELECT id, parent_atom_id FROM agent_atom_registry WHERE is_active AND mcp_exposed AND body <> ''")
    parents = {row["id"]: row["parent_atom_id"] for row in rows}
    for id_, agent in AGENTS.items():
      assert [parents.get(pack, "unknown") for pack in agent.knowledge] == [None] * len(agent.knowledge), id_
      assert [parents.get(reference) for reference in agent.references] == [r.rsplit("/", 1)[0] for r in agent.references], id_

  def test_gives_every_agent_at_least_one_area_from_the_fixed_set(self) -> None:
    for id_, agent in AGENTS.items():
      assert agent.areas, id_
      assert set(agent.areas) <= set(AREAS), id_

  def test_names_only_company_facts_that_exist(self) -> None:
    for id_, agent in AGENTS.items():
      assert all(predicate_def(fact) for fact in agent.facts), id_

  def test_gives_every_checkable_connection_a_settings_page(self) -> None:
    checkable = {c for agent in AGENTS.values() for c in agent.connections if is_checkable(c)}
    assert checkable == {"bank", "skatteverket"}
    assert all(CONNECTION_SETTINGS[c].startswith("/settings/") for c in checkable if is_checkable(c))


class TestAnalyses:
  def test_ships_three_analyses_loadable_like_any_built_in_skill(self) -> None:
    assert [s["slug"] for s in analysis_skills] == ["analys-manadsoversikt", "analys-kassaprognos", "analys-kostnadskoll"]
    for skill in analysis_skills:
      assert skill in workflow_skills
      assert (skill["itemKind"], skill["source"], skill["tier"]) == ("analysis", "accounted", "workflow")

  def test_builds_the_cash_forecast_from_its_tool_instead_of_recomputing_it_from_invoices_and_the_journal(self) -> None:
    body = workflow("analys-kassaprognos")["body"]
    assert "`gnubok_get_cash_forecast`" in body
    assert "räkna inte om den" in body
    for recomputed in ("gnubok_query_journal", "gnubok_list_invoices", "gnubok_list_supplier_invoices", "gnubok_list_uncategorized_transactions"):
      assert recomputed not in body

  def test_asks_for_a_dashboard_drawn_without_external_libraries_from_our_figures_only_and_changes_nothing(self) -> None:
    for skill in analysis_skills:
      for rule in ("artifact", "enkel SVG", "Använd bara belopp du hämtat från Fortknox", "Ändra ingenting i Fortknox"):
        assert rule in skill["body"]


def company(entity_type: Any, *, has_employees: bool = True, vat_registered: bool = True) -> SkillCompanyContext:
  return SkillCompanyContext(entity_type=entity_type, has_employees=has_employees, vat_registered=vat_registered)


class TestSkillAppliesToCompany:
  @pytest.mark.parametrize(
    ("entity_type", "ab", "ef"),
    [
      ("aktiebolag", True, False),
      ("enskild_firma", False, True),
      # Neither AB nor EF: form-specific skills stay hidden, "both" and untagged ones show. An ekonomisk förening files INK2 like
      # an aktiebolag, but AB skills speak of aktiekapital, ABL and aktieägare.
      ("ideell_forening", False, False),
      ("ekonomisk_forening", False, False),
      ("bostadsrattsforening", False, False),
    ],
  )
  def test_legal_form(self, entity_type: str, ab: bool, ef: bool) -> None:
    tags: list[SkillApplicability] = [{"entity_type": "AB"}, {"entity_type": "EF"}, {"entity_type": "both"}, {}]
    assert [skill_applies_to_company(tag, company(entity_type)) for tag in tags] == [ab, ef, True, True]

  def test_covers_every_legal_form_in_the_registry(self) -> None:
    assert sorted(ENTITY_TYPES) == ["aktiebolag", "bostadsrattsforening", "ekonomisk_forening", "enskild_firma", "ideell_forening"]

  # AB and EF are skill tags, never stored forms.
  @pytest.mark.parametrize("entity_type", [None, "", "handelsbolag", 42, "AB", "EF"])
  def test_does_not_filter_on_an_unresolved_form(self, entity_type: Any) -> None:
    assert skill_applies_to_company({"entity_type": "AB"}, company(entity_type))
    assert skill_applies_to_company({"entity_type": "EF"}, company(entity_type))

  def test_applies_a_skill_without_applicability_everywhere(self) -> None:
    assert all(skill_applies_to_company(None, company(form, has_employees=False, vat_registered=False)) for form in ENTITY_TYPES)

  def test_hides_an_employees_skill_until_the_company_has_an_employee(self) -> None:
    rule: SkillApplicability = {"entity_type": "both", "requires": ["employees"]}
    assert [skill_applies_to_company(rule, company("aktiebolag", has_employees=has)) for has in (False, True)] == [False, True]

  def test_hides_a_vat_skill_for_a_company_that_is_not_vat_registered(self) -> None:
    rule: SkillApplicability = {"entity_type": "both", "requires": ["vat_registered"]}
    assert [skill_applies_to_company(rule, company("enskild_firma", vat_registered=vat)) for vat in (False, True)] == [False, True]

  def test_ands_the_form_with_the_requirements(self) -> None:
    rule: SkillApplicability = {"entity_type": "AB", "requires": ["employees"]}
    assert not skill_applies_to_company(rule, company("aktiebolag", has_employees=False))
    assert not skill_applies_to_company(rule, company("enskild_firma"))
    assert skill_applies_to_company(rule, company("aktiebolag"))

  def test_shows_the_ab_year_end_close_to_an_aktiebolag_only(self) -> None:
    rule = workflow("year-end-close")["applicability"]
    assert rule["entity_type"] == "AB"
    assert [skill_applies_to_company(rule, company(form)) for form in ("aktiebolag", "enskild_firma", "ideell_forening")] == [True, False, False]

  def test_shows_every_shipped_skill_to_at_least_one_legal_form_of_a_fully_set_up_company(self) -> None:
    for skill in workflow_skills:
      assert any(skill_applies_to_company(skill.get("applicability"), company(form)) for form in ENTITY_TYPES), skill["slug"]


class TestRegistry:
  def test_tags_nothing_when_the_worklist_is_empty(self) -> None:
    assert skills_to_do_now({}) == skills_to_do_now({"book_transaction": 0, "verifikat_missing_document": 0}) == {}

  def test_tags_kvittojakten_when_a_verifikat_is_missing_its_document(self) -> None:
    assert skills_to_do_now({"verifikat_missing_document": 2}) == {"kvittojakten": 2}

  def test_adds_up_every_category_a_skill_answers(self) -> None:
    counts = {"book_transaction": 5, "book_skattekonto": 1, "verifikat_missing_document": 2, "inbox_document": 3, "reconciliation_due": 1}
    assert skills_to_do_now(counts) == {"bookkeep": 6, "kvittojakten": 5, "reconcile-month": 1}

  def test_ignores_categories_no_skill_answers(self) -> None:
    assert skills_to_do_now({"pending_operations": 4, "deadline_action": 1}) == {}

  def test_knows_which_skills_can_ever_be_all_done(self) -> None:
    assert [has_todo_signal("bookkeep"), has_todo_signal("year-end-close")] == [True, False]

  def test_never_calls_reconciliation_done_its_count_is_0_before_the_first_sign_off(self) -> None:
    assert has_todo_signal("reconcile-month") is False
    assert skills_to_do_now({"reconciliation_due": 2})["reconcile-month"] == 2


class TestSkillUri:
  @pytest.mark.parametrize("slug", ["month-end-close", "vertical/konsult-it", "own/1 å"])
  def test_reads_back_the_slug_it_wrote(self, slug: str) -> None:
    assert skill_slug_from_uri(skill_uri(slug)) == slug

  def test_encodes_the_slash_and_knows_no_other_uri(self) -> None:
    assert skill_uri("vertical/konsult-it") == "Accounted://skill/vertical%2Fkonsult-it"
    assert [skill_slug_from_uri(uri) for uri in ("Accounted://skill/", "https://x/y", "Accounted://skill/a%ff")] == [None, None, "a%ff"]


async def own(session: AsyncSession, tenant: Seeded, **values: Any) -> str:
  row = {"company_id": tenant.company_id, "created_by": tenant.user_id, "name": "Egen", "description": "D", "body": "Steg.", **values}
  return await insert_row(session, "company_skills", **row)


@pytest.mark.asyncio
class TestCatalog:
  async def test_loads_each_kvittojakten_body_by_its_client_slug_so_the_page_can_copy_it(self, session: AsyncSession, tenant: Seeded) -> None:
    skill = await load_catalog_skill(session, tenant.company_id, "kvittojakten-claude")
    assert skill is not None
    assert skill["slug"] == "kvittojakten-claude"
    assert "## Your harness: Claude" in skill["body"]
    assert "kvittojakten-claude" not in [item["slug"] for item in await load_skill_catalog(session, tenant.company_id)]

  async def test_lists_an_ai_saved_draft_for_the_page_but_never_hands_it_to_an_agent(self, session: AsyncSession, tenant: Seeded) -> None:
    slug = f"own/{await own(session, tenant, name='Utkast', draft=True)}"
    listed = next(item for item in await load_skill_catalog(session, tenant.company_id) if item["slug"] == slug)
    assert (listed["active"], listed["draft"], listed["shareStatus"]) == (False, True, "private")
    assert await load_catalog_skill(session, tenant.company_id, slug) is None
    shown = await load_catalog_skill(session, tenant.company_id, slug, include_inactive=True)
    assert shown is not None and shown["body"] == "Steg."

  @pytest.mark.parametrize("draft", [True, False])
  async def test_adds_who_saved_an_own_item_only_when_asked(self, session: AsyncSession, tenant: Seeded, draft: bool) -> None:
    await session.execute(text("UPDATE profiles SET full_name = 'Anna Andersson' WHERE id = :u"), {"u": tenant.user_id})
    slug = f"own/{await own(session, tenant, draft=draft)}"
    named = await load_catalog_skill(session, tenant.company_id, slug, include_inactive=True, with_creators=True)
    assert named is not None and named["createdBy"] == {"name": "Anna Andersson", "deleted": False}
    plain = await load_catalog_skill(session, tenant.company_id, slug, include_inactive=True)
    assert plain is not None and "createdBy" not in plain

  async def test_still_falls_back_to_references_for_unknown_slugs(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await load_catalog_skill(session, tenant.company_id, "horizontal/x/ref") is None
    await insert_atom(session, "horizontal/x", "horizontal", "X", "Pack.")
    await insert_atom(session, "horizontal/x/ref", "horizontal", "Ref", "Om ref.", body="# Ref", parent_atom_id="horizontal/x")
    reference = await load_catalog_skill(session, tenant.company_id, "horizontal/x/ref")
    assert reference is not None
    assert (reference["name"], reference["summary"], reference["tags"], reference["body"]) == ("Ref", "Om ref.", ["horizontal", "reference"], "# Ref")
    # The kill switch of the pack reaches its references.
    await session.execute(text("UPDATE agent_atom_registry SET mcp_exposed = false WHERE id = 'horizontal/x'"))
    assert await load_reference_by_id(session, "horizontal/x/ref") is None

  async def test_an_atom_is_active_when_general_or_chosen_and_says_where_it_is_installed(self, session: AsyncSession, tenant: Seeded) -> None:
    """Fortknox's own case: the TS tests mock the registry away."""
    for slug in ("installed", "profiled", "other"):
      await insert_atom(session, f"vertical/{slug}", "vertical", slug, "D")
    await insert_atom(session, "community/delad", "community", "Delad", "D")
    await insert_atom(session, "horizontal/tom", "horizontal", "Tom", "D", body="")
    await insert_atom(session, "horizontal/allman", "horizontal", "Allmän", "D")
    team = await scalar(session, "INSERT INTO teams (name, created_by, kind) VALUES ('Byrå', :u, 'byra') RETURNING id", u=tenant.user_id)
    await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": team, "c": tenant.company_id})
    installation = await insert_row(session, "company_skills", team_id=team, created_by=tenant.user_id, atom_id="vertical/installed")
    await insert_row(session, "agent_profiles", company_id=tenant.company_id, vertical_atoms=["vertical/profiled"])
    catalog = {item["slug"]: item for item in await load_skill_catalog(session, tenant.company_id)}
    assert {slug: catalog[f"vertical/{slug}"]["active"] for slug in ("installed", "profiled", "other")} == {"installed": True, "profiled": True, "other": False}
    assert catalog["vertical/installed"]["installations"] == [{"installation_id": installation, "scope": "team"}]
    assert (catalog["community/delad"]["source"], catalog["community/delad"]["active"]) == ("community", False)
    assert (catalog["horizontal/allman"]["source"], catalog["horizontal/allman"]["active"]) == ("accounted", True)
    assert "horizontal/tom" not in catalog

  async def test_an_own_item_carries_its_sharing_and_no_other_company_sees_it(self, session: AsyncSession, tenant: Seeded) -> None:
    sent_back = f"own/{await own(session, tenant, review_note='Ta bort telefonnumret')}"
    listed = {item["slug"]: item for item in await load_skill_catalog(session, tenant.company_id)}
    assert listed[sent_back]["reviewNote"] == "Ta bort telefonnumret"
    assert (listed[sent_back]["active"], listed[sent_back]["itemKind"]) == (True, "workflow")
    other = await second_company(session, tenant)
    assert sent_back not in [item["slug"] for item in await load_skill_catalog(session, other)]

  async def test_tags_a_pack_by_its_industry(self, session: AsyncSession) -> None:
    await insert_atom(session, "vertical/a", "vertical", "A", "Första meningen. " + "x" * 300)
    await session.execute(text("UPDATE agent_atom_registry SET sni_prefixes = '{62.010,63}' WHERE id = 'vertical/a'"))
    atom = next(skill for skill in await load_atoms_as_skills(session) if skill["slug"] == "vertical/a")
    assert (atom["tags"], atom["summary"]) == (["vertical", "sni-62"], "Första meningen.")
    assert atom["description"].endswith("x" * 300)


class TestBankReconciliationSkill:
  """The currency revaluation is about open invoices (1510/2440 against 3960/7960). The skill once said it also clears a
  difference on a foreign bank account, so an agent left a real one alone."""

  body = workflow("bank-reconciliation")["body"]

  def test_says_at_every_mention_that_it_is_about_invoices_not_bank_accounts(self) -> None:
    mentions = [line for line in self.body.split("\n") if "gnubok_run_currency_revaluation" in line]
    assert mentions
    for line in mentions:
      assert "customer and supplier invoices" in line
      assert re.search("not bank accounts|not revalue a bank account", line)

  def test_never_tells_an_agent_to_leave_a_difference_on_a_foreign_account_for_a_revaluation_to_clear(self) -> None:
    assert not re.search(r"(?i)phantom mismatch|FX accounts[^.\n]*(need|must be) revalu", self.body)
    assert "(FX accounts only)" not in self.body


class TestReconcileMonthSkill:
  """The bank bridge compares movements inside the window; bank.balance_check is the one comparison with the bank's balance."""

  body = workflow("reconcile-month")["body"]

  def test_says_the_bank_bridge_compares_movements_not_balances(self) -> None:
    assert "On a bank account the bridge compares movements inside the window, not balances" in self.body

  def test_never_stops_an_account_on_unexplained_difference_0_alone(self) -> None:
    assert "bank.balance_check" in next(line for line in self.body.split("\n") if "Stop working an account" in line)

  def test_explains_every_part_of_balance_check_its_date_and_its_refusals(self) -> None:
    for part in ("`unbooked`", "`before_history`", "`rest`", "`as_of`", "NO_BANK_BALANCE", "FOREIGN_CURRENCY_ACCOUNT", "NO_FISCAL_PERIOD"):
      assert part in self.body
    assert "When `as_of` is after the month end, say so plainly" in self.body

  def test_reads_the_bank_balance_on_the_sign_off_date_from_the_preview_and_its_warning_never_blocks(self) -> None:
    step4 = self.body[self.body.index("## Step 4: Sign off") : self.body.index("## Report")]
    for name in ("`bank_balance`", "`booked_balance`", "`before_history`", "`warning`", "BANK_BALANCE_DIFFERS", "NO_BANK_BALANCE"):
      assert name in step4
    assert "The warning never blocks" in step4


def sek(amount: int | Decimal) -> str:
  """29600 -> "29 600", as the skill writes amounts."""
  return f"{int(amount):,}".replace(",", " ")


AMOUNT = r"(?<!\d)(?<!\d )(\d{1,3}(?: \d{3})*) SEK"


class TestYearEndCloseSkill:
  """The agent reads the figures as text, the code holds them as numbers: these fail when the two drift apart."""

  body = workflow("year-end-close")["body"].replace("\u00a0", " ")

  def half_base_amounts(self) -> dict[int, str]:
    start = self.body.index("half a prisbasbelopp (")
    return {int(year): amount for amount, year in re.findall(rf"{AMOUNT} for (\d{{4}})", self.body[start : self.body.index(")", start)])}

  def test_the_k2_accrual_limits_are_the_two_the_code_applies(self) -> None:
    bullet = next(line for line in self.body.split("\n") if line.startswith("- Under K2,"))
    assert set(re.findall(AMOUNT, bullet)) == {sek(ACCRUAL_LIMIT_FROM_BFNAR_2025_2_SEK), sek(ACCRUAL_LIMIT_SEK)}

  def test_half_prisbasbelopp_matches_the_code_for_every_year_both_know(self) -> None:
    known = {year: amount for year, amount in self.half_base_amounts().items() if year in CAPITALIZATION_THRESHOLD_YEARS}
    assert known
    assert known == {year: sek(get_capitalization_threshold(year)) for year in known}

  def test_half_prisbasbelopp_covers_the_latest_year_the_code_knows(self) -> None:
    assert max(CAPITALIZATION_THRESHOLD_YEARS) in self.half_base_amounts()

  def test_does_not_call_readiness_the_scope_of_work(self) -> None:
    assert not re.search(r"(?i)readiness[^\n]*scope of work", self.body)
    assert "`ready: true` means the close can run, not that the bokslut is done" in self.step1()

  def test_points_to_the_bokslutsbilagor_checklist_in_step_1_and_in_the_tool_list(self) -> None:
    assert "gnubok_get_bokslutsbilagor" in self.step1()
    assert "checklist.items" in self.step1()
    assert "gnubok_get_bokslutsbilagor" in self.body[self.body.index("## Tools") :]

  def step1(self) -> str:
    return self.body[self.body.index("## Step 1: Readiness") : self.body.index("## Step 2")]


class TestCompanyFactsImportSkill:
  def test_says_where_the_user_sees_the_saved_facts(self) -> None:
    assert "Agenter > Minne" in MEMORY_PLACE_IN_APP
    assert "/wiki?view=memory" in MEMORY_PLACE_IN_APP
    assert MEMORY_PLACE_IN_APP in workflow("company-facts-import")["body"]


class TestStartCompanySkill:
  """It is served by the connector (`workflow` finds it)."""

  body = workflow("start-company")["body"]

  def test_never_asks_for_a_personnummer_in_the_chat(self) -> None:
    assert "Never ask for, repeat or store a personnummer in the chat" in self.body

  def test_names_only_the_actions_gnubok_formation_has(self) -> None:
    assert set(re.findall(r'action: "(\w+)"', self.body)) == {"save", "submitted", "setup", "status"}
