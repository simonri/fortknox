"""compute_annual_depreciation and its component path: ports of src/lib/bokslut/__tests__/depreciation-engine.test.ts (11
cases) and, under src/lib/bokslut/assets/__tests__/, depreciation-fiscal-year-length.test.ts (24),
depreciation-prospective.test.ts (28; its proposals are in test_pg_depreciation_postings.py) and the engine's cases of
opening-depreciation.test.ts (9 with openingDepreciationOf) and k3-components.test.ts (12). Golden parity:
tests/parity/closing/annual_depreciation and component_depreciation."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

import pytest
from api.closing.asset_disposal import AssetDisposalBlockedError, build_asset_disposal_plan
from api.closing.component_depreciation import PlanOpening, compute_component_depreciation
from api.closing.depreciation_engine import (
  AnnualDepreciation,
  PostedDepreciationPeriod,
  compute_annual_depreciation,
  opening_depreciation_of,
  posted_depreciation_history,
  prior_depreciation_total,
)
from api.money import js_math_round, round_ore

type Row = dict[str, Any]

MONEY = ("acquisition_cost", "salvage_value", "opening_accumulated_depreciation")


def asset(**overrides: Any) -> Row:
  row = {
    "id": "asset-1",
    "name": "Test",
    "category": "equipment",
    "acquisition_date": "2025-01-01",
    "acquisition_cost": 60_000,
    "salvage_value": 0,
    "useful_life_months": 60,
    "depreciation_method": "linear",
    "bas_asset_account": "1220",
    "bas_accumulated_account": "1229",
    "bas_expense_account": "7832",
    "disposed_at": None,
    "k3_components": None,
    "opening_accumulated_depreciation": 0,
    "opening_depreciation_date": None,
    **overrides,
  }
  return {**row, **{key: Decimal(str(row[key])) for key in MONEY}}


def span(start: str, end: str) -> Row:
  return {"period_start": start, "period_end": end}


def year(y: int) -> Row:
  return span(f"{y}-01-01", f"{y}-12-31")


def years(first: int, last: int) -> list[Row]:
  return [year(y) for y in range(first, last + 1)]


def posted(period: Mapping[str, Any], amount: Any) -> PostedDepreciationPeriod:
  return PostedDepreciationPeriod(period["period_start"], period["period_end"], Decimal(amount))


def charge(asset_: Row, period: Row, prior: Any = 0) -> tuple[Decimal, bool]:
  result = compute_annual_depreciation(asset_, period, prior)
  return result.amount, result.pro_rated


def amounts(history: Sequence[PostedDepreciationPeriod]) -> list[Decimal]:
  return [row.amount for row in history]


def run_life(asset_: Row, periods: Sequence[Row], edits: Mapping[str, Row] | None = None) -> list[PostedDepreciationPeriod]:
  """Posts every year in order as the year-end does: each year sees the periods posted before it. `edits` change the
  asset from a given year on."""
  history: list[PostedDepreciationPeriod] = []
  for period in periods:
    asset_ = {**asset_, **(edits or {}).get(period["period_start"], {})}
    amount, _ = charge(asset_, period, list(history))
    if amount > 0:
      history.append(posted(period, amount))
  return history


class TestComputeAnnualDepreciation:
  def test_linear_over_a_full_year(self) -> None:
    assert charge(asset(), year(2025)) == (12_000, False)

  def test_only_depreciates_cost_less_salvage(self) -> None:
    assert charge(asset(salvage_value=10_000), year(2025))[0] == 10_000

  def test_is_zero_without_a_depreciable_base(self) -> None:
    assert charge(asset(acquisition_cost=10_000, salvage_value=10_000), year(2025))[0] == 0

  def test_pro_rates_the_first_year_of_a_mid_period_acquisition(self) -> None:
    # 184 of 365 days.
    assert charge(asset(acquisition_date="2025-07-01"), year(2025)) == (6_049, True)

  def test_pro_rates_the_final_year_when_the_life_ends_mid_period(self) -> None:
    # The life ends 2026-07-01: 181 of 365 days.
    assert charge(asset(acquisition_date="2021-07-01"), year(2026)) == (5_951, True)

  def test_is_zero_for_an_asset_disposed_before_the_period(self) -> None:
    assert charge(asset(disposed_at="2024-06-30"), year(2025))[0] == 0

  def test_pro_rates_an_asset_disposed_mid_period(self) -> None:
    assert charge(asset(disposed_at="2025-06-30"), year(2025)) == (5_951, True)

  def test_is_zero_for_an_asset_fully_depreciated_before_the_period(self) -> None:
    assert charge(asset(acquisition_date="2018-01-01"), year(2025))[0] == 0

  def test_the_five_year_schablon_for_inventarier(self) -> None:
    assert charge(asset(acquisition_cost=100_000), year(2025))[0] == 20_000

  def test_a_three_year_computer(self) -> None:
    assert charge(asset(category="computer", acquisition_cost=30_000, useful_life_months=36), year(2025))[0] == 10_000

  def test_an_end_of_month_acquisition_does_not_overflow_the_end_of_the_life(self) -> None:
    # Acquired 31 January for 12 months: 1-30 January remain, 30 days of 12 000 a year (34 days would give 1 118).
    late = asset(acquisition_date="2025-01-31", acquisition_cost=12_000, useful_life_months=12)
    assert charge(late, year(2026))[0] == 986


# 12 000 kr over 60 months: 2 400 kr per 12 months, 200 kr per month.
def inventarie(**overrides: Any) -> Row:
  return asset(**{"acquisition_cost": 12_000, **overrides})


# Two K3 components, each 1 200 kr per 12 months.
def byggnad(**overrides: Any) -> Row:
  components = [{"name": "Stomme", "cost": 120_000, "useful_life_months": 1_200}, {"name": "Tak", "cost": 36_000, "useful_life_months": 360}]
  return asset(**{"category": "building", "acquisition_cost": 156_000, "useful_life_months": 1_200, "k3_components": components, **overrides})


def per_component(asset_: Row, period: Row) -> tuple[list[tuple[str, Decimal]], Decimal, bool]:
  result = compute_component_depreciation(asset_, period)
  return [(line.name, line.amount) for line in result.per_component], result.amount, result.pro_rated


LONG_15_MONTHS = span("2025-06-01", "2026-08-31")
LONG_18_MONTHS = span("2025-01-01", "2026-06-30")
SHORT_6_MONTHS = span("2025-07-01", "2025-12-31")


class TestTwelveMonthYearsAreUnchanged:
  @pytest.mark.parametrize(
    ("period", "overrides", "expected"),
    [
      pytest.param(year(2025), {}, (2_400, False), id="calendar year, held all year"),
      pytest.param(year(2025), {"acquisition_date": "2025-07-01"}, (1_210, True), id="calendar year, acquired 1 July"),
      pytest.param(span("2025-09-01", "2026-08-31"), {"acquisition_date": "2026-03-01"}, (1_210, True), id="brutet year, acquired 1 March"),
      pytest.param(year(2024), {"acquisition_date": "2024-10-01"}, (603, True), id="leap calendar year, acquired 1 October"),
      pytest.param(span("2023-05-01", "2024-04-30"), {"acquisition_date": "2023-05-01"}, (2_400, False), id="brutet year across a leap day"),
      pytest.param(year(2025), {"acquisition_date": "2020-07-01"}, (1_190, True), id="life ends 30 June"),
      pytest.param(year(2025), {"acquisition_date": "2024-01-01", "disposed_at": "2025-03-31"}, (592, True), id="disposed 31 March"),
    ],
  )
  def test_linear(self, period: Row, overrides: Row, expected: tuple[int, bool]) -> None:
    assert charge(inventarie(**overrides), period) == expected

  def test_an_opening_balance(self) -> None:
    opened = inventarie(acquisition_date="2023-01-01", opening_accumulated_depreciation=4_800, opening_depreciation_date="2024-12-31")
    assert charge(opened, year(2025)) == (2_400, False)

  def test_k3_components_each_rounded(self) -> None:
    assert per_component(byggnad(acquisition_date="2025-04-01"), year(2025)) == ([("Stomme", 904), ("Tak", 904)], 1_808, True)


class TestAFirstYearOfFifteenMonths:
  def test_an_asset_held_all_year_gets_fifteen_months(self) -> None:
    assert charge(inventarie(acquisition_date="2025-06-01"), LONG_15_MONTHS) == (3_000, False)

  def test_a_mid_year_acquisition_gets_its_months_of_use(self) -> None:
    assert charge(inventarie(acquisition_date="2025-09-01"), LONG_15_MONTHS) == (2_396, True)

  def test_an_acquisition_three_months_before_the_year_end_gets_about_three_months(self) -> None:
    assert charge(inventarie(acquisition_date="2026-06-01"), LONG_15_MONTHS) == (604, True)

  def test_a_first_year_from_the_registration_date_counts_its_part_month(self) -> None:
    # 15 months and 14 of 30 days.
    assert charge(inventarie(acquisition_date="2025-03-17"), span("2025-03-17", "2026-06-30")) == (3_093, False)

  def test_an_opening_balance_runs_fifteen_months(self) -> None:
    opened = inventarie(acquisition_date="2023-06-01", opening_accumulated_depreciation=4_800, opening_depreciation_date="2025-05-31")
    assert charge(opened, LONG_15_MONTHS) == (3_000, False)

  def test_k3_components_get_fifteen_months_each(self) -> None:
    assert per_component(byggnad(acquisition_date="2025-06-01"), LONG_15_MONTHS) == ([("Stomme", 1_500), ("Tak", 1_500)], 3_000, False)

  def test_a_disposal_inside_the_year_gets_its_months_of_use(self) -> None:
    assert charge(inventarie(acquisition_date="2025-06-01", disposed_at="2026-02-28"), LONG_15_MONTHS) == (1_792, True)


class TestALifeEndLandsOnCost:
  def test_a_life_that_ends_inside_an_eighteen_month_year(self) -> None:
    assert charge(asset(acquisition_cost=100_000, useful_life_months=12), LONG_18_MONTHS) == (100_000, True)

  def test_a_life_that_ends_in_the_year_after_it(self) -> None:
    machine = asset(acquisition_cost=100_000, useful_life_months=24)
    first = charge(machine, LONG_18_MONTHS)
    following = charge(machine, span("2026-07-01", "2027-06-30"), [posted(LONG_18_MONTHS, first[0])])
    assert (first, following) == ((75_000, False), (25_000, True))

  def test_a_mid_year_acquisition_in_a_fifteen_month_year(self) -> None:
    periods = [LONG_15_MONTHS, *(span(f"{y}-09-01", f"{y + 1}-08-31") for y in range(2026, 2030))]
    history = run_life(inventarie(acquisition_date="2025-09-01"), periods)
    assert amounts(history) == [2_396, 2_400, 2_400, 2_400, 2_404]

  def test_a_bare_total_is_capped_but_not_trued_up(self) -> None:
    last = span("2029-09-01", "2030-08-31")
    assert charge(inventarie(acquisition_date="2025-09-01"), last, 9_596)[0] == 2_400


class TestAYearOfSixMonths:
  def test_an_asset_held_all_year_gets_six_months(self) -> None:
    assert charge(inventarie(acquisition_date="2025-07-01"), SHORT_6_MONTHS) == (1_200, False)

  def test_an_acquisition_halfway_through_gets_three_months(self) -> None:
    assert charge(inventarie(acquisition_date="2025-10-01"), SHORT_6_MONTHS) == (600, True)

  def test_an_opening_balance_runs_six_months(self) -> None:
    opened = inventarie(acquisition_date="2023-07-01", opening_accumulated_depreciation=4_800, opening_depreciation_date="2025-06-30")
    assert charge(opened, SHORT_6_MONTHS) == (1_200, False)

  def test_k3_components_get_six_months_each(self) -> None:
    assert per_component(byggnad(acquisition_date="2025-07-01"), SHORT_6_MONTHS) == ([("Stomme", 600), ("Tak", 600)], 1_200, False)


def maskin(**overrides: Any) -> Row:
  """100 000 kr over ten years from 2020."""
  return asset(**{"category": "machinery", "acquisition_date": "2020-01-01", "acquisition_cost": 100_000, "useful_life_months": 120, **overrides})


class TestAChangedUsefulLifeIsAppliedProspectively:
  """K3 10.9, K2 10.26: what is left is spread over the remaining life from the start of the year of the change."""

  def test_ten_years_changed_to_twenty_after_three_totals_the_cost(self) -> None:
    history = run_life(maskin(), years(2020, 2045), {"2023-01-01": {"useful_life_months": 240}})
    assert amounts(history)[:4] == [10_000, 10_000, 10_000, 4_118]
    assert (history[-1].period_start, len(history), sum(amounts(history))) == ("2039-01-01", 20, 100_000)
    assert all(abs(amount - Decimal(70_000) / 17) < 2 for amount in amounts(history)[3:])

  def test_a_shortened_life_spreads_what_is_left_over_the_shorter_remaining_life(self) -> None:
    history = run_life(maskin(), years(2020, 2030), {"2023-01-01": {"useful_life_months": 60}})
    assert amounts(history) == [10_000, 10_000, 10_000, 35_000, 35_000]

  def test_a_life_shortened_to_end_before_the_year_leaves_the_rest_to_that_year(self) -> None:
    history = run_life(maskin(), years(2020, 2030), {"2023-01-01": {"useful_life_months": 24}})
    assert amounts(history) == [10_000, 10_000, 10_000, 70_000]

  def test_a_change_in_a_brutet_year_runs_from_that_years_start(self) -> None:
    periods = [span(f"{y}-07-01", f"{y + 1}-06-30") for y in range(2022, 2032)]
    van = maskin(acquisition_date="2022-07-01", acquisition_cost=60_000, useful_life_months=60)
    history = run_life(van, periods, {"2024-07-01": {"useful_life_months": 96}})
    assert amounts(history)[:3] == [12_000, 12_000, 6_000]
    assert (history[-1].period_end, sum(amounts(history))) == ("2030-06-30", 60_000)


class TestAChangedSalvageValueIsAppliedProspectively:
  def test_a_raised_salvage_value_stops_the_asset_there(self) -> None:
    history = run_life(maskin(), years(2020, 2032), {"2023-01-01": {"salvage_value": Decimal(20_000)}})
    assert (history[3].amount, sum(amounts(history)), history[-1].period_start) == (7_143, 80_000, "2029-01-01")

  def test_a_lowered_salvage_value_spreads_the_extra_over_the_remaining_life(self) -> None:
    history = run_life(maskin(salvage_value=10_000), years(2020, 2032), {"2022-01-01": {"salvage_value": Decimal(0)}})
    assert (amounts(history)[:3], sum(amounts(history))) == ([9_000, 9_000, 10_250], 100_000)

  def test_a_salvage_value_above_the_book_value_books_nothing_more(self) -> None:
    history = run_life(maskin(), years(2020, 2032), {"2023-01-01": {"salvage_value": Decimal(80_000)}})
    assert amounts(history) == [10_000, 10_000, 10_000]


FEBRUARY = {"acquisition_date": "2026-02-10", "acquisition_cost": 10_000, "useful_life_months": 36}


class TestTheFinalPeriodTakesWhatIsLeft:
  def test_whole_krona_rounding_strands_nothing(self) -> None:
    assert amounts(run_life(maskin(**FEBRUARY), years(2026, 2030))) == [2_968, 3_333, 3_333, 366]

  def test_nor_does_it_ever_book_more_than_the_cost(self) -> None:
    short = maskin(acquisition_date="2024-06-15", acquisition_cost=1_000, useful_life_months=7)
    assert sum(amounts(run_life(short, years(2024, 2026)))) == 1_000

  def test_a_cost_in_ore_lands_ore_exact(self) -> None:
    odd = maskin(acquisition_date="2023-03-01", acquisition_cost="12345.67", useful_life_months=60)
    assert sum(amounts(run_life(odd, years(2023, 2029)))) == Decimal("12345.67")


@pytest.mark.parametrize(
  ("acquired", "cost", "life", "salvage"),
  [
    pytest.param("2020-01-01", 100_000, 120, 0, id="calendar years from 1 January"),
    pytest.param("2021-07-01", 36_000, 36, 0, id="mid-year acquisition"),
    pytest.param("2022-02-10", 54_321, 50, 0, id="odd date and cost"),
    pytest.param("2021-04-01", 80_000, 48, 8_000, id="salvage value"),
  ],
)
def test_unchanged_estimates_give_the_plain_plan_in_every_year_but_the_last(acquired: str, cost: int, life: int, salvage: int) -> None:
  machine = maskin(acquisition_date=acquired, acquisition_cost=cost, useful_life_months=life, salvage_value=salvage)
  history = run_life(machine, years(2020, 2035))
  plain = [posted(period, charge(machine, period)[0]) for period in years(2020, 2035)]
  plain = [row for row in plain if row.amount > 0]
  assert [row.period_start for row in history] == [row.period_start for row in plain]
  assert history[:-1] == plain[:-1]
  assert sum(amounts(history)) == cost - salvage


class TestHistoryTheRegisterDoesNotHold:
  def test_an_asset_older_than_the_first_posted_year_is_not_replanned(self) -> None:
    history = [posted(year(2023), 10_000), posted(year(2024), 10_000)]
    assert charge(maskin(useful_life_months=240), year(2025), history)[0] == 5_000
    # Nor is the final year trued up to "what is left".
    assert charge(maskin(), year(2029), history + [posted(y, 10_000) for y in years(2025, 2028)])[0] == 10_000

  def test_a_skipped_year_is_not_replanned_either(self) -> None:
    history = [posted(year(2020), 10_000), posted(year(2022), 10_000)]
    assert charge(maskin(useful_life_months=60), year(2023), history)[0] == 20_000

  def test_a_bare_total_keeps_the_plain_plan_capped_at_what_is_left(self) -> None:
    assert charge(maskin(useful_life_months=240), year(2023), 30_000)[0] == 5_000
    assert charge(maskin(), year(2029), 95_000)[0] == 5_000


class TestAnOpeningBalanceOverTheYears:
  OPENED = {"acquisition_date": "2022-01-01", "useful_life_months": 60, "opening_accumulated_depreciation": 40_000, "opening_depreciation_date": "2023-12-31"}

  def test_an_unchanged_plan(self) -> None:
    assert amounts(run_life(maskin(**self.OPENED), years(2024, 2028))) == [20_000, 20_000, 20_000]

  def test_a_life_extended_after_posting_spreads_what_is_left(self) -> None:
    history = run_life(maskin(**self.OPENED), years(2024, 2031), {"2025-01-01": {"useful_life_months": 96}})
    assert amounts(history) == [20_000, 8_000, 8_000, 8_000, 8_000, 8_000]


def dated(first: int, last: int) -> list[Row]:
  return [{"id": f"p-{y}", **year(y)} for y in range(first, last + 1)]


def schedule(y: int, amount: int) -> Row:
  return {"id": f"s-{y}", "fiscal_period_id": f"p-{y}", "planned_depreciation": Decimal(amount), "journal_entry_id": f"je-{y}"}


class TestTheDisposalChargesWhatTheProposalBooked:
  PERIODS = dated(2026, 2029)

  def scrap(self, asset_: Row, y: int, periods: list[Row], schedules: list[Row]) -> tuple[Decimal, Decimal, Decimal]:
    plan = build_asset_disposal_plan(
      asset=asset_,
      proceeds_account="1930",
      input_={"disposal_type": "scrap", "disposed_at": f"{y}-12-31", "disposed_proceeds": Decimal(0), "fiscal_period_id": f"p-{y}"},
      fiscal_period=year(y) | {"id": f"p-{y}"},
      periods=periods,
      schedules=schedules,
    )
    return plan["current_depreciation"], plan["accumulated_depreciation"], plan["gain_or_loss"]

  def schedules(self, final: int) -> list[Row]:
    return [schedule(2026, 2_968), schedule(2027, 3_333), schedule(2028, 3_333), schedule(2029, final)]

  def test_a_trued_up_final_year_is_no_mismatch(self) -> None:
    assert self.scrap(maskin(**FEBRUARY), 2029, self.PERIODS, self.schedules(366)) == (0, 10_000, 0)

  def test_a_final_year_posted_at_the_old_charge_is_accepted(self) -> None:
    # The stranded krona is the scrapping loss.
    assert self.scrap(maskin(**FEBRUARY), 2029, self.PERIODS, self.schedules(365)) == (0, 9_999, -1)

  def test_a_posted_year_that_matches_neither_charge_is_refused(self) -> None:
    with pytest.raises(AssetDisposalBlockedError):
      self.scrap(maskin(**FEBRUARY), 2029, self.PERIODS, self.schedules(3_333))

  def test_without_the_period_dates_it_falls_back_to_the_bare_total(self) -> None:
    undated = [{"id": period["id"], "period_start": period["period_start"]} for period in self.PERIODS]
    with pytest.raises(AssetDisposalBlockedError):
      self.scrap(maskin(**FEBRUARY), 2029, undated, self.schedules(366))

  def test_after_a_changed_life_it_charges_the_replanned_amount(self) -> None:
    schedules = [schedule(y, 10_000) for y in (2020, 2021, 2022)]
    assert self.scrap(maskin(useful_life_months=240), 2023, dated(2020, 2023), schedules)[:2] == (4_118, 34_118)


class TestThePostedHistory:
  def test_maps_posted_rows_to_their_periods_and_skips_unposted_ones(self) -> None:
    rows = [schedule(2023, 10_000), {**schedule(2024, 5_000), "journal_entry_id": None}]
    assert posted_depreciation_history(rows, dated(2023, 2024)) == [posted(year(2023), 10_000)]

  def test_is_none_when_a_posted_rows_period_is_unknown(self) -> None:
    assert posted_depreciation_history([schedule(2023, 1)], []) is None

  def test_the_total_counts_only_periods_that_end_before_the_period(self) -> None:
    history = [posted(year(2023), 10_000), posted(year(2025), 7_000)]
    assert prior_depreciation_total(history, "2024-01-01") == 10_000
    assert prior_depreciation_total(Decimal("12345.678"), "2024-01-01") == Decimal("12345.68")


# 100 000 kr over five years from 2022, 60 000 written off in the previous system per 2024-12-31: exactly the plan.
def migrated(**overrides: Any) -> Row:
  opening = {"opening_accumulated_depreciation": 60_000, "opening_depreciation_date": "2024-12-31"}
  return asset(**{"acquisition_date": "2022-01-01", "acquisition_cost": 100_000, **opening, **overrides})


class TestOpeningDepreciationOf:
  def test_is_none_without_an_amount_or_without_a_date(self) -> None:
    assert opening_depreciation_of(asset()) is None
    assert opening_depreciation_of(asset(opening_accumulated_depreciation=500)) is None

  def test_reads_the_stored_pair(self) -> None:
    opened = migrated(opening_accumulated_depreciation="60000.50")
    assert opening_depreciation_of(opened) == PlanOpening(Decimal("60000.5"), "2024-12-31")


class TestAnOpeningBalance:
  def test_reproduces_the_original_plan_when_the_previous_system_followed_it(self) -> None:
    unopened = migrated(opening_accumulated_depreciation=0, opening_depreciation_date=None)
    # What lies before the opening date is in the opening amount.
    assert charge(migrated(), year(2024))[0] == 0
    assert charge(migrated(), year(2025))[0] == charge(unopened, year(2025))[0] == 20_000
    assert charge(migrated(), year(2026), 20_000)[0] == 20_000
    assert charge(migrated(), year(2027), 40_000)[0] == 0

  def test_continues_from_the_actual_book_value_when_it_did_not(self) -> None:
    slower = migrated(opening_accumulated_depreciation=50_000)
    assert charge(slower, year(2025))[0] == 25_000
    assert charge(slower, year(2026), 25_000)[0] == 25_000

  def test_the_opening_and_every_charge_sum_to_the_cost(self) -> None:
    odd = asset(
      acquisition_date="2023-01-01",
      acquisition_cost="10000.55",
      useful_life_months=36,
      opening_accumulated_depreciation="3333.33",
      opening_depreciation_date="2023-12-31",
    )
    first, _ = charge(odd, year(2024))
    second, _ = charge(odd, year(2025), first)
    assert (first, second) == (3_334, Decimal("3333.22"))
    assert round_ore(Decimal("3333.33") + first + second) == Decimal("10000.55")
    assert charge(odd, year(2026), first + second)[0] == 0

  def test_pro_rates_the_period_that_holds_a_mid_year_opening_date(self) -> None:
    opened = asset(acquisition_date="2024-01-01", opening_accumulated_depreciation=6_000, opening_depreciation_date="2024-06-30")
    # 12 000 a year, 184 of 366 days.
    assert charge(opened, year(2024)) == (js_math_round(12_000 * 184 / 366), True) == (6_033, True)

  def test_stops_at_the_salvage_value(self) -> None:
    opened = asset(acquisition_date="2024-01-01", salvage_value=10_000, opening_accumulated_depreciation=20_000, opening_depreciation_date="2025-12-31")
    assert charge(opened, year(2026))[0] == 10_000
    assert charge(opened, year(2028), 20_000)[0] == 10_000

  def test_is_zero_when_fully_depreciated_or_past_the_life(self) -> None:
    assert charge(migrated(opening_accumulated_depreciation=100_000), year(2025))[0] == 0
    assert charge(migrated(acquisition_date="2015-01-01", opening_accumulated_depreciation=90_000), year(2025))[0] == 0

  def test_is_capped_at_what_is_left_after_what_is_booked_here(self) -> None:
    assert charge(migrated(), year(2025), 39_990)[0] == 10
    assert charge(migrated(), year(2025), 40_000)[0] == 0


BUILDING = [
  {"name": "Tak", "cost": 300_000, "useful_life_months": 240},
  {"name": "Fasad", "cost": 500_000, "useful_life_months": 480},
  {"name": "Installationer", "cost": 200_000, "useful_life_months": 120},
]


def with_components(*components: Row, **overrides: Any) -> Row:
  return asset(**{"category": "building", "acquisition_cost": 1_000_000, "useful_life_months": 240, "k3_components": list(components), **overrides})


class TestComputeComponentDepreciation:
  def test_sums_each_components_own_plan(self) -> None:
    lines, total, pro_rated = per_component(with_components(*BUILDING), year(2025))
    assert lines == [("Tak", 15_000), ("Fasad", 12_500), ("Installationer", 20_000)]
    assert (total, pro_rated) == (47_500, False)

  def test_a_half_year(self) -> None:
    lines, total, pro_rated = per_component(with_components(*BUILDING, acquisition_date="2025-07-01"), year(2025))
    # 184 of 365 days.
    assert (lines[0], total, pro_rated) == (("Tak", 7_562), 23_945, True)

  def test_a_mid_year_disposal(self) -> None:
    _, total, pro_rated = per_component(with_components(*BUILDING, disposed_at="2025-06-30"), year(2025))
    assert (total, pro_rated) == (23_555, True)

  def test_a_components_salvage_value(self) -> None:
    component = {"name": "A", "cost": 100_000, "useful_life_months": 60, "salvage_value": 20_000}
    assert per_component(with_components(component), year(2025))[1] == 16_000

  def test_no_components_charge_nothing(self) -> None:
    assert per_component(with_components(), year(2025))[:2] == ([], 0)

  def test_a_component_past_its_life_is_charged_nothing(self) -> None:
    short, long = {"name": "Kort", "cost": 30_000, "useful_life_months": 12}, {"name": "Lång", "cost": 70_000, "useful_life_months": 240}
    lines, total, _ = per_component(with_components(short, long, acquisition_date="2023-01-01"), year(2025))
    assert (lines, total) == ([("Kort", 0), ("Lång", 3_500)], 3_500)

  def test_a_component_without_cost_or_life_is_charged_nothing(self) -> None:
    broken, sound = {"name": "Trasig", "cost": 0, "useful_life_months": 0}, {"name": "Ok", "cost": 100_000, "useful_life_months": 60}
    assert per_component(with_components(broken, sound), year(2025))[0] == [("Trasig", 0), ("Ok", 20_000)]

  def test_a_nameless_component_gets_a_label(self) -> None:
    assert per_component(with_components({"name": "", "cost": 100_000, "useful_life_months": 60}), year(2025))[0][0][0] == "Komponent 1"


class TestWhichPathAnAssetTakes:
  def test_components_win_over_the_assets_own_life(self) -> None:
    assert charge(with_components(*BUILDING, useful_life_months=60), year(2025)) == (47_500, False)

  def test_an_asset_without_components_is_linear(self) -> None:
    assert charge(asset(), year(2025)) == (12_000, False)

  def test_an_empty_component_list_is_no_components(self) -> None:
    assert charge(asset(k3_components=[]), year(2025))[0] == 12_000

  def test_a_disposal_before_the_period_leaves_nothing_even_with_components(self) -> None:
    assert compute_annual_depreciation(with_components(*BUILDING, disposed_at="2024-12-31"), year(2025)) == AnnualDepreciation(Decimal(0), False)
