"""The K2 mapping of the trial balances (src/lib/bokslut/ixbrl/__tests__/k2-mapper.test.ts)."""

from collections.abc import Sequence
from dataclasses import fields
from decimal import Decimal
from typing import Any

import pytest
from api.annual_report.ixbrl.k2_mapper import K2MappingResult, UnclosedYearDerivation, map_trial_balances_to_k2
from api.annual_report.trial_balance import TrialBalancePair
from api.tests.annual_report.ixbrl_inputs import amount
from api.tests.annual_report.trial_balance_years import CURRENT, PREVIOUS, tb_row, unclosed

AVSKRIVNINGAR = "AvskrivningarNedskrivningarMateriellaImmateriellaAnlaggningstillgangar"
HALF = Decimal("0.5")

type Row = dict[str, Any]


def _map_rows(*rows: Row) -> K2MappingResult:
  return map_trial_balances_to_k2(unclosed(rows), None)


def _any(warnings: Sequence[str], *parts: str) -> bool:
  return any(all(part in warning for part in parts) for warning in warnings)


@pytest.fixture
def closed() -> K2MappingResult:
  """The realistic post-bokslut pairs: the full trial balance has class 3-8 zeroed and 2099 booked; the pre-closing one has them open."""
  return map_trial_balances_to_k2(CURRENT, PREVIOUS)


