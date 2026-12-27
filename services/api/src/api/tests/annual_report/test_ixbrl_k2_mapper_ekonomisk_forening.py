"""The K2 mapping of an ekonomisk förening (src/lib/bokslut/ixbrl/__tests__/k2-mapper-ekonomisk-forening.test.ts)."""

from decimal import Decimal

import pytest
from api.annual_report.ixbrl.k2_mapper import K2MappingResult, map_trial_balances_to_k2
from api.annual_report.statement_rows import build_br_rows
from api.annual_report.trial_balance import TrialBalancePair
from api.tests.annual_report.ixbrl_inputs import amount
from api.tests.annual_report.trial_balance_years import tb_row, unclosed

# A small kooperativ after closing: 300 000 kr bank against 200 000 kr medlemsinsatser, 50 000 kr förlagsinsatser, 20 000 kr reservfond,
# 10 000 kr balanserat and 20 000 kr årets resultat.
_BALANCES = [
  tb_row("1930", 300_000, 0, "Företagskonto"),
  tb_row("2083", 0, 200_000, "Medlemsinsatser"),
  tb_row("2084", 0, 50_000, "Förlagsinsatser"),
  tb_row("2086", 0, 20_000, "Reservfond"),
  tb_row("2091", 0, 10_000, "Balanserat resultat"),
]
FULL = [*_BALANCES, tb_row("2099", 0, 20_000, "Årets resultat")]
PRE_CLOSING = [*_BALANCES, tb_row("3001", 0, 20_000, "Försäljning")]
CURRENT = TrialBalancePair(FULL, PRE_CLOSING)


def _forening(current: TrialBalancePair, previous: TrialBalancePair | None = None) -> K2MappingResult:
  return map_trial_balances_to_k2(current, previous, legal_form="ekonomisk_forening")


@pytest.fixture
def forening() -> K2MappingResult:
  return _forening(CURRENT)


@pytest.fixture
def ab() -> K2MappingResult:
  return map_trial_balances_to_k2(CURRENT, None)


