"""src/lib/bokslut/arsredovisning/__tests__/k3-presentation.test.ts: the K3 posts laid over the K2 balance sheet."""

from copy import deepcopy
from typing import Any

import pytest
from api.annual_report.equity_specification import k2_equity_posts
from api.annual_report.ixbrl.k2_mapper import K2MappingResult, map_trial_balances_to_k2
from api.annual_report.k3_presentation import k3_equity_posts, to_k3_presentation
from api.annual_report.statement_rows import build_br_rows
from api.annual_report.trial_balance import TrialBalancePair
from api.annual_report.types import StatementRow
from api.tests.annual_report.trial_balance_years import tb_row

REVIEW_2089 = "Fond för utvecklingsutgifter (2089)"


def row(account: str, debit_net: int) -> dict[str, Any]:
  return tb_row(account, max(debit_net, 0), max(-debit_net, 0))


# A balanced year: assets 1010 dev costs, 1220 inventarier, 1370 deferred tax asset, 1640 tax receivable, 1930 bank; equity 2081,
# 2089, 2096, 2098, 2099; provisions 2240, 2250; payables 2440.
FULL: list[Any] = [
  row("1010", 200_000),
  row("1019", -40_000),
  row("1220", 50_000),
  row("1370", 10_000),
  row("1640", 3_000),
  row("1930", 300_000),
  row("2081", -25_000),
  row("2089", -160_000),
  row("2096", -5_000),
  row("2098", -150_000),
  row("2099", -73_000),
  row("2240", -60_000),
  row("2250", -2_000),
  row("2440", -48_000),
]
PRE_CLOSING: list[Any] = [row("3001", -200_000), row("5010", 127_000)]


@pytest.fixture
def k2() -> K2MappingResult:
  return map_trial_balances_to_k2(TrialBalancePair(full=FULL, pre_closing=PRE_CLOSING), None, legal_form="aktiebolag")


class TestToK3Presentation:
  def test_carves_k3_posts_out_of_the_k2_posts_and_leaves_every_total_unchanged(self, k2: K2MappingResult) -> None:
    k3 = to_k3_presentation(k2, FULL, None)
    assert k3.presentation == "k3"
    assert k3.totals == k2.totals
    expected = {
      "BalanseradeUtgifterUtvecklingsarbetenLiknandeArbeten": 160_000,
      "KoncessionerPatentLicenserVarumarkenLiknandeRattigheter": 0,
      "UppskjutenSkattefordran": 10_000,
      "AndraLangfristigaFordringar": 0,
      "AktuellSkattefodran": 3_000,
      "FondUtvecklingsutgifter": 160_000,
      "Reservfond": 0,
      "FondVerkligtVarde": 5_000,
      "BalanseratResultat": 150_000,
      "UppskjutenSkatteskuld": 60_000,
      "AvsattningarOvrigSkatt": 2_000,
      "OvrigaAvsattningar": 0,
    }
    assert {concept: k3.br[concept].current for concept in expected} == expected

  def test_does_not_touch_the_k2_mapping_it_was_given(self, k2: K2MappingResult) -> None:
    before = deepcopy(k2)
    to_k3_presentation(k2, FULL, None)
    assert k2 == before

  def test_drops_the_k2_nudge_to_review_2089_under_reservfond(self, k2: K2MappingResult) -> None:
    assert any(warning.startswith(REVIEW_2089) for warning in k2.warnings)
    assert not any(warning.startswith(REVIEW_2089) for warning in to_k3_presentation(k2, FULL, None).warnings)

  def test_treats_an_overpaid_25xx_as_aktuell_skattefordran(self) -> None:
    # Keeps the year balanced: 1640 (3 000) out, 25xx net debit 3 000 in.
    full = [r for r in FULL if r["account_number"] not in ("1640", "1930")] + [row("2518", 8_000), row("2512", -5_000), row("1930", 300_000)]
    k3 = to_k3_presentation(map_trial_balances_to_k2(TrialBalancePair(full=full, pre_closing=PRE_CLOSING), None), full, None)
    assert k3.br["AktuellSkattefodran"].current == 3_000


class TestBuildBrRowsWithK3Posts:
  def test_prints_the_k3_posts_in_a_k3_report_and_nothing_new_in_a_k2_one(self, k2: K2MappingResult) -> None:
    k2_rows, k3_rows = build_br_rows(k2), build_br_rows(to_k3_presentation(k2, FULL, None))
    k3_only = {
      "Balanserade utgifter för utvecklingsarbeten och liknande arbeten",
      "Uppskjuten skattefordran",
      "Aktuell skattefordran",
      "Fond för utvecklingsutgifter",
      "Fond för verkligt värde",
      "Avsättningar för uppskjutna skatter",
      "Avsättningar för övriga skatter",
    }
    assert k3_only <= {r["label"] for r in [*k3_rows.assets, *k3_rows.equity_liabilities]}
    assert not k3_only & {r["label"] for r in [*k2_rows.assets, *k2_rows.equity_liabilities]}

    def total(rows: list[StatementRow], label: str) -> Any:
      return next(r["current"] for r in rows if r["label"] == label)

    assert total(k3_rows.assets, "Summa tillgångar") == total(k2_rows.assets, "Summa tillgångar") == 523_000
    assert total(k3_rows.equity_liabilities, "Summa eget kapital") == total(k2_rows.equity_liabilities, "Summa eget kapital") == 413_000


class TestK3EquityPosts:
  def test_gives_2089_and_2096_their_own_posts_and_takes_them_out_of_reservfond_and_balanserat_resultat(self) -> None:
    posts = k3_equity_posts("aktiebolag")
    assert [post.concept for post in posts] == [
      "Aktiekapital",
      "EjRegistreratAktiekapital",
      "OverkursfondBunden",
      "Uppskrivningsfond",
      "Reservfond",
      "FondUtvecklingsutgifter",
      "Overkursfond",
      "FondVerkligtVarde",
      "BalanseratResultat",
      "AretsResultatEgetKapital",
    ]
    ranges = {post.concept: list(post.ranges) for post in posts}
    assert ranges["Reservfond"] == [("2083", "2084"), ("2086", "2086"), ("2088", "2088")]
    assert ranges["BalanseratResultat"] == [("2090", "2095"), ("2098", "2098")]
    # K2 is untouched.
    assert ("2088", "2089") in next(post.ranges for post in k2_equity_posts("aktiebolag") if post.concept == "Reservfond")
