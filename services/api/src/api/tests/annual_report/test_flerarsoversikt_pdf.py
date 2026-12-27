"""src/lib/bokslut/arsredovisning/__tests__/flerarsoversikt-pdf.test.ts: the flerårsöversikt in the rendered PDFs, in whole
kronor by default and in thousands when the year asks for it; the statements stay in whole kronor."""

import pytest
from api.tests.annual_report.report_data import Row, disposition, pdf_text, report, row


def _report(framework: str, tkr: bool | None = None) -> Row:
  # An exact zero and a loss on a half, an amount under 500 kr, an exact half and a loss.
  years = [("2023", 0, -1_500, 100), ("2024", 400, 400, 98.4), ("2025", 2_650_500, -4_684, 81.6)]
  management = {
    "flerarsoversikt": [{"year": y, "net_revenue": net, "result_after_financial": result, "soliditet_pct": pct} for y, net, result, pct in years],
    "egen_kapital_changes": [{"label": "Aktiekapital", "amount": 25_000}],
    "resultatdisposition_amounts": disposition(retained_earnings=400, current_year_result=-4_684, total=-4_284, carried_forward=-4_284),
  }
  if tkr is not None:
    management["flerarsoversikt_tkr"] = tkr
  return report(framework, management=management, income=[row("Nettoomsättning", 2_650_500, indent=1)])


@pytest.mark.parametrize("framework", ["k2", "k3"])
class TestFlerarsoversikt:
  def test_prints_whole_kronor_by_default(self, framework: str) -> None:
    text = pdf_text(_report(framework))
    assert "Flerårsöversikt (kr)" in text
    assert "Flerårsöversikt (tkr)" not in text
    # Year, nettoomsättning, resultat efter finansiella poster, soliditet.
    assert "2023 0 -1 500 100.0" in text
    assert "2024 400 400 98.4" in text
    assert "2025 2 650 500 -4 684 81.6" in text

  def test_prints_the_same_with_the_choice_off(self, framework: str) -> None:
    assert pdf_text(_report(framework, False)) == pdf_text(_report(framework))

  def test_prints_thousands_when_the_year_asks_a_half_away_from_zero(self, framework: str) -> None:
    text = pdf_text(_report(framework, True))
    assert "Flerårsöversikt (tkr)" in text
    assert "Flerårsöversikt (kr)" not in text
    assert "2023 0 -2 100.0" in text
    assert "2024 0 0 98.4" in text
    assert "2025 2 651 -5 81.6" in text
    assert "Soliditet (%)" in text
    assert "Resultaträkning (kr)" in text
    assert "2 650 500" in text