class TestTheMapping:
  def test_maps_rr_posts_with_natural_orientation_for_both_years(self, closed: K2MappingResult) -> None:
    expected = {
      "Nettoomsattning": amount(1_000_000, 500_000),
      "RavarorFornodenheterKostnader": amount(200_000, 200_000),
      "OvrigaExternaKostnader": amount(100_000, 80_000),
      "Personalkostnader": amount(525_660, 150_000),
      AVSKRIVNINGAR: amount(20_000, 8_000),
      "OvrigaRanteintakterLiknandeResultatposter": amount(1_000, 0),
      "RantekostnaderLiknandeResultatposter": amount(4_000, 2_000),
      # 8811 avsättning is a debit: the credit-oriented concept goes negative.
      "ForandringPeriodiseringsfond": amount(-10_000, 0),
      "SkattAretsResultat": amount(21_340, 20_000),
    }
    assert {concept: closed.rr[concept] for concept in expected} == expected

  def test_computes_rr_subtotals_down_to_arets_resultat(self, closed: K2MappingResult) -> None:
    totals = closed.totals
    assert totals.rorelseintakter.current == 1_000_000
    assert totals.rorelsekostnader.current == 845_660
    assert totals.rorelseresultat.current == 154_340
    assert totals.finansiella_poster.current == -3_000
    assert totals.resultat_efter_finansiella_poster.current == 151_340
    assert totals.bokslutsdispositioner.current == -10_000
    assert totals.resultat_fore_skatt.current == 141_340
    assert totals.arets_resultat == amount(120_000, 40_000)

  def test_maps_br_posts_and_nets_contra_accounts(self, closed: K2MappingResult) -> None:
    expected = {
      "InventarierVerktygInstallationer": amount(60_000, 68_000),
      "Kundfordringar": amount(50_000, 0),
      "KassaBankExklRedovisningsmedel": amount(270_000, 185_000),
      "Aktiekapital": amount(25_000, 25_000),
      "BalanseratResultat": amount(100_000, 60_000),
      "AretsResultatEgetKapital": amount(120_000, 40_000),
      "Periodiseringsfonder": amount(40_000, 30_000),
      "Leverantorsskulder": amount(30_000, 25_000),
      "Skatteskulder": amount(35_000, 15_000),
      # Moms (2610) lands in övriga kortfristiga skulder.
      "OvrigaKortfristigaSkulder": amount(20_000, 8_000),
      "UpplupnaKostnaderForutbetaldaIntakter": amount(10_000, 50_000),
    }
    assert {concept: closed.br[concept] for concept in expected} == expected

  def test_balances(self, closed: K2MappingResult) -> None:
    """Summa tillgångar is Summa eget kapital och skulder (kontrollera 3005)."""
    assert closed.totals.tillgangar == amount(380_000, 253_000)
    assert closed.totals.eget_kapital_skulder == amount(380_000, 253_000)
    assert closed.warnings == []
    assert closed.unmapped_accounts == []

  def test_reconciles_the_rr_result_against_2099(self, closed: K2MappingResult) -> None:
    assert closed.totals.arets_resultat.current == closed.br["AretsResultatEgetKapital"].current

  def test_reclassifies_tax_and_vat_balances_by_economic_sign(self) -> None:
    mapping = _map_rows(tb_row("1930", 100, 0), tb_row("1630", 0, 20), tb_row("2518", 30, 0), tb_row("2641", 5, 0), tb_row("2081", 0, 115))
    assert mapping.br["OvrigaFordringarKortfristiga"].current == 35
    assert mapping.br["Skatteskulder"].current == 20
    assert mapping.br["OvrigaKortfristigaSkulder"].current == 0
    assert mapping.totals.tillgangar.current == 135
    assert mapping.totals.eget_kapital_skulder.current == 135
    for ranges in ("1630-1659", "2500-2599", "2610-2659"):
      assert _any(mapping.warnings, ranges)

  def test_maps_7833_depreciation_from_the_pre_closing_balance(self) -> None:
    balances = [tb_row("1250", 50, 0), tb_row("1259", 0, 10), tb_row("1930", 100, 0), tb_row("2081", 0, 50)]
    pair = TrialBalancePair([*balances, tb_row("2099", 0, 90)], [*balances, tb_row("3010", 0, 100), tb_row("7833", 10, 0)])
    mapping = map_trial_balances_to_k2(pair, None)
    assert mapping.rr[AVSKRIVNINGAR].current == 10
    assert mapping.totals.arets_resultat.current == 90
    assert mapping.br["AretsResultatEgetKapital"].current == 90
    assert mapping.totals.tillgangar.current == mapping.totals.eget_kapital_skulder.current

  def test_presents_a_debit_on_2650_as_a_receivable_for_each_year(self) -> None:
    current = unclosed([tb_row("1930", 75, 0), tb_row("2081", 0, 100), tb_row("2650", 25, 0)])
    previous = unclosed([tb_row("1930", 100, 0), tb_row("2081", 0, 75), tb_row("2650", 0, 25)])
    mapping = map_trial_balances_to_k2(current, previous)
    assert mapping.br["OvrigaFordringarKortfristiga"] == amount(25, 0)
    assert mapping.br["OvrigaKortfristigaSkulder"] == amount(0, 25)
    assert mapping.totals.tillgangar == amount(100, 100)
    assert mapping.totals.eget_kapital_skulder == amount(100, 100)

  def test_nets_paid_preliminary_tax_against_the_current_tax_liability(self) -> None:
    mapping = _map_rows(tb_row("1930", 100, 0), tb_row("2512", 0, Decimal("123.18")), tb_row("2518", Decimal("23.18"), 0))
    assert mapping.br["Skatteskulder"].current == 100
    assert mapping.br["OvrigaFordringarKortfristiga"].current == 0

  def test_nets_domestic_vat_without_offsetting_excise_duty(self) -> None:
    mapping = _map_rows(tb_row("1930", 15, 0), tb_row("2611", 0, 50), tb_row("2641", 75, 0), tb_row("2660", 0, 40))
    assert mapping.br["OvrigaFordringarKortfristiga"].current == 25
    assert mapping.br["OvrigaKortfristigaSkulder"].current == 40
    assert mapping.totals.tillgangar.current == 40
    assert mapping.totals.eget_kapital_skulder.current == 40

  def test_reclassifies_a_previous_year_tax_account_credit_independently(self) -> None:
    current = unclosed([tb_row("1930", 100, 0), tb_row("2081", 0, 100)])
    mapping = map_trial_balances_to_k2(current, unclosed([tb_row("1930", 20, 0), tb_row("1630", 0, 20)]))
    assert mapping.br["OvrigaFordringarKortfristiga"] == amount(0, 0)
    assert mapping.br["Skatteskulder"] == amount(0, 20)
    assert _any(mapping.warnings, "1630-1659")

  def test_does_not_offset_a_tax_account_liability_against_a_separate_tax_receivable(self) -> None:
    mapping = _map_rows(tb_row("1630", 0, 100), tb_row("1650", 100, 0), tb_row("2081", 0, 100), tb_row("1930", 100, 0))
    assert mapping.br["OvrigaFordringarKortfristiga"].current == 100
    assert mapping.br["Skatteskulder"].current == 100
    assert mapping.totals.tillgangar.current == 200
    assert mapping.totals.eget_kapital_skulder.current == 200

  def test_a_post_bokslut_pair_gives_a_non_zero_rr_and_a_balancing_br(self, closed: K2MappingResult) -> None:
    """Mapping a single trial balance can never do both: the closing entry zeroes class 3-8, so the RR posts would collapse to 0."""
    assert closed.rr["Nettoomsattning"].current == 1_000_000
    assert closed.totals.arets_resultat.current == closed.br["AretsResultatEgetKapital"].current == 120_000
    assert closed.totals.tillgangar.current == closed.totals.eget_kapital_skulder.current
    assert closed.warnings == []

    wrong = map_trial_balances_to_k2(unclosed(CURRENT.full), None)
    assert wrong.rr["Nettoomsattning"].current == 0

  def test_handles_the_first_fiscal_year(self) -> None:
    mapping = map_trial_balances_to_k2(CURRENT, None)
    assert mapping.rr["Nettoomsattning"] == amount(1_000_000)
    assert mapping.totals.tillgangar.previous is None

  def test_flags_unmapped_accounts(self) -> None:
    """Their balance never reaches the BR."""
    mapping = map_trial_balances_to_k2(TrialBalancePair(CURRENT.full, [*CURRENT.pre_closing, tb_row("9999", 5_000, 0, "Internkonto")]), None)
    assert [each.account for each in mapping.unmapped_accounts] == ["9999"]
    assert _any(mapping.warnings, "9999")

  def test_warns_when_the_balance_sheet_does_not_balance(self) -> None:
    full = [{**row, "closing_debit": 275_000} if row["account_number"] == "1930" else row for row in CURRENT.full]
    assert _any(map_trial_balances_to_k2(TrialBalancePair(full, CURRENT.pre_closing), None).warnings, "3005")

  def test_warns_when_2099_is_not_booked(self) -> None:
    """Bokslut not run: the full trial balance is the pre-closing one, so 2099 carries no result."""
    assert _any(map_trial_balances_to_k2(unclosed(CURRENT.pre_closing), None).warnings, "2099")

  def test_routes_lagerforandringar_per_k2_split(self) -> None:
    mapping = _map_rows(tb_row("3010", 0, 100_000), tb_row("4910", 0, 5_000), tb_row("4940", 0, 7_000), tb_row("4960", 3_000, 0))
    assert mapping.rr["RavarorFornodenheterKostnader"].current == -5_000
    assert mapping.rr["ForandringLagerProdukterIArbeteFardigaVarorPagaendeArbetenAnnansRakning"].current == 7_000
    assert mapping.rr["HandelsvarorKostnader"].current == 3_000

  def test_splits_class_4_purchases_by_the_bas_2026_group_tags(self) -> None:
    """40-42 and 498x are handelsvaror, 43-48 råvaror och förnödenheter."""
    mapping = _map_rows(
      tb_row("3010", 0, 100_000),
      tb_row("4010", 10_000, 0),
      tb_row("4075", 2_000, 0),
      tb_row("4211", 400, 0),
      tb_row("4981", 300, 0),
      tb_row("4310", 1_000, 0),
      tb_row("4545", 200, 0),
      tb_row("4610", 3_000, 0),
      tb_row("4731", 0, 100),
      tb_row("4890", 50, 0),
    )
    assert mapping.rr["HandelsvarorKostnader"].current == 12_700
    assert mapping.rr["RavarorFornodenheterKostnader"].current == 4_150

  def test_routes_77xx_nedskrivningar_per_k2_split(self) -> None:
    """7710-7733 are anläggningstillgångar, 7740 and 7790 omsättningstillgångar."""
    mapping = _map_rows(
      tb_row("7710", 10_000, 0),
      tb_row("7730", 5_000, 0),
      tb_row("7770", 0, 2_000),
      tb_row("7740", 4_000, 0),
      tb_row("7790", 0, 1_000),
      tb_row("7810", 20_000, 0),
    )
    # 10 000 + 5 000 - 2 000 återföring + 20 000 avskrivningar.
    assert mapping.rr[AVSKRIVNINGAR].current == 33_000
    # 4 000 - 1 000 återföring.
    assert mapping.rr["NedskrivningarOmsattningstillgangarUtoverNormalaNedskrivningar"].current == 3_000


