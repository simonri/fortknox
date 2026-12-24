"""ÅRL uppställningsform presentation rows for the årsredovisning PDF (src/lib/bokslut/arsredovisning/statement-rows.ts).

Walks the row lists the digital filing prints (ixbrl/document/statements.py) with the same K2 risbs mapping
(ixbrl/k2_mapper.py): one list of posts, labels and order per framework, one reading of what is hidden, so the
human-readable PDF and the iXBRL cannot diverge.

Account numbers must never appear in these labels: Bolagsverket rejects balans- och resultaträkningar that contain
kontonummer; the statutory uppställningsform (ÅRL bilaga 1-2) knows only posts, never BAS accounts.

Sign conventions match the iXBRL document layer: every ConceptAmount is oriented to the concept's natural balance, and
cost/deduction posts get a presentational minus (`display_minus`) so the RR reads top-to-bottom as intäkter less kostnader
= resultat.
"""

from collections.abc import Sequence
from decimal import Decimal
from typing import NamedTuple

from api.annual_report.ixbrl.document.statements import (
  K2_BALANSRAKNING_EGET_KAPITAL_SKULDER,
  K2_BALANSRAKNING_TILLGANGAR,
  K2_RESULTATRAKNING,
  K3_BALANSRAKNING_EGET_KAPITAL_SKULDER,
  K3_BALANSRAKNING_TILLGANGAR,
  K3_RESULTATRAKNING,
  HeadingNode,
  StatementNode,
  SumNode,
  forening_equity_and_liabilities,
  printed_rows,
)
from api.annual_report.ixbrl.k2_mapper import ConceptAmounts, K2MappingResult
from api.annual_report.ixbrl.k3_adapters import k3_concept_amounts
from api.annual_report.types import StatementRow

# Rows whose legal meaning other checks read, keyed by concept, never by label.
_SEMANTIC_KEYS = {
  "AretsResultat": "income_statement_result",
  "AretsResultatEgetKapital": "balance_sheet_current_year_result",
  "Aktiekapital": "balance_sheet_share_capital",
  "Forlagsinsatser": "balance_sheet_forlagsinsatser",
  "EgetKapital": "balance_sheet_equity_total",
}

_ZERO = Decimal(0)


class BalanceSheetRows(NamedTuple):
  assets: list[StatementRow]
  equity_liabilities: list[StatementRow]


def _statement_rows(mapping: K2MappingResult, nodes: Sequence[StatementNode], amounts: ConceptAmounts) -> list[StatementRow]:
  """The PDF's rows of one list. A section sets its posts one step in; a subsection two steps, its sum one, and that sum
  closes it."""
  # The mapper leaves `previous` None on every concept when the company has no previous fiscal year.
  has_previous = mapping.totals.tillgangar.previous is not None
  in_subsection = False
  rows: list[StatementRow] = []
  for node, amount in printed_rows(nodes, amounts, mapping.totals):
    if isinstance(node, HeadingNode):
      in_subsection = node.level == "subsection"
      rows.append({"label": node.label, "current": None, "previous": None, "is_heading": True, "indent": 1 if in_subsection else 0})
      continue
    is_total = isinstance(node, SumNode)
    if is_total:
      indent = 1 if in_subsection else 0
      in_subsection = False
    else:
      indent = 0 if not node.indent else 2 if in_subsection else 1
    sign = -1 if node.display_minus else 1
    row: StatementRow = {
      "label": node.label,
      "current": sign * amount.current + _ZERO,
      "previous": sign * (amount.previous or _ZERO) + _ZERO if has_previous else None,
    }
    if node.concept in _SEMANTIC_KEYS:
      row["semantic_key"] = _SEMANTIC_KEYS[node.concept]
    if is_total:
      row["is_total"] = True
    if indent:
      row["indent"] = indent
    rows.append(row)
  return rows


def _concept_amounts(mapping: K2MappingResult) -> tuple[ConceptAmounts, ConceptAmounts]:
  """The amounts under the framework's own concept names: K3 renames three K2 posts."""
  return k3_concept_amounts(mapping.rr, mapping.br) if mapping.presentation == "k3" else (mapping.rr, mapping.br)


def build_rr_rows(mapping: K2MappingResult) -> list[StatementRow]:
  """Resultaträkning: kostnadsslagsindelad per ÅRL bilaga 2, in uppställningsform order."""
  nodes = K3_RESULTATRAKNING if mapping.presentation == "k3" else K2_RESULTATRAKNING
  return _statement_rows(mapping, nodes, _concept_amounts(mapping)[0])


def build_br_rows(mapping: K2MappingResult) -> BalanceSheetRows:
  """Balansräkning per ÅRL bilaga 1, in the company's equity layout."""
  k3 = mapping.presentation == "k3"
  br = _concept_amounts(mapping)[1]
  equity = K3_BALANSRAKNING_EGET_KAPITAL_SKULDER if k3 else K2_BALANSRAKNING_EGET_KAPITAL_SKULDER
  if mapping.legal_form == "ekonomisk_forening":
    equity = forening_equity_and_liabilities(equity)
  return BalanceSheetRows(
    _statement_rows(mapping, K3_BALANSRAKNING_TILLGANGAR if k3 else K2_BALANSRAKNING_TILLGANGAR, br), _statement_rows(mapping, equity, br)
  )
