"""Legal-form readers (partial port of src/lib/company/entity-type.ts and the lib/company/forms profiles, ported early
by tenancy.api.01 for the readers its routes need; tenancy.api.03 ports the rest of the profile).

Only the profile fields these readers consult are carried here: the creation flag, the income return and the
accounting frameworks of each form. Call sites read a capability, never compare entity_type to a string.
"""

from dataclasses import dataclass
from typing import Any, Literal, TypeGuard, get_args

from api.common.public_flags import flag_enabled

type EntityType = Literal["enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening"]
ENTITY_TYPES: tuple[EntityType, ...] = get_args(EntityType.__value__)

type AccountingFramework = Literal["K1", "K2", "K3"]
type IncomeReturn = Literal["INK2", "NE", "INK3"] | None

# Accounted's NEXT_PUBLIC_*_ENABLED creation flags: settings fields (FORTKNOX_IDEELL_FORENING_ENABLED, ...), read
# at call time.
IDEELL_FORENING_FLAG = "IDEELL_FORENING_ENABLED"
EKONOMISK_FORENING_FLAG = "EKONOMISK_FORENING_ENABLED"


@dataclass(frozen=True, slots=True)
class _Profile:
  income_return: IncomeReturn
  frameworks: tuple[AccountingFramework, ...]
  org_id: Literal["personnummer", "organisationsnummer"] = "organisationsnummer"
  creation_flag: str | None = None
  # fiscalYear.calendarOnly: BFL 3 kap 1 §, a fysisk person is bound to the calendar year.
  calendar_only: bool = False


# lib/company/forms/se-*.ts: filings.incomeReturn, filings.frameworks, identity.orgId, fiscalYear.calendarOnly and
# creationFlag.
_PROFILES: dict[str, _Profile] = {
  "enskild_firma": _Profile(income_return="NE", frameworks=("K1",), org_id="personnummer", calendar_only=True),
  "aktiebolag": _Profile(income_return="INK2", frameworks=("K2", "K3")),
  "ideell_forening": _Profile(income_return=None, frameworks=("K1",), creation_flag=IDEELL_FORENING_FLAG),
  "ekonomisk_forening": _Profile(income_return="INK2", frameworks=("K2",), creation_flag=EKONOMISK_FORENING_FLAG),
}


class UnknownEntityTypeError(Exception):
  code = "COMPANY_ENTITY_TYPE_UNKNOWN"

  def __init__(self, value: Any) -> None:
    import json

    shown = json.dumps(value) if isinstance(value, str | int | float | bool) or value is None else repr(value)
    super().__init__(f"Unknown company entity_type {shown}: expected one of {', '.join(ENTITY_TYPES)}")


def is_entity_type(value: Any) -> TypeGuard[EntityType]:
  return isinstance(value, str) and value in ENTITY_TYPES


def _profile(entity_type: str) -> _Profile:
  profile = _PROFILES.get(entity_type)
  if profile is None:
    raise UnknownEntityTypeError(entity_type)
  return profile


def is_entity_type_creatable(entity_type: EntityType) -> bool:
  """A form behind a creation flag is creatable only while its flag is on (exactly "true")."""
  flag = _profile(entity_type).creation_flag
  if not flag:
    return True
  from api.settings import settings

  return flag_enabled(getattr(settings, flag, None))


def files_income_return(entity_type: EntityType) -> IncomeReturn:
  return _profile(entity_type).income_return


def uses_ink2(entity_type: EntityType) -> bool:
  """Whether the form files Inkomstdeklaration 2 (aktiebolag, ekonomisk förening)."""
  return files_income_return(entity_type) == "INK2"


def supports_accounting_framework(entity_type: EntityType, framework: AccountingFramework) -> bool:
  return framework in _profile(entity_type).frameworks


def uses_personnummer_as_org_number(entity_type: EntityType) -> bool:
  """The org number is the owner's personnummer only for an enskild firma."""
  return _profile(entity_type).org_id == "personnummer"


def fiscal_year_locked_to_calendar(entity_type: EntityType) -> bool:
  """BFL 3 kap 1 §: a fysisk person (enskild firma) is bound to the calendar year."""
  return _profile(entity_type).calendar_only
