"""Port of src/lib/company/__tests__/onboarding-input.test.ts (21 cases).

The TS's `{...base, key: undefined}` is the key left out here."""

from datetime import date
from typing import Any

import pytest
from api.common.zod import parse, safe_parse
from api.companies import company_helpers
from api.companies.onboarding_input import CompanySetupSchema, plan_company_setup
from api.settings import settings
from api.tests.port_manifest import behind_pin
from api.tests.tenancy.owner_fakes import owner_fakes  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("owner_fakes")

BASE: dict[str, Any] = {
  "name": "Testbolaget AB",
  "entity_type": "aktiebolag",
  "org_number": "5560000001",
  "vat_registered": True,
  "moms_period": "quarterly",
  "accounting_method": "accrual",
  "f_skatt": True,
}


def with_(**changes: Any) -> dict[str, Any]:
  """{...base, ...changes}; a change to None that the TS spelled `undefined` drops the key (see `without`)."""
  return {**BASE, **changes}


def without(*keys: str, **changes: Any) -> dict[str, Any]:
  out = with_(**changes)
  for key in keys:
    out.pop(key, None)
  return out


def paths(result: Any) -> list[str]:
  return [".".join(str(p) for p in issue.path) for issue in result.error.issues]


class TestCompanySetupSchema:
  def test_accepts_a_complete_aktiebolag_setup(self) -> None:
    assert safe_parse(CompanySetupSchema, BASE).success

  def test_refuses_a_vat_registered_company_without_a_moms_period(self) -> None:
    result = safe_parse(CompanySetupSchema, without("moms_period"))
    assert not result.success
    assert "moms_period" in paths(result)

  def test_refuses_a_moms_period_on_a_company_that_is_not_vat_registered(self) -> None:
    assert not safe_parse(CompanySetupSchema, with_(vat_registered=False)).success

  def test_accepts_a_non_vat_company_with_no_moms_period(self) -> None:
    assert safe_parse(CompanySetupSchema, without("moms_period", vat_registered=False)).success

  def test_defaults_an_omitted_accounting_method_by_form_and_flags_it_in_the_plan(self) -> None:
    ab = safe_parse(CompanySetupSchema, without("accounting_method"))
    assert ab.success
    plan = plan_company_setup(ab.data)
    assert plan.ok
    assert (plan.accounting_method, plan.accounting_method_defaulted) == ("accrual", True)
    assert plan.input is not None and plan.input.settings["accounting_method"] == "accrual"

    ef = safe_parse(CompanySetupSchema, without("accounting_method", entity_type="enskild_firma"))
    assert ef.success
    ef_plan = plan_company_setup(ef.data)
    assert ef_plan.ok and ef_plan.accounting_method == "cash"

  def test_an_explicit_accounting_method_always_wins_over_the_form_default(self) -> None:
    parsed = safe_parse(CompanySetupSchema, with_(accounting_method="cash"))
    assert parsed.success
    plan = plan_company_setup(parsed.data)
    assert plan.ok and plan.accounting_method == "cash"
    assert plan.accounting_method_defaulted is False

  def test_refuses_a_vat_registered_company_without_an_org_number(self) -> None:
    result = safe_parse(CompanySetupSchema, without("org_number"))
    assert not result.success
    assert "org_number" in paths(result)

  def test_accepts_a_non_vat_company_without_an_org_number(self) -> None:
    assert safe_parse(CompanySetupSchema, without("org_number", "moms_period", vat_registered=False)).success

  def test_refuses_an_omitted_f_skatt(self) -> None:
    assert not safe_parse(CompanySetupSchema, without("f_skatt")).success

  def test_refuses_an_enskild_firma_first_fiscal_year_that_does_not_end_on_31_december(self) -> None:
    result = safe_parse(CompanySetupSchema, with_(entity_type="enskild_firma", first_fiscal_year={"start": "2026-03-15", "end": "2027-06-30"}))
    assert not result.success
    assert "first_fiscal_year.end" in paths(result)

  def test_refuses_a_malformed_organisationsnummer(self) -> None:
    assert not safe_parse(CompanySetupSchema, with_(org_number="1234")).success