class TestOreRoundingResiduals:
  def test_absorbs_a_br_residual_of_a_krona_into_a_post_with_ore(self) -> None:
    # Assets round up twice (,50 each), liabilities once up and once down: 202 against 201 although the trial balance ties at 201,00. The
    # residual lands on a fractional post, never on an exact whole-krona balance.
    mapping = _map_rows(
      tb_row("1510", 100 + HALF, 0), tb_row("1930", 100 + HALF, 0), tb_row("2440", 0, Decimal("100.75")), tb_row("2510", 0, Decimal("100.25"))
    )
    assert mapping.totals.tillgangar.current == 201
    assert mapping.totals.eget_kapital_skulder.current == 201
    assert mapping.br["Kundfordringar"].current == 100
    assert mapping.br["Leverantorsskulder"].current == 101
    assert mapping.br["Skatteskulder"].current == 100
    assert mapping.warnings == []

  def test_absorbs_an_rr_residual_of_a_krona_so_the_result_equals_2099(self) -> None:
    # Two revenue posts of 100,25 each round to 200 while the booked 2099 (200,50) rounds to 201: the largest RR post absorbs it.
    revenue = Decimal("100.25")
    bank = tb_row("1930", 2 * revenue, 0)
    pair = TrialBalancePair(
      full=[bank, tb_row("2099", 0, 2 * revenue), tb_row("3010", revenue, revenue), tb_row("3990", revenue, revenue)],
      pre_closing=[bank, tb_row("3010", 0, revenue), tb_row("3990", 0, revenue)],
    )
    mapping = map_trial_balances_to_k2(pair, None)
    assert mapping.rr["Nettoomsattning"].current == 101
    assert mapping.totals.arets_resultat.current == 201
    assert mapping.br["AretsResultatEgetKapital"].current == 201
    assert mapping.totals.tillgangar.current == mapping.totals.eget_kapital_skulder.current
    assert mapping.warnings == []

  def test_distributes_a_multi_krona_br_residual_over_fractional_posts(self) -> None:
    assets = [tb_row(account, HALF, 0) for account in ("1510", "1630", "1710", "1810", "1930")]
    mapping = _map_rows(*assets, tb_row("2081", 0, 5 * HALF))
    assert mapping.totals.tillgangar.current == 3
    assert mapping.totals.eget_kapital_skulder.current == 3
    assert not _any(mapping.warnings, "3005")

  def test_sums_exact_ore_before_whole_krona_rounding(self) -> None:
    # Floats on purpose: 0.03 + 0.29 + 0.18 falls just short of 0.5 in binary.
    mapping = _map_rows(tb_row("1510", 0.03, 0), tb_row("1710", 0.29, 0), tb_row("1930", 0.18, 0), tb_row("2081", 0, 0.5))
    assert mapping.totals.tillgangar.current == 1
    assert mapping.totals.eget_kapital_skulder.current == 1
    assert not _any(mapping.warnings, "3005")

  def test_distributes_a_multi_krona_rr_residual_over_fractional_posts(self) -> None:
    accounts = ("3010", "3810", "3910", "8010", "8310")
    bank = tb_row("1930", 5 * HALF, 0)
    pair = TrialBalancePair(
      full=[bank, tb_row("2099", 0, 5 * HALF), *(tb_row(account, HALF, HALF) for account in accounts)],
      pre_closing=[bank, *(tb_row(account, 0, HALF) for account in accounts)],
    )
    mapping = map_trial_balances_to_k2(pair, None)
    assert mapping.totals.arets_resultat.current == 3
    assert mapping.br["AretsResultatEgetKapital"].current == 3
    assert not _any(mapping.warnings, "2099")

  def test_leaves_real_bookkeeping_differences_alone_and_reports_them(self) -> None:
    mapping = _map_rows(tb_row("1930", 1_000, 0), tb_row("2440", 0, 990))
    assert mapping.br["Leverantorsskulder"].current == 990
    assert _any(mapping.warnings, "3005")


