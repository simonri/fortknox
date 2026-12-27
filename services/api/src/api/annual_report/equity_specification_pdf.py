"""The specification of changes in equity as a PDF table (ÅRL 6 kap. 2 § andra stycket, K3 6.3)
(src/lib/bokslut/arsredovisning/equity-specification-pdf.tsx): one column per equity post that holds anything and a
total, rows from the opening balance through each kind of movement to the closing balance. One builder for the K2 and
the K3 document, so the two cannot present the same figures differently."""

from collections.abc import Mapping
from typing import Any

from api.annual_report.equity_kinds import EquityFramework
from api.annual_report.equity_specification import equity_specification_table
from api.annual_report.pdf_document import Block, Cell, Group, Row, Text
from api.annual_report.pdf_format import format_pdf_kronor


def equity_specification_block(year: Mapping[str, Any], *, caption: str | None = None, framework: EquityFramework = "k3") -> Group:
  """`caption` is printed above the table (the year's name when both years are shown). `framework` is the year's
  regelverk: a K2 årsredovisning prints the K2 taxonomy's row labels."""
  table = equity_specification_table(year, framework)
  blocks: list[Block] = [Text(caption, "equity-caption")] if caption else []
  blocks.append(
    Row([Cell(" ", "equity-label"), *(Cell(column.label, "equity-amount") for column in table.columns), Cell("Totalt", "equity-amount")], "equity-header")
  )
  blocks += [
    Row(
      [Cell(row.label, "equity-label"), *(Cell(format_pdf_kronor(amount), "equity-amount") for amount in (*row.cells, row.total))],
      "equity-total" if row.is_total else "equity-row",
    )
    for row in table.rows
  ]
  return Group(blocks, "keep-together")
