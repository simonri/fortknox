"""The K3 rules of the iXBRL preflight (src/lib/bokslut/ixbrl/__tests__/k3-preflight.test.ts)."""

import re
from copy import deepcopy
from decimal import Decimal
from typing import Literal

import pytest
from api.annual_report.ixbrl.k3_adapters import k3_cash_flow_from_summary, k3_equity_from_closing_balances
from api.annual_report.ixbrl.types import read_statements
from api.annual_report.ixbrl.validate.issues import PreflightIssue
from api.annual_report.ixbrl.validate.k3_rules import run_k3_preflight_checks
from api.annual_report.ixbrl.validate.rules import run_preflight_checks
from api.tests.annual_report.ixbrl_inputs import K3_EQUITY_PREVIOUS_YEAR, Input, make_input, make_k3_input


def issues(ixbrl: Input) -> list[PreflightIssue]:
  return list(run_k3_preflight_checks(ixbrl, read_statements(ixbrl)))


def codes(ixbrl: Input) -> list[str]:
  return [issue["code"] for issue in issues(ixbrl)]


def set_row(ixbrl: Input, key: str, year: Literal["current", "previous"], amount: int) -> None:
  row = next(row for row in ixbrl["k3"]["cash_flow"]["rows"] if row["key"] == key)
  row[year] = Decimal(amount)


@pytest.fixture
def ixbrl() -> Input:
  return make_k3_input()


class TestRunK3PreflightChecks:
  def test_passes_the_fixture(self, ixbrl: Input) -> None:
    assert issues(ixbrl) == []

  def test_adds_nothing_for_a_k2_input(self) -> None:
    assert issues(make_input()) == []

  def test_leaves_the_k3_fixture_with_no_error_in_the_whole_preflight(self, ixbrl: Input) -> None:
    assert run_preflight_checks(ixbrl, "2026-03-20")["errors"] == []

  def test_refuses_to_file_the_fallbacks(self, ixbrl: Input) -> None:
    ixbrl["k3"] |= {
      "balance_sheet_source": "k2_mapping",
      "equity": k3_equity_from_closing_balances(ixbrl["br"]),
      "cash_flow": k3_cash_flow_from_summary(
        {
          "lopande": {"resultat_efter_finansiella_poster": 151_340, "total": 151_340},
          "investerings": {"total": 0},
          "finansierings": {"delta_lan": -66_340, "total": -66_340},
          "total_cash_flow": 85_000,
          "reconciliation": {"opening_cash_1xxx": 185_000, "closing_cash_1xxx": 270_000, "is_reconciled": True},
        }
      ),
    }
    found = issues(ixbrl)
    assert [issue["code"] for issue in found] == ["ACC-K3-POSTS-SOURCE", "ACC-K3-EQUITY-SOURCE", "ACC-K3-KFA-SOURCE"]
    assert all(issue["severity"] == "error" for issue in found)

  def test_requires_the_redovisningsprinciper_and_medelantal_notes(self, ixbrl: Input) -> None:
    ixbrl["noter"] = [note for note in ixbrl["noter"] if not re.search("principer|medelantal", note["title"], re.IGNORECASE)]
    assert codes(ixbrl) == ["ACC-K3-PRINCIPLES", "ACC-K3-MEDELANTAL"]