NOTE_8999 = "Konto 8999 (Årets resultat) ingår inte i K2-mappningen: årets resultat beräknas från resultaträkningens summa. Ingen åtgärd behövs."


class TestAretsResultatOn8999:
  """A year imported already closed by another system: the result sits on 8999 in the pre-closing trial balance (feedback seq 345150)."""

  def test_does_not_report_8999_as_missing(self) -> None:
    mapping = map_trial_balances_to_k2(TrialBalancePair(CURRENT.full, [*CURRENT.pre_closing, tb_row("8999", 0, 120_000, "Årets resultat")]), None)
    assert mapping.unmapped_accounts == []
    assert not _any(mapping.warnings, "8999", "saknas")
    assert [warning for warning in mapping.warnings if warning.startswith("Konto 8999")] == [NOTE_8999]
    # 8999 is outside every RR range.
    assert mapping.totals.arets_resultat.current == 120_000

  def test_notes_it_once_across_both_years_and_still_flags_a_real_unmapped_account(self) -> None:
    current = [*CURRENT.pre_closing, tb_row("8999", 0, 120_000), tb_row("9999", 5_000, 0, "Internkonto")]
    mapping = map_trial_balances_to_k2(
      TrialBalancePair(CURRENT.full, current), TrialBalancePair(PREVIOUS.full, [*PREVIOUS.pre_closing, tb_row("8999", 0, 40_000)])
    )
    assert len([warning for warning in mapping.warnings if warning.startswith("Konto 8999")]) == 1
    assert [each.account for each in mapping.unmapped_accounts] == ["9999"]
    assert _any(mapping.warnings, "9999", "täcks inte av K2-mappningen")


