"""Port of src/lib/modules/__tests__/capabilities.test.ts at the f55bc8614 pin (58 cases, 58 ported).

The resolver is pure, so its cases run without a database. The loader's per-table Supabase mock becomes rows in the
test database (each company's creation-time trial grants are cleared first, so a case sees exactly the grants it
inserts); the mock's table and select-column records become a spy on session.execute that keeps the SQL it ran, and a
table's `{error}` is that read raising. The company_capability_grant_rows RPC is the module-level read in
api.companies.capabilities, spied or failed the same way.

BOLAGET_COMPANY_IDS is read by src/lib/env/commitments-switch.ts, which platform ports (stubs/tenancy.csv): the cases
replace api.common.commitments_switch.commitments_enabled_for with a fake rollout list, as the TS stubbed the env
(parsing the variable is platform's test). User-visible resolutions carry Fortknox's brand: FORTKNOX_CONNECTOR_KEY,
the deployment's support address (get_branding().support_email) and FORTKNOX_BOLAGET_COMPANY_IDS.
"""

import dataclasses
import json
import re
from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pytest
from api.common import commitments_switch
from api.companies import capabilities as has_capability
from api.companies.branding_config import get_branding
from api.companies.entitlement_keys import CAPABILITY, CapabilityKey
from api.companies.modules.capabilities import (
  AVAILABILITY_STATUSES,
  CAPABILITY_REASONS,
  PACKAGE_REASONS,
  PART_REASONS,
  CapabilityInputs,
  CompanyCapabilities,
  CompanyRow,
  EntitlementsRead,
  ModuleCapability,
  ModulePartCapability,
  PackageCapability,
  capability_digest,
  capability_inputs_from_entitlements,
  capability_surface,
  capability_surface_without_company,
  load_company_capabilities,
  published_capabilities,
  resolve_capabilities,
)
from api.companies.modules.manifest import MODULES
from api.companies.modules.packages import PACKAGE_CONFIG_KEYS, PACKAGES, package_for_module
from api.companies.profiles import StoredProfile
from api.settings import Environment, settings
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

MODULE_KEYS: list[CapabilityKey] = [CAPABILITY.ai, CAPABILITY.bank_sync, CAPABILITY.skatteverket, CAPABILITY.collections]

_UNSET: Any = object()


def inputs(**overrides: Any) -> CapabilityInputs:
  base = CapabilityInputs(
    jurisdiction="SE",
    ledger_currency="SEK",
    entity_type="aktiebolag",
    pays_salaries=None,
    entitled=frozenset(MODULE_KEYS),
    disabled=frozenset(),
    self_hosted=False,
  )
  return dataclasses.replace(base, **overrides)


def all_but(*keys: str) -> frozenset[str]:
  return frozenset(k for k in MODULE_KEYS if k not in keys)


# Avtal och åtaganden, a part of year-end switched on company by company, when it is on.
COMMITMENTS_ON: ModulePartCapability = {
  "id": "commitments",
  "name": "Agreements and commitments",
  "name_sv": "Avtal och åtaganden",
  "status": "active",
  "reasons": [],
  "resolution": None,
}

# Every case the TS ran with every module key a CapabilityInputs worst case turns off.
WORST_NO = dict(jurisdiction="NO", entitled=frozenset(), disabled=frozenset(MODULE_KEYS), entity_type=None)


def module_of(result: CompanyCapabilities, module_id: str) -> ModuleCapability:
  for m in result["modules"]:
    if m["id"] == module_id:
      return m
  raise AssertionError(f"no module {module_id}")


def package_of(result: CompanyCapabilities, package_id: str) -> PackageCapability:
  for p in result["packages"]:
    if p["id"] == package_id:
      return p
  raise AssertionError(f"no package {package_id}")


def matches(actual: Any, expected: dict[str, Any]) -> None:
  """toMatchObject: every expected key equals the actual one."""
  assert {k: actual[k] for k in expected} == expected


