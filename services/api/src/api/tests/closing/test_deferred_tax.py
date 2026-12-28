"""Uppskjuten skatt, BFNAR 2012:1 kap. 29 (src/lib/bokslut/tax-provision/__tests__/deferred-tax.test.ts, its 10 cases without a
database): temporary differences (29.14), the deferred tax at the rate (29.25), net presentation on 2240/1370 (29.32) with the
change on 8940 (29.22), and a loss carried forward only when recognised (29.29)."""

from decimal import Decimal
from typing import Any

from api.closing.deferred_tax import DeferredTaxAssessmentSchema, closing_deficit_of, deferred_tax_items
from api.closing.deferred_tax_rules import (
  DeferredTaxBalances,
  TemporaryDifferenceInput,
  deferred_tax_item,
  deferred_tax_posting,
  loss_carryforward_difference,
  temporary_difference,
)
from api.common.zod import safe_parse

NOTHING: dict[str, Any] = {"loss_recognised": False, "loss_reason": None, "manual_items": []}


def balances(liability: int, asset: int) -> DeferredTaxBalances:
  return DeferredTaxBalances(Decimal(liability), Decimal(asset))


def booked(lines: list[dict[str, Any]]) -> list[tuple[str, Decimal, Decimal]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines]


class TestTemporaryDifferences:
  """K3 29.14."""

  def test_an_asset_above_its_tax_value_is_taxable_and_below_deductible_the_reverse_for_a_liability(self) -> None:
    def difference(nature: Any, carrying_amount: int, tax_value: int) -> Decimal:
      return temporary_difference(TemporaryDifferenceInput("manual", "Post", nature, Decimal(carrying_amount), Decimal(tax_value)))

    assert difference("asset", 900_000, 800_000) == 100_000
    assert difference("asset", 700_000, 800_000) == -100_000
    assert difference("liability", 50_000, 0) == -50_000

  def test_gives_the_deferred_tax_at_the_rate_a_loss_carried_forward_as_a_deductible_difference(self) -> None:
    item = deferred_tax_item(TemporaryDifferenceInput("manual", " Byggnad ", "asset", Decimal(900_000), Decimal(800_000)), 0.206)
    assert item == {
      "kind": "manual",
      "label": "Byggnad",
      "carrying_amount": 900_000,
      "tax_value": 800_000,
      "temporary_difference": 100_000,
      "tax_rate": Decimal("0.206"),
      "deferred_tax": 20_600,
    }
    assert deferred_tax_item(loss_carryforward_difference(Decimal(250_000)), 0.206)["deferred_tax"] == -51_500


class TestTheVoucher:
  """K3 29.22, 29.32."""

  def test_books_a_new_asset_on_1370_against_8940(self) -> None:
    posting = deferred_tax_posting(balances(0, 0), Decimal(-20_600))
    assert (posting.opening, posting.closing, posting.change) == (0, -20_600, -20_600)
    assert booked(posting.lines) == [("8940", 0, 20_600), ("1370", 20_600, 0)]

  def test_moves_a_liability_to_an_asset_presented_net(self) -> None:
    posting = deferred_tax_posting(balances(10_000, 0), Decimal(-5_000))
    assert posting.change == -15_000
    assert booked(posting.lines) == [("8940", 0, 15_000), ("2240", 10_000, 0), ("1370", 5_000, 0)]

  def test_nets_a_gross_balance_without_touching_the_result_and_posts_nothing_when_it_already_stands(self) -> None:
    netting = deferred_tax_posting(balances(8_000, 3_000), Decimal(5_000))
    assert netting.change == 0
    assert booked(netting.lines) == [("2240", 3_000, 0), ("1370", 0, 3_000)]
    assert deferred_tax_posting(balances(5_000, 0), Decimal(5_000)).lines == []


class TestTheYearsDifferences:
  def test_recognises_the_loss_only_when_judged_recoverable_and_takes_the_manual_ones(self) -> None:
    manual = {"label": "Garantiavsättning", "nature": "liability", "carrying_amount": Decimal(40_000), "tax_value": Decimal(0)}
    assert deferred_tax_items(NOTHING, Decimal(100_000)) == []
    items = deferred_tax_items({"loss_recognised": True, "loss_reason": "Ny storkund", "manual_items": [manual]}, Decimal(100_000))
    assert [(item["kind"], item["deferred_tax"]) for item in items] == [("loss_carryforward", -20_600), ("manual", -8_240)]

  def test_carries_the_29_29_reason_onto_the_loss_item(self) -> None:
    # The snapshot commit_deferred_tax keeps.
    [loss] = deferred_tax_items({"loss_recognised": True, "loss_reason": "  Ny storkund  ", "manual_items": []}, Decimal(100_000))
    assert (loss["kind"], loss["reason"]) == ("loss_carryforward", "Ny storkund")
    warranty = {"label": "Garanti", "nature": "liability", "carrying_amount": Decimal(10_000), "tax_value": Decimal(0)}
    [manual] = deferred_tax_items({**NOTHING, "manual_items": [warranty]}, Decimal(0))
    assert "reason" not in manual

  def test_takes_a_buildings_carrying_amount_against_its_tax_value_on_the_tax_plan(self) -> None:
    office = TemporaryDifferenceInput("building", "Kontorshus", "asset", Decimal(900_000), Decimal(860_000))
    [item] = deferred_tax_items(NOTHING, Decimal(0), 0.206, [office])
    assert (item["kind"], item["temporary_difference"], item["deferred_tax"]) == ("building", 40_000, 8_240)

  def test_reads_the_closing_underskott_off_the_bolagsskatt_computation(self) -> None:
    assert closing_deficit_of({"computation": {"taxableResult": Decimal("-125000.5")}}) == Decimal("125000.5")
    assert closing_deficit_of({"computation": {"taxableResult": 40_000}}) == 0
    assert closing_deficit_of(None) == 0

  def test_wants_a_reason_to_recognise_a_loss(self) -> None:
    # K3 29.29
    recognised = {"loss_recognised": True, "manual_items": []}
    assert not safe_parse(DeferredTaxAssessmentSchema, recognised).success
    assert safe_parse(DeferredTaxAssessmentSchema, {**recognised, "loss_reason": "Ny storkund"}).success