# crm#1080. The comparison year in every shape the books can leave it in. PREVIOUS made 40 000 kr: 253 000 kr assets against 25 000
# aktiekapital, 60 000 balanserat, the result and 128 000 reserves and liabilities. NEVER_CLOSED is that year with the result still on the
# result accounts and nothing on 2099, which is how a year closed in another system arrives when its closing entry was never booked.
NEVER_CLOSED = unclosed(PREVIOUS.pre_closing)
CHECK = "Stäm av jämförelsetalen mot föregående års fastställda årsredovisning."
DERIVED = (
  "Jämförelseåret avslutades aldrig i bokföringen: årets resultat (40000 kr) står kvar på resultatkontona. Årets resultat i "
  + "jämförelseårets balansräkning är därför hämtat från resultaträkningen."
)
AS_BOOKED = "Jämförelsetalen visas som de är bokförda: stäm av dem mot föregående års fastställda årsredovisning."


def _result_differs(result: int, booked: int) -> str:
  return (
    f"Jämförelseårets resultat enligt resultaträkningen ({result} kr) stämmer inte med konto 2099 ({booked} kr), och skillnaden kan inte "
    + f"förklaras av ett år som aldrig avslutades. {AS_BOOKED}"
  )


def _does_not_balance(assets: int, equity_liabilities: int) -> str:
  return f"Jämförelseårets balansräkning balanserar inte: Summa tillgångar {assets} kr ≠ Summa eget kapital och skulder {equity_liabilities} kr. " + AS_BOOKED


def _carried_in(credit: int) -> Row:
  """2099 with a balance that came in with the opening balance and never moved."""
  return tb_row("2099", 0, credit, period_debit=0, period_credit=0)


