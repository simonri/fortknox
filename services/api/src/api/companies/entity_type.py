"""The legal forms Fortknox books for, and the readers every call site uses to ask what a form can do (port of
src/lib/company/entity-type.ts; the first readers were ported early by tenancy.api.01/02, the rest by tenancy.api.03).

The facts live in one profile per form (api.companies.forms, contract docs/LEGAL-FORMS.md). Call sites read a
capability (`files_income_return(form) == "INK2"`, `has_owners(form)`) and never compare the form to a string.
"""

import json
from collections.abc import Callable, Mapping
from typing import Any, Literal, TypeGuard, get_args
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.public_flags import flag_enabled
from api.companies.forms import (
  LEGAL_FORMS,
  PLANNED_LEGAL_FORMS,
  AccountingFramework,
  EntityTypeCode,
  Glossary,
  IncomeReturn,
  LegalFormProfile,
  PlannedLegalForm,
)

type EntityType = EntityTypeCode
ENTITY_TYPES: tuple[EntityType, ...] = get_args(EntityTypeCode.__value__)

__all__ = [
  "ENTITY_TYPES",
  "ENTITY_TYPE_LABELS_SV",
  "AccountingFramework",
  "EntityType",
  "IncomeReturn",
  "UnknownEntityTypeError",
]


class UnknownEntityTypeError(Exception):
  code = "COMPANY_ENTITY_TYPE_UNKNOWN"

  def __init__(self, value: Any) -> None:
    shown = json.dumps(value, ensure_ascii=False) if isinstance(value, str | int | float | bool) or value is None else repr(value)
    if value is None:
      # JSON.stringify(undefined) is undefined; a missing value shows as the TS rendered it.
      shown = "undefined"
    super().__init__(f"Unknown company entity_type {shown}: expected one of {', '.join(ENTITY_TYPES)}")


def is_entity_type(value: Any) -> TypeGuard[EntityType]:
  return isinstance(value, str) and value in ENTITY_TYPES


def parse_entity_type(value: Any) -> EntityType:
  """Narrow a raw DB/JSON value; raises instead of defaulting."""
  if is_entity_type(value):
    return value
  raise UnknownEntityTypeError(value)


def legal_form_profile(entity_type: EntityType) -> LegalFormProfile:
  """The profile behind a form; a corrupt string that slipped past the DB CHECK raises."""
  profile = LEGAL_FORMS.get(entity_type) if isinstance(entity_type, str) else None
  if profile is None:
    raise UnknownEntityTypeError(entity_type)
  return profile


# Statutory Swedish names, kept in Swedish in both locales.
ENTITY_TYPE_LABELS_SV: dict[EntityType, str] = {form: LEGAL_FORMS[form].label for form in ENTITY_TYPES}


def by_entity_type[T](entity_type: EntityType, arms: Mapping[str, T]) -> T:
  """Exhaustive dispatch for the few sites where the answer is genuinely per form and not a capability."""
  if not isinstance(entity_type, str) or entity_type not in arms:
    raise UnknownEntityTypeError(entity_type)
  return arms[entity_type]


async def resolve_company_entity_type(session: AsyncSession, company_id: UUID | str, hint: Any = None) -> EntityType:
  """A company's legal form for a booking path: a valid `hint` (usually company_settings.entity_type) as is, else the
  canonical companies.entity_type. Never defaults: a wrong form books to the wrong equity account."""
  if is_entity_type(hint):
    return hint
  try:
    async with session.begin_nested():
      value = (await session.execute(text("SELECT entity_type FROM companies WHERE id = :c"), {"c": company_id})).scalar_one_or_none()
  except SQLAlchemyError as e:
    raise RuntimeError(f"Failed to load company entity type: {e}") from e
  return parse_entity_type(value)


# ── Creation gate ────────────────────────────────────────────────────

# Accounted's NEXT_PUBLIC_*_ENABLED creation flags (the profiles' creation_flag) are settings fields here
# (FORTKNOX_IDEELL_FORENING_ENABLED, ...), read at call time.
IDEELL_FORENING_FLAG = "NEXT_PUBLIC_IDEELL_FORENING_ENABLED"
EKONOMISK_FORENING_FLAG = "NEXT_PUBLIC_EKONOMISK_FORENING_ENABLED"
BOSTADSRATTSFORENING_FLAG = "NEXT_PUBLIC_BOSTADSRATTSFORENING_ENABLED"


