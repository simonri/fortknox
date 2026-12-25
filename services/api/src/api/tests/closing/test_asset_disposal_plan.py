"""What a disposal books and the jämkning of input VAT: ports of src/lib/bokslut/assets/__tests__/asset-disposal-plan.test.ts
(previewAssetDisposal is in test_pg_asset_disposal_service.py), component-disposal.test.ts, jamkning.test.ts and the
disposal case of opening-depreciation.test.ts. Golden parity: tests/parity/closing/test_parity_closing_api04_disposal.py."""

from decimal import Decimal
from typing import Any

import pytest
from api.closing.asset_component_history import ComponentSplit
from api.closing.asset_disposal import (
  AssetAdjustmentDocumentRequiredError,
  AssetBusinessTransferConfirmationRequiredError,
  AssetDisposalBlockedError,
  build_asset_disposal_plan,
)
from api.closing.asset_jamkning import assess_jamkning, assess_jamkning_eligibility

PERIOD = {"id": "period-2026", "period_start": "2026-01-01", "period_end": "2026-12-31"}
PERIODS = [{"id": f"period-{year}", "period_start": f"{year}-01-01"} for year in (2025, 2026, 2027)]
MACHINE = {
  "id": "asset-1",
  "name": "Machine",
  "category": "equipment",
  "acquisition_date": "2025-01-01",
  "acquisition_cost": Decimal(100_000),
  "salvage_value": Decimal(0),
  "useful_life_months": 60,
  "bas_asset_account": "1220",
  "bas_accumulated_account": "1229",
  "bas_expense_account": "7832",
  "disposed_at": None,
  "k3_components": None,
}
SALE = {
  "disposal_type": "sale",
  "disposed_at": "2026-06-30",
  "disposed_proceeds": Decimal(100_000),
  "fiscal_period_id": PERIOD["id"],
  "vat_treatment": "standard_25",
}
SCRAP = {"disposal_type": "scrap", "disposed_at": "2026-06-30", "disposed_proceeds": Decimal(0), "fiscal_period_id": PERIOD["id"]}
TRANSFER = {**SCRAP, "disposal_type": "business_transfer", "disposed_proceeds": Decimal(100_000)}


def posted(period: str, amount: int, entry: str | None = "entry") -> dict[str, Any]:
  return {"id": f"schedule-{period}", "fiscal_period_id": period, "planned_depreciation": Decimal(amount), "journal_entry_id": entry}


def build(input_: dict[str, Any] = SALE, *, asset: dict[str, Any] | None = None, schedules: list[dict[str, Any]] | None = None) -> dict[str, Any]:
  return build_asset_disposal_plan(
    asset={**MACHINE, **(asset or {})},
    proceeds_account="1930",
    input_=input_,
    fiscal_period=PERIOD,
    periods=PERIODS,
    schedules=[posted("period-2025", 20_000)] if schedules is None else schedules,
  )


def booked(plan: dict[str, Any]) -> list[tuple[str, Decimal]]:
  """(account, debit less credit) per line."""
  return [(line["account_number"], line["debit_amount"] - line["credit_amount"]) for line in plan["lines"]]


