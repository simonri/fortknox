"""Nedskrivning (ÅRL 4:5, K3 27), mark and the depreciation start (K3 17.18): the pure cases of
src/lib/bokslut/assets/__tests__/value-adjustments.test.ts. The posting is in test_pg_asset_value_adjustments.py."""

from decimal import Decimal
from typing import Any

import pytest
from api.accounts.bas_reference import BAS_REFERENCE
from api.accounts.sru_mapping import compute_sru_code
from api.bookkeeping.service import AssetValueAdjustmentBlockedError
from api.closing.asset_component_history import ComponentSplit
from api.closing.asset_disposal import AssetDisposalBlockedError, build_asset_disposal_plan
from api.closing.asset_impairment_accounts import ImpairmentAccounts, impairment_accounts_for, is_goodwill
from api.closing.asset_units import plain_asset_unit, uses_unit_engine
from api.closing.asset_value_adjustment_plan import WeightedShare, allocate_by_weight, build_value_adjustment_plan
from api.closing.asset_write_downs import (
  WriteDownMovement,
  effective_adjustments,
  net_written_down,
  register_write_downs_by_account,
  write_down_movement,
  written_down_by_account,
  written_down_by_key,
)
from api.closing.component_depreciation import compute_unit_charge

type Row = dict[str, Any]


def fiscal_year(year: int) -> Row:
  return {"id": f"fp-{year}", "period_start": f"{year}-01-01", "period_end": f"{year}-12-31", "is_closed": False, "locked_at": None}


PERIODS = [fiscal_year(year) for year in range(2024, 2028)]
P2024, P2025, P2026, P2027 = PERIODS


def adjustment(**overrides: Any) -> Row:
  return {
    "id": "adj-1",
    "asset_id": "asset-1",
    "component_id": None,
    "kind": "impairment",
    "adjustment_date": "2026-12-31",
    "amount": Decimal(240_000),
    "accumulated_account": "1118",
    "journal_entry": {"status": "posted"},
    "created_at": "2027-01-10T00:00:00Z",
  } | overrides


WRITTEN_DOWN = {"value_adjustments": [adjustment()]}


def building(**overrides: Any) -> Row:
  return {
    "id": "asset-1",
    "name": "Kontorshus",
    "category": "building",
    "acquisition_date": "2024-01-01",
    "acquisition_cost": Decimal(1_000_000),
    "salvage_value": Decimal(0),
    "useful_life_months": 600,
    "bas_asset_account": "1110",
    "bas_accumulated_account": "1119",
    "bas_expense_account": "7821",
    "disposed_at": None,
    "k3_components": None,
    "components": [],
    "value_adjustments": [],
  } | overrides


def component(id_: str, cost: int, life: int, sort_order: int) -> Row:
  return {
    "id": id_,
    "name": id_.capitalize(),
    "cost": Decimal(cost),
    "useful_life_months": life,
    "salvage_value": Decimal(0),
    "acquisition_date": "2024-01-01",
    "derecognised_at": None,
    "sort_order": sort_order,
    "created_at": "2024-01-01T00:00:00Z",
  }


def yearly(amount: int, *years: int) -> list[Row]:
  return [{"id": f"s-{year}", "fiscal_period_id": f"fp-{year}", "planned_depreciation": Decimal(amount), "journal_entry_id": f"je-{year}"} for year in years]


def plan(asset: Row, schedules: list[Row], *, splits: list[ComponentSplit] | None = None, **overrides: Any) -> Row:
  input_ = {"kind": "impairment", "fiscal_period_id": "fp-2026", "recoverable_amount": Decimal(700_000), "reason": "Marknadsvärdet har fallit."}
  return build_value_adjustment_plan(asset=asset, input_=input_ | overrides, periods=PERIODS, schedules=schedules, splits=splits or [])


def refused(asset: Row, schedules: list[Row], **overrides: Any) -> str:
  with pytest.raises(AssetValueAdjustmentBlockedError) as error:
    plan(asset, schedules, **overrides)
  reason: str = error.value.reason
  return reason


