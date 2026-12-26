"""src/lib/bokslut/arsredovisning/__tests__/k2-fixed-asset-note.test.ts: the K2 note on fixed assets, per balance sheet post."""

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, cast

import pytest
from api.annual_report.anlaggningstillgangar_note import AnlaggningAsset
from api.annual_report.asset_note_figures import AssetDepreciationFigures
from api.annual_report.ixbrl.document.statements import k2_asset_post_label
from api.annual_report.ixbrl.k2_mapper import K2_BR_MAPPINGS, k2_br_post_for_account
from api.annual_report.k2_fixed_asset_note import (
  CarriedOpening,
  FixedAssetNoteRows,
  FixedAssetPostTieOut,
  align_carrying_with_balance_sheet,
  build_k2_fixed_asset_tables,
  carried_from_earlier_years,
  fixed_asset_note_body,
  fixed_asset_note_carrying_total,
  fixed_asset_opening_carrying,
  fixed_asset_post_tie_out,
  merge_fixed_asset_note_rows,
  normalize_fixed_asset_note_rows,
  stated_row_issue,
  stated_translation_issues,
  stated_write_down_issues,
  unstated_write_down_releases,
)
from api.annual_report.ledger_fixed_asset_notes import PostGrossMovement, WriteDownsOutsideRegister
from api.annual_report.types import FixedAssetNoteTable
from api.closing.asset_write_downs import WriteDownMovement

BYGG = "ByggnaderMark"
MASKINER = "MaskinerAndraTekniskaAnlaggningar"
INV = "InventarierVerktygInstallationer"
MINUS = chr(0x2212)

type Amount = int | str


def figures(ib_ack: Amount = 0, arets_avskrivning: Amount = 0, avgaende_ack: Amount = 0) -> AssetDepreciationFigures:
  return AssetDepreciationFigures(Decimal(ib_ack), Decimal(arets_avskrivning), Decimal(avgaende_ack))


def movement(opening: int = 0, written_down: int = 0, reversed_: int = 0, disposed: int = 0, closing: int = 0) -> WriteDownMovement:
  return WriteDownMovement(*(Decimal(value) for value in (opening, written_down, reversed_, disposed, closing)))


def make_asset(**overrides: Any) -> AnlaggningAsset:
  row = {
    "category": "equipment",
    "acquisition_date": "2024-01-01",
    "acquisition_cost": 60_000,
    "salvage_value": Decimal(0),
    "useful_life_months": 60,
    "disposed_at": None,
    "bas_asset_account": "1220",
    "figures": figures(),
    **overrides,
  }
  return cast(AnlaggningAsset, {**row, "acquisition_cost": Decimal(row["acquisition_cost"])})


def building(**overrides: Any) -> AnlaggningAsset:
  return make_asset(**{"category": "building", "bas_asset_account": "1110", "acquisition_cost": 1_000_000, **overrides})


def machine(**overrides: Any) -> AnlaggningAsset:
  return make_asset(**{"category": "machinery", "bas_asset_account": "1210", "acquisition_cost": 500_000, **overrides})


def rows(**posts: Mapping[str, int]) -> FixedAssetNoteRows:
  return {post: {row: Decimal(amount) for row, amount in stated.items()} for post, stated in posts.items()}


def label(post: str) -> str:
  return k2_asset_post_label(post) or post


def build(
  assets: Sequence[AnlaggningAsset],
  stated: FixedAssetNoteRows | None = None,
  outside: Mapping[str, WriteDownsOutsideRegister] | None = None,
  carried: Mapping[str, CarriedOpening] | None = None,
) -> list[FixedAssetNoteTable]:
  return build_k2_fixed_asset_tables(
    assets=assets,
    period_start="2025-01-01",
    period_end="2025-12-31",
    stated=stated or {},
    post_of_account=lambda account: k2_br_post_for_account(account, "aktiebolag"),
    label_of_post=label,
    post_order=[mapping.concept for mapping in K2_BR_MAPPINGS],
    outside_write_downs=outside,
    carried=carried,
  )


def outside_register(opening: Amount = 0, written: Amount = 0, released: Amount = 0) -> WriteDownsOutsideRegister:
  return WriteDownsOutsideRegister(Decimal(opening), Decimal(written), Decimal(released))


def plain_spaces(text: str) -> str:
  """The PDF amount format groups thousands with a no-break space."""
  return re.sub(r"[\u00a0\u202f]", " ", text)


def amounts(table: FixedAssetNoteTable) -> dict[str, Any]:
  return {row["key"]: row["amount"] for block in table["blocks"] for row in block["rows"]}


def posts(tables: Sequence[FixedAssetNoteTable]) -> list[str | None]:
  return [table["post"] for table in tables]


