"""Port of src/lib/reports/__tests__/operational-report-pdf-template.test.ts, and the dimension cross PDF it left untested."""

from decimal import Decimal
from typing import Any

import pypdfium2
import pytest
from api.reports.operational_report_pdf import render_balansrapport_pdf, render_dimension_cross_pdf, render_resultatrapport_pdf

pytestmark = pytest.mark.asyncio

COMPANY = {"company_name": "Testbolaget AB", "org_number": "5566778899", "vat_number": "SE556677889901"}
YEAR = {"start": "2026-01-01", "end": "2026-12-31"}


def pages_of(pdf: bytes) -> list[str]:
  assert pdf.startswith(b"%PDF-")
  return [" ".join(page.get_textpage().get_text_range().split()) for page in pypdfium2.PdfDocument(pdf)]


def balansrapport(**changes: Any) -> dict[str, Any]:
  # A range that starts after the year's first day: the year opened at 40 000, the range at 50 000.
  amounts = [Decimal(value) for value in (40_000, 50_000, 25_000, 75_000)]
  subtotals = dict(zip(("subtotal_year_ib", "subtotal_ib", "subtotal_change", "subtotal_ub"), amounts, strict=True))
  row = {"account_number": "1930", "account_name": "Företagskonto", **dict(zip(("year_ib", "ib", "period_change", "ub"), amounts, strict=True))}
  bank = {"key": "kassaBank", "label": "Kassa och bank", "total_label": "Summa kassa och bank", "rows": [row], "sections": [], **subtotals}
  current = {
    "key": "omsattningstillgangar",
    "label": "Omsättningstillgångar",
    "total_label": "Summa omsättningstillgångar",
    "rows": [],
    "sections": [bank],
    **subtotals,
  }
  return {
    "groups": [{"class": 1, "class_label": "1 Tillgångar", "sections": [current], **subtotals}],
    "total_assets_ub": Decimal(75_000),
    "total_equity_liabilities_ub": Decimal(-75_000),
    "beraknat_resultat": Decimal(0),
    "differens": Decimal(0),
    "is_balanced": True,
    "period": YEAR,
    **changes,
  }


def account(number: str, name: str, current: int, prior: int = 0) -> dict[str, Any]:
  return {"account_number": number, "account_name": name, "current_period": Decimal(current), "prior_period": Decimal(prior)}


def resultatrapport(*groups: dict[str, Any], **changes: Any) -> dict[str, Any]:
  sales = {
    "class": 3,
    "class_label": "3 Rörelsens inkomster/intäkter",
    "rows": [account("3001", "Försäljning 25%", 100_000, 80_000)],
    "subtotal_current": Decimal(100_000),
    "subtotal_prior": Decimal(80_000),
  }
  return {
    "groups": [sales, *groups],
    "net_result_current": Decimal(100_000),
    "net_result_prior": Decimal(80_000),
    "period": YEAR,
    "prior_period": {"start": "2025-01-01", "end": "2025-12-31"},
    **changes,
  }


def in_order(printed: str, *labels: str) -> list[str]:
  """The labels not found after the end of the one before them."""
  at, missing = 0, []
  for label in labels:
    found = printed.find(label, at)
    if found < 0:
      missing.append(label)
    else:
      at = found + len(label)
  return missing


class TestBalansrapport:
  async def test_the_latest_voucher_line_in_the_header(self) -> None:
    vouchers = [{"series": "A", "last_number": 214}, {"series": "B", "last_number": 37}]
    [printed] = pages_of(await render_balansrapport_pdf(balansrapport(latest_vouchers=vouchers), COMPANY))
    assert "Senaste bokförda verifikat: A 214, B 37" in printed

  async def test_no_such_line_without_vouchers(self) -> None:
    [printed] = pages_of(await render_balansrapport_pdf(balansrapport(), COMPANY))
    assert "Senaste bokförda verifikat" not in printed

  async def test_the_arl_headings_and_their_summa_lines_around_the_accounts(self) -> None:
    [printed] = pages_of(await render_balansrapport_pdf(balansrapport(), COMPANY))
    labels = ("1 Tillgångar", "Omsättningstillgångar", "Kassa och bank", "Företagskonto")
    assert in_order(printed, *labels, "Summa kassa och bank", "Summa omsättningstillgångar", "Summa 1 Tillgångar") == []

  async def test_the_years_ib_the_ingaende_saldo_the_change_and_ub_in_that_order(self) -> None:
    [printed] = pages_of(await render_balansrapport_pdf(balansrapport(), COMPANY))
    assert "ING. BALANS ING. SALDO FÖRÄNDRING UTG. BALANS" in printed.upper()
    amounts = "40 000,00 50 000,00 25 000,00 75 000,00"
    assert f"Företagskonto {amounts}" in printed
    assert f"Summa kassa och bank {amounts}" in printed

  async def test_the_differens_only_when_it_does_not_balance(self) -> None:
    [printed] = pages_of(await render_balansrapport_pdf(balansrapport(), COMPANY))
    assert "Differens" not in printed
    unbalanced = balansrapport(total_equity_liabilities_ub=Decimal(-45_000), differens=Decimal(30_000), is_balanced=False)
    [printed] = pages_of(await render_balansrapport_pdf(unbalanced, COMPANY))
    assert "Differens 30 000,00" in printed
    assert "Balanserar ej" in printed


