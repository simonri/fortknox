"""The specification of changes in equity (ÅRL 6 kap. 2 § andra stycket, K3 6.3) as a table
(src/lib/bokslut/arsredovisning/equity-specification.ts:equitySpecificationTable). closing.api.09 ports the builder that
makes the specification from the ledger."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.annual_report.equity_kinds import EQUITY_MOVEMENT_KINDS, EquityFramework, equity_movement_label
from api.money import Number, is_zero_ore


@dataclass(frozen=True)
class EquityTableColumn:
  concept: str
  label: str


@dataclass(frozen=True)
class EquityTableRow:
  # 'opening', 'closing' or the EquityMovementKind.
  key: str
  label: str
  # One cell per column, then the total.
  cells: list[Number]
  total: Number
  is_total: bool


@dataclass(frozen=True)
class EquityTable:
  year: str
  columns: list[EquityTableColumn]
  rows: list[EquityTableRow]


def equity_specification_table(year: Mapping[str, Any], framework: EquityFramework = "k3") -> EquityTable:
  """An EquitySpecificationYear as a table: one column per post that holds anything, rows from the opening balance
  through each kind to the closing balance. Shared by the K2 and K3 PDFs and the in-app preview so they cannot differ;
  the row labels are the regelverk's (equity_movement_label)."""
  posts, totals = year["posts"], year["totals"]
  rows = [EquityTableRow("opening", "Belopp vid årets ingång", [post["opening"] for post in posts], totals["opening"], True)]
  for info in EQUITY_MOVEMENT_KINDS:
    total = totals["movements"].get(info.kind)
    cells = [post["movements"].get(info.kind) or Decimal(0) for post in posts]
    if total is None and all(is_zero_ore(cell) for cell in cells):
      continue
    rows.append(EquityTableRow(info.kind, equity_movement_label(info.kind, framework), cells, total or Decimal(0), False))
  rows.append(EquityTableRow("closing", "Belopp vid årets utgång", [post["closing"] for post in posts], totals["closing"], True))
  return EquityTable(year["name"], [EquityTableColumn(post["concept"], post["label"]) for post in posts], rows)