class TestTheRegisterPerBalanceSheetPost:
  def test_sums_register_categories_that_share_a_post_into_one_table_in_balance_sheet_order(self) -> None:
    tables = build(
      [
        make_asset(category="computer", bas_asset_account="1250", acquisition_cost=20_000, figures=figures(4_000, 4_000)),
        make_asset(figures=figures(12_000, 12_000)),
        building(figures=figures(50_000, 25_000)),
      ]
    )
    assert posts(tables) == [BYGG, INV]
    assert [table["label"] for table in tables] == ["Byggnader och mark", "Inventarier, verktyg och installationer"]
    assert amounts(tables[1]) == {
      "cost.opening": 80_000,
      "cost.closing": 80_000,
      "depreciation.opening": 16_000,
      "depreciation.arets": 16_000,
      "depreciation.closing": 32_000,
    }
    assert tables[1]["carrying"] == 48_000

  def test_prints_the_year_the_register_tells(self) -> None:
    sold = make_asset(
      disposed_at="2025-06-30", acquisition_cost=40_000, figures=figures(8_000, 4_000, 12_000), write_downs=movement(3_000, 2_000, 1_000, 4_000, 0)
    )
    [table] = build([make_asset(acquisition_date="2025-03-01", acquisition_cost=30_000, figures=figures(0, 5_000)), sold])
    assert amounts(table) == {
      "cost.opening": 40_000,
      "cost.inkop": 30_000,
      "cost.forsaljningar": 40_000,
      "cost.closing": 30_000,
      "depreciation.opening": 8_000,
      "depreciation.forsaljningar": 12_000,
      "depreciation.arets": 9_000,
      "depreciation.closing": 5_000,
      "impairment.opening": 3_000,
      "impairment.forsaljningar": 4_000,
      "impairment.aterforda": 1_000,
      "impairment.arets": 2_000,
      "impairment.closing": 0,
    }
    assert table["carrying"] == 25_000

  def test_keeps_an_asset_without_an_account_in_a_post_as_a_table_of_its_own_untagged(self) -> None:
    [table] = build([make_asset(category="other_tangible", bas_asset_account=None)])
    assert table["post"] is None
    assert table["label"] == "Övriga materiella anläggningstillgångar"

  def test_has_no_table_without_assets_and_without_stated_rows(self) -> None:
    assert build([]) == []

  def test_prints_an_asset_booked_on_a_post_with_other_rows_under_that_posts_name_untagged(self) -> None:
    # A building registered on 1180 sits in pågående nyanläggningar on the balance sheet: the taxonomy gives that post's note other
    # rows.
    tables = build([building(bas_asset_account="1180", acquisition_cost=400_000), building()])
    assert [(table["post"], table["label"]) for table in tables] == [
      (BYGG, "Byggnader och mark"),
      (None, "Pågående nyanläggningar och förskott avseende materiella anläggningstillgångar"),
    ]
    assert tables[1]["carrying"] == 400_000


def came_in(acquisition_type: str | None, cost: int, **overrides: Any) -> AnlaggningAsset:
  how = {} if acquisition_type is None else {"acquisition_type": acquisition_type}
  return machine(**{"acquisition_date": "2025-04-01", "acquisition_cost": cost, **how, **overrides})


class TestHowTheYearsNewAssetsCameIn:
  def test_puts_each_new_asset_on_the_row_of_how_it_was_acquired(self) -> None:
    tables = build(
      [
        came_in("purchase", 10_000),
        came_in(None, 5_000),
        came_in("business_acquisition", 20_000),
        came_in("merger", 30_000),
        came_in("reclassification", 40_000),
      ]
    )
    assert posts(tables) == [MASKINER]
    assert amounts(tables[0]) == {
      "cost.opening": 0,
      # An asset without a stated type is a purchase.
      "cost.inkop": 15_000,
      "cost.rorelseforvarv": 20_000,
      "cost.fusion": 30_000,
      "cost.omklassificeringar": 40_000,
      "cost.closing": 105_000,
    }

  def test_counts_only_the_years_new_assets(self) -> None:
    [table] = build([came_in("merger", 30_000, acquisition_date="2023-05-01")])
    assert amounts(table) == {"cost.opening": 30_000, "cost.closing": 30_000}

  def test_shows_the_avskrivningar_an_asset_carried_when_it_came_in_by_fusion_on_the_fusion_row(self) -> None:
    # Taken over at 100 000 with 40 000 depreciated; 6 000 more in the year.
    [table] = build([came_in("merger", 100_000, figures=figures(40_000, 6_000))])
    assert amounts(table) == {
      "cost.opening": 0,
      "cost.fusion": 100_000,
      "cost.closing": 100_000,
      "depreciation.opening": 0,
      "depreciation.fusion": 40_000,
      "depreciation.arets": 6_000,
      "depreciation.closing": 46_000,
    }
    assert table["carrying"] == 54_000

  def test_shows_what_came_in_with_an_omklassificering_as_an_increase_of_the_avskrivningar(self) -> None:
    """A negative amount on a "minskning (ökning)" row."""
    [table] = build([came_in("reclassification", 80_000, figures=figures(25_000, 5_000))])
    assert amounts(table) == {
      "cost.opening": 0,
      "cost.omklassificeringar": 80_000,
      "cost.closing": 80_000,
      "depreciation.opening": 0,
      "depreciation.omklassificeringar": -25_000,
      "depreciation.arets": 5_000,
      "depreciation.closing": 30_000,
    }
    assert table["carrying"] == 50_000

  def test_counts_what_a_previous_system_depreciated_on_an_asset_bought_in_the_year_as_the_years_avskrivningar(self) -> None:
    # Bought in April, 3 000 depreciated in the old system before the move, 6 000 more posted here: the year's avskrivningar are
    # 9 000.
    [table] = build([came_in("purchase", 60_000, figures=figures(3_000, 6_000))])
    found = amounts(table)
    assert [found[f"depreciation.{row}"] for row in ("opening", "arets", "closing")] == [0, 9_000, 9_000]

  def test_nets_a_taken_over_asset_sold_the_same_year_out_of_every_block(self) -> None:
    [table] = build([came_in("merger", 100_000, disposed_at="2025-11-30", figures=figures(40_000, 5_000, 45_000))])
    assert amounts(table) == {
      "cost.opening": 0,
      "cost.fusion": 100_000,
      "cost.forsaljningar": 100_000,
      "cost.closing": 0,
      "depreciation.opening": 0,
      "depreciation.fusion": 40_000,
      "depreciation.forsaljningar": 45_000,
      "depreciation.arets": 5_000,
      "depreciation.closing": 0,
    }
    assert table["carrying"] == 0

  def test_prints_goodwill_the_register_holds_as_bought_as_rorelseforvarv(self) -> None:
    """The taxonomy has no inköp for it."""
    goodwill = {"category": "immaterial", "bas_asset_account": "1070", "acquisition_date": "2025-02-01"}
    [table] = build([came_in(None, 200_000, **goodwill), came_in("business_acquisition", 50_000, **goodwill), came_in("merger", 30_000, **goodwill)])
    assert table["post"] == "Goodwill"
    assert amounts(table) == {"cost.opening": 0, "cost.rorelseforvarv": 250_000, "cost.fusion": 30_000, "cost.closing": 280_000}


