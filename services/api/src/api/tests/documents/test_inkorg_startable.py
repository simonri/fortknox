"""Port of src/lib/inkorg/__tests__/startable.test.ts."""

import dataclasses
from typing import Any

from api.companies.modules.capabilities import CapabilityInputs, CompanyCapabilities, resolve_capabilities
from api.companies.profiles import StoredProfile
from api.documents.inkorg_decision import ALL_STARTABLE
from api.documents.inkorg_startable import InkorgCompanyFacts, inkorg_company


def capabilities(**overrides: Any) -> CompanyCapabilities:
  base = CapabilityInputs(
    jurisdiction="SE",
    ledger_currency="SEK",
    entity_type="aktiebolag",
    pays_salaries=None,
    entitled=frozenset(),
    disabled=frozenset(),
    self_hosted=False,
  )
  return resolve_capabilities(dataclasses.replace(base, **overrides))


AB: InkorgCompanyFacts = {"entity_type": "aktiebolag", "accounting_method": "accrual"}
EF: InkorgCompanyFacts = {"entity_type": "enskild_firma", "accounting_method": "cash"}
SOLE_TRADER = StoredProfile(id="sole-trader", version=1)


class TestInkorgCompany:
  def test_a_company_without_a_profile_or_a_switch_has_every_package_on(self) -> None:
    company = inkorg_company(capabilities(), AB)
    assert company["startable"] == ALL_STARTABLE
    assert company["owner_account"] is None

  def test_the_sole_trader_profile_has_supplier_invoices_and_expenses_off_the_owners_money_is_2018(self) -> None:
    company = inkorg_company(capabilities(entity_type="enskild_firma", profile=SOLE_TRADER), EF)
    assert company["startable"] == {"supplier_invoices": False, "expenses": False, "sole_trader": True, "cash_method": True}
    assert company["owner_account"] == "2018"

  def test_the_companys_own_switch_wins_over_its_profile_both_ways(self) -> None:
    on = inkorg_company(capabilities(profile=SOLE_TRADER, package_choices={"supplier-invoices-and-payments": True}), EF)
    assert on["startable"]["supplier_invoices"] is True
    assert on["startable"]["expenses"] is False
    off = inkorg_company(capabilities(package_choices={"expenses": False}), AB)
    assert off["startable"] == {**ALL_STARTABLE, "expenses": False}

  def test_a_package_winding_down_starts_nothing_as_the_start_gate_refuses_it(self) -> None:
    company = inkorg_company(
      capabilities(
        package_choices={"supplier-invoices-and-payments": False},
        open_obligations={"supplier-invoices-and-payments": ["open_supplier_invoices"]},
      ),
      AB,
    )
    assert company["startable"]["supplier_invoices"] is False

  def test_outside_the_packages_country_it_starts_nothing_either(self) -> None:
    assert inkorg_company(capabilities(jurisdiction="NO"), AB)["startable"]["supplier_invoices"] is False

  def test_counts_every_package_on_when_the_capabilities_could_not_be_read(self) -> None:
    assert inkorg_company(None, EF)["startable"] == {"supplier_invoices": True, "expenses": True, "sole_trader": True, "cash_method": True}

  def test_reads_the_legal_form_from_its_profile_and_never_guesses_one(self) -> None:
    for entity_type in ["aktiebolag", "ideell_forening", "ekonomisk_forening"]:
      company = inkorg_company(capabilities(), {"entity_type": entity_type, "accounting_method": "cash"})
      assert company["startable"]["sole_trader"] is False, entity_type
      assert company["owner_account"] is None, entity_type
    for unknown in [None, "handelsbolag"]:
      company = inkorg_company(capabilities(), {"entity_type": unknown, "accounting_method": "cash"})
      assert company["startable"]["sole_trader"] is False
      assert company["owner_account"] is None
    company = inkorg_company(capabilities(), {"accounting_method": "cash"})  # type: ignore[typeddict-item]
    assert company["startable"]["sole_trader"] is False
    assert company["owner_account"] is None

  def test_kontantmetoden_only_when_the_company_says_cash(self) -> None:
    assert inkorg_company(capabilities(), {**AB, "accounting_method": "cash"})["startable"]["cash_method"] is True
    assert inkorg_company(capabilities(), {**AB, "accounting_method": "accrual"})["startable"]["cash_method"] is False
    assert inkorg_company(capabilities(), {**AB, "accounting_method": None})["startable"]["cash_method"] is False
