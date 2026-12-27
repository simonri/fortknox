"""Port of src/lib/reports/__tests__/kassaflodesanalys-pdf-template.test.ts."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

import pypdfium2
import pytest
from api.reports.cash_flow_tax import CashFlowTaxBridge
from api.reports.kassaflodesanalys_pdf import render_kassaflodesanalys_pdf
from api.reports.kassaflodesanalys_statement import build_kassaflodesanalys_year, likvida_medel_definition

COMPANY = {"company_name": "Testbolaget AB", "org_number": "5566778899"}
NO_TAX = CashFlowTaxBridge(paid_income_tax=Decimal(0), other_tax_liability_change=Decimal(0), expense_in_operating_profit=Decimal(0))


def row(account: str, opening: str, movement: str) -> dict[str, Any]:
  """A trial-balance row from IB and period movement (debit positive)."""
  sides = {"opening": Decimal(opening), "period": Decimal(movement), "closing": Decimal(opening) + Decimal(movement)}
  amounts = {f"{name}_{side}": max(Decimal(0), sign * net) for name, net in sides.items() for side, sign in (("debit", 1), ("credit", -1))}
  return {"account_number": account, "account_name": account, "account_class": int(account[0]), **amounts}


def year(start: str, end: str, *rows: dict[str, Any], vouchers: Sequence[Mapping[str, Decimal]] | None = None) -> dict[str, Any]:
  definition = likvida_medel_definition(start)
  return build_kassaflodesanalys_year(period_start=start, period_end=end, rows=rows, tax=NO_TAX, vouchers=vouchers, definition=definition)


async def printed(current: dict[str, Any], previous: dict[str, Any] | None = None) -> str:
  report = {
    "period_start": "2026-01-01",
    "period_end": "2026-12-31",
    "statement": {"method": "indirect", "current": current, "previous": previous, "previous_status": "included" if previous else "not_requested"},
  }
  pdf = await render_kassaflodesanalys_pdf(report=report, company=COMPANY, generated_at="2026-08-29T10:00:00Z")
  return " ".join(" ".join(page.get_textpage().get_text_range() for page in pypdfium2.PdfDocument(pdf)).split())


@pytest.mark.asyncio
class TestTheKassaflodesanalysPdf:
  async def test_prints_negative_cash_flows_with_an_ascii_minus(self) -> None:
    text = await printed(
      year(
        "2026-01-01",
        "2026-12-31",
        row("1930", "50000", "-15634.74"),
        row("5010", "0", "4684.24"),  # a cost paid
        row("1220", "0", "12000"),  # inventarier bought
        row("1510", "0", "-1049.5"),  # receivables collected
        row("2091", "-50000", "0"),
      )
    )
    for shown in ("-4 684,24", "-12 000,00", "-15 634,74", "Indirekt metod enligt K3 kapitel 7", "Investeringar i materiella anläggningstillgångar"):
      assert shown in text
    # Lines that are zero stay out of the statement.
    for absent in (chr(0x12), chr(0x2212), "Övriga poster", "Erlagd ränta", "Kursdifferens i likvida medel"):
      assert absent not in text

  async def test_prints_interest_gross_loans_the_kursdifferens_and_the_named_ovriga_poster_when_they_moved(self) -> None:
    text = await printed(
      year(
        "2026-01-01",
        "2026-12-31",
        row("1930", "100000", "297200"),
        row("1980", "20000", "1000"),
        row("8331", "0", "-1000"),  # a currency account revalued: kursdifferens
        row("8410", "0", "3300"),  # interest paid
        row("2350", "-200000", "-300000"),  # borrowed
        row("9999", "0", "-500"),
        row("2091", "80000", "0"),
        row("3001", "0", "-500"),
        row("1510", "0", "500"),
        vouchers=[{"1980": Decimal(1000), "8331": Decimal(-1000)}],
      )
    )
    for shown in (
      "Erlagd ränta -3 300,00",
      "Upptagna lån 300 000,00",
      "Kursdifferens i likvida medel",
      "Övriga poster (konto 9999)",
      "Avstämning mot likvida medel",
    ):
      assert shown in text

  async def test_prints_the_comparative_year_beside_the_year(self) -> None:
    previous = year("2025-01-01", "2025-12-31", row("1930", "10000", "7777"), row("3001", "0", "-7777"), row("2091", "-10000", "0"))
    current = year("2026-01-01", "2026-12-31", row("1930", "17777", "1000"), row("3001", "0", "-1000"), row("2091", "-17777", "0"))
    text = await printed(current, previous)
    assert "2026 2025" in text
    assert "Rörelseresultat 1 000,00 7 777,00" in text
    assert "Likvida medel vid årets början 17 777,00 10 000,00" in text
