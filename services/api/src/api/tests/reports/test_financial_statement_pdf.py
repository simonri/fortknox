"""Ports of src/lib/reports/__tests__/financial-statement-pdf.test.ts and financial-statement-pdf-template.test.ts."""

from decimal import Decimal
from typing import Any

import pypdfium2
import pytest
from api.reports.financial_statement_pdf import build_income_statement_pdf_model, income_statement_layout, render_financial_statement_pdf
from api.reports.income_definitions import NET_RESULT_LABEL

COMPANY = {
  "company_name": "Gnubok",
  "org_number": "5566778899",
  "vat_number": "SE556677889901",
  "address_line1": "Kungsgatan 1",
  "postal_code": "11143",
  "city": "Stockholm",
  "country": "SE",
  "entity_type": "aktiebolag",
}
INTEREST = "Räntekostnader"
DISPOSITIONS = "Bokslutsdispositioner"
TAXES = "Skatter och årets resultat"


def section(title: str, *rows: tuple[str, str, Any]) -> dict[str, Any]:
  amounts = [(account, name, Decimal(str(amount))) for account, name, amount in rows]
  return {
    "title": title,
    "rows": [{"account_number": account, "account_name": name, "amount": amount} for account, name, amount in amounts],
    "subtotal": sum((amount for *_, amount in amounts), Decimal(0)),
  }


def report(net_result: int, *financial: tuple[str, str, int]) -> dict[str, Any]:
  return {
    "revenue_sections": [section("Huvudintäkter", ("3001", "Huvudintäkter", 500_000))],
    "total_revenue": Decimal(500_000),
    "expense_sections": [section("Lokalkostnader", ("5010", "Lokalkostnader", 120_000))],
    "total_expenses": Decimal(120_000),
    "financial_sections": [section(title, (account, title, amount)) for title, account, amount in financial],
    "total_financial": Decimal(sum(amount for *_, amount in financial)),
    "net_result": Decimal(net_result),
    "period": {"start": "2026-01-01", "end": "2026-12-31"},
  }


class TestTheIncomeStatementsModel:
  def test_the_bottom_line_is_resultat_fore_bokslutstransaktioner_never_arets_resultat(self) -> None:
    summary = build_income_statement_pdf_model(report(378_000, (INTEREST, "8410", -2_000)))["summary"]
    assert NET_RESULT_LABEL == "Resultat före bokslutstransaktioner"
    assert summary[-1] == {"label": NET_RESULT_LABEL, "amount": 378_000, "emphasis": True}
    assert "Årets resultat" not in [row["label"] for row in summary]

  def test_no_tax_or_dispositions_line_when_no_88xx_or_89xx_is_booked(self) -> None:
    summary = build_income_statement_pdf_model(report(378_000, (INTEREST, "8410", -2_000)))["summary"]
    assert [row["label"] for row in summary] == ["Rörelseresultat", "Resultat efter finansiella poster", NET_RESULT_LABEL]

  def test_88xx_and_89xx_booked_outside_the_year_end_close_are_shown(self) -> None:
    assert build_income_statement_pdf_model(report(262_000, (DISPOSITIONS, "8811", -50_000), (TAXES, "8910", -68_000)))["summary"] == [
      {"label": "Rörelseresultat", "amount": 380_000},
      {"label": "Bokslutsdispositioner", "amount": -50_000},
      {"label": "Skatt på årets resultat", "amount": -68_000},
      {"label": NET_RESULT_LABEL, "amount": 262_000, "emphasis": True},
    ]

  def test_class_8_is_grouped_as_the_uppstallningsform(self) -> None:
    booked = (("Ränteintäkter", "8314", 1_000), (INTEREST, "8410", -3_000), (DISPOSITIONS, "8811", -50_000), (TAXES, "8910", -68_000))
    model = build_income_statement_pdf_model(report(260_000, *booked))
    assert [(g["heading"], g["total_label"], g["total"]) for g in model["groups"]] == [
      ("Rörelseintäkter", "Summa rörelseintäkter", 500_000),
      ("Rörelsekostnader", "Summa rörelsekostnader", 120_000),
      ("Finansiella poster", "Summa finansiella poster", -2_000),
      ("Bokslutsdispositioner", "Summa bokslutsdispositioner", -50_000),
      ("Skatter", "Summa skatter", -68_000),
    ]
    assert model["summary"] == [
      {"label": "Rörelseresultat", "amount": 380_000},
      {"label": "Resultat efter finansiella poster", "amount": 378_000},
      {"label": "Bokslutsdispositioner", "amount": -50_000},
      {"label": "Skatt på årets resultat", "amount": -68_000},
      {"label": NET_RESULT_LABEL, "amount": 260_000, "emphasis": True},
    ]