class TestTheRowsTheUserStates:
  def test_adds_omrakningsdifferenser_by_the_direction_their_standard_label_names(self) -> None:
    stated = rows(MaskinerAndraTekniskaAnlaggningar={"cost.omrakningsdifferenser": 12_000, "depreciation.omrakningsdifferenser": -3_000})
    [table] = build([machine(figures=figures(100_000, 50_000))], stated)
    assert amounts(table) == {
      "cost.opening": 500_000,
      # "Ökning (minskning)": a positive amount raises the anskaffningsvärden.
      "cost.omrakningsdifferenser": 12_000,
      "cost.closing": 512_000,
      "depreciation.opening": 100_000,
      "depreciation.arets": 50_000,
      # "Minskning (ökning)": a negative amount raises the accumulated avskrivningar.
      "depreciation.omrakningsdifferenser": -3_000,
      "depreciation.closing": 153_000,
    }
    assert table["carrying"] == 359_000

  def test_gives_a_post_with_stated_rows_its_table_even_without_a_register_asset(self) -> None:
    [table] = build([], rows(ByggnaderMark={"cost.omrakningsdifferenser": 5_000}))
    assert table["post"] == BYGG
    assert amounts(table) == {"cost.opening": 0, "cost.omrakningsdifferenser": 5_000, "cost.closing": 5_000}

  def test_ignores_rows_stated_for_a_post_that_is_not_one_of_the_notes(self) -> None:
    assert posts(build([machine()], rows(AndelarKoncernforetag={"cost.omrakningsdifferenser": 5_000}))) == [MASKINER]


class TestWhatTheEarlierYearsStatedCarriesIntoTheOpeningBalances:
  def test_sums_the_omrakningsdifferenser_of_the_years_before_per_post_and_in_the_direction_of_each_row(self) -> None:
    carried = carried_from_earlier_years(
      [
        rows(MaskinerAndraTekniskaAnlaggningar={"cost.omrakningsdifferenser": 12_000, "depreciation.omrakningsdifferenser": -3_000}),
        # A year that states nothing leaves the balances as they were.
        {},
        rows(MaskinerAndraTekniskaAnlaggningar={"cost.omrakningsdifferenser": -2_000}, ByggnaderMark={"depreciation.omrakningsdifferenser": 5_000}),
      ]
    )
    assert list(carried.items()) == [
      # "Ökning (minskning)": +12 000 - 2 000 in the anskaffningsvärden. "Minskning (ökning)": -3 000 raised the accumulated
      # avskrivningar by 3 000.
      (MASKINER, CarriedOpening(Decimal(10_000), Decimal(3_000))),
      (BYGG, CarriedOpening(Decimal(0), Decimal(-5_000))),
    ]

  def test_carries_nothing_for_the_nedskrivning_rows(self) -> None:
    """The ledger holds that balance."""
    assert carried_from_earlier_years([rows(ByggnaderMark={"impairment.fusion": 11_000, "impairment.omklassificeringar": 4_000})]) == {}

  def test_forgets_a_difference_a_later_year_took_out_again(self) -> None:
    # The asset was sold: the opposite amount takes the difference out.
    years = [rows(ByggnaderMark={"cost.omrakningsdifferenser": amount}) for amount in (8_000, -8_000)]
    assert carried_from_earlier_years(years) == {}

  def test_opens_the_year_with_the_register_and_what_was_carried_and_rolls_forward_from_there(self) -> None:
    carried = {MASKINER: CarriedOpening(Decimal(10_000), Decimal(3_000))}
    [table] = build([machine(figures=figures(100_000, 50_000))], carried=carried)
    assert amounts(table) == {
      "cost.opening": 510_000,
      "cost.closing": 510_000,
      "depreciation.opening": 103_000,
      "depreciation.arets": 50_000,
      "depreciation.closing": 153_000,
    }
    assert fixed_asset_opening_carrying(table) == 407_000
    assert table["carrying"] == 357_000

  def test_gives_a_post_that_only_carries_an_amount_its_table(self) -> None:
    [table] = build([], carried={BYGG: CarriedOpening(cost=Decimal(5_000))})
    assert table["post"] == BYGG
    assert amounts(table) == {"cost.opening": 5_000, "cost.closing": 5_000}


