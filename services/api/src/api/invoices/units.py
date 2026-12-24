"""src/lib/invoices/units.ts (invoicing.api.13): the unit vocabulary offered on article and invoice lines.

These are suggestions, not validation: `unit` is free text (the API accepts any non-empty string up to 32 characters),
and the list only keeps the common units one click away on every surface. A suggested unit needs a UN/ECE Rec 20 code
in api.invoices.peppol_bis_billing.UNIT_CODES, a plain name in UNIT_NAMES, and an English label in
api.invoices.pdf_parts.unit_label when the code is a Swedish word (tests/invoicing/test_units.py pins all three).

The codes stay Swedish in both locales: they are invoice data, not UI chrome.
"""

from collections.abc import Sequence
from typing import Literal, NotRequired, TypedDict

from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.zod import js_trim

type UnitSuggestion = Literal["st", "tim", "dag", "månad", "km", "kg", "m", "kvm", "år", "l", "m3", "vecka"]

# Ordered by how often the unit is used, so the picker reads top down.
UNIT_SUGGESTIONS: tuple[UnitSuggestion, ...] = ("st", "tim", "dag", "månad", "km", "kg", "m", "kvm", "år", "l", "m3", "vecka")

# Mirrors `unit`'s max length in the API schemas, so the input cannot produce a 400.
UNIT_MAX_LENGTH = 32


class UnitName(TypedDict):
  sv: str
  en: str


# The plain name the unit picker prints beside each code. UI chrome, so it follows the interface language.
UNIT_NAMES: dict[UnitSuggestion, UnitName] = {
  "st": {"sv": "styck", "en": "pieces"},
  "tim": {"sv": "timmar", "en": "hours"},
  "dag": {"sv": "dagar", "en": "days"},
  "månad": {"sv": "månader", "en": "months"},
  "km": {"sv": "kilometer", "en": "kilometres"},
  "kg": {"sv": "kilogram", "en": "kilograms"},
  "m": {"sv": "meter", "en": "metres"},
  "kvm": {"sv": "kvadratmeter", "en": "square metres"},
  "år": {"sv": "år", "en": "years"},
  "l": {"sv": "liter", "en": "litres"},
  "m3": {"sv": "kubikmeter", "en": "cubic metres"},
  "vecka": {"sv": "veckor", "en": "weeks"},
}

_WHITESPACE_RUN = js_re(r"\s+")


def is_unit_suggestion(unit: str) -> bool:
  return unit in UNIT_SUGGESTIONS


def unit_name(unit: str, locale: str) -> str | None:
  """The name printed beside a code in the picker, or None: a unit we do not suggest, or a name that only repeats the
  code ("år  år")."""
  if not is_unit_suggestion(unit):
    return None
  name = UNIT_NAMES[unit]["en" if locale == "en" else "sv"]  # type: ignore[index]
  return None if name == unit else name


def unit_picker_options(current: str | None, earlier: Sequence[str] = ()) -> list[str]:
  """The codes the picker lists for a field holding `current`: always the whole suggestion list. A stored unit we do
  not suggest goes first, so it shows as the current choice; `earlier` carries such a unit the field held before."""
  custom: list[str] = []
  for candidate in [current if current is not None else "", *earlier]:
    unit = js_trim(candidate)
    if unit != "" and not is_unit_suggestion(unit) and unit not in custom:
      custom.append(unit)
  return [*custom, *UNIT_SUGGESTIONS]


def normalize_custom_unit(text: str) -> str:
  """The "Annan enhet" text as the picker would commit it: trimmed, inner whitespace collapsed. Never shortened: a unit
  over UNIT_MAX_LENGTH is refused by custom_unit_outcome, not silently cut to a different word. Empty means nothing to
  commit."""
  return _WHITESPACE_RUN.sub(" ", js_trim(text))


type CustomUnitTrigger = Literal["enter", "close", "escape"]
"""What ends an "Annan enhet" entry: Enter in the field, the list closing any other way, or Escape."""


class CustomUnitOutcome(TypedDict):
  """commit: put `unit` in the field and close the list. close: leave the field as it was. keep_open: `invalid` marks the
  text as one the API would refuse."""

  action: Literal["commit", "close", "keep_open"]
  unit: NotRequired[str]
  invalid: NotRequired[bool]


def custom_unit_outcome(text: str, trigger: CustomUnitTrigger) -> CustomUnitOutcome:
  """What the picker does with the typed text when an entry ends: closing the list commits it as Enter does (PH 180), and
  Escape is the one way to leave without it. Blank text never overwrites the field, and text over UNIT_MAX_LENGTH keeps
  the list open rather than committing a unit the API would answer with a 400."""
  if trigger == "escape":
    return {"action": "close"}
  unit = normalize_custom_unit(text)
  if js_slice(unit, UNIT_MAX_LENGTH) != unit:
    return {"action": "keep_open", "invalid": True}
  if unit:
    return {"action": "commit", "unit": unit}
  return {"action": "keep_open", "invalid": False} if trigger == "enter" else {"action": "close"}