def _with_balanserat(credit: int) -> list[Any]:
  return [{**row, "closing_credit": credit} if row["account_number"] == "2091" else row for row in PREVIOUS.pre_closing]


def _figures(mapping: K2MappingResult) -> tuple[Any, ...]:
  return mapping.rr, mapping.br, mapping.totals


def _current_column(mapping: K2MappingResult) -> dict[str, Decimal]:
  totals = {field.name: getattr(mapping.totals, field.name) for field in fields(mapping.totals)}
  return {key: each.current for key, each in {**mapping.rr, **mapping.br, **totals}.items()}


def _equity(mapping: K2MappingResult) -> tuple[Decimal | None, Decimal | None]:
  """The comparison year's (Årets resultat, Balanserat resultat)."""
  return mapping.br["AretsResultatEgetKapital"].previous, mapping.br["BalanseratResultat"].previous


def _sums(mapping: K2MappingResult) -> tuple[Decimal | None, Decimal | None]:
  """The comparison year's (Summa tillgångar, Summa eget kapital och skulder)."""
  return mapping.totals.tillgangar.previous, mapping.totals.eget_kapital_skulder.previous


class TestTheComparisonYearAndItsClosingEntry:
  def test_a_closed_here_is_read_from_2099_without_a_notice(self, closed: K2MappingResult) -> None:
    assert _equity(closed) == (40_000, 60_000)
    assert _sums(closed) == (253_000, 253_000)
    assert closed.warnings == []

  def test_b_closed_elsewhere_with_8999_against_2099_is_read_from_2099(self, closed: K2MappingResult) -> None:
    # exclude-final drops the 8999/2099 voucher from the pre-closing balance.
    full = [*PREVIOUS.pre_closing, tb_row("2099", 0, 40_000), tb_row("8999", 40_000, 0, "Årets resultat")]
    mapping = map_trial_balances_to_k2(CURRENT, TrialBalancePair(full, PREVIOUS.pre_closing))
    assert _figures(mapping) == _figures(closed)
    assert mapping.warnings == [NOTE_8999]

  def test_c_never_closed_the_books_as_they_stand_are_out_by_the_result(self) -> None:
    # Mapped as a current year the mapper demands the closing instead of deriving it, so this is what is booked.
    as_booked = map_trial_balances_to_k2(NEVER_CLOSED, None)
    assert as_booked.br["AretsResultatEgetKapital"].current == 0
    assert as_booked.totals.tillgangar.current == 253_000
    assert as_booked.totals.eget_kapital_skulder.current == 213_000
    assert as_booked.totals.arets_resultat.current == 40_000

  def test_c_never_closed_takes_arets_resultat_from_the_income_statement(self, closed: K2MappingResult) -> None:
    mapping = map_trial_balances_to_k2(CURRENT, NEVER_CLOSED)
    assert mapping.br["AretsResultatEgetKapital"] == amount(120_000, 40_000)
    assert mapping.br["BalanseratResultat"] == amount(100_000, 60_000)
    assert mapping.totals.arets_resultat.previous == 40_000
    assert mapping.totals.fritt_eget_kapital.previous == 100_000
    assert mapping.totals.eget_kapital.previous == 125_000
    assert _sums(mapping) == (253_000, 253_000)
    # Exactly the column the same year shows when it is closed in the books.
    assert _figures(mapping) == _figures(closed)
    assert mapping.warnings == [f"{DERIVED} {CHECK}"]

  def test_d_never_closed_an_earlier_result_still_on_2099_is_balanserat_resultat(self, closed: K2MappingResult) -> None:
    # 15 000 kr of the 60 000 kr retained earnings never left 2099.
    pair = unclosed([*_with_balanserat(45_000), _carried_in(15_000)])
    # As booked, Årets resultat would read the earlier year's 15 000 kr.
    assert map_trial_balances_to_k2(pair, None).br["AretsResultatEgetKapital"].current == 15_000

    mapping = map_trial_balances_to_k2(CURRENT, pair)
    assert _equity(mapping) == (40_000, 60_000)
    assert _sums(mapping) == (253_000, 253_000)
    assert _figures(mapping) == _figures(closed)
    assert mapping.warnings == [f"{DERIVED} Saldot på konto 2099 (15000 kr) fanns redan vid jämförelseårets ingång och visas som Balanserat resultat. {CHECK}"]

  @pytest.mark.parametrize("activity", [{"period_debit": 0, "period_credit": 15_000}, {}], ids=["moved during the year", "of unknown origin"])
  def test_d_never_closed_a_balance_on_2099_that_did_not_come_in_is_not_derived(self, activity: dict[str, int]) -> None:
    rows = [*_with_balanserat(45_000), tb_row("2099", 0, 15_000, **activity)]
    mapping = map_trial_balances_to_k2(CURRENT, unclosed(rows))
    assert _equity(mapping) == (15_000, 45_000)
    assert _sums(mapping) == (253_000, 213_000)
    assert mapping.warnings == [_result_differs(40_000, 15_000), _does_not_balance(253_000, 213_000)]

  def test_e_closed_against_another_account_than_2099_stays_as_booked(self) -> None:
    # The result went straight to 2098. The column balances, but which post received the result cannot be read from the balances.
    rows = [*PREVIOUS.pre_closing, tb_row("2098", 0, 40_000), tb_row("8999", 40_000, 0, "Årets resultat")]
    mapping = map_trial_balances_to_k2(CURRENT, unclosed(rows))
    assert _equity(mapping) == (0, 100_000)
    assert mapping.totals.arets_resultat.previous == 40_000
    assert _sums(mapping) == (253_000, 253_000)
    assert mapping.warnings == [NOTE_8999, _result_differs(40_000, 0)]

  def test_f_first_fiscal_year_an_unbooked_result_is_still_demanded(self) -> None:
    mapping = map_trial_balances_to_k2(NEVER_CLOSED, None)
    assert mapping.br["AretsResultatEgetKapital"] == amount(0)
    assert mapping.totals.tillgangar == amount(253_000)
    assert mapping.totals.eget_kapital_skulder == amount(213_000)
    assert mapping.warnings == [
      "Årets resultat enligt resultaträkningen (40000 kr) stämmer inte med konto 2099 (0 kr). Kontrollera att bokslutet är genomfört "
      + "(resultatdisposition bokad).",
      "Balansräkningen balanserar inte: Summa tillgångar 253000 kr ≠ Summa eget kapital och skulder 213000 kr (kontrollera-kod 3005).",
    ]

  @staticmethod
  def _zero_result(*equity: Row) -> TrialBalancePair:
    return unclosed([tb_row("1930", 100_000, 0), tb_row("2081", 0, 25_000), *equity, tb_row("3010", 0, 50_000), tb_row("5010", 50_000, 0)])

  def test_g_a_zero_result_never_closed_has_nothing_to_derive(self) -> None:
    mapping = map_trial_balances_to_k2(CURRENT, self._zero_result(tb_row("2091", 0, 75_000)))
    assert _equity(mapping) == (0, 75_000)
    assert _sums(mapping) == (100_000, 100_000)
    assert mapping.warnings == []

  def test_g_a_zero_result_with_an_earlier_result_on_2099(self) -> None:
    mapping = map_trial_balances_to_k2(CURRENT, self._zero_result(tb_row("2091", 0, 45_000), _carried_in(30_000)))
    assert _equity(mapping) == (0, 75_000)
    assert _sums(mapping) == (100_000, 100_000)
    assert mapping.warnings == [f"Saldot på konto 2099 (30000 kr) fanns redan vid jämförelseårets ingång och visas som Balanserat resultat. {CHECK}"]

  def test_a_difference_that_is_not_the_unbooked_result_is_never_derived_away(self) -> None:
    # 1 000 kr on the asset side with no counterpart: the column is out by 41 000 kr, the result is 40 000 kr.
    mapping = map_trial_balances_to_k2(CURRENT, unclosed([*PREVIOUS.pre_closing, tb_row("1510", 1_000, 0)]))
    assert mapping.br["AretsResultatEgetKapital"].previous == 0
    assert _sums(mapping) == (254_000, 213_000)
    assert mapping.warnings == [_result_differs(40_000, 0), _does_not_balance(254_000, 213_000)]

  def test_a_result_that_was_partly_closed_is_not_guessed_at(self) -> None:
    # 30 000 kr of the 40 000 kr result was closed against 2099, the rest was booked afterwards and never closed.
    partly = [tb_row("2099", 0, 30_000, period_debit=0, period_credit=30_000), tb_row("8999", 30_000, 0, "Årets resultat")]
    mapping = map_trial_balances_to_k2(CURRENT, TrialBalancePair([*PREVIOUS.pre_closing, *partly], PREVIOUS.pre_closing))
    assert mapping.br["AretsResultatEgetKapital"].previous == 30_000
    assert _sums(mapping) == (253_000, 243_000)
    assert mapping.warnings == [NOTE_8999, _result_differs(40_000, 30_000), _does_not_balance(253_000, 243_000)]

  def test_leaves_the_current_year_column_untouched_in_every_shape(self, closed: K2MappingResult) -> None:
    for previous in (NEVER_CLOSED, unclosed([*_with_balanserat(45_000), _carried_in(15_000)])):
      assert _current_column(map_trial_balances_to_k2(CURRENT, previous)) == _current_column(closed)

  def test_rounds_and_smooths_a_derived_result_like_a_booked_one(self) -> None:
    # Result 500,50 kr on two posts of ,25: 2099 would round to 501 and the income statement to 300 + 200. The derived post goes through the
    # same smoothing, so both statements say 501 and the column ties at 1 001.
    rows = [
      tb_row("1930", 1_000 + HALF, 0),
      tb_row("2081", 0, 500),
      tb_row("3010", 0, Decimal("300.25")),
      tb_row("3990", 0, Decimal("200.25")),
    ]
    mapping = map_trial_balances_to_k2(CURRENT, unclosed(rows))
    assert mapping.br["AretsResultatEgetKapital"].previous == 501
    assert mapping.totals.arets_resultat.previous == 501
    assert _sums(mapping) == (1_001, 1_001)
    assert mapping.warnings == [f"{DERIVED.replace('40000', '501')} {CHECK}"]

  def test_derives_an_open_current_year_and_names_it_instead_of_warning(self) -> None:
    mapping = map_trial_balances_to_k2(NEVER_CLOSED, None, current_year_open=True)
    assert mapping.br["AretsResultatEgetKapital"].current == 40_000
    assert mapping.totals.tillgangar.current == 253_000
    assert mapping.totals.eget_kapital_skulder.current == 253_000
    assert mapping.current_year_derived == UnclosedYearDerivation(result=Decimal(40_000), carried_in=Decimal(0))
    assert mapping.warnings == []

    # An earlier year's result still on 2099 is Balanserat resultat, as for a comparison year.
    carried = map_trial_balances_to_k2(unclosed([*_with_balanserat(45_000), _carried_in(15_000)]), None, current_year_open=True)
    assert carried.br["AretsResultatEgetKapital"].current == 40_000
    assert carried.br["BalanseratResultat"].current == 60_000
    assert carried.current_year_derived == UnclosedYearDerivation(result=Decimal(40_000), carried_in=Decimal(15_000))

  def test_reads_a_year_marked_open_as_booked_when_its_books_are_closed(self, closed: K2MappingResult) -> None:
    mapping = map_trial_balances_to_k2(CURRENT, PREVIOUS, current_year_open=True)
    assert _figures(mapping) == _figures(closed)
    assert mapping.current_year_derived is None
    assert mapping.warnings == closed.warnings

  def test_derives_a_prior_year_mapped_on_its_own_when_the_caller_says_it_is_one(self) -> None:
    """The flerårsöversikt maps each earlier year without a comparison year."""
    mapping = map_trial_balances_to_k2(NEVER_CLOSED, None, current_is_prior_year=True)
    assert mapping.br["AretsResultatEgetKapital"].current == 40_000
    assert mapping.totals.eget_kapital.current == 125_000
    assert mapping.totals.tillgangar == amount(253_000)
    assert mapping.totals.eget_kapital_skulder.current == 253_000