class TestTheRegisterView:
  def test_counts_posted_vouchers_only_net_of_reversals_by_component_and_by_account(self) -> None:
    reversal = adjustment(id="adj-2", kind="impairment_reversal", amount=Decimal(40_000), adjustment_date="2027-12-31")
    undone = adjustment(id="adj-3", amount=Decimal(99_999), journal_entry={"status": "reversed"})
    asset = building(value_adjustments=[adjustment(), reversal, undone])
    assert len(effective_adjustments(asset)) == 2
    assert (net_written_down(asset), net_written_down(asset, "2026-12-31")) == (200_000, 240_000)
    assert written_down_by_key(asset, before="2027-01-01") == {"asset-1": 240_000}
    assert written_down_by_account(asset) == {"1118": 200_000}

  @pytest.mark.parametrize(
    ("category", "own", "accounts"),
    [
      ("building", "1119", ImpairmentAccounts("1118", "7720", "7770")),
      ("equipment", "1229", ImpairmentAccounts("1228", "7732", "7782")),
      # 1249 is a free account with no 1248 in BAS 2026.
      ("vehicle", "1249", ImpairmentAccounts("1228", "7732", "7782")),
      ("immaterial", "1019", ImpairmentAccounts("1018", "7710", "7760")),
      ("land", "1118", ImpairmentAccounts("1118", "7720", "7770")),
      # Förbättringsutgifter på annans fastighet: BAS 2026 has no 1128, and the category's 1118 sits in another
      # balance-sheet post (Byggnader och mark).
      ("building", "1129", ImpairmentAccounts("1128", "7720", "7770")),
    ],
  )
  def test_books_on_the_12x8_beside_the_assets_12x9_else_the_categorys(self, category: str, own: str, accounts: ImpairmentAccounts) -> None:
    assert impairment_accounts_for({"category": category, "bas_accumulated_account": own}) == accounts

  def test_goodwill_is_1070_to_1079(self) -> None:
    assert (is_goodwill({"bas_asset_account": "1070"}), is_goodwill({"bas_asset_account": "1090"})) == (True, False)

  def test_keeps_every_write_down_in_the_balance_sheet_post_of_the_assets_accumulated_depreciation(self) -> None:
    categories = ("immaterial", "building", "land", "land_improvement", "machinery", "equipment", "vehicle", "computer", "other_tangible")
    numbers = [account["account_number"] for account in BAS_REFERENCE if "1000" <= account["account_number"] <= "1299" and account["account_number"][-1] == "9"]
    assert len(numbers) > 10
    elsewhere = [
      (own, category)
      for own in numbers
      for category in categories
      if compute_sru_code(impairment_accounts_for({"category": category, "bas_accumulated_account": own}).accumulated) != compute_sru_code(own)
    ]
    assert elsewhere == []


class TestTheUnitEngine:
  def charge(self, asset: Row, period: Row, *, posted: int = 0, written_down: int = 0) -> Decimal:
    unit = plain_asset_unit(asset, period["period_start"], posted=Decimal(posted), written_down=Decimal(written_down), is_complete=lambda _: True)
    return compute_unit_charge(unit, period).amount

  def test_plans_only_the_assets_the_asset_level_path_cannot(self) -> None:
    assert not uses_unit_engine(building())
    assert uses_unit_engine(building(category="land", useful_life_months=0))
    assert uses_unit_engine(building(depreciation_start_date="2024-04-01"))
    assert not uses_unit_engine(building(depreciation_start_date="2024-01-01"))
    assert uses_unit_engine(building(**WRITTEN_DOWN))
    assert not uses_unit_engine(building(value_adjustments=[adjustment(journal_entry={"status": "reversed"})]))

  def test_never_depreciates_mark(self) -> None:
    land = building(category="land", useful_life_months=0, bas_asset_account="1130", bas_accumulated_account="1118")
    assert plain_asset_unit(land, "2026-01-01", posted=Decimal(0), written_down=Decimal(0), is_complete=lambda _: True).useful_life_months is None
    assert self.charge(land, P2026) == 0

  def test_starts_the_plan_on_the_start_date_and_runs_the_full_life_from_it(self) -> None:
    # 60 000 over 60 months from 1 July: 184 of 2024's 366 days.
    asset = building(acquisition_cost=Decimal(60_000), useful_life_months=60, depreciation_start_date="2024-07-01")
    assert self.charge(asset, P2024) == 6_033

  def test_spreads_what_is_left_after_a_write_down_over_the_remaining_life(self) -> None:
    # 1 000 000 over 50 years, 60 000 posted 2024-2026, 240 000 written down at 2026-12-31: 700 000 over the 564 months left.
    assert self.charge(building(**WRITTEN_DOWN), P2027, posted=60_000, written_down=240_000) == 14_894


