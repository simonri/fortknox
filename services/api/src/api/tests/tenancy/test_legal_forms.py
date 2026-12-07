"""Ports of src/lib/company/__tests__/entity-type.test.ts (15 cases) and legal-forms.test.ts (13 cases).

The Supabase stub of resolveCompanyEntityType becomes rows in the test database; the creation-flag env stubs are the
settings fields FORTKNOX_IDEELL_FORENING_ENABLED / FORTKNOX_EKONOMISK_FORENING_ENABLED. The cross-module parts of two
cases (the BAS reference check, ledger's; the revenue and category resolvers, bookkeeping's) are their own
needs_stub cases, so the tenancy assertions run now.
"""

import json
from uuid import uuid4

import pytest
from api.accounts import service as accounts_service
from api.bookkeeping import service as bookkeeping_service
from api.companies.entity_type import (
  ENTITY_TYPE_LABELS_SV,
  ENTITY_TYPES,
  UnknownEntityTypeError,
  books_current_tax,
  by_entity_type,
  creatable_entity_types,
  creation_flag_reader,
  default_accounting_method,
  files_income_return,
  fiscal_year_locked_to_calendar,
  has_owners,
  is_entity_type,
  is_entity_type_creatable,
  legal_form_glossary,
  legal_form_profile,
  owner_settlement_account,
  parse_entity_type,
  planned_legal_forms,
  prepares_arsredovisning,
  requires_auditor_regardless_of_size,
  resolve_company_entity_type,
  result_closing_accounts,
  simplified_year_end_regelverk,
  supports_accounting_framework,
  supports_corporate_tax_dispositions,
  supports_member_capital,
  template_account_for_form,
  uses_ink2,
  uses_personnummer_as_org_number,
)
from api.companies.forms import LEGAL_FORMS, PLANNED_LEGAL_FORMS, Glossary, LegalFormProfile
from api.models.user import User
from api.settings import settings
from api.tests.fixtures.pg import insert_company
from api.tests.port_manifest import behind_pin
from sqlalchemy.ext.asyncio import AsyncSession

ARMS = {"enskild_firma": 1, "aktiebolag": 2, "ideell_forening": 3, "ekonomisk_forening": 4, "bostadsrattsforening": 5}

# The pin adds the bostadsrättsförening form and new profile fields (src/lib/company/forms/*, entity-type.ts), which
# tenancy.delta.07 brings.
FORMS_AT_PIN = behind_pin("files", "src/lib/company/entity-type.ts", "bostadsrattsforening and the new profile fields (tenancy.delta.07)")


def flags(monkeypatch: pytest.MonkeyPatch, *, ideell: str = "", ekonomisk: str = "") -> None:
  monkeypatch.setattr(settings, "IDEELL_FORENING_ENABLED", ideell)
  monkeypatch.setattr(settings, "EKONOMISK_FORENING_ENABLED", ekonomisk)


# ── entity-type.test.ts ──────────────────────────────────────────────


class TestParsing:
  @FORMS_AT_PIN
  def test_lists_the_supported_forms(self) -> None:
    assert list(ENTITY_TYPES) == ["enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening", "bostadsrattsforening"]

  def test_narrows_known_values_and_rejects_everything_else(self) -> None:
    assert is_entity_type("ideell_forening")
    assert not is_entity_type("handelsbolag")
    assert not is_entity_type(None)
    assert not is_entity_type(1930)
    assert parse_entity_type("aktiebolag") == "aktiebolag"
    with pytest.raises(UnknownEntityTypeError):
      parse_entity_type("handelsbolag")
    with pytest.raises(UnknownEntityTypeError, match="expected one of"):
      parse_entity_type(None)

  def test_by_entity_type_refuses_a_corrupt_value_at_runtime(self) -> None:
    assert by_entity_type("ideell_forening", ARMS) == 3
    with pytest.raises(UnknownEntityTypeError):
      by_entity_type("stiftelse", ARMS)  # type: ignore[arg-type]