class TestTheEquity:
  """ÅRL 3 kap. 10 b §."""

  def test_presents_medlemsinsatser_and_forlagsinsatser_as_their_own_bundet_posts(self, forening: K2MappingResult) -> None:
    assert forening.legal_form == "ekonomisk_forening"
    assert forening.br["Medlemsinsatser"] == amount(200_000)
    assert forening.br["Forlagsinsatser"] == amount(50_000)
    assert forening.br["Reservfond"] == amount(20_000)
    totals = forening.totals
    assert (totals.bundet_eget_kapital, totals.fritt_eget_kapital, totals.eget_kapital) == (amount(270_000), amount(30_000), amount(300_000))

  def test_does_not_warn_about_the_insatser_unlike_the_aktiebolag_table(self, forening: K2MappingResult, ab: K2MappingResult) -> None:
    assert not any("Medlemsinsatser (2083)" in warning for warning in forening.warnings)
    assert any("Medlemsinsatser (2083)" in warning for warning in ab.warnings)
    assert ab.br["Reservfond"].current == 270_000
    assert ab.legal_form == "aktiebolag"

  def test_renders_the_equity_rows_for_the_form(self, forening: K2MappingResult, ab: K2MappingResult) -> None:
    labels = {row["label"] for row in build_br_rows(forening).equity_liabilities}
    assert {"Medlemsinsatser", "Förlagsinsatser", "Reservfond"} <= labels
    assert not {"Aktiekapital", "Överkursfond"} & labels
    ab_labels = {row["label"] for row in build_br_rows(ab).equity_liabilities}
    assert "Aktiekapital" in ab_labels
    assert "Medlemsinsatser" not in ab_labels

  def test_treats_2087_as_medlemsinsatser_and_the_rows_sum_to_the_bundet_total(self) -> None:
    emission = [tb_row("2087", 0, 30_000, "Insatsemission"), tb_row("1930", 30_000, 0, "Bank")]
    mapping = _forening(TrialBalancePair([*FULL, *emission], PRE_CLOSING))

    assert mapping.br["Medlemsinsatser"].current == 230_000
    assert "OverkursfondBunden" not in mapping.br
    assert mapping.totals.bundet_eget_kapital.current == 300_000
    rows = build_br_rows(mapping).equity_liabilities
    posts = [row["current"] or 0 for row in rows if row["label"] in ("Medlemsinsatser", "Förlagsinsatser", "Uppskrivningsfond", "Reservfond")]
    assert [sum(posts)] == [row["current"] for row in rows if row["label"] == "Summa bundet eget kapital"]
    assert not any("2087" in warning for warning in mapping.warnings)

  def test_warns_when_share_capital_shows_up_in_an_association(self) -> None:
    share_capital = [tb_row("2081", 0, 25_000, "Aktiekapital"), tb_row("1930", 25_000, 0, "Bank")]
    mapping = _forening(TrialBalancePair([*FULL, *share_capital], PRE_CLOSING))
    assert any("Aktiekapital (2081)" in warning for warning in mapping.warnings)

  def test_absorbs_an_ore_rounding_residual_into_the_insatser(self) -> None:
    # Two insatser posts of 50,49 each round to 50 + 50 = 100 while the bank balance (100,98) rounds to 101. The +1 residual must land on
    # one of the förening's own fractional equity posts; the aktiebolag candidate set holds neither concept and would leave a false error.
    insats = Decimal("50.49")
    mapping = _forening(unclosed([tb_row("1930", 2 * insats, 0), tb_row("2083", 0, insats), tb_row("2084", 0, insats)]))

    assert mapping.totals.tillgangar.current == 101
    assert mapping.totals.eget_kapital_skulder.current == 101
    assert mapping.br["Medlemsinsatser"].current + mapping.br["Forlagsinsatser"].current == 101
    assert mapping.warnings == []


class TestAComparisonYearNeverClosed:
  """crm#1080: an ekonomisk förening closes to 2099 and carries to 2098 like an aktiebolag, and its fritt eget kapital has the same two
  posts, so the comparison year is derived the same way with the förening's own equity table."""

  def test_derives_arets_resultat_and_keeps_the_insatser_posts(self) -> None:
    mapping = _forening(CURRENT, unclosed(PRE_CLOSING))
    assert mapping.br["AretsResultatEgetKapital"] == amount(20_000, 20_000)
    assert mapping.br["BalanseratResultat"] == amount(10_000, 10_000)
    assert mapping.br["Medlemsinsatser"] == amount(200_000, 200_000)
    assert mapping.totals.tillgangar.previous == 300_000
    assert mapping.totals.eget_kapital_skulder.previous == 300_000
    assert mapping.warnings == [
      "Jämförelseåret avslutades aldrig i bokföringen: årets resultat (20000 kr) står kvar på resultatkontona. Årets resultat i "
      + "jämförelseårets balansräkning är därför hämtat från resultaträkningen. Stäm av jämförelsetalen mot föregående års fastställda "
      + "årsredovisning."
    ]

  def test_presents_an_earlier_result_left_on_2099_as_balanserat_resultat(self) -> None:
    rows = [row for row in PRE_CLOSING if row["account_number"] != "2091"]
    rows.append(tb_row("2099", 0, 10_000, period_debit=0, period_credit=0))
    mapping = _forening(CURRENT, unclosed(rows))
    assert mapping.br["AretsResultatEgetKapital"].previous == 20_000
    assert mapping.br["BalanseratResultat"].previous == 10_000
    assert mapping.totals.tillgangar.previous == 300_000
    assert mapping.totals.eget_kapital_skulder.previous == 300_000
    [warning] = mapping.warnings
    assert "Saldot på konto 2099 (10000 kr) fanns redan vid jämförelseårets ingång och visas som Balanserat resultat." in warning