def test_allocates_by_weight_in_ore_within_each_cap_summing_exactly() -> None:
  shares = allocate_by_weight(100_000, [WeightedShare("tak", Decimal(176_000), Decimal(176_000)), WeightedShare("stomme", Decimal(776_000), Decimal(776_000))])
  assert shares == {"tak": Decimal("18487.39"), "stomme": Decimal("81512.61")}


class TestPreview:
  def test_writes_the_carrying_amount_down_to_the_recoverable_amount_on_the_balansdag(self) -> None:
    preview = plan(building(), yearly(20_000, 2024, 2025, 2026))
    keys = ("adjustment_date", "carrying_amount_before", "amount", "carrying_amount_after", "expense_account", "accumulated_account")
    assert tuple(preview[key] for key in keys) == ("2026-12-31", 940_000, 240_000, 700_000, "7720", "1118")
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in preview["lines"]] == [("7720", 240_000, 0), ("1118", 0, 240_000)]
    assert "components" not in preview

  def test_wants_the_years_depreciation_posted_first(self) -> None:
    assert refused(building(), yearly(20_000, 2024, 2025)) == "year_not_depreciated"

  def test_refuses_when_an_earlier_year_is_missing_from_the_register(self) -> None:
    assert refused(building(), yearly(20_000, 2025, 2026)) == "history_incomplete"

  def test_refuses_when_the_recoverable_amount_is_not_lower(self) -> None:
    assert refused(building(), yearly(20_000, 2024, 2025, 2026), recoverable_amount=Decimal(950_000)) == "no_write_down"

  def test_reverses_at_most_to_the_carrying_amount_without_the_write_down(self) -> None:
    schedules = yearly(20_000, 2024, 2025, 2026) + yearly(14_894, 2027)
    given = {"kind": "impairment_reversal", "fiscal_period_id": "fp-2027", "recoverable_amount": Decimal(1_000_000)}
    preview = plan(building(**WRITTEN_DOWN), schedules, **given)
    # Without the write-down: 1 000 000 - 4 x 20 000 = 920 000; carried at 1 000 000 - 74 894 - 240 000 = 685 106 (K3 27.15).
    assert preview["amount"] == 234_894
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in preview["lines"]] == [("1118", 234_894, 0), ("7770", 0, 234_894)]

  def test_never_reverses_a_goodwill_write_down(self) -> None:
    goodwill = building(
      category="immaterial", bas_asset_account="1070", bas_accumulated_account="1079", value_adjustments=[adjustment(accumulated_account="1078")]
    )
    assert refused(goodwill, [], kind="impairment_reversal", fiscal_period_id="fp-2027", recoverable_amount=Decimal(1_000_000)) == "goodwill_reversal"

  def test_spreads_a_component_assets_write_down_by_carrying_amount(self) -> None:
    asset = building(components=[component("tak", 200_000, 300, 0), component("stomme", 800_000, 1200, 1)])
    schedules = yearly(16_000, 2024, 2025, 2026)
    splits = [ComponentSplit(row["id"], key, Decimal(8_000)) for row in schedules for key in ("tak", "stomme")]
    preview = plan(asset, schedules, splits=splits, recoverable_amount=Decimal(852_000))
    assert preview["amount"] == 100_000
    # K3 27.13 b.
    assert preview["components"] == [
      {"component_id": "tak", "name": "Tak", "amount": Decimal("18487.39")},
      {"component_id": "stomme", "name": "Stomme", "amount": Decimal("81512.61")},
    ]