class TestTheTieOfEachPostToItsBooks:
  STATED = rows(ByggnaderMark={"cost.omrakningsdifferenser": 70_000})

  @pytest.fixture
  def tables(self) -> list[FixedAssetNoteTable]:
    return build([building(), make_asset()], self.STATED)

  @staticmethod
  def _tie(
    tables: Sequence[FixedAssetNoteTable],
    *,
    closing: tuple[Amount, Amount],
    opening: tuple[Amount, Amount] = (1_000_000, 60_000),
    stated: set[str] | None = None,
  ) -> FixedAssetPostTieOut:
    """`closing` and `opening`: what the books hold on byggnader and on inventarier."""
    at_end, at_start = (dict(zip((BYGG, INV), map(Decimal, held), strict=True)) for held in (closing, opening))
    return fixed_asset_post_tie_out(tables, {BYGG} if stated is None else stated, booked_opening=at_start.__getitem__, booked_closing=at_end.__getitem__)

  def test_says_nothing_when_every_post_is_within_a_krona_of_its_books_at_both_ends_of_the_year(self, tables: list[FixedAssetNoteTable]) -> None:
    assert self._tie(tables, closing=("1070000.60", 60_000)) == FixedAssetPostTieOut([], [], [], False, set())

  def test_blocks_a_post_with_stated_rows_and_only_warns_for_one_the_register_alone_fills(self, tables: list[FixedAssetNoteTable]) -> None:
    result = self._tie(tables, closing=(1_000_000, 50_000))
    [error], [warning] = result.errors, result.closing_warnings
    assert "Anläggningsnoten för Byggnader och mark: redovisat värde (1 070 000 kr)" in plain_spaces(error)
    assert "innan årsredovisningen kan låsas" in error
    assert result.closing_blocked is True
    assert "Anläggningsnoten för Inventarier, verktyg och installationer: redovisat värde (60 000 kr)" in plain_spaces(warning)
    assert result.opening_warnings == []

  def test_compares_the_opening_balance_of_a_post_that_closes_right(self, tables: list[FixedAssetNoteTable]) -> None:
    # The building was bought in the year and booked then, but is registered with an earlier date: the note opens with 1 000 000
    # the books did not hold.
    result = self._tie(tables, closing=(1_070_000, 60_000), opening=(0, 0))
    [error], [warning] = result.errors, result.opening_warnings
    assert (
      "Anläggningsnoten för Byggnader och mark: ingående redovisat värde (1 000 000 kr) stämmer inte med postens bokförda värde vid årets ingång (0 kr)"
    ) in plain_spaces(error)
    assert "innan årsredovisningen kan låsas" in error
    # The post closes right: the note-level check still runs.
    assert result.closing_blocked is False
    assert result.closing_warnings == []
    assert "Anläggningsnoten för Inventarier, verktyg och installationer: ingående redovisat värde (60 000 kr)" in plain_spaces(warning)
    # Both name what the register can hold that opens a post wrong.
    for message in (error, warning):
      assert "har ett tidigare anskaffningsdatum än dagen den kom in" in message
      assert "redan avskrivet belopp är angivet per ett datum inne i året" in message
      assert "flyttats till ett konto i en annan post" in message
      assert "avyttring är bokförd ett annat år än den är registrerad" in message

  def test_names_the_posts_that_do_not_tie_at_either_end_of_the_year(self, tables: list[FixedAssetNoteTable]) -> None:
    assert self._tie(tables, closing=(1_000_000, 60_000)).untied_posts == {BYGG}
    assert self._tie(tables, closing=(1_070_000, 60_000), opening=(1_000_000, 0)).untied_posts == {INV}

  def test_reports_one_cause_per_post(self, tables: list[FixedAssetNoteTable]) -> None:
    """A post that closes wrong is not also reported for its opening."""
    result = self._tie(tables, closing=(1_000_000, 60_000), opening=(0, 60_000))
    [error] = result.errors
    assert "redovisat värde (" in error
    assert "ingående redovisat värde" not in error
    assert (result.closing_warnings, result.opening_warnings) == ([], [])

  def test_treats_a_post_that_carries_an_amount_from_earlier_years_as_stated(self) -> None:
    """Its ties block."""
    carried = {INV: CarriedOpening(cost=Decimal(5_000))}
    result = self._tie(build([make_asset()], carried=carried), closing=(0, 60_000), opening=(0, 65_000), stated=set(carried))
    [error] = result.errors
    assert "redovisat värde (65 000 kr)" in plain_spaces(error)

  def test_reads_the_opening_redovisat_varde_off_the_blocks(self) -> None:
    [table] = build([make_asset(figures=figures(12_000, 12_000), write_downs=movement(opening=3_000, closing=3_000))])
    assert fixed_asset_opening_carrying(table) == 45_000

  def test_sums_the_note_over_every_table(self, tables: list[FixedAssetNoteTable]) -> None:
    assert fixed_asset_note_carrying_total(tables) == 1_130_000


