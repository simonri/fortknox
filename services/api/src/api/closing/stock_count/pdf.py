"""The inventeringslista (LIV 1955:257 1-2 §; src/lib/bokslut/stock-count/pdf.tsx): every counted item valued at the lower of cost
and net realisable value, the totals per kind of stock, and the statement the bokföringsskyldig signs "på heder och samvete".

Swedish-only on purpose, like every underlag (räkenskapsinformation). The same PDF is archived and sent for BankID signing, or
printed and signed by hand."""

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from api.closing.stock_count.valuation import STOCK_CATEGORY_ACCOUNTS, CategoryTotal
from api.common.format import intl_decimal
from api.common.pdf.number_text import pdf_amount, pdf_number_text
from api.common.pdf.render import render_html, render_pdf

_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
_TEMPLATE = "closing/stock_count.html"

# The statement the signer makes (LIV 2 §).
STOCK_COUNT_HONOUR_STATEMENT = "Jag intygar på heder och samvete att varulagret har inventerats och att uppgifterna i denna inventeringslista är riktiga."


@dataclass(frozen=True, slots=True)
class StockCountPdfInput:
  company_name: str | None
  org_number: str | None
  period_start: str
  period_end: str
  balance_date: str
  count_date: str
  roll_forward_note: str | None
  note: str | None
  # inventory_count_rows by position.
  rows: Sequence[Mapping[str, Any]]
  totals: Sequence[CategoryTotal]
  total_value: Decimal
  # Set once the count is signed (by hand or with BankID).
  signed_by: str | None
  signed_on: str | None
  generated_at: str


def stock_count_pdf_filename(balance_date: str) -> str:
  return f"Inventeringslista_{balance_date}.pdf"


def _percent(share: Decimal) -> str:
  return "" if share == 0 else pdf_number_text(intl_decimal(share, maximum_fraction_digits=2))


def _context(input_: StockCountPdfInput) -> dict[str, Any]:
  return {
    **asdict(input_),
    "title": "Inventeringslista",
    "rows": [
      {
        "position": row["position"],
        "description": row["description"],
        "kind": STOCK_CATEGORY_ACCOUNTS[row["category"]].label_sv,
        "unit": row["unit"] or "",
        "quantity": pdf_number_text(intl_decimal(row["quantity"], maximum_fraction_digits=3)),
        "unit_cost": pdf_amount(row["unit_cost"]),
        "write_down": _percent(row["write_down_percent"]),
        "value": pdf_amount(row["value"]),
      }
      for row in input_.rows
    ],
    "totals": [
      {
        "kind": STOCK_CATEGORY_ACCOUNTS[total["category"]].label_sv,
        "cost": pdf_amount(total["cost"]),
        "write_down": pdf_amount(total["write_down"]),
        "value": pdf_amount(total["value"]),
      }
      for total in input_.totals
    ],
    "total_value": pdf_amount(input_.total_value),
    "statement": STOCK_COUNT_HONOUR_STATEMENT,
  }


def render_stock_count_html(input_: StockCountPdfInput) -> str:
  return render_html(_TEMPLATE, _context(input_), [_TEMPLATES_DIR])


async def render_stock_count_pdf(input_: StockCountPdfInput) -> bytes:
  return await render_pdf(_TEMPLATE, _context(input_), [_TEMPLATES_DIR])
