"""src/lib/bokslut/arsredovisning/__tests__/in-year-opening.test.ts: opening amounts dated inside the year being reported."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Literal, cast

import pytest
from api.accounts.bas_data.accumulated_contra_accounts import is_accumulated_contra_account
from api.annual_report.anlaggningstillgangar_note import AnlaggningAsset
from api.annual_report.asset_note_figures import AssetDepreciationFigures, PeriodLike, TransitionSplitOpening, compute_asset_note_figures, note_asset
from api.annual_report.in_year_opening import InYearOpeningOutcome, in_year_opening_warnings, move_in_year_openings, opening_dated_in_year
from api.annual_report.ixbrl.k2_mapper import k2_br_post_for_account
from api.annual_report.k2_fixed_asset_note import FixedAssetPostTieOut, build_k2_fixed_asset_tables, fixed_asset_opening_carrying, fixed_asset_post_tie_out
from api.annual_report.k3_presentation import k3_br_post_for_account
from api.annual_report.trial_balance import net
from api.annual_report.types import FixedAssetNoteTable

type Row = dict[str, Any]

FY2024, FY2025, FY2026 = PERIODS = [PeriodLike(f"fy{year}", f"{year}-01-01", f"{year}-12-31") for year in (2024, 2025, 2026)]
INV = "InventarierVerktygInstallationer"
MASKINER = "MaskinerAndraTekniskaAnlaggningar"
BYGG = "ByggnaderMark"
NBSP = chr(0x00A0)
MONEY = ("acquisition_cost", "salvage_value", "opening_accumulated_depreciation")


def post_of(account: str) -> str | None:
  return k2_br_post_for_account(account, "aktiebolag")


def asset(**overrides: Any) -> Row:
  """60 000 kr over 60 months from 2023-01-01, 30 000 stated as depreciated per 2025-06-30 (the issue's example)."""
  row = {
    "id": "a1",
    "name": "Maskin",
    "category": "equipment",
    "acquisition_date": "2023-01-01",
    "acquisition_cost": 60_000,
    "salvage_value": 0,
    "useful_life_months": 60,
    "depreciation_method": "linear",
    "bas_asset_account": "1220",
    "bas_accumulated_account": "1229",
    "disposed_at": None,
    "k3_components": None,
    "opening_accumulated_depreciation": 30_000,
    "opening_depreciation_date": "2025-06-30",
    **overrides,
  }
  return {**row, **{key: Decimal(row[key]) for key in MONEY}}


def computer(**overrides: Any) -> Row:
  return asset(**{"id": "c1", "category": "computer", "bas_asset_account": "1224", "acquisition_cost": 36_000, "useful_life_months": 36, **overrides})


def book(account: str, opening: Any, debit: Any = 0, credit: Any = 0, name: str | None = None) -> Row:
  """A trial balance row: the year opens with `opening` (net debit), `debit` and `credit` move it."""
  start, up, down = Decimal(opening), Decimal(debit), Decimal(credit)
  end, zero = start + up - down, Decimal(0)
  return {
    "account_number": account,
    "account_name": name or account,
    "opening_debit": max(start, zero),
    "opening_credit": max(-start, zero),
    "period_debit": up,
    "period_credit": down,
    "closing_debit": max(end, zero),
    "closing_credit": max(-end, zero),
  }


# The issue's books: 1229 opens 2025 at 24 000, the previous system books 6 000 to June, Accounted 6 049 for the rest.
ISSUE_BOOKS = [book("1220", 60_000), book("1229", -24_000, 0, 12_049)]


def figures(ib_ack: Any, arets_avskrivning: Any, avgaende_ack: Any = 0) -> AssetDepreciationFigures:
  return AssetDepreciationFigures(Decimal(ib_ack), Decimal(arets_avskrivning), Decimal(avgaende_ack))


def plan(assets: Sequence[Row], period: PeriodLike = FY2025) -> dict[str, AssetDepreciationFigures]:
  return compute_asset_note_figures(assets=assets, posted_schedules=[], fiscal_periods=PERIODS, current_period_id=period.id)


def arets(*assets: Row) -> Decimal:
  return sum((f.arets_avskrivning for f in plan(assets).values()), Decimal(0))


@dataclass
class Note:
  before: dict[str, AssetDepreciationFigures]
  after: dict[str, AssetDepreciationFigures]
  outcomes: list[InYearOpeningOutcome]
  tables: list[FixedAssetNoteTable]
  tie: FixedAssetPostTieOut

  def amount(self, post: str, key: str) -> Any:
    table = next(table for table in self.tables if table["post"] == post)
    return next((row["amount"] for block in table["blocks"] for row in block["rows"] if row["key"] == key), 0)

  def assert_outcome(self, **expected: Any) -> None:
    outcome = self.outcomes[0]
    assert {key: getattr(outcome, key) for key in expected} == expected

  def assert_ties(self) -> None:
    assert (self.tie.errors, self.tie.closing_warnings, self.tie.opening_warnings) == ([], [], [])


def run(assets: Sequence[Row], rows: Sequence[Row], period: PeriodLike = FY2025) -> Note:
  """The note as build_data makes it: the figures, the move, the K2 table and its tie to the books per post."""
  books = cast(Any, rows)
  before = plan(assets, period)
  after, outcomes = move_in_year_openings(assets=assets, figures=before, period=period, post_of_account=post_of, rows=books)
  tables = build_k2_fixed_asset_tables(
    assets=[cast(AnlaggningAsset, {**a, "figures": after.get(a["id"], figures(0, 0))}) for a in assets],
    period_start=period.period_start,
    period_end=period.period_end,
    stated={},
    post_of_account=post_of,
    label_of_post=lambda post: post,
    post_order=[BYGG, MASKINER, INV],
  )

  def on_books(post: str, at: Literal["opening", "closing"]) -> Decimal:
    return sum((net(row, at) for row in books if post_of(row["account_number"]) == post), Decimal(0))

  tie = fixed_asset_post_tie_out(tables, set(), booked_opening=lambda post: on_books(post, "opening"), booked_closing=lambda post: on_books(post, "closing"))
  return Note(before, after, outcomes, tables, tie)


class TestIsAccumulatedContraAccount:
  @pytest.mark.parametrize("account", ["1019", "1118", "1119", "1129", "1229", "1248", "1249", "1298", "1299", "12291"])
  def test_reads_10x8_10x9_to_12x8_12x9_as_accumulated(self, account: str) -> None:
    assert is_accumulated_contra_account(account)

  @pytest.mark.parametrize("account", ["1088", "1188", "1288", "1220", "1226", "1130", "1319", "1369", "2099"])
  def test_never_reads_forskott_or_another_account_as_accumulated(self, account: str) -> None:
    assert not is_accumulated_contra_account(account)


class TestK3BrPostForAccount:
  def test_puts_balanserade_utgifter_on_k3s_own_post_and_everything_else_on_the_k2_post(self) -> None:
    assert k3_br_post_for_account("1019", "aktiebolag") == "BalanseradeUtgifterUtvecklingsarbetenLiknandeArbeten"
    assert k3_br_post_for_account("1039", "aktiebolag") == "KoncessionerPatentLicenserVarumarkenLiknandeRattigheter"
    assert k3_br_post_for_account("1229", "aktiebolag") == INV


class TestOpeningDatedInYear:
  @pytest.mark.parametrize("stated_day", ["2025-06-30", "2025-01-01", "2025-12-31"])
  def test_is_the_opening_amount_of_an_asset_on_the_books_at_the_start_whose_stated_day_is_inside_the_year(self, stated_day: str) -> None:
    assert opening_dated_in_year(asset(opening_depreciation_date=stated_day), FY2025) == 30_000

  @pytest.mark.parametrize(
    ("overrides", "period"),
    [
      ({"opening_depreciation_date": "2024-12-31"}, FY2025),
      ({}, FY2024),
      ({"acquisition_date": "2025-01-01"}, FY2025),
      ({"disposed_at": "2024-12-31"}, FY2025),
      ({"opening_accumulated_depreciation": 0, "opening_depreciation_date": None}, FY2025),
    ],
  )
  def test_is_0_for_a_stated_day_outside_the_year_an_asset_bought_in_it_and_one_disposed_before_it(self, overrides: Row, period: PeriodLike) -> None:
    assert opening_dated_in_year(asset(**overrides), period) == 0


ISSUE_OUTCOME = InYearOpeningOutcome(
  post=INV,
  in_year=Decimal(30_000),
  register_at_start=Decimal(30_000),
  books_at_start=Decimal(24_000),
  cost_at_start=Decimal(60_000),
  books_cost_at_start=Decimal(60_000),
  moved=Decimal(6_000),
  estimated_across=[],
  reason="moved",
)


def outcome(*, estimated_across: Sequence[str] = (), reason: Any = "moved", **amounts: int) -> InYearOpeningOutcome:
  changed: Mapping[str, Any] = {key: Decimal(value) for key, value in amounts.items()}
  return replace(ISSUE_OUTCOME, estimated_across=list(estimated_across), reason=reason, **changed)


class TestMoveInYearOpenings:
  def test_opens_the_issue_example_at_the_books_and_books_12_049_for_the_year(self) -> None:
    note = run([asset()], ISSUE_BOOKS)
    # What the note said before: the whole 30 000 as ingående.
    assert note.before["a1"] == figures(30_000, 6_049)
    assert note.after["a1"] == figures(24_000, 12_049)
    assert note.outcomes == [ISSUE_OUTCOME]
    assert [note.amount(INV, f"depreciation.{row}") for row in ("opening", "arets", "closing")] == [24_000, 12_049, 36_049]
    note.assert_ties()

  def test_moves_the_whole_year_for_a_stated_day_on_the_years_last_day_and_leaves_the_next_year_alone(self) -> None:
    year_end = asset(opening_accumulated_depreciation=36_000, opening_depreciation_date="2025-12-31")
    note = run([year_end], [book("1220", 60_000), book("1229", -24_000, 0, 12_000)])
    assert note.before["a1"] == figures(36_000, 0)
    assert note.after["a1"] == figures(24_000, 12_000)
    assert note.tie.opening_warnings == []
    # 2026 opens with the 36 000 the books closed 2025 with: nothing is inside that year.
    following = run([year_end], [book("1220", 60_000), book("1229", -36_000, 0, 12_000)], FY2026)
    assert following.outcomes == []
    assert following.after["a1"] == figures(36_000, 12_000)

  def test_moves_nothing_for_a_stated_day_on_the_years_first_day_when_the_books_held_the_amount_at_the_start(self) -> None:
    first_day = asset(opening_accumulated_depreciation=24_000, opening_depreciation_date="2025-01-01")
    # Accounted books the plan from 2 January.
    booked = arets(first_day)
    note = run([first_day], [book("1220", 60_000), book("1229", -24_000, 0, booked)])
    assert note.outcomes == [outcome(in_year=24_000, register_at_start=24_000, moved=0)]
    assert note.after["a1"] == figures(24_000, booked)
    note.assert_ties()

  def test_leaves_an_opening_stated_before_the_year_as_it_is(self) -> None:
    before_year = asset(opening_accumulated_depreciation=24_000, opening_depreciation_date="2024-12-31")
    note = run([before_year], [book("1220", 60_000), book("1229", -24_000, 0, 12_000)])
    assert note.outcomes == []
    assert note.after["a1"] == figures(24_000, 12_000)

  def test_leaves_an_asset_bought_in_the_year_alone(self) -> None:
    # What it carried in is already on the year's rows.
    bought = asset(acquisition_date="2025-03-01", opening_accumulated_depreciation=5_000)
    note = run([bought], [book("1220", 0, 60_000), book("1229", 0, 0, 12_000)])
    assert note.outcomes == []
    assert note.after["a1"] == note.before["a1"]

  def test_reads_the_post_not_the_register_account(self) -> None:
    # The books keep the vehicles on 1248/1249, the register says 1229.
    vehicle = {"category": "vehicle", "bas_asset_account": "1226", "opening_depreciation_date": "2025-12-31"}
    v1 = asset(id="v1", acquisition_date="2023-07-01", acquisition_cost=215_700, opening_accumulated_depreciation=107_850, **vehicle)
    v2 = asset(id="v2", acquisition_date="2024-07-01", acquisition_cost=180_000, opening_accumulated_depreciation=54_000, **vehicle)
    name = "Ackumulerade avskrivningar på bilar"
    note = run([v1, v2], [book("1240", 395_700), book("1248", -18_000, 0, 36_000, name), book("1249", -64_710, 0, 43_140, name)])
    note.assert_outcome(register_at_start=161_850, books_at_start=82_710, moved=79_140, estimated_across=[], reason="moved")
    assert note.amount(INV, "depreciation.opening") == 82_710
    assert note.amount(INV, "depreciation.arets") == 79_140
    # Each takes about its own year (43 140 and 36 000), the post exactly.
    assert abs(note.after["v1"].arets_avskrivning - 43_140) < 150
    assert abs(note.after["v2"].arets_avskrivning - 36_000) < 150
    note.assert_ties()

  def test_shares_the_move_between_assets_of_different_kinds_by_what_each_plan_writes_off_before_its_stated_day(self) -> None:
    note = run([asset(), computer()], [book("1220", 96_000), book("1229", -48_000, 0, 6_000 + 6_049 + 6_000 + 6_000)])
    note.assert_outcome(register_at_start=60_000, books_at_start=48_000, moved=12_000, estimated_across=[], reason="moved")
    # Half a year of each plan: 6 000 on the machine and 6 000 on the computer.
    assert (note.after["a1"].ib_ack, note.after["c1"].ib_ack) == (24_000, 24_000)
    note.assert_ties()

  def test_says_when_the_books_do_not_split_as_the_plans_do(self) -> None:
    # The machine's previous system booked once a year, so nothing of 2025 by the stated day; the computer's booked every month.
    # The books cannot say which asset the 6 000 is, and the plans would give 12 000.
    machine, pc = asset(opening_accumulated_depreciation=24_000), computer()
    note = run([machine, pc], [book("1220", 96_000), book("1229", -48_000, 0, 6_000 + arets(machine, pc))])
    note.assert_outcome(moved=6_000, estimated_across=["equipment", "computer"], reason="moved")
    # The post is the books' either way.
    assert note.amount(INV, "depreciation.opening") == 48_000

  def test_shares_by_the_plans_without_an_estimate_when_the_books_are_within_a_krona_of_them(self) -> None:
    # A previous system that booked each month to the öre: 0.60 kr off the plans in all.
    booked = Decimal("11999.40") + arets(asset(), computer())
    note = run([asset(), computer()], [book("1220", 96_000), book("1229", "-48000.60", 0, booked)])
    note.assert_outcome(moved=Decimal("11999.40"), estimated_across=[], reason="moved")

  def test_never_moves_more_than_the_openings_dated_inside_the_year(self) -> None:
    # a2 states nothing; the register plans 36 000 on it before 2025, the books held none of it and caught all of it up in 2025.
    # Only a1's 30 000 can be inside the year.
    a2 = asset(id="a2", acquisition_date="2022-01-01", opening_accumulated_depreciation=0, opening_depreciation_date=None)
    note = run([asset(), a2], [book("1220", 120_000), book("1229", -24_000, 0, 6_000 + 6_049 + 36_000 + 12_000)])
    note.assert_outcome(in_year=30_000, register_at_start=66_000, books_at_start=24_000, moved=30_000, reason="clamped")
    assert note.tie.closing_warnings == []
    assert len(note.tie.opening_warnings) == 1

  def test_moves_nothing_when_the_books_hold_more_than_the_register_at_the_start(self) -> None:
    note = run([asset()], [book("1220", 60_000), book("1229", -40_000, 16_000, 12_049)])
    note.assert_outcome(moved=0, reason="clamped")
    assert note.after["a1"] == note.before["a1"]

  def test_moves_nothing_while_the_year_is_not_booked_to_its_end_and_the_closing_warning_stays(self) -> None:
    note = run([asset()], [book("1220", 60_000), book("1229", -24_000, 0, 6_000)])
    note.assert_outcome(moved=0, reason="closing-not-tied")
    assert note.after["a1"] == note.before["a1"]
    assert len(note.tie.closing_warnings) == 1

  def test_moves_nothing_when_the_rest_of_the_year_is_depreciated_by_hand_at_another_rate(self) -> None:
    # 7 000 by hand from July instead of the plan's 6 049.
    note = run([asset()], [book("1220", 60_000), book("1229", -24_000, 0, 6_000 + 7_000)])
    note.assert_outcome(moved=0, reason="closing-not-tied")
    assert len(note.tie.closing_warnings) == 1

  def test_a_stated_amount_a_few_kronor_off_what_was_booked_moves_nothing_and_within_the_krona_it_moves(self) -> None:
    # The previous system booked 29 998 by the stated day, rounding each month.
    off = run([asset()], [book("1220", 60_000), book("1229", -24_000, 0, 5_998 + 6_049)])
    off.assert_outcome(moved=0, reason="closing-not-tied")
    assert len(off.tie.closing_warnings) == 1
    within = run([asset()], [book("1220", 60_000), book("1229", -24_000, 0, "12048.60")])
    within.assert_outcome(moved=6_000, reason="moved")
    within.assert_ties()

  def test_a_cost_booked_during_the_year_stays_the_opening_warning_and_is_not_turned_into_depreciation(self) -> None:
    # The books got 15 000 of the cost in 2025; the register holds all of it since 2023.
    note = run([asset()], [book("1220", 45_000, 15_000), book("1229", -24_000, 0, 12_049)])
    assert note.after["a1"] == figures(24_000, 12_049)
    assert len(note.tie.opening_warnings) == 1
    assert fixed_asset_opening_carrying(note.tables[0]) - (45_000 - 24_000) == 15_000

  def test_mark_the_register_lacks_keeps_its_warning_while_the_depreciation_rows_open_at_the_books(self) -> None:
    building = asset(
      id="b1",
      category="building",
      bas_asset_account="1110",
      bas_accumulated_account="1119",
      acquisition_date="2020-01-01",
      acquisition_cost=1_200_000,
      useful_life_months=600,
      opening_accumulated_depreciation=132_000,
    )
    note = run([building], [book("1110", 1_200_000), book("1130", 500_000), book("1119", -120_000, 0, 12_000 + 12_099)])
    assert (note.after["b1"].ib_ack, note.after["b1"].arets_avskrivning) == (120_000, 24_099)
    assert len(note.tie.closing_warnings) == 1

  def test_an_asset_with_depreciation_the_register_lacks_keeps_the_post_as_it_was_with_its_warning(self) -> None:
    note = run([asset()], [book("1220", 100_000), book("1229", -34_000, 0, 12_049 + 8_000)])
    note.assert_outcome(moved=0, reason="closing-not-tied")
    assert len(note.tie.closing_warnings) == 1

  def test_an_asset_on_an_account_of_another_post_keeps_the_post_as_it_was_with_its_warning(self) -> None:
    # The register says 1220, the books hold the machine on 1210/1219.
    note = run([asset()], [book("1210", 60_000), book("1219", -24_000, 0, 12_049)])
    note.assert_outcome(post=INV, moved=0, reason="closing-not-tied")
    assert note.after["a1"] == note.before["a1"]
    assert len(note.tie.closing_warnings) == 1

  def test_a_disposal_the_register_lacks_moves_nothing_when_it_outweighs_the_in_year_part(self) -> None:
    # A machine of 50 000 with 20 000 depreciated, on the books at the start, sold in 2025.
    note = run([asset()], [book("1220", 110_000, 0, 50_000), book("1229", -44_000, 20_000, 12_049)])
    note.assert_outcome(register_at_start=30_000, books_at_start=44_000, moved=0, reason="clamped")
    assert len(note.tie.opening_warnings) == 1

  def test_a_disposal_the_register_lacks_that_is_smaller_than_the_in_year_part_nets_into_the_year(self) -> None:
    # The sold machine had 4 000 depreciated: the post opens at the books, the year shows the net.
    note = run([asset()], [book("1220", 70_000, 0, 10_000), book("1229", -28_000, 4_000, 12_049)])
    note.assert_outcome(register_at_start=30_000, books_at_start=28_000, moved=2_000, reason="moved")
    assert note.amount(INV, "depreciation.opening") == 28_000
    assert len(note.tie.opening_warnings) == 1

  def test_keeps_the_closing_of_an_asset_disposed_of_in_the_year_at_zero(self) -> None:
    sold = asset(disposed_at="2025-09-30")
    note = run([sold], [book("1220", 60_000, 0, 60_000), book("1229", -24_000, 24_000 + 6_000 + 3_000, 6_000 + 3_000)])
    found = note.after["a1"]
    assert found.ib_ack == 24_000
    assert found.ib_ack + found.arets_avskrivning - found.avgaende_ack == 0

  def test_leaves_a_post_with_nedskrivningar_on_its_books_as_it_is(self) -> None:
    note = run([asset()], [*ISSUE_BOOKS, book("1228", -5_000, name="Ackumulerade nedskrivningar på inventarier")])
    # The books' avskrivningar leave the nedskrivningar out: 24 000, not 29 000.
    note.assert_outcome(books_at_start=24_000, moved=0, reason="write-downs")
    assert note.after["a1"] == note.before["a1"]

  def test_leaves_a_post_with_nedskrivningar_in_the_register_as_it_is(self) -> None:
    write_down = {
      "id": "w1",
      "asset_id": "a1",
      "component_id": None,
      "kind": "impairment",
      "adjustment_date": "2024-12-31",
      "fiscal_period_id": "fy2024",
      "amount": Decimal(5_000),
      "recoverable_amount": None,
      "reason": "Värdenedgång",
      "expense_account": "7732",
      "accumulated_account": "1228",
      "journal_entry_id": "je-w1",
      "created_at": "2024-12-31T00:00:00Z",
    }
    note = run([asset(value_adjustments=[write_down])], [*ISSUE_BOOKS, book("1228", -5_000)])
    note.assert_outcome(moved=0, reason="write-downs")


def component(name: str, cost: int, life: int, opening: int, stated_day: str) -> Row:
  return {
    "id": name,
    "asset_id": "k1",
    "name": name,
    "cost": Decimal(cost),
    "useful_life_months": life,
    "salvage_value": Decimal(0),
    "acquisition_date": "2023-01-01",
    "depreciation_start_date": "2023-01-01",
    "opening_accumulated_depreciation": Decimal(opening),
    "opening_depreciation_date": stated_day,
    "derecognised_at": None,
    "sort_order": 0 if name == "stomme" else 1,
    "created_at": "2025-07-01T00:00:00Z",
  }


def component_machine(**overrides: Any) -> Row:
  """The stomme states 8 000 per 2024-12-31, the motor 10 000 per 2025-06-30: the register keeps 18 000 per the later day on the
  asset."""
  projected = [("stomme", 40_000, 120), ("motor", 20_000, 60)]
  row = {
    "id": "k1",
    "category": "machinery",
    "bas_asset_account": "1210",
    "bas_accumulated_account": "1219",
    "useful_life_months": 120,
    "opening_accumulated_depreciation": 18_000,
    "components": [component("stomme", 40_000, 120, 8_000, "2024-12-31"), component("motor", 20_000, 60, 10_000, "2025-06-30")],
    "k3_components": [{"component_id": key, "name": key, "cost": cost, "useful_life_months": life, "salvage_value": 0} for key, cost, life in projected],
  }
  return asset(**{**row, **overrides})


class TestAComponentAsset:
  def test_reads_a_k3_transition_split_as_the_note_does(self) -> None:
    # Split at 2025-01-01 with what was depreciated carried into the components per 2024-12-31; before the split it was a plain
    # asset taken over with 20 000 stated per 2024-06-30.
    split = TransitionSplitOpening("k1", "2025-01-01", Decimal(60_000), Decimal(20_000), "2024-06-30", Decimal(0))
    machine = component_machine(
      opening_accumulated_depreciation=24_000,
      opening_depreciation_date="2024-12-31",
      components=[component("stomme", 40_000, 120, 12_000, "2024-12-31"), component("motor", 20_000, 60, 12_000, "2024-12-31")],
    )
    assert opening_dated_in_year(note_asset(machine, split, FY2024.period_start), FY2024) == 20_000
    assert opening_dated_in_year(note_asset(machine, split, FY2025.period_start), FY2025) == 0

  def test_counts_only_the_components_whose_stated_day_is_inside_the_year(self) -> None:
    assert opening_dated_in_year(component_machine(), FY2025) == 10_000

  def test_moves_what_the_motor_booked_in_the_year_before_its_stated_day(self) -> None:
    # The books opened 2025 with 8 000 on the stomme and 8 000 on the motor; 2 000 more was booked on the motor before July, then
    # the plan's year.
    machine = component_machine()
    note = run([machine], [book("1210", 60_000), book("1219", -16_000, 0, 2_000 + arets(machine))])
    note.assert_outcome(post=MASKINER, in_year=10_000, register_at_start=18_000, books_at_start=16_000, moved=2_000, reason="moved")
    assert note.amount(MASKINER, "depreciation.opening") == 16_000
    note.assert_ties()

  def test_shares_a_move_with_another_kind_of_asset_by_the_plans_of_its_components_stated_inside_the_year(self) -> None:
    # On the same post, a computer for production stated 30 000 per 2025-06-30. The books opened 2025 with 16 000 on the machine and
    # 24 000 on the computer; the motor's 2 000 and the computer's 6 000 were booked before July.
    machine, pc = component_machine(), computer(bas_asset_account="1214", bas_accumulated_account="1219")
    note = run([machine, pc], [book("1210", 60_000), book("1214", 36_000), book("1219", -40_000, 0, 8_000 + arets(machine, pc))])
    note.assert_outcome(post=MASKINER, in_year=40_000, moved=8_000, estimated_across=[], reason="moved")
    # The motor's half year (2 000), not the asset's plan over its stomme too (3 000).
    assert (note.after["k1"].ib_ack, note.after["c1"].ib_ack) == (16_000, 24_000)

  def test_never_moves_the_opening_of_a_component_stated_before_the_year(self) -> None:
    # 12 000 short at the start: only the motor's 10 000 can be inside the year.
    machine = component_machine()
    note = run([machine], [book("1210", 60_000), book("1219", -6_000, 0, 12_000 + arets(machine))])
    note.assert_outcome(in_year=10_000, moved=10_000, reason="clamped")
    assert note.amount(MASKINER, "depreciation.opening") == 8_000


def warn(*outcomes: InYearOpeningOutcome) -> list[str]:
  posts, categories = {INV: "Inventarier, verktyg och installationer"}, {"equipment": "Inventarier", "computer": "Datorer"}
  warnings = in_year_opening_warnings(outcomes, lambda post: posts.get(post, post), lambda category: categories.get(category, category))
  return [text.replace(NBSP, " ") for text in warnings]


class TestInYearOpeningWarnings:
  """The K3 note, which ties only its total and prints per category."""

  def test_says_nothing_for_a_post_that_now_opens_as_the_books_do(self) -> None:
    assert warn(ISSUE_OUTCOME) == []

  def test_names_a_post_whose_opening_could_not_be_placed_with_both_figures(self) -> None:
    [warning] = warn(outcome(moved=0, reason="closing-not-tied"))
    assert (
      "Anläggningsnoten för Inventarier, verktyg och installationer: ackumulerade avskrivningar vid årets ingång (30 000 kr) stämmer inte med "
      + "postens bokförda (24 000 kr)."
    ) in warning
    assert "redan avskrivet belopp är det som var bokfört det datumet" in warning

  def test_names_what_is_left_after_a_clamp(self) -> None:
    [warning] = warn(outcome(register_at_start=66_000, moved=30_000, reason="clamped"))
    assert "(36 000 kr) stämmer inte med postens bokförda (24 000 kr)" in warning

  def test_names_a_post_with_nedskrivningar_whose_avskrivningar_differ_and_not_one_whose_do_not(self) -> None:
    assert len(warn(outcome(moved=0, reason="write-downs"))) == 1
    # Stated per the year's first day: the books held the amount at the start.
    assert warn(outcome(books_at_start=30_000, moved=0, reason="write-downs")) == []

  def test_names_a_move_made_while_the_anskaffningsvarden_differ(self) -> None:
    [warning] = warn(outcome(cost_at_start=60_000, books_cost_at_start=70_000))
    assert "ingående anskaffningsvärden (60 000 kr) stämmer inte med postens bokförda (70 000 kr)" in warning
    # Nothing moved: the anskaffningsvärden are not this note's to explain.
    assert warn(outcome(books_at_start=30_000, moved=0, books_cost_at_start=70_000)) == []

  def test_names_a_move_shared_between_categories_by_estimate(self) -> None:
    [warning] = warn(outcome(estimated_across=["equipment", "computer"]))
    assert "6 000 kr av årets avskrivningar bokfördes före de datum som redan avskrivet belopp är angivet per" in warning
    assert "fördelar det mellan Inventarier och Datorer efter tillgångarnas avskrivningsplaner" in warning
    assert warn(outcome(estimated_across=["equipment"])) == []
