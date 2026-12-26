"""Skatteverket's INK3 field codes, pinned per SKV269 edition (port of src/lib/reports/ink3/field-table.ts).

Each table is derived from the field-name xls files Skatteverket publishes in an edition's SKV269 package (INK3R, INK3S,
INK3SUF) and records their names and sha256. An edition holds until the next one is published, and its package lists the
beskattningsperioder it covers. No code is guessed: a räkenskapsår no table covers is refused. The next edition is one more JSON
file derived the same way, plus one line below.

Labels are Skatteverket's form labels and stay Swedish in both locales."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from api.tax.sru.envelope import sru_income_year, sru_period_suffix

Ink3Blankett = Literal["INK3R", "INK3S", "INK3SUF"]
# INK3R's income statement has two columns: what the books say, and the taxable part.
Ink3Column = Literal["bokforing", "skattepliktig"]
# The package's Vardeforrad value sets: Numeriskt_A any whole krona amount, _B a non-negative one, _N 0 to 100, Str_X a ticked
# box ("X"), Str_36 at most 36 characters of text.
Ink3Datatyp = Literal["Numeriskt_A", "Numeriskt_B", "Numeriskt_N", "Str_X", "Str_36"]


@dataclass(frozen=True, slots=True)
class Ink3FieldDefinition:
  code: str
  blankett: Ink3Blankett
  # The printed row, e.g. '5.1', '6.2', '7.3a'; None for an unnumbered box.
  ruta: str | None
  label: str
  # The xls attribute text, whitespace collapsed.
  attribute: str
  datatyp: Ink3Datatyp
  mandatory: bool
  # The printed sign: '+' adds, '-' subtracts, '*' a stated amount.
  sign: Literal["+", "-", "*"] | None
  rule: str | None
  column: Ink3Column | None


# Compared by identity, so the layout can be cached per table.
@dataclass(frozen=True, eq=False)
class Ink3FieldTable:
  # The edition: the beskattningsperiod the package is published from.
  beskattningsperiod: str
  # Every beskattningsperiod the package lists as covered, the edition's own first.
  covers: tuple[str, ...]
  source: Mapping[str, Any]
  datatypes: Mapping[str, str]
  notes: Mapping[str, str]
  fields: tuple[Ink3FieldDefinition, ...]
  by_code: Mapping[str, Ink3FieldDefinition]


def _load(name: str) -> Ink3FieldTable:
  raw = json.loads((Path(__file__).parent / name).read_text())
  fields = tuple(Ink3FieldDefinition(**{key: field[key] for key in Ink3FieldDefinition.__slots__}) for field in raw["fields"])
  return Ink3FieldTable(
    beskattningsperiod=raw["beskattningsperiod"],
    covers=tuple(raw["covers"]),
    source=raw["source"],
    datatypes=raw["datatypes"],
    notes=raw["notes"],
    fields=fields,
    by_code={field.code: field for field in fields},
  )


# Add an edition here, never a guess in code.
INK3_FIELD_TABLES: dict[str, Ink3FieldTable] = {"2026P4": _load("field_table_2026P4.json")}


def ink3_beskattningsperiod(period_end: str) -> str:
  """ink3Beskattningsperiod: the beskattningsperiod a räkenskapsår belongs to, from its last day: '2026P4' for 2026-12-31."""
  return f"{sru_income_year(period_end)}{sru_period_suffix(period_end)}"


class Ink3PeriodNotSupportedError(Exception):
  code = "TAX_DECL_INK3_PERIOD_NOT_SUPPORTED"
  name = "Ink3PeriodNotSupportedError"

  def __init__(self, beskattningsperiod: str, supported: list[str]) -> None:
    super().__init__(
      f"INK3-underlaget finns för beskattningsperiod {', '.join(supported)}. Räkenskapsåret hör till {beskattningsperiod}, och "
      + "Skatteverkets fältkoder för den perioden är inte inlagda."
    )
    self.beskattningsperiod = beskattningsperiod
    self.supported = supported


def resolve_ink3_field_table(period_end: str) -> Ink3FieldTable:
  """resolveInk3FieldTable: the pinned table whose edition covers the räkenskapsår; raises when none does."""
  period = ink3_beskattningsperiod(period_end)
  for table in INK3_FIELD_TABLES.values():
    if period in table.covers:
      return table
  raise Ink3PeriodNotSupportedError(period, [covered for table in INK3_FIELD_TABLES.values() for covered in table.covers])