class TestTheIncomeStatementsLayout:
  def test_resultat_efter_finansiella_poster_comes_after_every_block_above_it(self) -> None:
    layout = income_statement_layout(report(327_500, (INTEREST, "8410", -3_000), ("Övriga finansiella poster", "8510", 500), (DISPOSITIONS, "8811", -50_000)))
    assert layout.operating_result == 380_000
    assert [(block.group.key, block.total) for block in layout.class8] == [
      ("finansiella_poster", -3_000),
      ("ovriga_finansiella_poster", 500),
      ("bokslutsdispositioner", -50_000),
    ]
    assert layout.result_after_financial == 377_500

  def test_none_when_class_8_holds_only_dispositions_and_tax(self) -> None:
    layout = income_statement_layout(report(312_000, (TAXES, "8910", -68_000)))
    assert [block.group.key for block in layout.class8] == ["skatter"]
    assert layout.result_after_financial is None


def group(heading: str, total: Any, *sections: dict[str, Any], **extra: Any) -> dict[str, Any]:
  return {"heading": heading, "sections": sections, "total_label": f"Summa {heading.lower()}", "total": Decimal(str(total)), **extra}


async def printed(title: str, *groups: dict[str, Any], summary: list[dict[str, Any]] | None = None, start: str = "2026-01-01", end: str = "2026-12-31") -> str:
  pdf = await render_financial_statement_pdf(title=title, groups=groups, summary=summary or [], period={"start": start, "end": end}, company=COMPANY)
  assert pdf.startswith(b"%PDF-")
  return " ".join(" ".join(page.get_textpage().get_text_bounded() for page in pypdfium2.PdfDocument(pdf)).split())


@pytest.mark.asyncio
class TestTheDocument:
  async def test_a_balansrakning(self) -> None:
    text = await printed(
      "Balansräkning",
      group("Tillgångar", 125_432.5, section("Kassa och bank", ("1930", "Företagskonto", 125_432.5))),
      group("Eget kapital och skulder", 125_432.5, section("Eget kapital", ("2010", "Eget kapital", 100_000), ("2091", "Balanserat resultat", 25_432.5))),
    )
    assert "Gnubok" in text
    assert "1930 Företagskonto 125 432,50" in text
    assert "Summa eget kapital och skulder 125 432,50" in text

  async def test_a_resultatrakning_with_its_summary_and_the_costs_negated(self) -> None:
    text = await printed(
      "Resultaträkning",
      group("Rörelseintäkter", 500_000, section("Huvudintäkter", ("3001", "Försäljning 25%", 500_000))),
      group("Rörelsekostnader", 120_000, section("Lokalkostnader", ("5010", "Lokalhyra", 120_000)), negate=True),
      summary=[{"label": "Rörelseresultat", "amount": Decimal(380_000)}, {"label": "Årets resultat", "amount": Decimal(380_000), "emphasis": True}],
    )
    assert "5010 Lokalhyra -120 000,00" in text
    assert "Summa rörelsekostnader -120 000,00" in text
    assert "Årets resultat 380 000,00" in text

  async def test_empty_groups_and_no_period(self) -> None:
    text = await printed("Balansräkning", group("Tillgångar", 0), group("Eget kapital och skulder", 0), start="", end="")
    assert "Summa tillgångar 0,00" in text

  async def test_a_loss_is_printed_with_its_sign(self) -> None:
    """Issue #1982: sv-SE's U+2212 was drawn as nothing."""
    loss = Decimal("-4684.24")
    text = await printed(
      "Balansräkning",
      group("Eget kapital och skulder", 20_315.76, section("Eget kapital", ("2081", "Aktiekapital", 25_000), ("2099", "Årets resultat", loss))),
      summary=[{"label": "Årets resultat", "amount": loss, "emphasis": True}],
      start="2025-10-14",
      end="2026-01-31",
    )
    assert text.count("Årets resultat -4 684,24") == 2
    assert "−" not in text
    assert "20 315,76" in text