class TestEquitySpecification:
  def test_flags_a_post_whose_movements_do_not_reach_its_closing_balance(self, ixbrl: Input) -> None:
    ixbrl["k3"]["equity"]["posts"][1]["movements"]["resultatdisposition"] = Decimal(30_000)
    assert codes(ixbrl) == ["ACC-K3-EQUITY-TIE"]

  def test_flags_a_closing_balance_that_differs_from_the_balance_sheet_and_the_total(self, ixbrl: Input) -> None:
    post = ixbrl["k3"]["equity"]["posts"][1]
    post["closing"] = Decimal(90_000)
    post["movements"]["resultatdisposition"] = Decimal(30_000)
    assert codes(ixbrl) == ["ACC-K3-EQUITY-TIE", "ACC-K3-EQUITY-TOTAL"]

  def test_checks_the_jamforelsear_of_a_statement_of_its_own_and_asks_for_it(self, ixbrl: Input) -> None:
    equity = ixbrl["k3"]["equity"]
    equity |= {"placement": "separate_statement", "previous": deepcopy(K3_EQUITY_PREVIOUS_YEAR["posts"])}
    assert codes(ixbrl) == []
    equity["previous"][1]["closing"] = 61_000
    found = issues(ixbrl)
    assert [issue["code"] for issue in found] == ["ACC-K3-EQUITY-TIE", "ACC-K3-EQUITY-TIE"]
    assert "(jämförelseåret)" in found[0]["message"]
    equity["previous"] = None
    assert codes(ixbrl) == ["ACC-K3-EQUITY-PREVIOUS"]

  def test_flags_an_opening_that_differs_from_last_years_eget_kapital(self, ixbrl: Input) -> None:
    post = ixbrl["k3"]["equity"]["posts"][0]
    post["opening"] = Decimal(20_000)
    post["movements"]["nyemission"] = Decimal(5_000)
    assert codes(ixbrl) == ["ACC-K3-EQUITY-TOTAL"]


class TestKassaflodesanalys:
  def test_flags_a_statement_that_does_not_reconcile_to_likvida_medel(self, ixbrl: Input) -> None:
    ixbrl["k3"]["cash_flow"]["reconciled"] = False
    set_row(ixbrl, "likvida_medel_ub", "current", 271_000)
    assert codes(ixbrl) == ["ACC-K3-KFA-TIE", "ACC-K3-KFA-TIE"]

  def test_flags_lines_that_do_not_add_up_to_their_subtotal_and_total(self, ixbrl: Input) -> None:
    set_row(ixbrl, "justeringar_ej_kassaflode", "current", 21_000)
    found = issues(ixbrl)
    assert [issue["code"] for issue in found] == ["ACC-K3-KFA-SUM"]
    assert "Kassaflöde från den löpande verksamheten före förändringar av rörelsekapital" in found[0]["message"]

  def test_flags_section_totals_that_do_not_add_up_to_arets_kassaflode(self, ixbrl: Input) -> None:
    set_row(ixbrl, "upptagna_lan", "current", 1_000)
    set_row(ixbrl, "kassaflode_finansiering", "current", 1_000)
    found = issues(ixbrl)
    assert [issue["code"] for issue in found] == ["ACC-K3-KFA-SUM"]
    assert "årets kassaflöde" in found[0]["message"]

  def test_flags_a_result_line_that_differs_from_the_rr(self, ixbrl: Input) -> None:
    """The document would tag the RR's figure over it."""
    set_row(ixbrl, "rorelseresultat", "current", 150_000)
    set_row(ixbrl, "justeringar_ej_kassaflode", "current", 24_340)
    assert codes(ixbrl) == ["ACC-K3-KFA-RESULT"]

  def test_checks_the_comparative_year_when_the_statement_has_one(self, ixbrl: Input) -> None:
    for row in ixbrl["k3"]["cash_flow"]["rows"]:
      row["previous"] = Decimal(0)
    for key in ("rorelseresultat", "kassaflode_fore_rorelsekapital", "kassaflode_lopande", "arets_kassaflode"):
      set_row(ixbrl, key, "previous", 62_000)
    set_row(ixbrl, "likvida_medel_ib", "previous", 123_000)
    set_row(ixbrl, "likvida_medel_ub", "previous", 185_000)
    assert codes(ixbrl) == []
    set_row(ixbrl, "kassaflode_lopande", "previous", 60_000)
    assert codes(ixbrl) == ["ACC-K3-KFA-SUM", "ACC-K3-KFA-SUM"]
    set_row(ixbrl, "kassaflode_lopande", "previous", 62_000)
    set_row(ixbrl, "likvida_medel_ub", "previous", 184_000)
    assert codes(ixbrl) == ["ACC-K3-KFA-TIE", "ACC-K3-KFA-TIE"]

  def test_asks_nothing_of_a_report_without_a_kassaflodesanalys(self, ixbrl: Input) -> None:
    ixbrl["k3"]["cash_flow"] = None
    assert codes(ixbrl) == []