class TestResolveCapabilities:
  def test_reports_every_module_once_in_manifest_order_with_its_manifest_copy_all_active_for_a_fully_entitled_aktiebolag(self) -> None:
    result = resolve_capabilities(inputs())
    assert result["jurisdiction"] == "SE"
    assert result["ledger_currency"] == "SEK"
    assert [m["id"] for m in result["modules"]] == [m.id for m in MODULES]
    for d in MODULES:
      assert module_of(result, d.id) == {
        "id": d.id,
        "kind": d.kind,
        "name": d.name,
        "name_sv": d.name_sv,
        "summary": d.summary,
        "depends_on": list(d.depends_on),
        "status": "active",
        "reasons": [],
        "resolution": None,
        "parts": [COMMITMENTS_ON] if d.id == "year-end" else [],
        "package": package_for_module(d.id),
        "availability": "on",
      }

  def test_reports_a_module_whose_plan_capability_is_missing_as_needs_plan_and_does_not_pass_a_plan_gate_on_to_its_dependents(self) -> None:
    result = resolve_capabilities(inputs(entitled=all_but(CAPABILITY.bank_sync, CAPABILITY.ai)))
    matches(module_of(result, "bank-feed"), {"status": "needs_plan", "reasons": ["needs_plan"], "resolution": "Upgrade the plan to use Bank feed."})
    matches(module_of(result, "agent"), {"status": "needs_plan", "reasons": ["needs_plan"]})
    # Payment files need no bank feed: payments stays active.
    matches(module_of(result, "payments"), {"status": "active", "reasons": []})

  def test_reports_a_module_the_company_disabled_as_off_and_its_dependents_as_off_through_the_dependency(self) -> None:
    result = resolve_capabilities(inputs(disabled=frozenset([CAPABILITY.bank_sync])))
    matches(
      module_of(result, "bank-feed"),
      {"status": "off", "reasons": ["disabled_by_company"], "resolution": "Bank feed is turned off for this company."},
    )
    matches(
      module_of(result, "payments"),
      {"status": "off", "reasons": ["dependency_unavailable"], "resolution": "Payments needs Bank feed, which is turned off for this company."},
    )
    assert module_of(result, "transactions")["status"] == "active"

  def test_ranks_needs_plan_over_off_and_lists_every_reason_in_precedence_order(self) -> None:
    result = resolve_capabilities(inputs(entitled=all_but(CAPABILITY.bank_sync), disabled=frozenset([CAPABILITY.bank_sync])))
    matches(
      module_of(result, "bank-feed"),
      {"status": "needs_plan", "reasons": ["needs_plan", "disabled_by_company"], "resolution": "Upgrade the plan to use Bank feed."},
    )
    # Disabled is what makes the module absent for its dependents, plan or no plan.
    matches(module_of(result, "payments"), {"status": "off", "reasons": ["dependency_unavailable"]})

  def test_reports_every_country_bound_block_as_unsupported_outside_its_jurisdictions_ranks_it_over_the_plan_and_lists_the_dependency_last(self) -> None:
    result = resolve_capabilities(inputs(jurisdiction="NO", entitled=all_but(CAPABILITY.bank_sync)))
    for m in result["modules"]:
      d = next(d for d in MODULES if d.id == m["id"])
      if d.kind == "kernel" or len(d.jurisdictions) == 0:
        assert m["status"] == "active", m["id"]
      else:
        assert m["status"] == "unsupported", m["id"]
        assert m["reasons"][0] == "unsupported_country", m["id"]
    matches(
      module_of(result, "bank-feed"),
      {"reasons": ["unsupported_country", "needs_plan", "dependency_unavailable"], "resolution": "Bank feed is available only for companies in SE."},
    )
    matches(module_of(result, "byra"), {"status": "active", "reasons": []})

  def test_keeps_the_kernels_active_whatever_the_inputs_say(self) -> None:
    result = resolve_capabilities(inputs(**WORST_NO))
    for module_id in ("platform", "ledger"):
      matches(module_of(result, module_id), {"status": "active", "reasons": [], "resolution": None})

  def test_tells_a_self_host_to_add_a_connector_key_instead_of_upgrading_a_plan(self) -> None:
    result = resolve_capabilities(inputs(self_hosted=True, entitled=all_but(CAPABILITY.skatteverket)))
    assert re.search(r"connector key \(FORTKNOX_CONNECTOR_KEY\)", module_of(result, "skatteverket")["resolution"] or "")

  def test_writes_every_resolution_as_one_dash_free_english_sentence_and_only_for_a_module_that_is_not_active(self) -> None:
    worst = [
      inputs(**WORST_NO),
      inputs(entitled=frozenset(), disabled=frozenset(MODULE_KEYS), entity_type="enskild_firma"),
      inputs(self_hosted=True, entitled=frozenset()),
    ]
    for case in worst:
      for m in resolve_capabilities(case)["modules"]:
        if m["status"] == "active":
          assert m["resolution"] is None, m["id"]
          continue
        resolution = m["resolution"]
        assert resolution is not None and re.fullmatch(r"[A-Z][^\n]*\.", resolution), m["id"]
        assert not re.search(r"\.\s", resolution[:-1]), m["id"]
        assert not re.search("[–—]", resolution), m["id"]
        assert len(m["reasons"]) > 0, m["id"]
        for r in m["reasons"]:
          assert r in CAPABILITY_REASONS, m["id"]


class TestPayrollOfferRule:
  """The payroll offer rule (the only legal-form gate today)."""

  def test_offers_payroll_to_every_legal_person(self) -> None:
    for entity_type in ("aktiebolag", "ekonomisk_forening", "ideell_forening"):
      assert module_of(resolve_capabilities(inputs(entity_type=entity_type)), "payroll")["status"] == "active", entity_type

  def test_reports_payroll_unsupported_for_an_enskild_firma_that_does_not_pay_salaries_with_the_way_to_turn_it_on(self) -> None:
    payroll = module_of(resolve_capabilities(inputs(entity_type="enskild_firma", pays_salaries=False)), "payroll")
    assert payroll["status"] == "unsupported"
    assert payroll["reasons"] == ["unsupported_legal_form"]
    assert "pays_salaries" in (payroll["resolution"] or "")

  def test_offers_payroll_to_an_enskild_firma_that_pays_salaries(self) -> None:
    payroll = module_of(resolve_capabilities(inputs(entity_type="enskild_firma", pays_salaries=True)), "payroll")
    matches(payroll, {"status": "active", "reasons": []})

  def test_leaves_the_decision_to_pays_salaries_when_the_stored_form_is_unknown(self) -> None:
    assert module_of(resolve_capabilities(inputs(entity_type=None)), "payroll")["status"] == "unsupported"
    assert module_of(resolve_capabilities(inputs(entity_type=None, pays_salaries=True)), "payroll")["status"] == "active"

  def test_does_not_pass_the_gate_on_an_enskild_firma_without_payroll_still_records_the_owners_utlagg(self) -> None:
    result = resolve_capabilities(inputs(entity_type="enskild_firma", pays_salaries=False))
    matches(module_of(result, "expenses"), {"status": "active", "reasons": []})


