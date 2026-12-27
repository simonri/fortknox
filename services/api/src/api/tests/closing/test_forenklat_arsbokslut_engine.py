"""Port of src/lib/bokslut/forenklat-arsbokslut/__tests__/engine.test.ts (17 cases)."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

import pytest
from api.annual_report.trial_balance import TrialBalancePair, TrialBalanceRow
from api.closing.forenklat_arsbokslut.engine import K1EngineInput, compute_forenklat_arsbokslut
from api.closing.forenklat_arsbokslut.types import K1Check, K1Computation, K1StatementRow

type Balances = Mapping[str, int]


def tb(balances: Balances) -> list[TrialBalanceRow]:
  """Trial balance rows from signed balances: debit positive, credit negative."""
  return [
    {"account_number": number, "account_name": f"Konto {number}", "closing_debit": max(balance, 0), "closing_credit": max(-balance, 0)}
    for number, balance in balances.items()
  ]


# The current year: medlemsavgifter, a gift, sales, costs, one interest income. Årets över-/underskott 51 500.
CURRENT_RESULT = {"3901": -100_000, "3993": -20_000, "3004": -15_000, "6710": 30_000, "5010": 40_000, "7210": 10_000, "8310": -500, "7832": 4_000}
CURRENT_BALANCE = {"1930": 155_000, "1220": 20_000, "1229": -4_000, "2440": -5_000, "2710": -2_000, "2067": -112_500}

# The previous year: an underskott of 5 000, closed into 2069.
PREVIOUS_RESULT = {"3901": -90_000, "6710": 60_000, "5010": 35_000}
PREVIOUS_BALANCE = {"1930": 120_000, "2440": -7_500, "2067": -117_500}


def closed_year(result: Balances, balance: Balances) -> TrialBalancePair:
  """A year closed by the wizard: P&L accounts zeroed against 2069."""
  return TrialBalancePair(tb({**balance, "2069": sum(result.values())}), tb({**result, **balance}))


def open_year(result: Balances, balance: Balances) -> TrialBalancePair:
  """A year never closed in these books: the P&L accounts still carry the result."""
  rows = tb({**result, **balance})
  return TrialBalancePair(rows, rows)


BOTH_YEARS = K1EngineInput(
  current=closed_year(CURRENT_RESULT, CURRENT_BALANCE), previous=closed_year(PREVIOUS_RESULT, PREVIOUS_BALANCE), is_closed=True, closing_account="2069"
)


def compute(**overrides: Any) -> K1Computation:
  return compute_forenklat_arsbokslut(replace(BOTH_YEARS, **overrides))


def row(rows: Sequence[K1StatementRow], label: str) -> K1StatementRow:
  (found,) = [r for r in rows if r["label"] == label]
  return found


def labels(rows: Sequence[K1StatementRow]) -> list[str]:
  return [r["label"] for r in rows]


def figures(rows: Sequence[K1StatementRow]) -> list[tuple[Any, ...]]:
  return [(r["label"], r["current"], r["previous"]) for r in rows]


def codes(checks: Sequence[K1Check]) -> list[str]:
  return [check["code"] for check in checks]


class TestAClosedYearWithComparatives:
  @pytest.fixture
  def result(self) -> K1Computation:
    return compute()

  def test_builds_the_resultatrakning_in_the_bilaga_2_layout_leaving_out_empty_lines_and_keeping_signs(self, result: K1Computation) -> None:
    assert figures(result["resultatrakning"]) == [
      ("Intäkter", None, None),
      ("Medlemsavgifter", 100_000, 90_000),
      ("Gåvor och bidrag", 20_000, 0),
      ("Försäljningsintäkter", 15_000, 0),
      ("Summa intäkter", 135_000, 90_000),
      ("Kostnader", None, None),
      ("Verksamhetskostnader", -30_000, -60_000),
      ("Övriga externa kostnader", -40_000, -35_000),
      ("Personalkostnader", -10_000, 0),
      ("Av- och nedskrivningar av materiella och immateriella anläggningstillgångar", -4_000, 0),
      ("Summa kostnader", -84_000, -95_000),
      ("Verksamhetens över-/underskott", 51_000, -5_000),
      ("Finansiella intäkter", 500, 0),
      ("Över-/underskott efter finansiella poster", 51_500, -5_000),
      ("Årets över-/underskott", 51_500, -5_000),
    ]

  def test_builds_the_balansrakning_with_arets_over_underskott_from_2069(self, result: K1Computation) -> None:
    assert figures(result["balansrakning"]) == [
      ("Tillgångar", None, None),
      ("Inventarier", 16_000, 0),
      ("Kassa och bank", 155_000, 120_000),
      ("Summa tillgångar", 171_000, 120_000),
      ("Eget kapital", None, None),
      ("Balanserade över-/underskott", 112_500, 117_500),
      ("Årets över-/underskott", 51_500, -5_000),
      ("Summa eget kapital", 164_000, 112_500),
      ("Skulder", None, None),
      ("Leverantörsskulder", 5_000, 7_500),
      ("Skatteskulder", 2_000, 0),
      ("Summa skulder", 7_000, 7_500),
      ("Summa eget kapital och skulder", 171_000, 120_000),
    ]

  def test_names_the_accounts_behind_a_post_for_the_screen_and_the_json_never_netting_one_post_into_another(self, result: K1Computation) -> None:
    assert row(result["balansrakning"], "Inventarier")["accounts"] == [
      {"account_number": "1220", "account_name": "Konto 1220", "current": 20_000, "previous": 0},
      {"account_number": "1229", "account_name": "Konto 1229", "current": -4_000, "previous": 0},
    ]
    assert row(result["resultatrakning"], "Medlemsavgifter")["accounts"] == [
      {"account_number": "3901", "account_name": "Konto 3901", "current": 100_000, "previous": 90_000}
    ]

  def test_has_no_blockers_or_warnings_and_reports_the_totals(self, result: K1Computation) -> None:
    assert result["blockers"] == []
    assert result["warnings"] == []
    assert result["totals"]["aretsOverUnderskott"] == {"current": 51_500, "previous": -5_000}
    assert result["totals"]["summaTillgangar"] == {"current": 171_000, "previous": 120_000}
    assert result["totals"]["nettoomsattning"] == {"current": 135_000, "previous": 90_000}


class TestTheFirstYear:
  def test_prints_no_comparison_column(self) -> None:
    result = compute(previous=None)
    assert figures([row(result["resultatrakning"], "Medlemsavgifter")]) == [("Medlemsavgifter", 100_000, None)]
    assert figures([row(result["balansrakning"], "Summa tillgångar")]) == [("Summa tillgångar", 171_000, None)]
    assert result["totals"]["aretsOverUnderskott"]["previous"] is None
    assert result["warnings"] == []

  def test_warns_when_a_previous_year_exists_but_could_not_be_read(self) -> None:
    assert codes(compute(previous=None, previous_unavailable=True)["warnings"]) == ["COMPARATIVE_YEAR_UNAVAILABLE"]


class TestBlockers:
  def test_refuses_an_open_year_but_still_previews_it_with_the_result_read_off_the_result_accounts(self) -> None:
    result = compute(current=open_year(CURRENT_RESULT, CURRENT_BALANCE), is_closed=False)
    assert codes(result["blockers"]) == ["YEAR_NOT_CLOSED"]
    assert row(result["balansrakning"], "Årets över-/underskott")["current"] == 51_500
    assert row(result["balansrakning"], "Summa eget kapital och skulder")["current"] == 171_000

  def test_refuses_a_year_whose_2069_still_carries_last_years_result(self) -> None:
    balance = {**CURRENT_BALANCE, "2067": -117_500}
    # The carry from 2069 to 2068 never ran: 2069 holds both years.
    current = TrialBalancePair(tb({**balance, "2069": -46_500}), closed_year(CURRENT_RESULT, balance).pre_closing)
    result = compute(current=current)
    assert codes(result["blockers"]) == ["RESULT_DIFFERS_FROM_CLOSING_ACCOUNT"]
    message = result["blockers"][0]["message"]
    assert re.search(r"51\s500,00", message)
    assert re.search(r"46\s500,00", message)
    assert "2069" in message

  def test_refuses_a_booked_avsattning_which_also_leaves_the_balansrakning_short(self) -> None:
    result = compute(current=closed_year(CURRENT_RESULT, {**CURRENT_BALANCE, "1930": 158_000, "2290": -3_000}))
    assert codes(result["blockers"]) == ["AVSATTNING_BOOKED", "BALANCE_SHEET_UNBALANCED"]
    assert "2290" in result["blockers"][0]["message"]
    assert "6.68" in result["blockers"][0]["message"]

  def test_refuses_another_forms_equity_account_and_names_it(self) -> None:
    result = compute(current=closed_year(CURRENT_RESULT, {**CURRENT_BALANCE, "2067": -100_000, "2091": -12_500}))
    assert codes(result["blockers"]) == ["ACCOUNT_OUTSIDE_LAYOUT", "BALANCE_SHEET_UNBALANCED"]
    assert "2091" in result["blockers"][0]["message"]


class TestWarnings:
  def test_warns_about_forutbetalda_medlemsavgifter_on_2972(self) -> None:
    result = compute(current=closed_year(CURRENT_RESULT, {**CURRENT_BALANCE, "1930": 160_000, "2972": -5_000}))
    assert result["blockers"] == []
    assert codes(result["warnings"]) == ["PREPAID_MEMBER_FEES"]
    assert row(result["balansrakning"], "Övriga skulder")["current"] == 5_000

  def test_warns_when_nettoomsattning_with_medlemsavgifter_gavor_and_bidrag_is_above_three_million(self) -> None:
    current = closed_year({**CURRENT_RESULT, "3901": -3_100_000}, {**CURRENT_BALANCE, "1930": 3_155_000})
    once = compute(current=current)
    assert codes(once["warnings"]) == ["NETTOOMSATTNING_ABOVE_LIMIT"]
    assert "ett enstaka år" in once["warnings"][0]["message"]

    previous = closed_year({**PREVIOUS_RESULT, "3901": -3_200_000}, {**PREVIOUS_BALANCE, "1930": 3_230_000})
    twice = compute(current=current, previous=previous)
    assert "även föregående år" in twice["warnings"][0]["message"]
    assert "6 kap. 4 §" in twice["warnings"][0]["message"]

  def test_derives_the_comparison_years_result_when_that_year_was_never_closed_in_these_books(self) -> None:
    result = compute(previous=open_year(PREVIOUS_RESULT, PREVIOUS_BALANCE))
    assert codes(result["warnings"]) == ["COMPARATIVE_YEAR_DERIVED"]
    assert row(result["balansrakning"], "Årets över-/underskott")["previous"] == -5_000
    assert row(result["balansrakning"], "Summa eget kapital och skulder")["previous"] == 120_000

  def test_warns_when_the_comparison_balansrakning_does_not_balance(self) -> None:
    result = compute(previous=closed_year(PREVIOUS_RESULT, {**PREVIOUS_BALANCE, "1930": 121_000}))
    assert result["blockers"] == []
    assert codes(result["warnings"]) == ["COMPARATIVE_YEAR_UNBALANCED"]


class TestClassification:
  def test_shows_a_net_skattefordran_under_ovriga_fordringar(self) -> None:
    result = compute(current=closed_year(CURRENT_RESULT, {**CURRENT_BALANCE, "2710": 0, "2650": 3_000, "1930": 150_000}))
    assert result["blockers"] == []
    assert "Skatteskulder" not in labels(result["balansrakning"])
    assert row(result["balansrakning"], "Övriga fordringar")["current"] == 3_000

  def test_keeps_financial_income_and_cost_apart_and_prints_the_line_after_financial_posts_only_when_it_adds_one(self) -> None:
    with_cost = {**CURRENT_RESULT, "8410": 1_000, "8220": -700}
    result = compute(current=closed_year(with_cost, {**CURRENT_BALANCE, "1930": 154_700}))
    assert row(result["resultatrakning"], "Finansiella intäkter")["current"] == 1_200
    assert row(result["resultatrakning"], "Finansiella kostnader")["current"] == -1_000

    no_financial = {number: balance for number, balance in CURRENT_RESULT.items() if number != "8310"}
    plain = compute(current=closed_year(no_financial, {**CURRENT_BALANCE, "1930": 154_500}), previous=None)
    assert "Över-/underskott efter finansiella poster" not in labels(plain["resultatrakning"])
    assert row(plain["resultatrakning"], "Årets över-/underskott")["current"] == 51_000

  def test_leaves_899x_out_of_the_posts(self) -> None:
    current = closed_year(CURRENT_RESULT, CURRENT_BALANCE)
    result = compute(current=TrialBalancePair(current.full, [*current.pre_closing, *tb({"8999": 1_000})]))
    assert result["totals"]["aretsOverUnderskott"]["current"] == 51_500
    assert result["blockers"] == []