@pytest.mark.asyncio
class TestResolveCompanyEntityType:
  async def test_uses_a_valid_hint_without_touching_the_database(self, session: AsyncSession) -> None:
    # A company id that does not exist: a database read would raise UnknownEntityTypeError.
    assert await resolve_company_entity_type(session, uuid4(), "ideell_forening") == "ideell_forening"

  async def test_falls_back_to_companies_entity_type_when_the_hint_is_missing(self, session: AsyncSession, user: User) -> None:
    company_id = await insert_company(session, user.id, entity_type="enskild_firma")
    assert await resolve_company_entity_type(session, company_id, None) == "enskild_firma"

  async def test_never_defaults_throws_when_neither_source_has_a_valid_form(self, session: AsyncSession) -> None:
    with pytest.raises(UnknownEntityTypeError):
      await resolve_company_entity_type(session, uuid4(), None)

  async def test_surfaces_a_read_error_instead_of_guessing(self, session: AsyncSession) -> None:
    with pytest.raises(RuntimeError, match="Failed to load company entity type"):
      await resolve_company_entity_type(session, "not-a-uuid")


class TestDomainFacts:
  def test_closes_the_year_to_the_equity_account_of_each_form(self) -> None:
    assert result_closing_accounts("enskild_firma") == {"closing": "2010", "closingName": "Eget kapital", "priorYearCarry": None}
    assert result_closing_accounts("aktiebolag") == {"closing": "2099", "closingName": "Årets resultat", "priorYearCarry": "2098"}
    assert result_closing_accounts("ideell_forening") == {"closing": "2069", "closingName": "Årets resultat", "priorYearCarry": "2068"}
    assert result_closing_accounts("ekonomisk_forening") == {"closing": "2099", "closingName": "Årets resultat", "priorYearCarry": "2098"}

  def test_settles_owner_money_on_the_form_specific_account_2890_for_a_forening(self) -> None:
    assert owner_settlement_account("enskild_firma", "withdrawal") == "2013"
    assert owner_settlement_account("enskild_firma", "contribution") == "2018"
    assert owner_settlement_account("aktiebolag", "withdrawal") == "2893"
    assert owner_settlement_account("aktiebolag", "contribution") == "2893"
    assert owner_settlement_account("ideell_forening", "withdrawal") == "2890"
    assert owner_settlement_account("ideell_forening", "contribution") == "2890"
    assert owner_settlement_account("ekonomisk_forening", "withdrawal") == "2890"
    assert owner_settlement_account("ekonomisk_forening", "contribution") == "2890"

  def test_keeps_the_form_specific_defaults(self) -> None:
    assert prepares_arsredovisning("aktiebolag") is True
    assert prepares_arsredovisning("ideell_forening") is False
    assert fiscal_year_locked_to_calendar("enskild_firma") is True
    assert fiscal_year_locked_to_calendar("ideell_forening") is False
    assert uses_personnummer_as_org_number("enskild_firma") is True
    assert uses_personnummer_as_org_number("ideell_forening") is False
    assert default_accounting_method("enskild_firma") == "cash"
    assert default_accounting_method("ideell_forening") == "accrual"
    assert simplified_year_end_regelverk("ideell_forening") == "K1"
    assert simplified_year_end_regelverk("aktiebolag") == "K2"
    assert prepares_arsredovisning("ekonomisk_forening") is True
    assert fiscal_year_locked_to_calendar("ekonomisk_forening") is False
    assert uses_personnummer_as_org_number("ekonomisk_forening") is False
    assert default_accounting_method("ekonomisk_forening") == "accrual"
    assert simplified_year_end_regelverk("ekonomisk_forening") == "K2"
    assert uses_ink2("ekonomisk_forening") is True
    assert supports_corporate_tax_dispositions("ekonomisk_forening") is True
    assert requires_auditor_regardless_of_size("ekonomisk_forening") is True
    assert supports_member_capital("ekonomisk_forening") is True
    assert supports_accounting_framework("ekonomisk_forening", "K2") is True
    # K3 opens for the form with its own equity statement (phase 2).
    assert supports_accounting_framework("ekonomisk_forening", "K3") is False
    assert requires_auditor_regardless_of_size("aktiebolag") is False
    assert supports_member_capital("aktiebolag") is False

  def test_gives_an_ekonomisk_forening_the_ab_override_accounts_with_owner_accounts_on_2890(self) -> None:
    assert template_account_for_form("ekonomisk_forening", "3100", "3004") == "3004"
    assert template_account_for_form("ekonomisk_forening", "6991", "7610") == "7610"
    assert template_account_for_form("ekonomisk_forening", "2013", "2893") == "2890"
    assert template_account_for_form("ekonomisk_forening", "5410", None) == "5410"
    # The ideell förening keeps its base-account behaviour.
    assert template_account_for_form("ideell_forening", "3100", "3004") == "3100"

  @pytest.mark.needs_stub("api.bookkeeping.service.get_revenue_account")
  def test_the_three_account_resolvers_agree_for_the_same_posting(self) -> None:
    # The cross-module half of the case above: bookkeeping's resolvers.
    assert bookkeeping_service.get_revenue_account("exempt", "ekonomisk_forening") == "3004"
    assert bookkeeping_service.get_default_account_for_category("expense_education", "ekonomisk_forening") == "7610"

  def test_taxes_an_ekonomisk_forening_as_a_juridisk_person_like_an_ab_and_unlike_both_other_forms(self) -> None:
    for form in ("aktiebolag", "ekonomisk_forening"):
      assert uses_ink2(form) is True
      assert books_current_tax(form) is True
      assert supports_corporate_tax_dispositions(form) is True
      assert prepares_arsredovisning(form) is True
    for form in ("enskild_firma", "ideell_forening"):
      assert uses_ink2(form) is False
      assert books_current_tax(form) is False
      assert supports_corporate_tax_dispositions(form) is False
      assert supports_accounting_framework(form, "K2") is False
      assert supports_accounting_framework(form, "K3") is False


