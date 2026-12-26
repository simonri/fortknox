"""The arithmetic of the printed INK3 blanketter, read off a pinned field table (port of src/lib/reports/ink3/layout.ts): which
boxes are the balance sheet, which bookkeeping box has a taxable twin, and which boxes are sums of others."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from typing import NamedTuple

from api.reports.ink3.field_table import Ink3FieldTable


class ResultCodes(NamedTuple):
  profit: str
  loss: str


# 6.20 Årets resultat enligt bokföringen.
INK3R_BOOKKEEPING_RESULT = ResultCodes("8663", "8763")
# 6.21 Justerat resultat (the taxable column's result).
INK3R_TAXABLE_RESULT = ResultCodes("8685", "8785")
# 7.1/7.2: 6.21 carried to INK3S.
INK3S_CARRIED_RESULT = ResultCodes("8686", "8786")
# 7.9 Överskott / 7.10 Underskott, carried to the first page p. 1.1/1.2.
INK3S_SURPLUS = ResultCodes("8695", "8795")
# 7.5a Beräknad schablonintäkt på periodiseringsfonder.
INK3S_PFOND_SCHABLON = "8688"

# Sums: they follow their parts and are never overridden or entered.
INK3_DERIVED_CODES = frozenset((*INK3R_BOOKKEEPING_RESULT, *INK3R_TAXABLE_RESULT, *INK3S_CARRIED_RESULT, *INK3S_SURPLUS))

# Boxes of which at most one may be filled (the xls "Får ej förekomma" rules on the yes/no boxes).
INK3_EXCLUSIVE_PAIRS: tuple[tuple[str, str], ...] = (("8040", "8041"), ("8044", "8045"))

_SURPLUS_RUTA = re.compile(r"7\.[1-8][a-d]?")


@dataclass(frozen=True, slots=True)
class Ink3Layout:
  # INK3R 5.1-5.11.
  asset_codes: tuple[str, ...]
  # INK3R 5.12-5.21.
  equity_liability_codes: tuple[str, ...]
  # Bookkeeping box to its taxable twin (6.1 and 6.19 have none).
  taxable_twin: Mapping[str, str | None]
  # INK3R bookkeeping boxes 6.1-6.19 with the factor of their printed sign.
  income_statement: Mapping[str, int]
  # The terms of 7.9/7.10 (rows 7.1-7.8) with the factor of their printed sign.
  surplus_terms: Mapping[str, int]


@cache
def ink3_layout(table: Ink3FieldTable) -> Ink3Layout:
  balance = [(field.code, int(field.ruta.split(".")[1])) for field in table.fields if field.blankett == "INK3R" and field.ruta and field.ruta.startswith("5.")]
  income = [field for field in table.fields if field.blankett == "INK3R" and field.column is not None and field.code not in INK3_DERIVED_CODES]
  twins = {(field.ruta, field.sign): field.code for field in reversed(income) if field.column == "skattepliktig"}
  booked = [field for field in income if field.column == "bokforing"]
  return Ink3Layout(
    asset_codes=tuple(code for code, row in balance if row <= 11),
    equity_liability_codes=tuple(code for code, row in balance if row >= 12),
    taxable_twin={field.code: twins.get((field.ruta, field.sign)) for field in booked},
    income_statement={field.code: 1 if field.sign == "+" else -1 for field in booked},
    surplus_terms={
      field.code: -1 if field.sign == "-" else 1 for field in table.fields if field.blankett == "INK3S" and field.ruta and _SURPLUS_RUTA.fullmatch(field.ruta)
    },
  )