class TestBuildAssetDisposalPlan:
  def test_books_depreciation_through_the_disposal_date_before_removing_the_asset(self) -> None:
    plan = build()
    assert (plan["current_depreciation"], plan["accumulated_depreciation"]) == (9_918, 29_918)
    assert booked(plan)[:4] == [("7832", 9_918), ("1229", -9_918), ("1229", 29_918), ("1220", -100_000)]
    assert sum(amount for _, amount in booked(plan)) == 0

  def test_derives_25_percent_output_vat_from_gross_proceeds_on_the_server(self) -> None:
    plan = build({**SALE, "disposed_proceeds": Decimal(125_000)})
    assert plan["proceeds_vat"] == 25_000
    assert {("1930", 125_000), ("2611", -25_000)} <= set(booked(plan))

  @pytest.mark.parametrize(
    ("category", "gain", "loss", "accounts"),
    [
      ("immaterial", "3971", "7971", ("1010", "1019", "7810")),
      ("building", "3972", "7972", ("1110", "1119", "7821")),
      ("land_improvement", "3972", "7972", ("1110", "1119", "7821")),
      ("equipment", "3973", "7973", ("1220", "1229", "7832")),
    ],
  )
  def test_uses_the_bas_disposal_pair_of_the_category(self, category: str, gain: str, loss: str, accounts: tuple[str, str, str]) -> None:
    asset = {"category": category, **dict(zip(("bas_asset_account", "bas_accumulated_account", "bas_expense_account"), accounts, strict=True))}
    sold = build({**SALE, "disposed_proceeds": Decimal(125_000)}, asset={**asset, "acquisition_cost": Decimal(20_000)}, schedules=[])
    scrapped = build(SCRAP, asset=asset, schedules=[])
    assert dict(booked(sold))[gain] < 0
    assert dict(booked(scrapped))[loss] > 0

  def test_fully_clears_a_fully_depreciated_asset_on_scrapping(self) -> None:
    plan = build(SCRAP, asset={"acquisition_date": "2021-01-01"}, schedules=[posted("period-2025", 100_000)])
    assert plan["gain_or_loss"] == 0
    assert booked(plan) == [("1229", 100_000), ("1220", -100_000)]

  def test_refuses_disposal_when_a_later_period_already_has_posted_depreciation(self) -> None:
    with pytest.raises(AssetDisposalBlockedError, match="later_depreciation_posted"):
      build(schedules=[posted("period-2027", 20_000)])

  def test_refuses_to_overwrite_a_mismatched_posted_current_period_schedule(self) -> None:
    with pytest.raises(AssetDisposalBlockedError, match="current_depreciation_mismatch"):
      build(schedules=[posted("period-2026", 20_000)])

  def test_books_negative_vat_adjustment_to_6999_and_2641(self) -> None:
    given = {**SALE, "vat_treatment": "exempt", "jamkning_original_input_vat": Decimal(75_000), "jamkning_original_deduction_percent": 100}
    plan = build(given, asset={"acquisition_cost": Decimal(300_000)})
    assert (plan["jamkning"]["direction"], plan["jamkning"]["amount"]) == ("decrease", 60_000)
    assert {("6999", 60_000), ("2641", -60_000)} <= set(booked(plan))

  def test_requires_explicit_ml_5_38_confirmation_for_a_business_transfer(self) -> None:
    with pytest.raises(AssetBusinessTransferConfirmationRequiredError):
      build(TRANSFER)

  def test_requires_an_adjustment_document_when_an_investment_good_obligation_transfers(self) -> None:
    given = {
      **TRANSFER,
      "business_transfer_confirmed": True,
      "jamkning_original_input_vat": Decimal(50_000),
      "jamkning_original_deduction_percent": 100,
    }
    machine = {"acquisition_cost": Decimal(300_000)}
    with pytest.raises(AssetAdjustmentDocumentRequiredError):
      build(given, asset=machine)
    assert build({**given, "adjustment_document_confirmed": True}, asset=machine)["jamkning"]["direction"] == "transferred"

  def test_clears_the_opening_amount_from_12x9_together_with_the_depreciation_booked_here(self) -> None:
    year = {"id": "p2025", "period_start": "2025-01-01", "period_end": "2025-12-31"}
    plan = build_asset_disposal_plan(
      asset={**MACHINE, "acquisition_date": "2022-01-01", "opening_accumulated_depreciation": Decimal(60_000), "opening_depreciation_date": "2024-12-31"},
      proceeds_account="1930",
      input_={**SCRAP, "disposed_at": "2025-06-30", "fiscal_period_id": "p2025"},
      fiscal_period=year,
      periods=[{"id": "p2025", "period_start": "2025-01-01"}],
      schedules=[],
    )
    # 20 000 x 181/365 through the disposal date.
    assert (plan["current_depreciation"], plan["accumulated_depreciation"], plan["gain_or_loss"]) == (9_918, 69_918, -30_082)
    assert {("1229", 69_918), ("1220", -100_000)} <= set(booked(plan))
    assert sum(amount for _, amount in booked(plan)) == 0