def _setting(name: str) -> Callable[[], str | None]:
  def read() -> str | None:
    from api.settings import settings

    return getattr(settings, name, None)

  return read


_CREATION_FLAG_READERS: dict[str, Callable[[], str | None]] = {
  IDEELL_FORENING_FLAG: _setting("IDEELL_FORENING_ENABLED"),
  EKONOMISK_FORENING_FLAG: _setting("EKONOMISK_FORENING_ENABLED"),
  BOSTADSRATTSFORENING_FLAG: _setting("BOSTADSRATTSFORENING_ENABLED"),
}


def creation_flag_reader(flag: str) -> Callable[[], str | None] | None:
  return _CREATION_FLAG_READERS.get(flag)


def is_entity_type_creatable(entity_type: EntityType) -> bool:
  """A form behind a creation flag is creatable only while its flag is on (exactly "true"). A flag without a reader
  is closed: silently open would be the worse bug."""
  flag = legal_form_profile(entity_type).creation_flag
  if not flag:
    return True
  read = _CREATION_FLAG_READERS.get(flag)
  return flag_enabled(read()) if read else False


def creatable_entity_types() -> list[EntityType]:
  """Forms a user may pick right now (feature flags applied)."""
  return [form for form in ENTITY_TYPES if is_entity_type_creatable(form)]


def planned_legal_forms() -> tuple[PlannedLegalForm, ...]:
  """Forms that are scoped but not creatable, for the picker's "kommer snart" stop."""
  return PLANNED_LEGAL_FORMS


# ── Capability readers ───────────────────────────────────────────────


def result_closing_accounts(entity_type: EntityType) -> dict[str, str | None]:
  """{closing, closingName, priorYearCarry}: the account the year's result closes to, its name, and the account the
  previous year's result moves to at the next year start (None when the form closes straight into equity)."""
  equity = legal_form_profile(entity_type).equity
  return {"closing": equity.closing, "closingName": equity.closing_name, "priorYearCarry": equity.prior_year_carry}


def retained_result_account(entity_type: EntityType) -> str:
  """Balanserat resultat: AB 2091, förening 2067; an enskild firma keeps earlier results on 2010."""
  return legal_form_profile(entity_type).equity.retained


def owner_settlement_account(entity_type: EntityType, direction: Literal["withdrawal", "contribution"]) -> str:
  """Money settled with the owner (EF egna uttag/insättningar, AB skuld till aktieägare); 2890 for a förening."""
  settlement = legal_form_profile(entity_type).equity.settlement
  return settlement.withdrawal if direction == "withdrawal" else settlement.contribution


def has_owners(entity_type: EntityType) -> bool:
  """Whether someone owns the company; False for a förening, which has members."""
  return legal_form_profile(entity_type).equity.has_owners


# Owner-side accounts a booking template may name in its base/AB columns.
_OWNER_SETTLEMENT_ACCOUNTS = frozenset(
  account
  for form in ENTITY_TYPES
  if LEGAL_FORMS[form].equity.has_owners
  for account in (LEGAL_FORMS[form].equity.settlement.withdrawal, LEGAL_FORMS[form].equity.settlement.contribution)
)


def template_account_for_form(entity_type: EntityType, base: str | None, ab_override: str | None) -> str | None:
  """A booking template's account for the form: the base (enskild firma) column or the `_ab` override per the form's
  template column; a form without owners turns any owner account into its member settlement account."""
  profile = legal_form_profile(entity_type)
  picked = (ab_override if ab_override is not None else base) if profile.bookkeeping.template_column == "ab" else base
  if not profile.equity.has_owners and picked and picked in _OWNER_SETTLEMENT_ACCOUNTS:
    return profile.equity.settlement.withdrawal
  return picked


def prepares_arsredovisning(entity_type: EntityType) -> bool:
  return legal_form_profile(entity_type).filings.arsredovisning


def prepares_forenklat_arsbokslut(entity_type: EntityType) -> Literal["BFNAR 2010:1"] | None:
  """The förenklat årsbokslut the product prepares for the form, by the BFN allmänt råd it follows (ideell förening:
  BFNAR 2010:1); None when none."""
  return legal_form_profile(entity_type).filings.forenklat_arsbokslut


def files_income_return(entity_type: EntityType) -> IncomeReturn:
  """The income return the product prepares for the form; None when none is modelled."""
  return legal_form_profile(entity_type).filings.income_return


def uses_ink2(entity_type: EntityType) -> bool:
  """Whether the form files Inkomstdeklaration 2 (aktiebolag, ekonomisk förening)."""
  return files_income_return(entity_type) == "INK2"