class TestPlanCompanySetup:
  def test_produces_the_wizard_shaped_settings_and_a_calendar_year_period_by_default(self) -> None:
    plan = plan_company_setup(parse(CompanySetupSchema, BASE))
    assert plan.ok and plan.input is not None and plan.fiscal_period is not None
    year = date.today().year
    assert plan.fiscal_period.start_date == f"{year}-01-01"
    assert plan.fiscal_period.end_date == f"{year}-12-31"
    expected = {
      "entity_type": "aktiebolag",
      "company_name": "Testbolaget AB",
      "org_number": "5560000001",
      "vat_registered": True,
      "vat_number": "SE556000000101",
      "moms_period": "quarterly",
      "accounting_method": "accrual",
      "f_skatt": True,
      "fiscal_year_start_month": 1,
      "is_first_fiscal_year": False,
    }
    assert {k: plan.input.settings[k] for k in expected} == expected

  def test_forces_enskild_firma_onto_the_calendar_year_regardless_of_the_requested_start_month(self) -> None:
    plan = plan_company_setup(parse(CompanySetupSchema, with_(entity_type="enskild_firma", fiscal_year_start_month=7)))
    assert plan.ok and plan.input is not None and plan.fiscal_period is not None
    assert plan.input.settings["fiscal_year_start_month"] == 1
    assert plan.fiscal_period.start_date.endswith("-01-01")

  def test_uses_the_first_fiscal_year_dates_and_derives_the_start_month_from_its_end(self) -> None:
    plan = plan_company_setup(parse(CompanySetupSchema, with_(first_fiscal_year={"start": "2026-03-15", "end": "2027-06-30"})))
    assert plan.ok and plan.input is not None and plan.fiscal_period is not None
    assert (plan.fiscal_period.start_date, plan.fiscal_period.end_date) == ("2026-03-15", "2027-06-30")
    assert "Första räkenskapsåret" in plan.fiscal_period.name
    assert plan.input.settings["fiscal_year_start_month"] == 7
    assert plan.input.settings["is_first_fiscal_year"] is True

  def test_keeps_an_enskild_firma_on_the_calendar_year_through_a_first_fiscal_year_ending_31_december(self) -> None:
    plan = plan_company_setup(parse(CompanySetupSchema, with_(entity_type="enskild_firma", first_fiscal_year={"start": "2026-03-15", "end": "2026-12-31"})))
    assert plan.ok and plan.input is not None and plan.fiscal_period is not None
    assert (plan.fiscal_period.start_date, plan.fiscal_period.end_date) == ("2026-03-15", "2026-12-31")
    assert plan.input.settings["fiscal_year_start_month"] == 1

  def test_carries_f_skatt_false_through_instead_of_defaulting_to_approved(self) -> None:
    plan = plan_company_setup(parse(CompanySetupSchema, with_(f_skatt=False)))
    assert plan.ok and plan.input is not None
    assert plan.input.settings["f_skatt"] is False

  def test_rejects_a_first_fiscal_year_longer_than_18_months(self) -> None:
    plan = plan_company_setup(parse(CompanySetupSchema, with_(first_fiscal_year={"start": "2026-01-01", "end": "2027-12-31"})))
    assert plan.ok is False

  @behind_pin("files", "src/lib/company/compute-fiscal-period.ts", "the running year of a broken fiscal year (tenancy.delta.07)")
  def test_gives_a_broken_year_company_the_year_running_today_not_the_next_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(company_helpers, "_today", lambda: date(2027, 1, 15))
    plan = plan_company_setup(parse(CompanySetupSchema, with_(fiscal_year_start_month=7)))
    assert plan.ok and plan.fiscal_period is not None
    assert (plan.fiscal_period.start_date, plan.fiscal_period.end_date, plan.fiscal_period.name) == (
      "2026-07-01",
      "2027-06-30",
      "Räkenskapsår 2026/2027",
    )

  def test_leaves_vat_number_null_and_moms_period_null_for_a_non_vat_company(self) -> None:
    plan = plan_company_setup(parse(CompanySetupSchema, without("moms_period", vat_registered=False)))
    assert plan.ok and plan.input is not None
    assert plan.input.settings["vat_number"] is None
    assert plan.input.settings["moms_period"] is None


IDEELL = {"name": "SS Testklubb", "entity_type": "ideell_forening", "org_number": "8144334458", "vat_registered": False, "f_skatt": False}


class TestIdeellForening:
  def test_is_refused_while_the_creation_flag_is_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "IDEELL_FORENING_ENABLED", "")
    result = safe_parse(CompanySetupSchema, IDEELL)
    assert not result.success
    assert "entity_type" in paths(result)

  def test_defaults_to_accrual_and_keeps_a_broken_fiscal_year_once_enabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "IDEELL_FORENING_ENABLED", "true")
    plan = plan_company_setup(parse(CompanySetupSchema, {**IDEELL, "fiscal_year_start_month": 7}))
    assert plan.ok and plan.input is not None
    assert (plan.accounting_method, plan.accounting_method_defaulted) == ("accrual", True)
    assert plan.input.settings["fiscal_year_start_month"] == 7
    assert plan.input.entity_type == "ideell_forening"