class TestDisposalOfAComponentAsset:
  """K3 17.21-17.22: every active component's accumulated depreciation leaves the books, its opening included, plus the
  year's charge to the disposal date per component; a component replaced earlier left with its own voucher."""

  def component(self, **overrides: Any) -> dict[str, Any]:
    return {
      "id": "tak",
      "name": "Tak",
      "cost": Decimal(200_000),
      "useful_life_months": 300,
      "salvage_value": Decimal(0),
      "acquisition_date": "2020-01-01",
      "depreciation_start_date": None,
      "opening_accumulated_depreciation": Decimal(40_000),
      "opening_depreciation_date": "2024-12-31",
      "derecognised_at": None,
      "sort_order": 0,
      "created_at": "2025-01-01T00:00:00Z",
      **overrides,
    }

  def scrap(self, components: list[dict[str, Any]], disposed_at: str, posted_2025: dict[str, int]) -> dict[str, Any]:
    return build_asset_disposal_plan(
      asset={
        "id": "a",
        "name": "Fastighet",
        "category": "building",
        "acquisition_date": "2020-01-01",
        "acquisition_cost": Decimal(1_000_000),
        "useful_life_months": 600,
        "bas_asset_account": "1110",
        "bas_accumulated_account": "1119",
        "bas_expense_account": "7821",
        # The asset-level opening is the components' projection: never read here.
        "opening_accumulated_depreciation": Decimal(80_000),
        "opening_depreciation_date": "2024-12-31",
        "components": components,
      },
      proceeds_account="1930",
      input_={**SCRAP, "disposed_at": disposed_at, "jamkning_original_input_vat": Decimal(0), "jamkning_original_deduction_percent": 0},
      fiscal_period=PERIOD,
      periods=[{"id": "period-2025", "period_start": "2025-01-01", "period_end": "2025-12-31"}, PERIOD],
      schedules=[posted("period-2025", sum(posted_2025.values()))],
      component_splits=[ComponentSplit("schedule-period-2025", component_id, Decimal(amount)) for component_id, amount in posted_2025.items()],
    )

  def test_clears_each_components_opening_posted_split_and_the_charge_to_the_disposal_date(self) -> None:
    frame = self.component(id="stomme", name="Stomme", cost=Decimal(800_000), useful_life_months=1200, sort_order=1)
    plan = self.scrap([self.component(), frame], "2026-06-30", {"tak": 8_000, "stomme": 7_000})
    assert [part["component_id"] for part in plan["components"]] == ["tak", "stomme"]
    charge = sum(part["amount"] for part in plan["components"])
    assert plan["current_depreciation"] == charge > 0
    assert plan["accumulated_depreciation"] == 40_000 + 8_000 + 40_000 + 7_000 + charge
    assert {("1110", -1_000_000), ("1119", plan["accumulated_depreciation"])} <= set(booked(plan))
    assert plan["gain_or_loss"] == -(1_000_000 - plan["accumulated_depreciation"])

  def test_does_not_clear_a_component_replaced_earlier(self) -> None:
    replaced = self.component(derecognised_at="2025-06-30", derecognition_journal_entry_id="je-r")
    new = self.component(id="nytt", name="Nytt tak", opening_accumulated_depreciation=Decimal(0), opening_depreciation_date=None, acquisition_date="2025-06-30")
    plan = self.scrap([replaced, new], "2026-01-01", {"nytt": 4_000})
    assert ("1110", -200_000) in booked(plan)
    assert plan["accumulated_depreciation"] == 4_000 + plan["current_depreciation"]


class TestJamkningEligibility:
  def test_counts_the_acquisition_and_disposal_tax_years_for_movable_property(self) -> None:
    result = assess_jamkning_eligibility(acquisition_date="2023-11-30", disposal_date="2026-01-02", category="equipment")
    assert (result["total_years"], result["elapsed_years"], result["remaining_years"]) == (5, 3, 2)

  def test_uses_ten_years_and_the_higher_threshold_for_real_property(self) -> None:
    result = assess_jamkning_eligibility(acquisition_date="2023-01-01", disposal_date="2026-12-31", bas_asset_account="1110")
    assert (result["total_years"], result["remaining_years"], result["threshold"]) == (10, 7, 100_000)


class TestAssessJamkning:
  @pytest.mark.parametrize(
    ("given", "expected"),
    [
      pytest.param(
        {
          "acquisition_date": "2023-01-01",
          "disposal_date": "2025-06-30",
          "original_input_vat": 100_000,
          "original_deduction_percent": 40,
          "vat_treatment": "standard_25",
          "net_proceeds": 1_000_000,
        },
        {"direction": "increase", "remaining_years": 3, "amount": 36_000, "capped": False},
        id="a positive adjustment from total original VAT",
      ),
      pytest.param(
        {
          "acquisition_date": "2025-01-01",
          "disposal_date": "2025-12-31",
          "original_input_vat": 100_000,
          "original_deduction_percent": 0,
          "vat_treatment": "standard_25",
          "net_proceeds": 40_000,
        },
        {"direction": "increase", "amount": 10_000, "capped": True},
        id="a positive movable-property adjustment capped at 25 percent of net proceeds",
      ),
      pytest.param(
        {
          "acquisition_date": "2024-01-01",
          "disposal_date": "2026-01-01",
          "category": "machinery",
          "original_input_vat": 75_000,
          "vat_treatment": "exempt",
          "net_proceeds": 200_000,
        },
        {"direction": "decrease", "remaining_years": 3, "amount": 45_000},
        id="a negative adjustment for an exempt sale",
      ),
      pytest.param(
        {"original_input_vat": 49_999, "vat_treatment": "exempt"},
        {"direction": "none", "amount": 0, "reason": "below_threshold"},
        id="no adjustment below the investment-good threshold",
      ),
      pytest.param(
        {"disposal_type": "business_transfer"},
        {"direction": "transferred", "amount": 0, "reason": "transferred"},
        id="the obligation transfers in a qualifying business transfer",
      ),
      pytest.param({"disposal_type": "scrap"}, {"direction": "none", "amount": 0, "reason": "scrap"}, id="no adjustment of a scrapped asset"),
    ],
  )
  def test_assesses(self, given: dict[str, Any], expected: dict[str, Any]) -> None:
    base = {
      "acquisition_date": "2026-01-01",
      "disposal_date": "2026-06-30",
      "category": "equipment",
      "original_input_vat": 50_000,
      "original_deduction_percent": 100,
      "disposal_type": "sale",
    }
    result = assess_jamkning(**{**base, **given})
    assert {key: result[key] for key in expected} == expected