class TestCreationFlag:
  def test_hides_ideell_forening_until_the_flag_is_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
    flags(monkeypatch)
    assert is_entity_type_creatable("ideell_forening") is False
    assert is_entity_type_creatable("aktiebolag") is True
    assert creatable_entity_types() == ["enskild_firma", "aktiebolag"]

  def test_offers_ideell_forening_when_the_flag_is_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
    flags(monkeypatch, ideell="true")
    assert is_entity_type_creatable("ideell_forening") is True
    assert creatable_entity_types() == ["enskild_firma", "aktiebolag", "ideell_forening"]

  def test_offers_ekonomisk_forening_only_when_its_flag_is_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
    flags(monkeypatch, ekonomisk="true")
    assert is_entity_type_creatable("ekonomisk_forening") is True
    assert creatable_entity_types() == ["enskild_firma", "aktiebolag", "ekonomisk_forening"]


# ── legal-forms.test.ts ──────────────────────────────────────────────


def leaves(profile: LegalFormProfile) -> dict[str, object]:
  """Leaf capability fields, dotted, in the order they appear on the profile."""
  return {
    "identity.orgId": profile.identity.org_id,
    "fiscalYear.calendarOnly": profile.fiscal_year.calendar_only,
    "bookkeeping.defaultMethod": profile.bookkeeping.default_method,
    "bookkeeping.simplifiedRegelverk": profile.bookkeeping.simplified_regelverk,
    "bookkeeping.templateColumn": profile.bookkeeping.template_column,
    "bookkeeping.skattekontoAccounts": json.dumps(getattr(profile.bookkeeping, "skattekonto_accounts", None), default=vars),
    "equity.closing": profile.equity.closing,
    "equity.priorYearCarry": profile.equity.prior_year_carry,
    "equity.retained": profile.equity.retained,
    "equity.hasOwners": profile.equity.has_owners,
    "equity.settlement": json.dumps([profile.equity.settlement.withdrawal, profile.equity.settlement.contribution]),
    "equity.memberCapital": profile.equity.member_capital,
    "equity.maintenanceFund": getattr(profile.equity, "maintenance_fund", None),
    "equity.shareRegister": getattr(profile.equity, "share_register", None),
    "filings.incomeReturn": profile.filings.income_return,
    "filings.booksCurrentTax": profile.filings.books_current_tax,
    "filings.corporateTaxDispositions": profile.filings.corporate_tax_dispositions,
    "filings.arsredovisning": profile.filings.arsredovisning,
    "filings.frameworks": json.dumps(profile.filings.frameworks),
    "filings.ixbrl": profile.filings.ixbrl,
    "filings.k3Document": getattr(profile.filings, "k3_document", None),
    "filings.auditorAlwaysRequired": profile.filings.auditor_always_required,
    "filings.forenklatArsbokslut": getattr(profile.filings, "forenklat_arsbokslut", None),
    "filings.revisorspateckningLagrum": getattr(profile.filings, "revisorspateckning_lagrum", None),
    "filings.cashFlowStatement": getattr(profile.filings, "cash_flow_statement", None),
    "filings.housingKeyRatios": getattr(profile.filings, "housing_key_ratios", None),
  }