class TestNedskrivningarTheLedgerHoldsBeyondTheRegister:
  @staticmethod
  def _impairment(outside: WriteDownsOutsideRegister, stated: Mapping[str, int] | None = None, asset: AnlaggningAsset | None = None) -> dict[str, Any]:
    """The nedskrivning rows of byggnader och mark, without the block's name."""
    tables = build([asset or building()], rows(ByggnaderMark={f"impairment.{row}": amount for row, amount in (stated or {}).items()}), {BYGG: outside})
    return {key.removeprefix("impairment."): amount for key, amount in amounts(tables[0]).items() if key.startswith("impairment.")}

  def test_shows_a_nedskrivning_booked_by_hand_in_the_posts_table(self) -> None:
    assert self._impairment(outside_register(written=40_000)) == {"opening": 0, "arets": 40_000, "closing": 40_000}

  def test_opens_with_what_last_year_closed_with_whatever_source_last_years_rows_had(self) -> None:
    # 11 000 came in through a fusion last year and was stated then: this year the ledger holds it and the register does not.
    assert self._impairment(outside_register(opening=11_000)) == {"opening": 11_000, "closing": 11_000}

  def test_takes_a_stated_nedskrivning_out_of_what_the_accounts_gained_beyond_the_register(self) -> None:
    # It is booked there: 11 000 from the fusion and 30 000 by hand were credited in the year.
    found = self._impairment(outside_register(written=41_000), {"fusion": 11_000})
    assert found == {"opening": 0, "fusion": 11_000, "arets": 30_000, "closing": 41_000}

  def test_takes_a_stated_decrease_out_of_what_the_accounts_released_beyond_the_register(self) -> None:
    # 11 000 from before was moved out of the post in the year.
    found = self._impairment(outside_register(opening=11_000, released=11_000), {"omklassificeringar": 11_000})
    assert found == {"opening": 11_000, "omklassificeringar": 11_000, "closing": 0}

  def test_shows_what_left_the_write_down_accounts_with_an_asset_sold_or_scrapped_on_that_row(self) -> None:
    # Not as an återföring: 9 000 written down by hand before the year left when the asset was sold.
    found = self._impairment(outside_register(opening=9_000, released=9_000), {"forsaljningar": 9_000})
    assert found == {"opening": 9_000, "forsaljningar": 9_000, "closing": 0}

  def test_adds_a_stated_forsaljning_to_what_the_register_disposed_of(self) -> None:
    disposed = building(disposed_at="2025-06-30", write_downs=movement(opening=20_000, disposed=20_000))
    found = self._impairment(outside_register(opening=9_000, released=9_000), {"forsaljningar": 9_000}, disposed)
    assert found == {"opening": 29_000, "forsaljningar": 29_000, "closing": 0}

  def test_reads_a_negative_omklassificering_or_omrakningsdifferens_as_nedskrivningar_that_came_in(self) -> None:
    # 8 000 moved in with an asset from another post, 2 000 more from an omräkning: both were credited to the post's write-down
    # accounts.
    stated = {"omklassificeringar": -8_000, "omrakningsdifferenser": -2_000}
    assert self._impairment(outside_register(written=10_000), stated) == {"opening": 0, **stated, "closing": 10_000}

  def test_adds_the_registers_own_nedskrivningar_to_what_the_ledger_holds_beyond_them(self) -> None:
    # The register wrote 20 000 down before the year; 40 000 more are from before Accounted. In the year 10 000 were reversed by
    # hand and 6 000 were moved out of the post and stated.
    registered = building(write_downs=movement(opening=20_000, closing=20_000))
    found = self._impairment(outside_register(opening=40_000, released=16_000), {"omklassificeringar": 6_000}, registered)
    assert found == {"opening": 60_000, "aterforda": 10_000, "omklassificeringar": 6_000, "closing": 44_000}

  def test_takes_nothing_out_for_a_stated_nedskrivning_the_write_down_accounts_do_not_hold(self) -> None:
    """The post is then left untied."""
    assert self._impairment(outside_register(opening=40_000), {"fusion": 11_000}) == {"opening": 40_000, "fusion": 11_000, "closing": 51_000}