class TestCapabilityDigest:
  def test_is_empty_when_every_module_is_active(self) -> None:
    assert capability_digest(resolve_capabilities(inputs())) == []

  def test_lists_only_the_modules_that_are_not_active_as_id_status_and_reasons(self) -> None:
    digest = capability_digest(resolve_capabilities(inputs(entitled=all_but(CAPABILITY.collections), entity_type="enskild_firma")))
    assert digest == [
      {"id": "payroll", "status": "unsupported", "reasons": ["unsupported_legal_form"]},
      {"id": "collections", "status": "needs_plan", "reasons": ["needs_plan"]},
    ]

  def test_stays_small_for_the_briefing_even_when_every_block_is_unavailable(self) -> None:
    digest = capability_digest(resolve_capabilities(inputs(**WORST_NO)))
    assert len(digest) == len([m for m in MODULES if m.kind == "block" and len(m.jurisdictions) > 0])
    # About 550 tokens in the worst case (one entry per block, 24 blocks since company formation); a typical company
    # lists zero to three modules. JSON.stringify's compact form.
    assert len(json.dumps(digest, separators=(",", ":"), ensure_ascii=False)) < 2_200

  def test_lists_an_active_module_whose_rollout_part_is_off_with_that_part(self) -> None:
    assert capability_digest(resolve_capabilities(inputs(rollout_parts={"commitments": False}))) == [
      {"id": "year-end", "status": "active", "reasons": [], "parts": [{"id": "commitments", "status": "off", "reasons": ["switched_on_per_company"]}]},
    ]


class TestRolloutPart:
  """resolveCapabilities: a part switched on company by company."""

  def test_reports_avtal_och_ataganden_off_with_the_way_to_get_it_when_the_rollout_does_not_name_the_company_and_year_end_stays_active(self) -> None:
    year_end = module_of(resolve_capabilities(inputs(rollout_parts={"commitments": False})), "year-end")
    matches(year_end, {"status": "active", "reasons": [], "resolution": None})
    support = get_branding().support_email
    assert year_end["parts"] == [
      {
        **COMMITMENTS_ON,
        "status": "off",
        "reasons": ["switched_on_per_company"],
        "resolution": (
          f"Agreements and commitments is switched on company by company and is not on for this company: write to {support} to have it switched on."
        ),
      }
    ]
    for r in year_end["parts"][0]["reasons"]:
      assert r in PART_REASONS

  def test_reports_it_on_when_the_rollout_names_the_company_or_when_that_is_not_known(self) -> None:
    assert module_of(resolve_capabilities(inputs(rollout_parts={"commitments": True})), "year-end")["parts"] == [COMMITMENTS_ON]
    assert module_of(resolve_capabilities(inputs()), "year-end")["parts"] == [COMMITMENTS_ON]

  def test_tells_a_self_host_where_the_switch_is_instead_of_writing_to_support(self) -> None:
    year_end = module_of(resolve_capabilities(inputs(self_hosted=True, rollout_parts={"commitments": False})), "year-end")
    assert year_end["parts"][0]["resolution"] == (
      "Agreements and commitments is switched on company by company: add the company id to FORTKNOX_BOLAGET_COMPANY_IDS on this instance."
    )


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def hosted(monkeypatch: pytest.MonkeyPatch) -> None:
  """Hosted, in the test environment, with no paywall flags: the loader cases read the grants the case inserts."""
  monkeypatch.setattr(settings, "ENV", Environment.testing)
  for name in ("SELF_HOSTED", "FORCE_PAYWALL", "DISABLE_PAYWALL"):
    monkeypatch.setattr(settings, name, "")


class Rollout:
  """BOLAGET_COMPANY_IDS as the TS stubbed it: the company ids commitments_enabled_for names."""

  def __init__(self) -> None:
    self.ids: set[str] = set()

  def enabled_for(self, company_id: str | None) -> bool:
    return bool(company_id) and str(company_id).lower() in self.ids


@pytest.fixture
def rollout(monkeypatch: pytest.MonkeyPatch) -> Rollout:
  fake = Rollout()
  monkeypatch.setattr(commitments_switch, "commitments_enabled_for", fake.enabled_for)
  return fake


class Reads:
  """Every SQL statement the loader ran on the session, and the tables they read."""

  def __init__(self) -> None:
    self.statements: list[str] = []
    self.grant_rows = 0
    # Statements run inside the company_capability_grant_rows read are that one RPC call, not a table read.
    self.in_grant_rows = False

  def tables(self) -> list[str]:
    return [t for sql in self.statements for t in re.findall(r"\bFROM\s+([a-z_]+)", sql)]


@pytest.fixture
def reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[Reads]:
  recorded = Reads()
  real_execute = session.execute

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if not recorded.in_grant_rows:
      recorded.statements.append(str(statement))
    return await real_execute(statement, *args, **kwargs)

  real_grant_rows = has_capability.company_capability_grant_rows

  async def grant_rows(*args: Any, **kwargs: Any) -> Any:
    recorded.grant_rows += 1
    recorded.in_grant_rows = True
    try:
      return await real_grant_rows(*args, **kwargs)
    finally:
      recorded.in_grant_rows = False

  monkeypatch.setattr(session, "execute", execute)
  monkeypatch.setattr(has_capability, "company_capability_grant_rows", grant_rows)
  yield recorded