def named_equity_accounts() -> list[tuple[str, str]]:
  named: list[tuple[str, str]] = []
  for form in ENTITY_TYPES:
    equity = LEGAL_FORMS[form].equity
    maintenance_fund = getattr(equity, "maintenance_fund", None)
    for account in (equity.closing, equity.prior_year_carry, equity.settlement.withdrawal, equity.settlement.contribution, maintenance_fund):
      if account is not None:
        named.append((form, account))
  return named


class TestRegistry:
  @FORMS_AT_PIN
  def test_has_one_profile_per_form_keyed_by_its_own_code_all_swedish(self) -> None:
    for form in ENTITY_TYPES:
      assert LEGAL_FORMS[form].code == form
      assert LEGAL_FORMS[form].jurisdiction == "SE"
      assert legal_form_profile(form) is LEGAL_FORMS[form]
    assert ENTITY_TYPE_LABELS_SV == {
      "enskild_firma": "Enskild firma",
      "aktiebolag": "Aktiebolag",
      "ideell_forening": "Ideell förening",
      "ekonomisk_forening": "Ekonomisk förening",
      "bostadsrattsforening": "Bostadsrättsförening",
    }

  def test_refuses_a_corrupt_form_at_runtime(self) -> None:
    with pytest.raises(UnknownEntityTypeError):
      legal_form_profile("handelsbolag")  # type: ignore[arg-type]

  def test_names_only_accounts_that_exist_in_the_bas_reference(self) -> None:
    for form, account in named_equity_accounts():
      assert accounts_service.get_bas_reference(account) is not None, f"{form}: {account} is not a BAS reference account"

  @FORMS_AT_PIN
  def test_has_no_field_every_form_answers_the_same_way(self) -> None:
    per_form = [leaves(LEGAL_FORMS[form]) for form in ENTITY_TYPES]
    for key in per_form[0]:
      answers = {json.dumps(p[key]) for p in per_form}
      assert len(answers) > 1, f"{key} is identical for every form"

  def test_has_a_flag_reader_for_every_profile_that_declares_a_creation_flag(self) -> None:
    for form in ENTITY_TYPES:
      flag = LEGAL_FORMS[form].creation_flag
      if not flag:
        continue
      assert callable(creation_flag_reader(flag)), f"{form}: no reader for {flag}"

  def test_lists_planned_forms_that_are_not_creatable_yet_with_labels(self) -> None:
    assert planned_legal_forms() is PLANNED_LEGAL_FORMS
    for planned in PLANNED_LEGAL_FORMS:
      assert planned.code not in ENTITY_TYPES
      assert len(planned.label) > 0
      assert planned.jurisdiction == "SE"