class TestStatedWriteDownIssues:
  @staticmethod
  def _issues(written: Amount, released: Amount, **stated: int) -> list[str]:
    outside = {BYGG: outside_register(50_000, written, released)}
    found = stated_write_down_issues(rows(ByggnaderMark={f"impairment.{row}": amount for row, amount in stated.items()}), outside, label)
    return [plain_spaces(issue) for issue in found]

  def test_says_nothing_when_the_rows_fit_what_the_write_down_accounts_moved_beyond_the_register(self) -> None:
    assert self._issues(11_000, 6_000, fusion=11_000, omklassificeringar=6_000) == []
    # Whole kronor against accounts in öre.
    assert self._issues("10999.60", "5999.50", fusion=11_000, omklassificeringar=6_000) == []

  def test_lets_the_krona_cover_rounding_of_what_is_booked_never_a_row_with_nothing_booked_in_its_direction(self) -> None:
    # 40 öre booked each way round to nothing, and a krona stated is within the rounding.
    assert self._issues("0.40", "0.40", fusion=1, forsaljningar=1) == []
    # Nothing booked at all: a single krona is still a movement the books do not hold.
    raised, lowered = self._issues(0, 0, fusion=1, forsaljningar=1)
    assert "ökar nedskrivningarna med 1 kr, men postens nedskrivningskonton har krediterats 0 kr" in raised
    assert "minskar nedskrivningarna med 1 kr, men postens nedskrivningskonton har debiterats 0 kr" in lowered

  def test_refuses_rows_that_raise_the_nedskrivningar_by_more_than_the_accounts_were_credited(self) -> None:
    [issue] = self._issues(10_000, 0, fusion=20_000)
    assert (
      "Anläggningsnoten för Byggnader och mark: de angivna raderna ökar nedskrivningarna med 20 000 kr, men postens nedskrivningskonton har "
      + "krediterats 10 000 kr utöver anläggningsregistret"
    ) in issue

  def test_refuses_rows_that_cancel_in_the_closing_balance_but_that_the_accounts_support_in_neither_direction(self) -> None:
    # The accounts were credited 10 000 and never debited. A fusion of 20 000 and a försäljning of 10 000 close at the same 60 000.
    stated = rows(ByggnaderMark={"impairment.fusion": 20_000, "impairment.forsaljningar": 10_000})
    [table] = build([building()], stated, {BYGG: outside_register(50_000, 10_000)})
    assert amounts(table)["impairment.closing"] == 60_000
    _, lowered = self._issues(10_000, 0, fusion=20_000, forsaljningar=10_000)
    assert "minskar nedskrivningarna med 10 000 kr, men postens nedskrivningskonton har debiterats 0 kr" in lowered

  def test_counts_a_negative_omklassificering_or_omrakningsdifferens_as_an_increase(self) -> None:
    assert self._issues(10_000, 0, omklassificeringar=-8_000, omrakningsdifferenser=-2_000) == []
    assert len(self._issues(5_000, 0, omklassificeringar=-8_000, omrakningsdifferenser=-2_000)) == 1

  def test_refuses_a_stated_nedskrivning_row_on_a_post_whose_accounts_hold_nothing_beyond_the_register(self) -> None:
    assert len(stated_write_down_issues(rows(Goodwill={"impairment.fusion": 5_000}), {}, label)) == 1
    assert stated_write_down_issues(rows(Goodwill={"cost.omrakningsdifferenser": 5_000}), {}, label) == []


class TestStatedTranslationIssues:
  # Equipment of 60 000 from before the year, 12 000 depreciated in it.
  EQUIPMENT = make_asset(figures=figures(12_000, 12_000))

  def _check(self, moved_cost: Amount, moved_depreciation: Amount | None, *more: AnlaggningAsset, **stated: int) -> list[str]:
    given = rows(InventarierVerktygInstallationer={f"{block}.omrakningsdifferenser": amount for block, amount in stated.items()})
    gross = {INV: PostGrossMovement(Decimal(moved_cost), None if moved_depreciation is None else Decimal(moved_depreciation))}
    return [plain_spaces(issue) for issue in stated_translation_issues(build([self.EQUIPMENT, *more], given), given, gross)]

  def test_says_nothing_when_the_accounts_moved_what_the_rows_state_beyond_the_register(self) -> None:
    # 8 000 on the anskaffningskonto; the accumulated account gained the year's 12 000 and 3 000 more ("minskning (ökning)": stated
    # as -3 000).
    assert self._check(8_000, 15_000, cost=8_000, depreciation=-3_000) == []
    # Whole kronor against accounts in öre.
    assert self._check("8000.40", "14999.50", cost=8_000, depreciation=-3_000) == []

  def test_refuses_two_rows_that_cancel_in_the_redovisat_varde_when_neither_is_booked(self) -> None:
    # Nothing moved beyond the year's depreciation: 20 000 more cost and 20 000 more avskrivningar leave the post's value where it
    # was.
    in_cost, in_depreciation = self._check(0, 12_000, cost=20_000, depreciation=-20_000)
    assert (
      "Anläggningsnoten för Inventarier, verktyg och installationer: omräkningsdifferensen i anskaffningsvärdena är angiven till 20 000 kr, men "
      + "postens anskaffningskonton har under året ändrats med 0 kr utöver anläggningsregistret."
    ) in in_cost
    assert f"omräkningsdifferensen i avskrivningarna är angiven till {MINUS}20 000 kr" in in_depreciation
    assert "har under året ändrats med 0 kr utöver anläggningsregistret" in in_depreciation

  def test_takes_the_registers_own_rows_of_the_year_out_of_what_the_accounts_moved(self) -> None:
    # A machine bought in the year for 50 000 is on the same accounts.
    bought = make_asset(acquisition_date="2025-04-01", acquisition_cost=50_000)
    assert self._check(58_000, 12_000, bought, cost=8_000) == []
    assert len(self._check(50_000, 12_000, bought, cost=8_000)) == 1

  def test_checks_only_the_block_a_row_is_stated_in_and_no_avskrivningar_that_cannot_be_told_from_nedskrivningar(self) -> None:
    # The accumulated account moved something the note does not explain: the post's tie reports that.
    assert self._check(8_000, 99_000, cost=8_000) == []
    assert self._check(0, None, depreciation=-3_000) == []
    assert len(self._check(0, 12_000, depreciation=-3_000)) == 1

  def test_treats_a_post_that_is_not_on_the_books_as_having_moved_nothing(self) -> None:
    stated = rows(InventarierVerktygInstallationer={"cost.omrakningsdifferenser": 8_000})
    assert len(stated_translation_issues(build([self.EQUIPMENT], stated), stated, {})) == 1
    assert stated_translation_issues(build([self.EQUIPMENT]), {}, {}) == []


