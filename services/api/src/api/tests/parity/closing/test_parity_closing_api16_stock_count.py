"""Golden parity of the year-end stock count's arithmetic and of what the inventeringslista prints (recorded by
docs/port/tools/parity/record_closing_api16_stock_count.py)."""

import re
from decimal import Decimal
from html import unescape
from typing import Any

from api.closing.stock_count.pdf import StockCountPdfInput, render_stock_count_html
from api.closing.stock_count.valuation import category_totals, stock_adjustment_lines, stock_adjustments, stock_row_value
from api.common.pdf.render import html_to_pdf
from api.tests.invoicing.pdf_doc import page_count
from api.tests.parity.closing.test_parity_closing_api03_assets import _check

type Row = dict[str, Any]

_LEAF = re.compile(r"<(div|td|th)\b[^>]*>([^<]+)</\1>")


def test_the_arithmetic_from_the_rows_to_the_lines() -> None:
  def counted(rows: list[Row], ledger: Row) -> Row:
    values = [stock_row_value(row["quantity"], row["unit_cost"], row["write_down_percent"]) for row in rows]
    totals = category_totals([{**row, "value": value} for row, value in zip(rows, values, strict=True)])
    adjustments = stock_adjustments(totals, ledger)
    return {"values": values, "totals": totals, "adjustments": adjustments, "lines": stock_adjustment_lines(adjustments)}

  results = _check("stock_count", counted)
  assert all(sum((line["debit_amount"] - line["credit_amount"] for line in result["lines"]), Decimal(0)) == 0 for result in results)
  assert {adjustment["adjustment"].compare(0) for result in results for adjustment in result["adjustments"]} == {-1, 0, 1}


def test_what_the_inventeringslista_prints() -> None:
  def printed(input_: Row) -> Row:
    html = render_stock_count_html(StockCountPdfInput(**input_))
    footer, body = html.partition('<div class="header">')[::2]
    texts = [unescape(text) for _, text in _LEAF.findall(body) + _LEAF.findall(footer) if text.strip()]
    return {"texts": texts, "pages": page_count(html_to_pdf(html))}

  results = _check("stock_count_pdf", printed)
  assert results[0]["pages"] == 1
  assert results[-1]["pages"] > 3
