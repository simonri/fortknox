"""Port of src/lib/bokslut/__tests__/dispositions-preview-equals-booked.test.ts (1 case). The preview and the commit compute each
amount with the same per-kind functions: the preview with the proposals before it as pending, the commit after posting them, so
the effect has moved from pending into the year's result. The amount booked for each kind is the amount the preview showed."""

from decimal import Decimal
from typing import Any

from api.closing.dispositions_proposal import ateforing_dispositions, avsattning_disposition, bolagsskatt_disposition, fond_uppraekning

RATE = {"schablonintaktRate": Decimal("0.025")}


def fond(account_number: str, cohort_year: int, balance: int, opening_balance: int, *, must_return: bool) -> dict[str, Any]:
  return {
    "account_number": account_number,
    "cohort_year": cohort_year,
    "balance": Decimal(balance),
    "opening_balance": Decimal(opening_balance),
    "must_return_this_year": must_return,
  }


def state_with(before_tax: int = 430_000, fonder: list[dict[str, Any]] | None = None) -> dict[str, Any]:
  return {
    "fiscalPeriodId": "period-1",
    "fiscalYear": 2025,
    "result": {"beforeDispositions": Decimal(430_000), "beforeTax": Decimal(before_tax)},
    "taxAdjustments": {"items": [], "nonDeductibleExpenses": 12_000, "nonTaxableIncome": 2_000, "deficitCarryforward": 0},
    "bookedTax": 0,
    "existingFonder": fonder or [fond("2129", 2019, 60_000, 60_000, must_return=True)],
    "buildingTaxAdjustment": 0,
    "periodStart": "2025-01-01",
    "taxYears": [],
  }


def nothing_pending(state: dict[str, Any]) -> dict[str, Any]:
  return {
    "pendingResultEffect": 0,
    "schablonintaktAmount": ateforing_dispositions(state, RATE)["schablonintaktAmount"],
    "uppraekningAmount": fond_uppraekning(state)["amount"],
  }


def test_for_ateforing_avsattning_and_bolagsskatt_committed_in_the_canonical_order() -> None:
  slp = 8_000

  # Preview: nothing posted, earlier proposals pending.
  preview = state_with()
  ateforing = ateforing_dispositions(preview, RATE)
  returned = sum(proposal["amount"] for proposal in ateforing["proposals"])
  assert returned == 60_000
  # The 2019 fond was set aside for a beskattningsår that began 2019-01-01: återförd at 104 %, so 4.6d is 2 400 kr, pending like
  # the återföring.
  assert ateforing["uppraekning"]["amount"] == 2_400
  carried = {"schablonintaktAmount": ateforing["schablonintaktAmount"], "uppraekningAmount": ateforing["uppraekning"]["amount"]}
  preview_avsattning = avsattning_disposition(preview, {"pendingResultEffect": returned - slp, **carried})
  assert preview_avsattning is not None
  preview_tax = bolagsskatt_disposition(preview, {"pendingResultEffect": returned - preview_avsattning["amount"] - slp, **carried})

  # Commit: återföring and SLP posted, their effect is in the result. The fond is returned: the closing balance is 0, the opening
  # (the schablonintäkt base) is unchanged.
  returned_fond = fond("2129", 2019, 0, 60_000, must_return=True)
  after_ateforing = state_with(430_000 + 60_000 - slp, [returned_fond])
  assert fond_uppraekning(after_ateforing)["amount"] == 2_400
  booked_avsattning = avsattning_disposition(after_ateforing, nothing_pending(after_ateforing))
  assert booked_avsattning is not None
  assert booked_avsattning["amount"] == preview_avsattning["amount"] > 0

  # Commit: avsättning posted too, bolagsskatt last.
  amount = booked_avsattning["amount"]
  before_tax = state_with(430_000 + 60_000 - slp - amount, [returned_fond, fond("2125", 2025, amount, 0, must_return=False)])
  booked_tax = bolagsskatt_disposition(before_tax, nothing_pending(before_tax))
  assert booked_tax["amount"] == preview_tax["amount"] > 0
  assert booked_tax["computation"]["resultBeforeTax"] == preview_tax["computation"]["resultBeforeTax"]