class TestUnstatedWriteDownReleases:
  @staticmethod
  def _notices(released: Amount, assets: Sequence[AnlaggningAsset] | None = None, **stated: int) -> list[str]:
    outside = {BYGG: outside_register(50_000, 0, released)}
    given = rows(ByggnaderMark={f"impairment.{row}": amount for row, amount in stated.items()}) if stated else {}
    tables = build([building()] if assets is None else assets, given, outside)
    return [plain_spaces(notice) for notice in unstated_write_down_releases(tables, given, outside)]

  def test_names_what_the_accounts_released_beyond_the_register_that_prints_as_aterforda_nedskrivningar(self) -> None:
    [notice] = self._notices(20_000)
    assert (
      "Nedskrivningar utanför anläggningsregistret, Byggnader och mark: postens nedskrivningskonton har debiterats 20 000 kr under året utöver "
      + "registret, och noten visar beloppet som återförda nedskrivningar."
    ) in notice
    assert "sålts eller utrangerats" in notice

  def test_counts_only_what_no_stated_row_accounts_for(self) -> None:
    [notice] = self._notices(20_000, forsaljningar=12_000)
    assert "har debiterats 8 000 kr under året" in notice
    assert self._notices(20_000, forsaljningar=12_000, omklassificeringar=8_000) == []

  def test_says_nothing_without_a_release_within_the_krona_rows_are_stated_in_or_for_a_post_without_a_table(self) -> None:
    assert self._notices(0) == []
    assert self._notices("20000.60", forsaljningar=20_000) == []
    assert self._notices(20_000, [make_asset()]) == []
    assert unstated_write_down_releases(build([building()]), {}, {}) == []


class TestAlignCarryingWithBalanceSheet:
  OWN = Decimal("60000.40")

  @classmethod
  def _carrying(cls, booked: Amount | None, presented: Amount | None, asset: AnlaggningAsset | None = None) -> Any:
    on_books, on_balance_sheet = (None if value is None else Decimal(value) for value in (booked, presented))
    tables = build([asset or make_asset(acquisition_cost=cls.OWN)])
    [table] = align_carrying_with_balance_sheet(tables, lambda _: on_books, lambda _: on_balance_sheet)
    return table["carrying"]

  def test_prints_the_balance_sheet_posts_own_figure_for_a_table_that_ties_to_the_posts_accounts(self) -> None:
    assert self._carrying("60000.90", 60_001) == 60_001

  def test_judges_the_tie_on_the_unrounded_books_as_the_tie_out_does(self) -> None:
    # 900 000,61 in the note and 900 001,60 on the accounts are within the krona; the balance sheet prints 900 002, which is 1,39
    # from the note.
    land = make_asset(category="land", bas_asset_account="1130", acquisition_cost="900000.61", useful_life_months=0)
    assert self._carrying("900001.60", 900_002, land) == 900_002

  @pytest.mark.parametrize(("booked", "presented"), [(59_000, 59_000), (None, 60_000), (60_000, None)])
  def test_keeps_the_notes_own_figure_when_it_does_not_tie_or_the_post_is_not_on_the_books_or_the_balance_sheet(
    self, booked: Amount | None, presented: Amount | None
  ) -> None:
    assert self._carrying(booked, presented) == self.OWN

  def test_keeps_the_figure_of_a_table_that_is_not_the_whole_post(self) -> None:
    # Its write-downs are in the ledger note: the accounts hold 20 000 of write-downs the table could not take. The table (60 000)
    # is not the post (40 000), whatever the tie-out subtracted before comparing.
    assert self._carrying("40000.40", 40_000) == self.OWN


class TestFixedAssetNoteBody:
  @staticmethod
  def _lines(*assets: AnlaggningAsset) -> list[str]:
    return plain_spaces(fixed_asset_note_body(build(assets))).split("\n")

  def test_prints_the_rows_as_text_a_reduction_with_a_minus_and_a_zero_without_one(self) -> None:
    assert self._lines(make_asset(acquisition_date="2025-03-01", acquisition_cost=30_000, figures=figures(0, 5_000))) == [
      "Inventarier, verktyg och installationer",
      "  Ingående anskaffningsvärden: 0 kr",
      "  Inköp: 30 000 kr",
      "  Utgående anskaffningsvärden: 30 000 kr",
      "  Ingående avskrivningar: 0 kr",
      f"  Årets avskrivningar: {MINUS}5 000 kr",
      f"  Utgående avskrivningar: {MINUS}5 000 kr",
      "  Redovisat värde: 25 000 kr",
    ]

  def test_prints_a_reversal_inside_a_reducing_block_without_a_minus_and_an_increase_that_came_in_with_one(self) -> None:
    lines = self._lines(
      make_asset(disposed_at="2025-06-30", acquisition_cost=40_000, figures=figures(8_000, 4_000, 12_000)),
      make_asset(acquisition_date="2025-05-01", acquisition_type="reclassification", acquisition_cost=20_000, figures=figures(7_000)),
    )
    assert "  Försäljningar/utrangeringar: 12 000 kr" in lines
    assert f"  Omklassificeringar: {MINUS}7 000 kr" in lines
    assert f"  Årets avskrivningar: {MINUS}4 000 kr" in lines

  def test_prints_a_negative_amount_that_ends_in_50_ore_a_whole_krona_away_from_zero_like_the_tagged_table(self) -> None:
    # 5 000,50 kr of avskrivningar came in with a reclassified asset: the row is -5 000,50 and prints as -5 001 kr.
    asset = make_asset(acquisition_date="2025-05-01", acquisition_type="reclassification", acquisition_cost=20_000, figures=figures("5000.50"))
    assert amounts(build([asset])[0])["depreciation.omklassificeringar"] == Decimal("-5000.50")
    assert f"  Omklassificeringar: {MINUS}5 001 kr" in self._lines(asset)

  def test_prints_each_figure_as_the_rounding_of_its_own_amount(self) -> None:
    """So the redovisat värde stays the balance sheet post. The document tags every figure to the krona (decimals 0): a row is the
    rounding of its own amount, never an amount adjusted to make a column add up. Four purchases of 10,49 on an opening of 100,49
    therefore print as 100 + 42 and a closing of 142 (142,45), the figure the balance sheet holds."""
    assets = [make_asset(acquisition_cost="100.49"), *(make_asset(acquisition_date="2025-02-01", acquisition_cost="10.49") for _ in range(4))]
    assert amounts(build(assets)[0]) == {"cost.opening": Decimal("100.49"), "cost.inkop": Decimal("41.96"), "cost.closing": Decimal("142.45")}
    assert self._lines(*assets) == [
      "Inventarier, verktyg och installationer",
      "  Ingående anskaffningsvärden: 100 kr",
      "  Inköp: 42 kr",
      "  Utgående anskaffningsvärden: 142 kr",
      "  Redovisat värde: 142 kr",
    ]