def books_current_tax(entity_type: EntityType) -> bool:
  """Whether the year-end books the year's income tax as a liability (AB 2510/8910)."""
  return legal_form_profile(entity_type).filings.books_current_tax


def supports_corporate_tax_dispositions(entity_type: EntityType) -> bool:
  """Periodiseringsfond and överavskrivningar proposals in the year-end wizard."""
  return legal_form_profile(entity_type).filings.corporate_tax_dispositions


def supports_accounting_framework(entity_type: EntityType, framework: AccountingFramework) -> bool:
  return framework in legal_form_profile(entity_type).filings.frameworks


def has_k3_arsredovisning_document(entity_type: EntityType) -> bool:
  """Whether the product's K3 årsredovisning document is built for the form (the aktiebolag today)."""
  return legal_form_profile(entity_type).filings.k3_document


def supports_ixbrl(entity_type: EntityType) -> bool:
  """Whether a Bolagsverket iXBRL taxonomy covers the form (the K2 taxonomy is aktiebolag-only)."""
  return legal_form_profile(entity_type).filings.ixbrl


def requires_auditor_regardless_of_size(entity_type: EntityType) -> bool:
  """A revisor is required whatever the size (ekonomisk förening, EFL 8 kap. 1 §)."""
  return legal_form_profile(entity_type).filings.auditor_always_required


def keeps_share_register(entity_type: EntityType) -> bool:
  """The company keeps an aktiebok (ABL 5 kap.): aktiebolag only."""
  return legal_form_profile(entity_type).equity.share_register


def revisorspateckning_lagrum(entity_type: EntityType) -> str | None:
  """The provision behind the revisorspåteckning (the revisor's hänvisning to the revisionsberättelse on the
  årsredovisning) for the form, as the PDF cites it; None when no statute has the form's revisor make one."""
  return legal_form_profile(entity_type).filings.revisorspateckning_lagrum


def supports_member_capital(entity_type: EntityType) -> bool:
  """Bound equity is member capital (2083/2084) rather than aktiekapital (2081)."""
  return legal_form_profile(entity_type).equity.member_capital


def requires_development_fund(entity_type: EntityType) -> bool:
  """ÅRL 4 kap. 2 § andra stycket: capitalised own development needs a fond för utvecklingsutgifter."""
  return legal_form_profile(entity_type).equity.development_fund


def fiscal_year_locked_to_calendar(entity_type: EntityType) -> bool:
  """BFL 3 kap 1 §: a fysisk person (enskild firma) is bound to the calendar year."""
  return legal_form_profile(entity_type).fiscal_year.calendar_only


def uses_personnummer_as_org_number(entity_type: EntityType) -> bool:
  """The org number is the owner's personnummer only for an enskild firma."""
  return legal_form_profile(entity_type).identity.org_id == "personnummer"


def default_accounting_method(entity_type: EntityType) -> Literal["accrual", "cash"]:
  return legal_form_profile(entity_type).bookkeeping.default_method


def simplified_year_end_regelverk(entity_type: EntityType) -> Literal["K1", "K2"]:
  """Simplified year-end regelverk label used by the accrual threshold logic (K1: 5 000 kr per post may stay
  unperiodised)."""
  return legal_form_profile(entity_type).bookkeeping.simplified_regelverk


def legal_form_glossary(entity_type: EntityType) -> Glossary:
  """Swedish nouns that differ by law, for standalone labels. Sentences stay form-neutral."""
  return legal_form_profile(entity_type).glossary


def maintenance_fund_account(entity_type: EntityType) -> str | None:
  """Fond för yttre underhåll (K3 38.14-38.15): the bundet account its omföring moves to and from, or None for a form
  without one."""
  return legal_form_profile(entity_type).equity.maintenance_fund


def cash_flow_statement_requirement(entity_type: EntityType) -> Literal["always", "larger"] | None:
  """When the årsredovisning must hold a kassaflödesanalys (ÅRL 2 kap. 1 § andra stycket): always for a
  bostadsrättsförening, as a större företag otherwise, None when no årsredovisning is prepared."""
  return legal_form_profile(entity_type).filings.cash_flow_statement


def requires_housing_key_ratios(entity_type: EntityType) -> bool:
  """The förvaltningsberättelse carries the ÅRL 6 kap. 3 a § key ratios (bostadsrättsförening)."""
  return legal_form_profile(entity_type).filings.housing_key_ratios
