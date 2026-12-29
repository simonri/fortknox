"""What a register import row states, as against what its parser fills in (port of src/lib/import/shared/stated-fields.ts).

The parsers fill in what a file does not give, so a new record is complete: a type read from the rest of the row, the
country SE. An update writes what the row states and keeps the record's own for the rest, so each parsed row says what it
states."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict

from api.common.zod import js_trim

# 'type' when the row's cell names one, 'business' when it says only that the party is a company, None when it is silent.
type TypeStated = Literal["type", "business"] | None

# Words for a company of no particular kind ("Företag" is Fortnox's own value).
ANY_BUSINESS_WORDS = ("företag", "foretag", "business")


def says_only_company(cell: str | None) -> bool:
  return cell is not None and js_trim(cell.lower()) in ANY_BUSINESS_WORDS


def stated_type(*, only_company: bool, names_type: bool) -> TypeStated:
  if only_company:
    return "business"
  return "type" if names_type else None


def update_writes_type(stated: TypeStated, record_type: str) -> bool:
  """updateWritesType: a type the row names, or a company where the record is a private person. A company keeps its own
  kind."""
  return stated == "type" or (stated == "business" and record_type == "individual")


@dataclass(frozen=True, slots=True)
class StatedTypeAndCountry:
  """A row's type and country as an update weighs them: what it reads, and what of it the file states."""

  type: str
  type_stated: TypeStated
  country: str
  country_stated: bool


class TypeAndCountryWrite(TypedDict):
  """What an update writes; a key left out keeps the record's own."""

  type: NotRequired[str]
  country: NotRequired[str]


@dataclass(frozen=True, slots=True)
class TypeAndCountryUpdate:
  """The fields to write, or the rule they break (`broken`) beside what the row states."""

  write: TypeAndCountryWrite
  broken: str | None = None


def type_and_country_for_update(
  row: StatedTypeAndCountry, record_type: str, record_country: str, broken_rule: Callable[[str, str, bool], str | None]
) -> TypeAndCountryUpdate:
  """typeAndCountryForUpdate. `broken_rule` judges a type and country on the register's own rules, told whether the update
  writes either. When what the row states breaks one, the row's own reading fills in the one it does not state from the
  one it does, but never a private person (a personnummer-shaped number may be a sole trader's org number)."""
  type_named = row.type_stated == "type"
  type_written = update_writes_type(row.type_stated, record_type)
  party_type = row.type if type_written else record_type
  country = row.country if row.country_stated else record_country
  stated: TypeAndCountryWrite = {}
  if type_written:
    stated["type"] = party_type
  if row.country_stated:
    stated["country"] = country
  broken = broken_rule(party_type, country, type_written or row.country_stated)
  if not broken:
    return TypeAndCountryUpdate(stated)
  fills_in = not row.country_stated and row.type != record_type if type_named else row.country_stated and not type_written and row.type != "individual"
  if not fills_in:
    return TypeAndCountryUpdate(stated, broken)
  if still_broken := broken_rule(row.type, row.country, True):
    return TypeAndCountryUpdate(stated, still_broken)
  return TypeAndCountryUpdate({"type": row.type, "country": row.country})