class TestNormalizeFixedAssetNoteRowsAndStatedRowIssue:
  def test_keeps_known_posts_and_rows_with_an_amount_in_whole_kronor(self) -> None:
    given = {
      MASKINER: {"cost.omrakningsdifferenser": 1_000.4, "impairment.fusion": 0},
      BYGG: {"depreciation.omrakningsdifferenser": -250.5, "impairment.forsaljningar": 9_000},
    }
    assert normalize_fixed_asset_note_rows(given) == {
      MASKINER: {"cost.omrakningsdifferenser": 1_000},
      BYGG: {"depreciation.omrakningsdifferenser": -251, "impairment.forsaljningar": 9_000},
    }

  def test_drops_what_is_not_a_post_not_a_stated_row_not_a_number_or_an_amount_its_row_cannot_carry(self) -> None:
    given = {
      "AndelarKoncernforetag": {"cost.omrakningsdifferenser": 1},
      "Goodwill": {"cost.fusion": 5, "cost.inkop": 5, "impairment.fusion": -5, "impairment.forsaljningar": -5, "impairment.omklassificeringar": "x"},
      BYGG: None,
    }
    assert [normalize_fixed_asset_note_rows(value) for value in (given, None, [])] == [{}, {}, {}]

  def test_refuses_a_negative_amount_only_on_a_row_whose_standard_label_names_one_direction(self) -> None:
    for row in ("impairment.fusion", "impairment.forsaljningar"):
      assert "positivt belopp" in (stated_row_issue(row, -1) or "")
      assert stated_row_issue(row, 1) is None
    for row in ("impairment.omklassificeringar", "impairment.omrakningsdifferenser", "cost.omrakningsdifferenser", "depreciation.omrakningsdifferenser"):
      assert stated_row_issue(row, -1) is None

  def test_refuses_an_amount_that_is_not_in_whole_kronor(self) -> None:
    assert stated_row_issue("cost.omrakningsdifferenser", 100.5) == "Ange beloppet i hela kronor."
    assert stated_row_issue("cost.omrakningsdifferenser", -100) is None


class TestMergeFixedAssetNoteRows:
  BUILDINGS = {"cost.omrakningsdifferenser": Decimal(100_000), "impairment.fusion": Decimal(50_000)}
  EQUIPMENT = {"depreciation.omrakningsdifferenser": Decimal(20_000)}
  STORED = {BYGG: BUILDINGS, INV: EQUIPMENT}

  def test_changes_only_the_rows_sent(self) -> None:
    """The rest of the post stays."""
    merged = merge_fixed_asset_note_rows(self.STORED, {BYGG: {"cost.omrakningsdifferenser": 250_000}})
    assert merged == {BYGG: {"cost.omrakningsdifferenser": 250_000, "impairment.fusion": 50_000}, INV: self.EQUIPMENT}

  def test_removes_one_row_on_none_and_keeps_the_others_of_the_post(self) -> None:
    merged = merge_fixed_asset_note_rows(self.STORED, {BYGG: {"impairment.fusion": None}})
    assert merged == {BYGG: {"cost.omrakningsdifferenser": 100_000}, INV: self.EQUIPMENT}

  def test_removes_a_row_stated_as_zero_and_the_post_with_its_last_row(self) -> None:
    assert merge_fixed_asset_note_rows(self.STORED, {INV: {"depreciation.omrakningsdifferenser": 0}}) == {BYGG: self.BUILDINGS}

  def test_removes_a_post_on_none_everything_on_a_top_level_none_and_adds_a_new_post(self) -> None:
    merged = merge_fixed_asset_note_rows(self.STORED, {BYGG: None, "Goodwill": {"impairment.omklassificeringar": -5_000}})
    assert merged == {INV: self.EQUIPMENT, "Goodwill": {"impairment.omklassificeringar": -5_000}}
    assert merge_fixed_asset_note_rows(self.STORED, None) == {}

  def test_starts_from_nothing_when_nothing_usable_is_stored(self) -> None:
    assert merge_fixed_asset_note_rows(None, {BYGG: {"cost.omrakningsdifferenser": 1}}) == {BYGG: {"cost.omrakningsdifferenser": 1}}
    assert merge_fixed_asset_note_rows("nonsense", {}) == {}
