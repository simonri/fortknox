"""Formatting shared by the formation document builders (port of src/lib/formation/documents/format.ts): kronor, counts, personnummer,
organisation numbers and the blank line printed where a value is not known yet. Pure string logic, so the builders stay pure."""

from collections.abc import Sequence
from typing import Final

from api.common.format import intl_decimal
from api.common.invariants.org_number import format_org_number_display
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.corporate.formation.answers import Answers, Party, primary_name
from api.corporate.formation.documents.context import DocumentContext
from api.customers.personal_number_shape import mask_personnummer
from api.money import Number, js_math_round, round_ore, to_double
from api.salary.personnummer import format_personnummer

# Printed where a value is unknown, so the founder fills it in by hand.
BLANK: Final = "____________"

_NO_BREAK_SPACE = js_re(r"[\u00a0\u202f]")
_NON_DIGIT = js_re(r"\D")
_TRAILING_STOP = js_re(r"[.\s]+$")


def _plain(text: str) -> str:
  """sv-SE groups digits with a no-break space and writes negatives with U+2212; both become their plain ASCII forms so every renderer
  and font prints them."""
  return _NO_BREAK_SPACE.sub(" ", text).replace("\u2212", "-")


def kr(amount: Number) -> str:
  """ "25 000 kr", or "33,33 kr" when the amount has öre."""
  return f"{_plain(intl_decimal(round_ore(amount), minimum_fraction_digits=2, maximum_fraction_digits=2, strip_if_integer=True))} kr"


def kronor(amount: Number) -> str:
  """ "25 000" without the unit, for the "lägst ... kronor" sentences."""
  return count(js_math_round(to_double(amount)))


def count(n: Number) -> str:
  """ "1 000" """
  return _plain(intl_decimal(n, maximum_fraction_digits=0))


def percent_text(value: float) -> str:
  """ "33,3 procent" from a 0-100 value."""
  return f"{_plain(intl_decimal(js_math_round(value * 10) / 10, maximum_fraction_digits=1))} procent"


def or_blank(value: str | None) -> str:
  return js_trim(value or "") or BLANK


def _digits_of(value: str | None) -> str:
  return _NON_DIGIT.sub("", value or "")


def display_personnummer(value: str | None) -> str:
  """ÅÅÅÅMMDD-NNNN for a 12-digit personnummer, the blank line when missing."""
  digits = _digits_of(value)
  return format_personnummer(digits) if len(digits) == 12 else or_blank(value)


def masked_personnummer(value: str | None) -> str:
  """The repository's own mask, the birth date shown and the last four hidden. Used where the text leaves Fortknox (bolaget.md for the
  founder's own AI assistant)."""
  digits = _digits_of(value)
  return mask_personnummer(digits) if digits else BLANK


def display_org_number(value: str | None) -> str:
  """NNNNNN-NNNN, the blank line when missing."""
  text = js_trim(value or "")
  return format_org_number_display(text) if text else BLANK


def party_id_number(p: Party) -> str:
  """Personnummer for a person, organisation number for a founding company."""
  return display_personnummer(p["personnummer"]) if p["type"] == "person" else display_org_number(p["orgNumber"])


def party_name(p: Party) -> str:
  return or_blank(p["name"])


def company_name(a: Answers, ctx: DocumentContext) -> str:
  """The registered name once known, else the first name proposal, else a blank."""
  registration = ctx.get("registration")
  registered = js_trim(registration["name"]) if registration else ""
  if registered:
    return registered
  return primary_name(a) if name_proposals(a) else BLANK


def company_name_with_status(a: Answers, ctx: DocumentContext) -> str:
  """ "Testbolaget AB under bildande" before registration, the name after."""
  name = company_name(a, ctx)
  return name if ctx.get("registration") else f"{name} under bildande"


def company_org_number(ctx: DocumentContext) -> str:
  """The organisation number once registered, else "Under bildande"."""
  registration = ctx.get("registration")
  return display_org_number(registration["orgNumber"]) if registration else "Under bildande"


def name_proposals(a: Answers) -> list[str]:
  """The name proposals that are filled in, in the order Bolagsverket tries them."""
  return filled(a["names"])


def filled(names: Sequence[str]) -> list[str]:
  """The names that are more than blanks, trimmed."""
  return [name for name in map(js_trim, names) if name]


def description_text(a: Answers) -> str:
  """The rest of the verksamhet sentence, without a trailing full stop."""
  return _TRAILING_STOP.sub("", js_trim(a["description"])) or BLANK


def business_sentence(a: Answers) -> str:
  return f"Aktiebolaget ska bedriva {description_text(a)}."


def join_names(names: Sequence[str]) -> str:
  """ "A", "A och B", "A, B och C" """
  if not names:
    return BLANK
  return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} och {names[-1]}"


def subtitle_for(a: Answers, ctx: DocumentContext) -> str:
  return f"{company_name_with_status(a, ctx)}, {ctx['today']}"
