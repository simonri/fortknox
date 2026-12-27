"""Port of src/lib/invoices/__tests__/migrated-deduction-plan.test.ts, over an invoice of 8 000 net + 2 000 moms = 10 000. The
work row is 6 000 + 1 500 moms, so a 50 % RUT deduction is 3 750 and the buyer's share 6 250."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from api.invoices.migrated_deduction_plan import (
  ApplyPlan,
  DoubleRequestPlan,
  MigratedDeductionPlan,
  PlanExpected,
  PlanInvoice,
  PlanItem,
  PlannedItemDeduction,
  ReviewPlan,
  SkipPlan,
  StatusOnlyPlan,
  plan_migrated_deduction,
  spread_deduction,
)

TODAY = "2026-10-14"
NOW = datetime(2026, 10, 14, 10, tzinfo=UTC)
# A Luhn-valid test personnummer.
BUYER = "19121212-1212"


def item(id_: str, order: int, quantity: int, unit: str, net: int, vat: int, line_type: str = "product") -> PlanItem:
  return PlanItem(id_, order, Decimal(quantity), unit, Decimal(net), Decimal(vat), line_type)


ITEMS = (item("item-work", 1, 12, "tim", 6000, 1500), item("item-material", 2, 1, "st", 2000, 500), item("item-text", 3, 0, "st", 0, 0, "text"))
BY_THE_PIECE = (replace(ITEMS[0], unit="st"), *ITEMS[1:])


def invoice(paid: int = 0, **overrides: Any) -> PlanInvoice:
  base = PlanInvoice(
    id="inv-1",
    invoice_number="1042",
    status="sent",
    currency="SEK",
    total=Decimal(10000),
    paid_amount=Decimal(paid),
    deduction_total=Decimal(0),
    items=ITEMS,
    payment_count=0,
    reclassification_voucher_id=None,
  )
  return replace(base, **overrides)


def line(amount: float, **work: Any) -> dict[str, Any]:
  return {"id": "1", "lineExtensionAmount": {"value": amount, "currencyCode": "SEK"}, **({"householdWork": work} if work else {})}


def rows(work_type: str | None = "STAD", amount: float = 6000, **work: Any) -> list[dict[str, Any]]:
  return [line(amount, workType=work_type, providerWorkType="9", **work), line(2000), line(0)]


def dto(*, lines: Sequence[dict[str, Any]] | None = None, remaining: float = 10000, payment_date: str | None = None, **deduction: Any) -> dict[str, Any]:
  return {
    "id": "visma-1",
    "lines": rows(hours=12) if lines is None else lines,
    "paymentStatus": {"paid": False, "balance": {"value": remaining, "currencyCode": "SEK"}, "lastPaymentDate": payment_date, "source": "enum"},
    "householdDeduction": {"kind": "rut", "amount": 3750, "buyers": [{"personnummer": BUYER, "amount": 3750}], "providerState": "open", **deduction},
  }


def without_deduction() -> dict[str, Any]:
  return {**dto(), "householdDeduction": None}


def plan(inv: PlanInvoice, source: dict[str, Any], today: str = TODAY) -> MigratedDeductionPlan:
  return plan_migrated_deduction(inv, source, today=today, now=NOW)


def applied(inv: PlanInvoice, source: dict[str, Any], today: str = TODAY) -> ApplyPlan:
  result = plan(inv, source, today)
  assert isinstance(result, ApplyPlan)
  return result


def reviewed(inv: PlanInvoice, source: dict[str, Any]) -> ReviewPlan:
  result = plan(inv, source)
  assert isinstance(result, ReviewPlan)
  assert result.invoice_id == "inv-1"
  return result


class TestNotYetRequestedAtTheProvider:
  def test_buyer_paid_nothing_apply_status_unchanged(self) -> None:
    assert plan(invoice(), dto()) == ApplyPlan(
      invoice_id="inv-1",
      deduction_type="rut",
      deduction_total=Decimal(3750),
      personnummer="191212121212",
      paid_on=None,
      resulting_status="sent",
      expected=PlanExpected(status="sent", total=Decimal(10000), paid_amount=Decimal(0), payment_count=0, item_count=3),
      items=(PlannedItemDeduction("item-work", Decimal(6000), Decimal(1500), Decimal(3750), Decimal(12), "STAD"),),
      reuse_voucher_id=None,
    )
    assert applied(invoice(status="overdue"), dto()).resulting_status == "overdue"

  def test_buyer_paid_part_of_their_share_partially_paid_no_payment_date(self) -> None:
    result = applied(invoice(1000), dto(remaining=9000))
    assert (result.resulting_status, result.paid_on, result.expected.paid_amount) == ("partially_paid", None, 1000)

  def test_buyer_paid_their_whole_share_paid_on_the_provider_payment_date(self) -> None:
    result = applied(invoice(6250), dto(remaining=3750, payment_date="2026-09-01T00:00:00"))
    assert (result.resulting_status, result.paid_on) == ("paid", "2026-09-01")

  def test_whole_share_paid_but_the_provider_remaining_differs(self) -> None:
    result = reviewed(invoice(6250), dto(remaining=3000, payment_date="2026-09-01"))
    assert (result.reason, result.deduction_type, result.deduction_total) == ("provider_remaining_differs", "rut", 3750)

  def test_whole_share_paid_in_a_year_whose_begaran_deadline_has_passed(self) -> None:
    source = dto(remaining=3750, payment_date="2025-06-01")
    result = reviewed(invoice(6250), source)
    assert (result.reason, result.paid_on) == ("past_deadline", "2025-06-01")
    # 31 January the year after is still in time.
    assert applied(invoice(6250), source, today="2026-01-31").resulting_status == "paid"

  @pytest.mark.parametrize("payment_date", [None, "2026-10-15"])
  def test_whole_share_paid_without_a_payment_date_or_with_one_to_come(self, payment_date: str | None) -> None:
    assert reviewed(invoice(6250), dto(remaining=3750, payment_date=payment_date)).reason == "payment_date_missing"


class TestRequestedOrRefusedAtTheProviderOrNoDeduction:
  @pytest.mark.parametrize(("state", "reason"), [("requested", "requested_at_provider"), ("rejected", "rejected_at_provider")])
  def test_never_applied_only_the_status_repair(self, state: str, reason: Any) -> None:
    assert plan(invoice(), dto(providerState=state)) == SkipPlan("inv-1", reason)
    repair = plan(invoice(6250), dto(providerState=state))
    assert isinstance(repair, StatusOnlyPlan)
    assert (repair.expected.status, repair.expected.paid_amount) == ("sent", 6250)

  def test_no_deduction_a_part_paid_import_is_repaired_anything_else_left_alone(self) -> None:
    assert isinstance(plan(invoice(500), without_deduction()), StatusOnlyPlan)
    assert plan(invoice(), without_deduction()) == SkipPlan("inv-1", "no_deduction")
    # Already partially_paid needs no repair.
    assert plan(invoice(500, status="partially_paid"), without_deduction()) == SkipPlan("inv-1", "no_deduction")

  def test_a_paid_or_credited_invoice_is_not_open(self) -> None:
    assert plan(invoice(10000, status="paid"), dto()) == SkipPlan("inv-1", "not_open")


class TestSentToReview:
  @pytest.mark.parametrize(
    ("source", "reason"),
    [
      pytest.param(dto(buyers=[{"personnummer": BUYER}, {"personnummer": BUYER}]), "several_buyers", id="two buyers"),
      pytest.param(dto(buyers=[]), "personnummer", id="no buyer"),
      pytest.param(dto(buyers=[{"personnummer": "19121212-1213"}]), "personnummer", id="an invalid personnummer"),
      pytest.param(dto(lines=rows(None, hours=12)), "unmapped_work_type", id="an unmapped work type"),
      pytest.param(dto(lines=rows("BYGG", hours=12)), "unmapped_work_type", id="a work type of the other kind"),
      pytest.param(dto(lines=rows(amount=5000, hours=12)), "rows_differ", id="rows that differ in amount"),
      pytest.param(dto(lines=rows(hours=12)[:2]), "rows_differ", id="rows that differ in number"),
      pytest.param(dto(lines=[line(6000), line(2000), line(0)]), "rows_differ", id="no work row"),
      pytest.param(dto(amount=3750.5), "deduction_not_whole_kronor", id="a deduction not in whole kronor"),
      pytest.param(dto(amount=7501), "rows_differ", id="a deduction above the work rows"),
      pytest.param(dto(lines=rows(hours=1000)), "missing_hours", id="more hours than the column holds"),
    ],
  )
  def test_the_invoice_needs_a_person(self, source: dict[str, Any], reason: str) -> None:
    assert reviewed(invoice(), source).reason == reason

  def test_a_deduction_larger_than_what_is_still_open(self) -> None:
    assert reviewed(invoice(7000), dto(remaining=3000)).reason == "deduction_exceeds_remaining"

  def test_an_invoice_not_in_sek(self) -> None:
    assert reviewed(invoice(currency="EUR"), dto()).reason == "not_sek"

  def test_a_work_row_without_hours_unless_its_unit_is_hours_or_its_type_a_schablon_service(self) -> None:
    assert reviewed(invoice(items=BY_THE_PIECE), dto(lines=rows())).reason == "missing_hours"
    # The quantity is the hours when the unit is hours.
    assert applied(invoice(), dto(lines=rows())).items[0].labor_hours == 12
    assert applied(invoice(items=BY_THE_PIECE), dto(lines=rows("TRANSPORT"))).items[0].labor_hours is None

  def test_rot_without_a_property_rot_on_an_apartment_with_the_forening_named(self) -> None:
    rot: dict[str, Any] = {"lines": rows("BYGG", hours=12), "kind": "rot", "amount": 2250}
    assert reviewed(invoice(), dto(**rot)).reason == "missing_property"
    apartment = {"type": "apartment", "designation": "1102", "brfOrgNumber": "769612-3456"}
    result = applied(invoice(), dto(**rot, property=apartment))
    [row] = result.items
    assert (result.deduction_type, row.apartment_number, row.brf_org_number, row.housing_designation) == ("rot", "1102", "769612-3456", None)
    assert reviewed(invoice(), dto(**rot, property={**apartment, "brfOrgNumber": "7696"})).reason == "missing_property"
    [row] = applied(invoice(), dto(**rot, property={"type": "property", "designation": " Berget 1:2 "})).items
    assert (row.apartment_number, row.housing_designation) == (None, "Berget 1:2")


class TestInvoicesTheStepHasAlreadyTouched:
  def test_already_carries_a_deduction_skipped_requested_from_the_provider_since_a_double_request(self) -> None:
    done = invoice(deduction_total=Decimal(3750), reclassification_voucher_id="je-1")
    assert plan(done, dto()) == SkipPlan("inv-1", "already_applied")
    assert plan(done, dto(providerState="requested")) == DoubleRequestPlan("inv-1", Decimal(3750))

  def test_a_voucher_without_the_deduction_is_completed_with_that_voucher_or_sent_to_review(self) -> None:
    halfway = invoice(reclassification_voucher_id="je-1")
    assert applied(halfway, dto()).reuse_voucher_id == "je-1"
    result = reviewed(halfway, dto(buyers=[]))
    assert (result.reason, result.deduction_total) == ("voucher_without_deduction", 3750)


class TestSpreadDeduction:
  def test_spreads_in_proportion_and_puts_the_rounding_ore_on_the_largest_row(self) -> None:
    assert spread_deduction(Decimal(1000), [Decimal(300), Decimal(300), Decimal(400)]) == [300, 300, 400]
    # 333.67 each would claim 1001.01: the öre comes off the (first) largest row.
    odd = spread_deduction(Decimal(1001), [Decimal(1)] * 3)
    assert odd == [Decimal("333.66"), Decimal("333.67"), Decimal("333.67")]
    assert spread_deduction(Decimal(100), [Decimal(0), Decimal(0)]) == [0, 0]

  def test_spreads_over_two_work_rows_in_the_planner_and_sums_to_the_deduction(self) -> None:
    result = applied(
      invoice(total=Decimal(3750), items=(item("a", 1, 3, "tim", 1000, 250), item("b", 2, 5, "tim", 2000, 500))),
      dto(
        remaining=3750,
        amount=1875,
        lines=[
          line(1000, workType="STAD", providerWorkType="9", hours=3),
          line(2000, workType="TRADGARD", providerWorkType="13", hours=5),
        ],
      ),
    )
    assert [(row.deduction_amount, row.work_type) for row in result.items] == [(625, "STAD"), (1250, "TRADGARD")]