class TestResultatrapport:
  async def test_the_voucher_line_and_the_filter_note(self) -> None:
    note = "Filtrerad (dimension 6: P001), ej fullständig rapport"
    report = resultatrapport(latest_vouchers=[{"series": "A", "last_number": 88}])
    [printed] = pages_of(await render_resultatrapport_pdf(report, COMPANY, filter_note=note))
    assert f"Senaste bokförda verifikat: A 88 {note}" in printed

  async def test_class_8_in_its_blocks_with_resultat_efter_finansiella_poster_between(self) -> None:
    def block(key: str, label: str, row: dict[str, Any], *, above: bool) -> dict[str, Any]:
      sums = {"subtotal_current": row["current_period"], "subtotal_prior": Decimal(0)}
      return {"key": key, "label": label, "total_label": f"Summa {label.lower()}", "above_result_after_financial": above, "rows": [row], **sums}

    blocks = [
      block("finansiella_poster", "Finansiella poster", account("8410", "Räntekostnader", -3_000), above=True),
      block("skatter", "Skatter", account("8910", "Skatt som belastar årets resultat", -20_000), above=False),
    ]
    class8 = {
      "class": 8,
      "class_label": "8 Finansiella poster och bokslutsdispositioner",
      "rows": [row for part in blocks for row in part["rows"]],
      "subtotal_current": Decimal(-23_000),
      "subtotal_prior": Decimal(0),
      "subgroups": blocks,
    }
    after = {"label": "Resultat efter finansiella poster", "current": Decimal(97_000), "prior": Decimal(80_000)}
    report = resultatrapport(class8, result_after_financial=after, net_result_current=Decimal(77_000))
    [printed] = pages_of(await render_resultatrapport_pdf(report, COMPANY))
    above = ("8 Finansiella poster och bokslutsdispositioner", "Finansiella poster", "Räntekostnader", "Summa finansiella poster")
    below = ("Skatter", "Skatt som belastar årets resultat", "Summa skatter", "Beräknat resultat")
    assert in_order(printed, *above, "Resultat efter finansiella poster", *below) == []
    # The line reads the report's figure; the class-8 total is not printed.
    assert "Resultat efter finansiella poster 97 000,00" in printed
    assert "23 000,00" not in printed


class TestDimensionCross:
  @staticmethod
  def report(rows: int, columns: int, name: str = "Projekt") -> dict[str, Any]:
    return {
      "dim_a": {"sie_dim_no": "1", "name": "Kostnadsställe"},
      "dim_b": {"sie_dim_no": "6", "name": name},
      "rows": [{"code": f"K{i}", "name": "Norr" if i == 1 else None} for i in range(1, rows)] + [{"code": None, "name": None}],
      "columns": [{"code": f"P{i}", "name": None} for i in range(1, columns + 1)],
      "cells": [[Decimal(-1000 * i - j) for j in range(1, columns + 1)] for i in range(1, rows + 1)],
      "row_totals": [Decimal(700 + i) for i in range(1, rows + 1)],
      "column_totals": [Decimal(800 + j) for j in range(1, columns + 1)],
      "total": Decimal("999.5"),
      "period": YEAR,
    }

  async def printed(self, report: dict[str, Any]) -> list[str]:
    return pages_of(await render_dimension_cross_pdf(report, COMPANY, measure_note="Belopp: konto 3000-3999"))

  async def test_a_down_b_across_with_totalt_last(self) -> None:
    [page] = await self.printed(self.report(2, 2))
    for shown in (
      "KOSTNADSSTÄLLE / PROJEKT P1 P2 TOTALT",
      "K1 Norr -1 001,00 -1 002,00 701,00",
      "(Utan dimension) -2 001,00 -2 002,00 702,00",
      "Totalt 801,00 802,00 999,50",
      "Resultat per Kostnadsställe och Projekt",
      "Period: 2026-01-01: 2026-12-31 Belopp: konto 3000-3999",
    ):
      assert shown in page, page

  async def test_the_columns_past_a_page_continue_with_the_row_labels_and_the_totalt_row_repeated(self) -> None:
    first, second = await self.printed(self.report(2, 7))
    assert "PROJEKT P1 P2 P3 P4 P5 P6 P7 K1 Norr" in first
    assert "Totalt 801,00 802,00 803,00 804,00 805,00 806,00 807,00" in first
    assert "PROJEKT TOTALT K1 Norr 701,00 (Utan dimension) 702,00 Totalt 999,50" in second

  async def test_a_title_of_two_lines_stays_clear_of_the_table(self) -> None:
    pdf = await render_dimension_cross_pdf(
      self.report(40, 1, "Projekt inom den löpande fastighetsförvaltningen"), COMPANY, measure_note="Belopp: konto 3000-3999"
    )
    page = pypdfium2.PdfDocument(pdf)[1]
    text, size = page.get_textpage(), page.get_size()
    assert size[0] > size[1]

    def box(shown: str) -> tuple[float, ...]:
      found = text.search(shown).get_next()
      assert found is not None, shown
      return text.get_charbox(found[0])

    # (left, bottom, right, top), from the page's foot: the table's first row on the page starts below the header's last line.
    row = next(f"K{i}" for i in range(1, 40) if text.search(f"K{i}").get_next())
    assert box(row)[3] < box("Belopp:")[1] - 14