class TestCapabilityReaders:
  @FORMS_AT_PIN
  def test_report_the_filing_capabilities_of_each_form(self) -> None:
    assert files_income_return("aktiebolag") == "INK2"
    assert files_income_return("enskild_firma") == "NE"
    assert files_income_return("ideell_forening") == "INK3"
    assert books_current_tax("aktiebolag") is True
    assert books_current_tax("ideell_forening") is False
    assert supports_corporate_tax_dispositions("aktiebolag") is True
    assert supports_corporate_tax_dispositions("enskild_firma") is False
    assert supports_corporate_tax_dispositions("ideell_forening") is False
    assert supports_accounting_framework("aktiebolag", "K3") is True
    assert supports_accounting_framework("ideell_forening", "K2") is False
    assert supports_accounting_framework("ideell_forening", "K1") is True

  @FORMS_AT_PIN
  def test_give_a_bostadsrattsforening_k3_only_an_always_required_kassaflodesanalys_the_6_3_a_key_ratios_and_its_fund(self) -> None:
    from api.companies import entity_type

    assert supports_accounting_framework("bostadsrattsforening", "K3") is True  # type: ignore[arg-type]
    assert supports_accounting_framework("bostadsrattsforening", "K2") is False  # type: ignore[arg-type]
    cash_flow_statement_requirement = entity_type.cash_flow_statement_requirement  # type: ignore[attr-defined]
    assert cash_flow_statement_requirement("bostadsrattsforening") == "always"
    assert cash_flow_statement_requirement("aktiebolag") == "larger"
    assert cash_flow_statement_requirement("enskild_firma") is None
    requires_housing_key_ratios = entity_type.requires_housing_key_ratios  # type: ignore[attr-defined]
    assert requires_housing_key_ratios("bostadsrattsforening") is True
    # The K3 document is the aktiebolag's: kapitel 38 is not in it yet.
    has_k3_arsredovisning_document = entity_type.has_k3_arsredovisning_document  # type: ignore[attr-defined]
    assert has_k3_arsredovisning_document("bostadsrattsforening") is False
    assert has_k3_arsredovisning_document("ekonomisk_forening") is False
    assert has_k3_arsredovisning_document("aktiebolag") is True
    assert requires_housing_key_ratios("ekonomisk_forening") is False
    maintenance_fund_account = entity_type.maintenance_fund_account  # type: ignore[attr-defined]
    assert maintenance_fund_account("bostadsrattsforening") == "2088"
    assert maintenance_fund_account("aktiebolag") is None
    # Not modelled yet: no income return, no tax booking, no dispositions.
    assert files_income_return("bostadsrattsforening") is None  # type: ignore[arg-type]
    assert books_current_tax("bostadsrattsforening") is False  # type: ignore[arg-type]
    assert supports_corporate_tax_dispositions("bostadsrattsforening") is False  # type: ignore[arg-type]
    assert has_owners("bostadsrattsforening") is False  # type: ignore[arg-type]

  @FORMS_AT_PIN
  def test_prepare_the_forenklat_arsbokslut_only_where_an_allmant_rad_for_it_is_modelled(self) -> None:
    from api.companies import entity_type

    prepares_forenklat_arsbokslut = entity_type.prepares_forenklat_arsbokslut  # type: ignore[attr-defined]
    assert prepares_forenklat_arsbokslut("ideell_forening") == "BFNAR 2010:1"
    assert prepares_forenklat_arsbokslut("aktiebolag") is None
    assert prepares_forenklat_arsbokslut("ekonomisk_forening") is None
    # BFNAR 2006:1 for the enskild firma is not built yet.
    assert prepares_forenklat_arsbokslut("enskild_firma") is None

  def test_know_that_a_forening_has_members_not_owners(self) -> None:
    assert has_owners("enskild_firma") is True
    assert has_owners("aktiebolag") is True
    assert has_owners("ideell_forening") is False
    assert legal_form_glossary("ideell_forening") == Glossary(entity="föreningen", owner="Medlem", meeting="årsmöte")
    assert legal_form_glossary("enskild_firma").meeting is None

  def test_resolve_a_template_account_per_form_exactly_as_before_the_profiles(self) -> None:
    assert template_account_for_form("enskild_firma", "2013", "2893") == "2013"
    assert template_account_for_form("aktiebolag", "2013", "2893") == "2893"
    assert template_account_for_form("aktiebolag", "6991", None) == "6991"
    assert template_account_for_form("ideell_forening", "2013", "2893") == "2890"
    assert template_account_for_form("ideell_forening", "2018", None) == "2890"
    assert template_account_for_form("ideell_forening", "6991", "6991") == "6991"
    assert template_account_for_form("ideell_forening", None, None) is None


class TestCreationGateReadsTheProfileFlag:
  def test_opens_a_flagged_form_only_when_its_variable_is_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
    flags(monkeypatch)
    assert is_entity_type_creatable("ideell_forening") is False
    flags(monkeypatch, ideell="true")
    assert is_entity_type_creatable("ideell_forening") is True
    assert is_entity_type_creatable("aktiebolag") is True

  @FORMS_AT_PIN
  def test_keeps_bostadsrattsforening_closed_until_its_flag_is_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BOSTADSRATTSFORENING_ENABLED", "", raising=False)
    assert is_entity_type_creatable("bostadsrattsforening") is False  # type: ignore[arg-type]
    monkeypatch.setattr(settings, "BOSTADSRATTSFORENING_ENABLED", "true", raising=False)
    assert is_entity_type_creatable("bostadsrattsforening") is True  # type: ignore[arg-type]
