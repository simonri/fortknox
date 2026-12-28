"""The underlag's fields grouped the way the printed blanketter lay them out (port of src/lib/reports/ink3/presentation.ts)."""

from collections.abc import Sequence
from typing import Literal, TypedDict

from api.reports.ink3.types import Ink3Field

_RESULT_RUTOR = frozenset(("6.20", "6.21"))


class Ink3IncomeRow(TypedDict):
  ruta: str
  label: str
  sign: Literal["+", "-"]
  # "Enligt redovisningen".
  bokforing: Ink3Field | None
  # "Som ska tas upp/dras av"; None for 6.1 and 6.19, which have no taxable box.
  skattepliktig: Ink3Field | None


class Ink3Sections(TypedDict):
  assets: list[Ink3Field]
  equity_liabilities: list[Ink3Field]
  income_statement: list[Ink3IncomeRow]
  # 6.20 and 6.21, vinst and förlust.
  results: list[Ink3Field]
  ink3s: list[Ink3Field]
  suf_purposes: list[Ink3Field]
  suf_property: list[Ink3Field]
  suf_amounts: list[Ink3Field]


def ink3_sections(fields: Sequence[Ink3Field]) -> Ink3Sections:
  ink3r = [field for field in fields if field["blankett"] == "INK3R"]
  balance = [(int((field["ruta"] or "").split(".")[1]), field) for field in ink3r if (field["ruta"] or "").startswith("5.")]

  rows: dict[tuple[str | None, str], Ink3IncomeRow] = {}
  for field in ink3r:
    if field["column"] is None or field["ruta"] in _RESULT_RUTOR:
      continue
    sign: Literal["+", "-"] = "-" if field["sign"] == "-" else "+"
    row = rows.setdefault((field["ruta"], sign), {"ruta": field["ruta"] or "", "label": field["label"], "sign": sign, "bokforing": None, "skattepliktig": None})
    row[field["column"]] = field

  suf = [field for field in fields if field["blankett"] == "INK3SUF"]
  return {
    "assets": [field for minor, field in balance if minor <= 11],
    "equity_liabilities": [field for minor, field in balance if minor >= 12],
    "income_statement": list(rows.values()),
    "results": [field for field in ink3r if field["ruta"] in _RESULT_RUTOR],
    "ink3s": [field for field in fields if field["blankett"] == "INK3S"],
    "suf_purposes": [field for field in suf if field["datatyp"] in ("Str_X", "Str_36")],
    "suf_property": [field for field in suf if field["ruta"] is None and field["datatyp"] in ("Numeriskt_N", "Numeriskt_A")],
    "suf_amounts": [field for field in suf if field["ruta"] is not None],
  }


def ink3_sign_mark(field: Ink3Field) -> str:
  """The sign a row prints with on the blankett: '+' or '-' before the box."""
  return field["sign"] if field["sign"] in ("+", "-") else ""