class TestTheDisposalOfAWrittenDownAsset:
  def dispose(self, on: str, period: Row, schedules: list[Row]) -> Row:
    scrap = {"disposal_type": "scrap", "disposed_at": on, "disposed_proceeds": Decimal(0), "fiscal_period_id": period["id"]}
    scrap |= {"jamkning_original_input_vat": Decimal(0), "jamkning_original_deduction_percent": Decimal(0)}
    return build_asset_disposal_plan(
      proceeds_account="1930", asset=building(**WRITTEN_DOWN), input_=scrap, fiscal_period=period, periods=PERIODS, schedules=schedules
    )

  def test_clears_the_write_down_from_12x8_and_takes_it_out_of_the_book_value(self) -> None:
    disposal = self.dispose("2027-12-31", P2027, yearly(20_000, 2024, 2025, 2026))
    # The year's charge after the write-down: 700 000 over 564 months.
    assert (disposal["written_down"], disposal["current_depreciation"]) == (240_000, 14_894)
    assert ("1118", 240_000) in [(line["account_number"], line["debit_amount"]) for line in disposal["lines"]]
    # Book value 1 000 000 - 74 894 - 240 000, all lost on a scrap.
    assert disposal["gain_or_loss"] == -685_106

  def test_refuses_a_disposal_dated_before_a_posted_write_down(self) -> None:
    with pytest.raises(AssetDisposalBlockedError) as error:
      self.dispose("2026-06-30", P2026, yearly(20_000, 2024, 2025))
    assert error.value.reason == "later_value_adjustment"


class TestTheAssetNote:
  def test_gives_the_years_write_downs_reversals_and_disposal(self) -> None:
    reversal = adjustment(id="adj-2", kind="impairment_reversal", amount=Decimal(40_000), adjustment_date="2027-12-31")
    asset = building(value_adjustments=[adjustment(), reversal, adjustment(id="adj-3", amount=Decimal(10_000), adjustment_date="2027-12-31")])
    zero = Decimal(0)
    in_2027 = WriteDownMovement(Decimal(240_000), Decimal(10_000), Decimal(40_000), zero, Decimal(210_000))
    assert write_down_movement(asset, "2027-01-01", "2027-12-31") == in_2027
    disposed = WriteDownMovement(Decimal(210_000), zero, zero, Decimal(210_000), zero)
    assert write_down_movement(asset | {"disposed_at": "2028-03-31"}, "2028-01-01", "2028-12-31") == disposed

  def test_sums_the_registers_write_downs_per_accumulated_account_and_skips_an_asset_gone_before_the_year(self) -> None:
    def row(account: str, kind: str, day: str, amount: int) -> Row:
      return adjustment(accumulated_account=account, kind=kind, adjustment_date=day, amount=Decimal(amount))

    assets: list[Row] = [
      {
        "id": "a",
        "disposed_at": None,
        "value_adjustments": [row("1218", "impairment", "2024-06-30", 10_000), row("1218", "impairment_reversal", "2025-06-30", 4_000)],
      },
      {
        "id": "b",
        "disposed_at": None,
        "value_adjustments": [row("1218", "impairment", "2025-03-31", 6_000), row("1118", "impairment", "2025-03-31", 1_000)],
      },
      {"id": "c", "disposed_at": "2024-12-31", "value_adjustments": [row("1218", "impairment", "2023-06-30", 9_000)]},
    ]
    zero = Decimal(0)
    assert register_write_downs_by_account(assets, "2025-01-01", "2025-12-31") == {
      "1218": WriteDownMovement(Decimal(10_000), Decimal(6_000), Decimal(4_000), zero, Decimal(12_000)),
      "1118": WriteDownMovement(zero, Decimal(1_000), zero, zero, Decimal(1_000)),
    }
