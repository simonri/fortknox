"""src/lib/bokslut/arsredovisning/__tests__/anlaggningstillgangar-note.test.ts. Depreciation figures are resolved
upstream; this suite supplies them and pins the aggregation and the text."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, cast

import pytest
from api.annual_report.anlaggningstillgangar_note import (
  AnlaggningAsset,
  CategoryRollforward,
  DepreciationPrinciplePosts,
  build_anlaggningstillgangar_note,
  build_rollforward,
  compute_rollforward_totals,
  depreciation_principle_lines,
  depreciation_principles,
  holds_write_downs,
  is_depreciation_principle_row,
)
from api.annual_report.asset_note_figures import AssetDepreciationFigures
from api.closing.asset_write_downs import WriteDownMovement

START, END = "2025-01-01", "2025-12-31"
MINUS, NBSP = chr(0x2212), chr(0x00A0)


def figures(ib_ack: Any = 0, arets_avskrivning: Any = 0, avgaende_ack: Any = 0) -> AssetDepreciationFigures:
  return AssetDepreciationFigures(Decimal(ib_ack), Decimal(arets_avskrivning), Decimal(avgaende_ack))


def movement(opening: int = 0, written_down: int = 0, reversed_: int = 0, disposed: int = 0, closing: int = 0) -> WriteDownMovement:
  return WriteDownMovement(*(Decimal(value) for value in (opening, written_down, reversed_, disposed, closing)))


def asset(**overrides: Any) -> AnlaggningAsset:
  row = {
    "category": "equipment",
    "acquisition_date": "2024-01-01",
    "acquisition_cost": 60_000,
    "salvage_value": Decimal(0),
    "useful_life_months": 60,
    "disposed_at": None,
    "figures": figures(),
    **overrides,
  }
  return cast(AnlaggningAsset, {**row, "acquisition_cost": Decimal(row["acquisition_cost"])})


def rollforward(*assets: AnlaggningAsset) -> list[CategoryRollforward]:
  return build_rollforward(assets, START, END)


def body(*assets: AnlaggningAsset) -> str:
  note = build_anlaggningstillgangar_note(note_number=4, assets=assets, period_start=START, period_end=END)
  assert note is not None
  return note["body"]


class TestRollforward:
  def test_returns_none_when_no_assets_fall_in_the_period(self) -> None:
    assert build_anlaggningstillgangar_note(note_number=5, assets=[], period_start=START, period_end=END) is None

  def test_writes_a_zero_reduction_without_a_sign(self) -> None:
    text = body(asset(acquisition_date="2025-06-01", figures=figures(arets_avskrivning=7_000)))
    assert "Ingående ackumulerade avskrivningar: 0 kr" in text
    assert f"Årets avskrivningar: {MINUS}7{NBSP}000 kr" in text
    assert "-0 kr" not in text
    assert f"{MINUS}0 kr" not in text

  def test_heads_marks_row_mark_after_byggnader(self) -> None:
    text = body(
      asset(category="land", useful_life_months=0, acquisition_cost=900_000), asset(category="building", useful_life_months=600, acquisition_cost=2_000_000)
    )
    assert [line for line in text.split("\n") if line and not line.startswith(" ")] == ["Byggnader", "Mark"]

  def test_skips_assets_disposed_before_the_period(self) -> None:
    assert rollforward(asset(acquisition_date="2020-01-01", acquisition_cost=100_000, disposed_at="2024-12-31", figures=figures(100_000))) == []

  def test_skips_assets_acquired_after_the_period(self) -> None:
    assert rollforward(asset(acquisition_date="2026-01-01")) == []

  def test_an_asset_acquired_before_the_period_opens_with_its_cost_and_depreciation(self) -> None:
    [row] = rollforward(asset(figures=figures(12_000, 12_000)))
    assert (row.ib_anskaffning, row.tillkommande, row.ub_anskaffning) == (60_000, 0, 60_000)
    assert (row.ib_ack, row.arets_avskrivning, row.ub_ack, row.ub_redovisat) == (12_000, 12_000, 24_000, 36_000)

  def test_an_asset_acquired_during_the_period_has_no_opening_depreciation(self) -> None:
    """Even if the upstream figure carries one."""
    [row] = rollforward(asset(acquisition_date="2025-07-01", figures=figures(999, 6_049)))
    assert (row.ib_anskaffning, row.tillkommande, row.ib_ack, row.arets_avskrivning) == (0, 60_000, 0, 6_049)
    assert (row.tillkommande_per_satt["purchase"], row.overtagna_ack["purchase"]) == (60_000, 999)

  def test_an_asset_that_came_in_by_merger_is_counted_as_one(self) -> None:
    [row] = rollforward(asset(acquisition_date="2025-07-01", acquisition_type="merger", figures=figures(999)))
    assert row.tillkommande_per_satt == {"purchase": 0, "business_acquisition": 0, "merger": 60_000, "reclassification": 0}
    assert row.overtagna_ack == {"purchase": 0, "business_acquisition": 0, "merger": 999, "reclassification": 0}

  def test_an_in_period_disposal_takes_the_cost_and_the_depreciation_off(self) -> None:
    [row] = rollforward(asset(acquisition_date="2023-01-01", disposed_at="2025-06-30", figures=figures(24_000, 5_951, 29_951)))
    assert (row.ib_anskaffning, row.avgaende, row.ub_anskaffning) == (60_000, 60_000, 0)
    assert (row.avgaende_ack, row.ub_ack, row.ub_redovisat) == (29_951, 0, 0)

  def test_groups_assets_of_one_category(self) -> None:
    [row] = rollforward(asset(figures=figures(12_000, 12_000)), asset(acquisition_date="2025-01-01", acquisition_cost=40_000, figures=figures(0, 8_000)))
    assert (row.ib_anskaffning, row.tillkommande, row.ub_anskaffning, row.arets_avskrivning, row.ub_ack) == (60_000, 40_000, 100_000, 20_000, 32_000)

  def test_separates_categories(self) -> None:
    rows = rollforward(
      asset(category="computer", acquisition_cost=20_000, useful_life_months=36, figures=figures(6_667, 6_667)), asset(figures=figures(12_000, 12_000))
    )
    assert [(row.category, row.ib_anskaffning) for row in rows] == [("equipment", 60_000), ("computer", 20_000)]

  def test_emits_the_note_line_by_line(self) -> None:
    note = build_anlaggningstillgangar_note(note_number=5, assets=[asset(figures=figures(12_000, 12_000))], period_start=START, period_end=END)
    assert note == {
      "number": 5,
      "title": "Anläggningstillgångar",
      "body": "\n".join(
        [
          "Inventarier",
          f"  Ingående anskaffningsvärde: 60{NBSP}000 kr",
          f"  Utgående anskaffningsvärde: 60{NBSP}000 kr",
          f"  Ingående ackumulerade avskrivningar: {MINUS}12{NBSP}000 kr",
          f"  Årets avskrivningar: {MINUS}12{NBSP}000 kr",
          f"  Utgående ackumulerade avskrivningar: {MINUS}24{NBSP}000 kr",
          f"  Utgående redovisat värde: 36{NBSP}000 kr",
        ]
      ),
    }

  def test_passes_upstream_figures_through_without_recomputing(self) -> None:
    [row] = rollforward(asset(figures=figures("1234.56", "7890.12")))
    assert (row.ib_ack, row.arets_avskrivning, row.ub_ack) == (Decimal("1234.56"), Decimal("7890.12"), Decimal("9124.68"))

  def test_a_fully_depreciated_asset_is_capped_by_its_figures_only(self) -> None:
    [row] = rollforward(asset(acquisition_date="2010-01-01", figures=figures(60_000)))
    assert (row.ib_ack, row.arets_avskrivning, row.ub_ack, row.ub_redovisat) == (60_000, 0, 60_000, 0)


def test_totals_sum_closing_book_value_and_depreciation_across_categories() -> None:
  assets = [asset(figures=figures(12_000, 12_000)), asset(category="computer", acquisition_cost=20_000, figures=figures(6_667, 6_667))]
  totals = compute_rollforward_totals(assets, START, END)
  # Equipment 60 000 - 24 000 = 36 000; computer 20 000 - 13 334 = 6 666.
  assert (totals.ub_ack, totals.ub_redovisat) == (37_334, 42_666)


def on_books(category: str, months: int, **columns: Any) -> Mapping[str, Any]:
  return {"category": category, "useful_life_months": months, "disposed_at": None, **columns}


MACHINERY, INVENTORY = "MaskinerAndraTekniskaAnlaggningar", "InventarierVerktygInstallationer"
POSTS = DepreciationPrinciplePosts(
  post_of_account=lambda account: MACHINERY if account < "1220" else INVENTORY,
  label_of_post=lambda post: "Maskiner och andra tekniska anläggningar" if post == MACHINERY else "Inventarier, verktyg och installationer",
)
INTRO = "Avskrivningar görs linjärt över bedömd nyttjandeperiod:"


class TestDepreciationPrinciples:
  def lines(self, *assets: Mapping[str, Any]) -> list[str]:
    return depreciation_principle_lines(depreciation_principles(assets))

  def test_states_that_mark_is_not_depreciated_instead_of_listing_it_with_0_years(self) -> None:
    assert self.lines(on_books("building", 600), on_books("land", 0), on_books("equipment", 60)) == [
      INTRO,
      "• Byggnader: 50 år",
      "• Inventarier: 5 år",
      "Mark skrivs inte av.",
    ]
    assert self.lines(on_books("land", 0)) == ["Mark skrivs inte av."]
    assert self.lines(on_books("land", 0, disposed_at="2025-03-01")) == []

  def test_one_row_per_category_with_the_span_of_its_periods_without_disposed_assets(self) -> None:
    principles = depreciation_principles([on_books("computer", 60), on_books("computer", 36), on_books("computer", 120, disposed_at="2025-03-01")])
    assert principles == ([{"label": "Datorer", "period": "3-5 år", "post": None}], False)

  def test_names_the_post_each_row_is_booked_on(self) -> None:
    assets = [
      on_books("machinery", 120, bas_asset_account="1210"),
      on_books("equipment", 60, bas_asset_account="1220"),
      on_books("computer", 36, bas_asset_account="1250"),
    ]
    assert depreciation_principles(assets, POSTS).rows == [
      {"label": "Maskiner", "period": "10 år", "post": MACHINERY},
      {"label": "Inventarier", "period": "5 år", "post": INVENTORY},
      {"label": "Datorer", "period": "3 år", "post": INVENTORY},
    ]

  def test_splits_a_category_booked_on_two_posts_into_a_row_per_post(self) -> None:
    principles = depreciation_principles([on_books("vehicle", 60, bas_asset_account="1215"), on_books("vehicle", 96, bas_asset_account="1240")], POSTS)
    assert principles.rows == [
      {"label": "Fordon (Maskiner och andra tekniska anläggningar)", "period": "5 år", "post": MACHINERY},
      {"label": "Fordon (Inventarier, verktyg och installationer)", "period": "8 år", "post": INVENTORY},
    ]
    assert depreciation_principle_lines(principles) == [
      INTRO,
      "• Fordon (Maskiner och andra tekniska anläggningar): 5 år",
      "• Fordon (Inventarier, verktyg och installationer): 8 år",
    ]

  def test_an_asset_without_an_account_in_a_post_is_a_row_without_one(self) -> None:
    assert depreciation_principles([on_books("equipment", 60)], POSTS).rows == [{"label": "Inventarier", "period": "5 år", "post": None}]

  @pytest.mark.parametrize(("line", "is_row"), [("• Inventarier: 5 år", True), (INTRO, False), ("Mark skrivs inte av.", False)])
  def test_tells_a_row_of_the_text_from_its_other_lines(self, line: str, is_row: bool) -> None:
    assert is_depreciation_principle_row(line) is is_row


class TestWriteDowns:
  """ÅRL 5:8 § p. 5."""

  def test_shows_the_write_down_and_the_reversal_and_takes_them_off_the_book_value(self) -> None:
    machine = asset(
      category="machinery",
      acquisition_cost=200_000,
      figures=figures(40_000, 20_000),
      write_downs=movement(opening=10_000, written_down=30_000, reversed_=5_000, closing=35_000),
    )
    lines = body(machine).split("\n")
    assert lines[-5:] == [
      f"  Ingående ackumulerade nedskrivningar: {MINUS}10{NBSP}000 kr",
      f"  Årets nedskrivningar: {MINUS}30{NBSP}000 kr",
      f"  Årets återförda nedskrivningar: 5{NBSP}000 kr",
      f"  Utgående ackumulerade nedskrivningar: {MINUS}35{NBSP}000 kr",
      # 200 000 - 60 000 - 35 000.
      f"  Utgående redovisat värde: 105{NBSP}000 kr",
    ]
    totals = compute_rollforward_totals([machine], START, END)
    assert (totals.ub_redovisat, totals.ub_ned) == (105_000, 35_000)
    assert holds_write_downs([machine]) is True

  def test_takes_a_disposed_assets_write_downs_off_with_it(self) -> None:
    text = body(asset(disposed_at="2025-09-30", figures=figures(12_000, 9_000, 21_000), write_downs=movement(opening=8_000, disposed=8_000)))
    assert f"Återförda nedskrivningar på avgående: 8{NBSP}000 kr" in text
    assert "Utgående ackumulerade nedskrivningar: 0 kr" in text
    assert "Utgående redovisat värde: 0 kr" in text

  def test_prints_no_write_down_rows_for_a_category_without_any(self) -> None:
    untouched = asset(write_downs=movement())
    assert "nedskrivningar" not in body(untouched)
    assert holds_write_downs([untouched]) is False