def failing_read(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, pattern: str, message: str) -> None:
  """A table read that answers an error: the statement matching `pattern` raises."""
  real_execute = session.execute

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if re.search(pattern, str(statement)):
      raise OperationalError("SELECT", {}, Exception(message))
    return await real_execute(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)


async def company(
  session: AsyncSession,
  *,
  entity_type: str = "aktiebolag",
  settings_row: dict[str, Any] | None | object = _UNSET,
  grants: list[str] | None = None,
  config: list[tuple[str, bool]] = (),  # type: ignore[assignment]
) -> UUID:
  """A company in SE/SEK with the given grants (every module key by default, from stripe) and config rows. The settings
  row is `settings_row` (pays_salaries is NOT NULL here, so the mocks' null is false: the same resolution); None
  removes it (the TS mock's `{ data: null }`)."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=entity_type)
  await insert_company_member(session, company_id, user_id, "owner")
  await session.execute(text("UPDATE companies SET jurisdiction = 'SE', ledger_currency = 'SEK' WHERE id = :c"), {"c": company_id})
  await session.execute(text("DELETE FROM capability_grants WHERE company_id = :c"), {"c": company_id})
  await session.execute(text("DELETE FROM company_capability_config WHERE company_id = :c"), {"c": company_id})
  exists = (await session.execute(text("SELECT 1 FROM company_settings WHERE company_id = :c"), {"c": company_id})).first()
  if settings_row is None:
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company_id})
  else:
    row = {"entity_type": entity_type, "pays_salaries": False} if settings_row is _UNSET else settings_row
    assert isinstance(row, dict)
    if exists:
      await session.execute(
        text("UPDATE company_settings SET entity_type = :e, pays_salaries = :p WHERE company_id = :c"),
        {"c": company_id, "e": row["entity_type"], "p": row["pays_salaries"]},
      )
    else:
      await session.execute(
        text("INSERT INTO company_settings (company_id, user_id, entity_type, pays_salaries) VALUES (:c, :u, :e, :p)"),
        {"c": company_id, "u": user_id, "e": row["entity_type"], "p": row["pays_salaries"]},
      )
  for key in MODULE_KEYS if grants is None else grants:
    await session.execute(
      text("INSERT INTO capability_grants (company_id, capability_key, source) VALUES (:c, :k, 'stripe')"),
      {"c": company_id, "k": key},
    )
  for key, enabled in config:
    await session.execute(
      text("INSERT INTO company_capability_config (company_id, capability_key, enabled) VALUES (:c, :k, :e)"),
      {"c": company_id, "k": key, "e": enabled},
    )
  return company_id


@pytest.mark.asyncio
class TestLoadCompanyCapabilities:
  async def test_reports_avtal_och_ataganden_off_for_a_company_the_rollout_does_not_name_on_for_one_it_names(
    self, session: AsyncSession, rollout: Rollout
  ) -> None:
    company_id = await company(session, settings_row={"entity_type": "aktiebolag", "pays_salaries": False})
    rollout.ids = {str(company_id)}
    named = await load_company_capabilities(session, company_id)
    assert named is not None and capability_digest(named) == []
    rollout.ids = {"22222222-2222-4222-8222-222222222222"}
    other = await load_company_capabilities(session, company_id)
    assert other is not None and capability_digest(other) == [
      {"id": "year-end", "status": "active", "reasons": [], "parts": [{"id": "commitments", "status": "off", "reasons": ["switched_on_per_company"]}]},
    ]

  async def test_reads_the_company_its_profile_its_settings_the_grants_and_the_config_and_resolves_them(
    self, session: AsyncSession, rollout: Rollout, reads: Reads
  ) -> None:
    company_id = await company(
      session,
      settings_row={"entity_type": "aktiebolag", "pays_salaries": False},
      grants=[k for k in MODULE_KEYS if k != "collections"],
      config=[("bank_sync", False)],
    )
    rollout.ids = {str(company_id)}
    reads.statements.clear()
    result = await load_company_capabilities(session, company_id)
    # companies twice: the company row as before, and the profile in a read of its own that resolves to Standard when
    # it fails. The grants are the company_capability_grant_rows read.
    loader_tables = [t for t in reads.tables() if t in ("companies", "company_settings", "company_capability_config")]
    assert sorted(loader_tables) == ["companies", "companies", "company_capability_config", "company_settings"]
    assert reads.grant_rows == 1
    assert result is not None
    assert capability_digest(result) == [
      {"id": "bank-feed", "status": "off", "reasons": ["disabled_by_company"]},
      {"id": "payments", "status": "off", "reasons": ["dependency_unavailable"]},
      {"id": "collections", "status": "needs_plan", "reasons": ["needs_plan"]},
    ]

  async def test_reads_the_legal_form_from_the_companies_row_when_the_settings_row_has_none(self, session: AsyncSession, rollout: Rollout) -> None:
    company_id = await company(session, entity_type="enskild_firma", settings_row=None)
    rollout.ids = {str(company_id)}
    result = await load_company_capabilities(session, company_id)
    assert result is not None
    assert capability_digest(result) == [{"id": "payroll", "status": "unsupported", "reasons": ["unsupported_legal_form"]}]

  async def test_answers_none_for_a_company_row_that_does_not_exist(self, session: AsyncSession, rollout: Rollout) -> None:
    assert await load_company_capabilities(session, "11111111-1111-4111-8111-111111111111") is None

  async def test_throws_on_a_failed_read_instead_of_reporting_a_reason_that_may_not_be_true(
    self, session: AsyncSession, rollout: Rollout, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id = await company(session)
    with monkeypatch.context() as m:
      failing_read(session, m, r"SELECT jurisdiction", "down")
      with pytest.raises(Exception, match="company: .*down"):
        await load_company_capabilities(session, company_id)

    async def rpc_down(*_args: Any, **_kwargs: Any) -> Any:
      raise OperationalError("SELECT", {}, Exception("rpc down"))

    monkeypatch.setattr(has_capability, "company_capability_grant_rows", rpc_down)
    with pytest.raises(Exception, match="rpc down"):
      await load_company_capabilities(session, company_id)

  async def test_on_a_self_host_holds_every_local_capability_and_says_how_to_unlock_a_connector_one(
    self, session: AsyncSession, rollout: Rollout, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "SELF_HOSTED", "true")
    company_id = await company(session, grants=[])
    rollout.ids = {str(company_id)}
    result = await load_company_capabilities(session, company_id)
    assert result is not None
    not_active = [m["id"] for m in capability_digest(result)]
    assert "agent" not in not_active
    assert {"bank-feed", "skatteverket", "collections"} <= set(not_active)
    assert "FORTKNOX_CONNECTOR_KEY" in (module_of(result, "bank-feed")["resolution"] or "")


@pytest.mark.asyncio
class TestLoadCompanyCapabilitiesPackageSwitches:
  async def test_reads_the_package_switches_in_the_same_config_query_as_the_capability_keys(
    self, session: AsyncSession, rollout: Rollout, reads: Reads
  ) -> None:
    company_id = await company(session, config=[("package:payroll", False), ("bank_sync", False)])
    reads.statements.clear()
    config_keys: list[list[str]] = []
    real_execute = session.execute

    async def execute(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
      if "FROM company_capability_config" in str(statement):
        config_keys.append(list(params["keys"]))
      return await real_execute(statement, params, *args, **kwargs)

    session.execute = execute  # type: ignore[method-assign]
    result = await load_company_capabilities(session, company_id)
    assert len(config_keys) == 1
    assert sorted(config_keys[0]) == sorted([*MODULE_KEYS, *PACKAGE_CONFIG_KEYS])
    assert reads.tables().count("company_capability_config") == 1
    assert result is not None
    matches(package_of(result, "payroll"), {"availability": "off", "reasons": ["turned_off_by_company"]})
    # The capability key still reads on its own axis, never as a package.
    matches(module_of(result, "bank-feed"), {"status": "off", "availability": "off"})
    assert package_of(result, "bank")["availability"] == "on"

  async def test_probes_the_obligations_of_a_switched_off_package_and_winds_it_down_while_one_is_open(
    self, session: AsyncSession, rollout: Rollout, reads: Reads
  ) -> None:
    company_id = await company(session, config=[("package:payroll", False)])
    user_id = (await session.execute(text("SELECT created_by FROM companies WHERE id = :c"), {"c": company_id})).scalar_one()
    await session.execute(
      text("""
        INSERT INTO salary_runs (company_id, user_id, period_year, period_month, payment_date, status)
        VALUES (:c, :u, 2026, 11, DATE '2026-11-25', 'draft')
      """),
      {"c": company_id, "u": user_id},
    )
    reads.statements.clear()
    result = await load_company_capabilities(session, company_id)
    assert result is not None
    matches(package_of(result, "payroll"), {"availability": "winding_down", "reasons": ["turned_off_by_company", "open_obligations"]})
    assert "open_salary_runs" in package_of(result, "payroll")["open_obligations"]
    # Only the switched-off package is probed.
    assert "invoices" not in reads.tables()
    assert "bank_connections" not in reads.tables()

  async def test_reads_no_obligation_for_a_company_with_every_package_on_and_none_when_asked_not_to(
    self, session: AsyncSession, rollout: Rollout, reads: Reads
  ) -> None:
    all_on = await company(session)
    reads.statements.clear()
    await load_company_capabilities(session, all_on)
    assert sorted(set(reads.tables())) == ["companies", "company_capability_config", "company_settings"]

    off = await company(session, config=[("package:payroll", False)])
    user_id = (await session.execute(text("SELECT created_by FROM companies WHERE id = :c"), {"c": off})).scalar_one()
    await session.execute(
      text("""
        INSERT INTO salary_runs (company_id, user_id, period_year, period_month, payment_date, status)
        VALUES (:c, :u, 2026, 11, DATE '2026-11-25', 'draft')
      """),
      {"c": off, "u": user_id},
    )
    reads.statements.clear()
    result = await load_company_capabilities(session, off, obligations=False)
    assert result is not None
    assert package_of(result, "payroll")["availability"] == "off"
    assert "salary_runs" not in reads.tables()


# ---------------------------------------------------------------------------
# Packages and availability
# ---------------------------------------------------------------------------


class TestResolveCapabilitiesPackages:
  def test_gives_every_company_the_implicit_standard_profile_with_every_package_on_when_it_can_use_them_all(self) -> None:
    result = resolve_capabilities(inputs())
    assert result["profile"] == {"id": "standard", "version": 1, "name": "Standard (everything on)", "name_sv": "Standard (allt på)", "source": "implicit"}
    assert [p["id"] for p in result["packages"]] == [p.id for p in PACKAGES]
    for p in result["packages"]:
      matches(p, {"availability": "on", "reasons": []})
    for m in result["modules"]:
      assert m["availability"] == "on", m["id"]

  def test_reports_each_package_with_its_swedish_name_its_modules_and_whether_it_can_be_switched(self) -> None:
    result = resolve_capabilities(inputs())
    matches(package_of(result, "bookkeeping"), {"name_sv": "Bokföring", "switchable": False})
    matches(
      package_of(result, "pos-and-webshop"),
      {"name": "Point of sale and webshop", "name_sv": "Kassa och webbshop", "switchable": True, "modules": ["pos", "webshop"]},
    )
    assert module_of(result, "collections")["package"] == "customer-invoices"
    assert module_of(result, "agent")["package"] is None

  def test_turns_a_package_off_on_the_company_choice_and_with_it_every_module_in_it_but_not_a_dependent_in_another_package(self) -> None:
    result = resolve_capabilities(inputs(package_choices={"payroll": False}))
    matches(package_of(result, "payroll"), {"availability": "off", "reasons": ["turned_off_by_company"]})
    matches(module_of(result, "payroll"), {"availability": "off", "status": "active"})
    # Utlägg needs payroll's code, not the Lön package switched on.
    assert module_of(result, "expenses")["availability"] == "on"

  def test_keeps_bokforing_on_whatever_the_company_chose(self) -> None:
    result = resolve_capabilities(inputs(package_choices={"bookkeeping": False}))
    matches(package_of(result, "bookkeeping"), {"availability": "on", "reasons": []})
    assert module_of(result, "vat")["availability"] == "on"

  def test_winds_a_switched_off_package_down_while_it_has_open_obligations(self) -> None:
    result = resolve_capabilities(inputs(package_choices={"payroll": False}, open_obligations={"payroll": ["open_salary_runs", "unfiled_agi"]}))
    matches(
      package_of(result, "payroll"),
      {"availability": "winding_down", "reasons": ["turned_off_by_company", "open_obligations"], "open_obligations": ["open_salary_runs", "unfiled_agi"]},
    )
    assert module_of(result, "payroll")["availability"] == "winding_down"
    # Obligations alone change nothing for a package that is on.
    on = resolve_capabilities(inputs(open_obligations={"payroll": ["open_salary_runs"]}))
    matches(package_of(on, "payroll"), {"availability": "on", "reasons": [], "open_obligations": []})
    # Settled: an empty list is off, so the package disappears.
    settled = resolve_capabilities(inputs(package_choices={"payroll": False}, open_obligations={"payroll": []}))
    matches(package_of(settled, "payroll"), {"availability": "off", "open_obligations": []})

  def test_winds_a_package_the_profile_leaves_off_down_the_same_way(self) -> None:
    result = resolve_capabilities(
      inputs(profile=StoredProfile(id="limited-company-no-employees", version=1), open_obligations={"payroll": ["open_salary_runs"]})
    )
    matches(package_of(result, "payroll"), {"availability": "winding_down", "reasons": ["off_in_profile", "open_obligations"]})

  def test_reports_a_package_as_outside_the_plan_only_when_every_module_in_it_needs_a_capability_the_plan_lacks(self) -> None:
    result = resolve_capabilities(inputs(entitled=all_but(CAPABILITY.bank_sync, CAPABILITY.collections)))
    matches(package_of(result, "bank"), {"availability": "not_in_plan", "reasons": ["needs_plan"]})
    assert module_of(result, "bank-feed")["availability"] == "not_in_plan"
    # Kundfakturor has free invoicing: on, with collections alone outside the plan.
    assert package_of(result, "customer-invoices")["availability"] == "on"
    assert module_of(result, "collections")["availability"] == "not_in_plan"
    assert module_of(result, "invoicing")["availability"] == "on"

  def test_ranks_a_switch_over_the_plan_a_package_the_company_turned_off_reads_off_not_upgrade(self) -> None:
    result = resolve_capabilities(inputs(entitled=all_but(CAPABILITY.bank_sync), package_choices={"bank": False}))
    matches(package_of(result, "bank"), {"availability": "off", "reasons": ["turned_off_by_company", "needs_plan"]})
    assert module_of(result, "bank-feed")["availability"] == "off"

  def test_reports_country_bound_packages_and_modules_as_not_in_country_and_never_the_kernel_or_the_country_neutral_modules(self) -> None:
    result = resolve_capabilities(inputs(jurisdiction="NO"))
    for p in result["packages"]:
      if p["id"] == "bookkeeping":
        assert p["availability"] == "on", p["id"]
      else:
        matches(p, {"availability": "not_in_country", "reasons": ["unsupported_country"]})
    assert module_of(result, "vat")["availability"] == "not_in_country"
    for module_id in ("platform", "ledger", "byra"):
      assert module_of(result, module_id)["availability"] == "on", module_id

  def test_maps_the_module_gates_onto_availability_legal_form_company_switch_and_a_turned_off_dependency_are_off(self) -> None:
    ef = resolve_capabilities(inputs(entity_type="enskild_firma", pays_salaries=False))
    matches(module_of(ef, "payroll"), {"status": "unsupported", "availability": "off"})
    assert package_of(ef, "payroll")["availability"] == "on"

    disabled = resolve_capabilities(inputs(disabled=frozenset([CAPABILITY.bank_sync])))
    assert module_of(disabled, "bank-feed")["availability"] == "off"
    assert module_of(disabled, "payments")["availability"] == "off"
    assert package_of(disabled, "bank")["availability"] == "on"

  def test_applies_no_country_gate_when_the_jurisdiction_is_not_known(self) -> None:
    result = resolve_capabilities(inputs(jurisdiction=None))
    for m in result["modules"]:
      assert m["availability"] == "on", m["id"]
    assert result["jurisdiction"] is None

  def test_only_ever_uses_the_declared_statuses_and_reasons(self) -> None:
    worst = [
      inputs(**WORST_NO),
      inputs(entitled=frozenset(), package_choices={p.id: False for p in PACKAGES}, open_obligations={"payroll": ["open_salary_runs"]}),
    ]
    for case in worst:
      result = resolve_capabilities(case)
      for p in result["packages"]:
        assert p["availability"] in AVAILABILITY_STATUSES, p["id"]
        for r in p["reasons"]:
          assert r in PACKAGE_REASONS, p["id"]
        if p["availability"] == "on":
          assert p["reasons"] == [], p["id"]
        else:
          assert len(p["reasons"]) > 0, p["id"]
      for m in result["modules"]:
        assert m["availability"] in AVAILABILITY_STATUSES, m["id"]


class TestCapabilitySurface:
  def test_hides_nothing_and_gates_nothing_for_a_company_that_can_use_everything(self) -> None:
    assert capability_surface(resolve_capabilities(inputs())) == {"hidden": [], "notForLegalForm": []}

  def test_names_payroll_as_not_offered_for_an_enskild_firma_that_does_not_pay_salaries_and_hides_nothing(self) -> None:
    surface = capability_surface(resolve_capabilities(inputs(entity_type="enskild_firma", pays_salaries=False)))
    assert surface == {"hidden": [], "notForLegalForm": ["payroll"]}

  def test_hides_nothing_for_missing_plan_capabilities_or_turned_off_capability_keys_those_gates_answer_at_the_door(self) -> None:
    surface = capability_surface(resolve_capabilities(inputs(entitled=frozenset(), disabled=frozenset(MODULE_KEYS))))
    assert surface["hidden"] == []

  def test_hides_every_module_of_a_switched_off_package_keeps_a_winding_down_one_and_hides_what_the_country_lacks(self) -> None:
    assert capability_surface(resolve_capabilities(inputs(package_choices={"pos-and-webshop": False})))["hidden"] == ["pos", "webshop"]
    winding = resolve_capabilities(inputs(package_choices={"payroll": False}, open_obligations={"payroll": ["unfiled_agi"]}))
    assert capability_surface(winding)["hidden"] == []
    abroad = capability_surface(resolve_capabilities(inputs(jurisdiction="NO")))
    assert "ledger" not in abroad["hidden"]
    assert "platform" not in abroad["hidden"]
    assert "vat" in abroad["hidden"]

  def test_without_an_active_company_gates_payroll_on_the_placeholder_legal_form_and_hides_nothing(self) -> None:
    assert capability_surface_without_company("enskild_firma") == {"hidden": [], "notForLegalForm": ["payroll"]}
    assert capability_surface_without_company("aktiebolag") == {"hidden": [], "notForLegalForm": []}


class TestCapabilityInputsFromEntitlements:
  def test_builds_the_same_inputs_the_loader_reads_from_get_company_entitlements_and_the_company_rows(self) -> None:
    built = capability_inputs_from_entitlements(
      CompanyRow(jurisdiction="SE", ledger_currency="SEK", entity_type="aktiebolag", pays_salaries=None),
      EntitlementsRead(
        capabilities=["skatteverket", "email_send"],
        entitled_capabilities=["skatteverket", "email_send", "bank_sync"],
        disabled_config_keys=["bank_sync", "package:assets", "package:nope", "something_else"],
      ),
    )
    assert (built.jurisdiction, built.ledger_currency, built.entity_type, built.pays_salaries) == ("SE", "SEK", "aktiebolag", None)
    assert sorted(built.entitled) == ["bank_sync", "email_send", "skatteverket"]
    assert list(built.disabled) == ["bank_sync"]
    assert built.package_choices == {"assets": False}
    result = resolve_capabilities(built)
    matches(module_of(result, "bank-feed"), {"status": "off", "reasons": ["disabled_by_company"]})
    assert package_of(result, "assets")["availability"] == "off"

  def test_reads_an_older_entitlements_answer_capabilities_only_as_entitled_with_nothing_turned_off(self) -> None:
    built = capability_inputs_from_entitlements(
      CompanyRow(jurisdiction=None, entity_type="aktiebolag", pays_salaries=None),
      EntitlementsRead(capabilities=["ai"]),
    )
    assert built.jurisdiction is None
    assert list(built.entitled) == ["ai"]
    assert len(built.disabled) == 0
    assert built.package_choices == {}


class TestPublishedCapabilities:
  def test_publishes_the_module_report_field_for_field_and_the_profile_beside_it_without_packages_or_availability(self) -> None:
    result = resolve_capabilities(inputs(entity_type="enskild_firma", pays_salaries=False))
    published = published_capabilities(result)
    assert list(published) == ["jurisdiction", "ledger_currency", "profile", "modules"]
    assert published["profile"] == result["profile"]
    assert len(published["modules"]) == len(MODULES)
    for m in published["modules"]:
      assert list(m) == ["id", "kind", "name", "name_sv", "summary", "depends_on", "status", "reasons", "resolution", "parts"]
    payroll = next(m for m in published["modules"] if m["id"] == "payroll")
    matches(payroll, {"status": "unsupported", "reasons": ["unsupported_legal_form"]})


# ---------------------------------------------------------------------------
# Profiles: the profile's package defaults beneath the company's choices
# ---------------------------------------------------------------------------


class TestProfileAsAnInput:
  def test_resolves_no_stored_profile_exactly_as_before_profiles_existed(self) -> None:
    before = resolve_capabilities(inputs())
    for profile in (None, StoredProfile(id=None, version=None)):
      assert resolve_capabilities(inputs(profile=profile)) == before
    ef = inputs(entity_type="enskild_firma", pays_salaries=False, disabled=frozenset([CAPABILITY.ai]))
    assert resolve_capabilities(dataclasses.replace(ef, profile=None)) == resolve_capabilities(ef)

  def test_turns_off_each_package_the_stored_profile_leaves_off_and_nothing_else(self) -> None:
    result = resolve_capabilities(inputs(profile=StoredProfile(id="sole-trader", version=1)))
    assert result["profile"] == {"id": "sole-trader", "version": 1, "name": "Sole trader", "name_sv": "Enskild firma", "source": "stored"}
    off = [p["id"] for p in result["packages"] if p["availability"] != "on"]
    assert off == ["supplier-invoices-and-payments", "expenses", "payroll", "assets", "pos-and-webshop"]
    for package_id in off:
      assert package_of(result, package_id)["reasons"] == ["off_in_profile"]
    assert package_of(result, "bookkeeping")["availability"] == "on"
    # The modules follow their package; the published status keeps what the gates say.
    matches(module_of(result, "payroll"), {"availability": "off", "status": "active"})
    assert sorted(capability_surface(result)["hidden"]) == ["assets", "expenses", "payments", "payroll", "pos", "supplier-invoices", "webshop"]

  def test_lets_a_company_choice_win_over_the_profile_both_ways(self) -> None:
    result = resolve_capabilities(inputs(profile=StoredProfile(id="limited-company-no-employees", version=1), package_choices={"payroll": True, "bank": False}))
    matches(package_of(result, "payroll"), {"availability": "on", "reasons": []})
    matches(package_of(result, "bank"), {"availability": "off", "reasons": ["turned_off_by_company"]})
    matches(package_of(result, "assets"), {"availability": "off", "reasons": ["off_in_profile"]})

  def test_keeps_the_country_gate_first_a_profile_never_makes_a_package_exist(self) -> None:
    result = resolve_capabilities(inputs(jurisdiction="NO", profile=StoredProfile(id="standard", version=1)))
    assert package_of(result, "payroll")["availability"] == "not_in_country"

  def test_reads_a_profile_id_or_version_it_does_not_know_as_the_implicit_standard(self) -> None:
    before = resolve_capabilities(inputs())
    unknown = resolve_capabilities(inputs(profile=StoredProfile(id="sole-trader", version=42)))
    assert unknown["profile"]["source"] == "implicit"
    assert unknown["packages"] == before["packages"]


class TestCapabilityInputsFromEntitlementsProfiles:
  """capabilityInputsFromEntitlements: profile and package switches turned on."""

  def test_passes_the_stored_profile_and_both_kinds_of_package_switch_through(self) -> None:
    built = capability_inputs_from_entitlements(
      CompanyRow(jurisdiction="SE", entity_type="aktiebolag", pays_salaries=None, profile_id="retail", profile_version=1),
      EntitlementsRead(
        capabilities=[],
        disabled_config_keys=["package:bank", "ai"],
        enabled_config_keys=["package:payroll", "package:nope", "bank_sync"],
      ),
    )
    assert built.profile == StoredProfile(id="retail", version=1)
    assert built.package_choices == {"bank": False, "payroll": True}

  def test_reads_a_key_turned_both_off_and_on_as_off(self) -> None:
    built = capability_inputs_from_entitlements(
      CompanyRow(jurisdiction="SE", entity_type="aktiebolag", pays_salaries=None),
      EntitlementsRead(capabilities=[], disabled_config_keys=["package:payroll"], enabled_config_keys=["package:payroll"]),
    )
    assert built.package_choices == {"payroll": False}
    assert built.profile == StoredProfile(id=None, version=None)


@pytest.mark.asyncio
class TestLoadCompanyCapabilitiesStoredProfile:
  async def test_applies_the_profile_the_company_stored_and_a_package_switched_on_over_it(self, session: AsyncSession, rollout: Rollout, reads: Reads) -> None:
    company_id = await company(session, config=[("package:payroll", True)])
    await session.execute(text("UPDATE companies SET profile_id = 'limited-company-no-employees', profile_version = 1 WHERE id = :c"), {"c": company_id})
    reads.statements.clear()
    result = await load_company_capabilities(session, company_id)
    assert result is not None
    matches(result["profile"], {"id": "limited-company-no-employees", "source": "stored"})
    assert package_of(result, "payroll")["availability"] == "on"
    matches(package_of(result, "assets"), {"availability": "off", "reasons": ["off_in_profile"]})
    # The company row read never carries the profile columns.
    company_selects = [s for s in reads.statements if re.search(r"FROM companies\b", s)]
    assert any("SELECT jurisdiction, ledger_currency, entity_type" in s and "profile_id" not in s for s in company_selects)
    assert any("SELECT profile_id, profile_version" in s for s in company_selects)

  async def test_resolves_standard_when_the_profile_read_fails_as_on_a_database_without_the_columns_yet(
    self, session: AsyncSession, rollout: Rollout, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id = await company(session)
    failing_read(session, monkeypatch, r"SELECT profile_id", "column companies.profile_id does not exist")
    result = await load_company_capabilities(session, company_id)
    assert result is not None
    matches(result["profile"], {"id": "standard", "source": "implicit"})
    for p in result["packages"]:
      assert p["availability"] == "on", p["id"]
