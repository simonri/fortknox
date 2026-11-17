"""bookkeeping.api.11 against Accounted, recorded by docs/port/tools/parity/record_bookkeeping_api11.py:
api.bookkeeping.result_appropriation_repair's classify_historical_result_repair over seeded snapshots (the result in
the TS's camelCase shape) and get_historical_result_repair_scope_error over every flag combination.

The amounts are the TS's doubles: recorded numbers go in as floats, strings and nulls as PostgREST returned them.
"""

from decimal import Decimal
from typing import Any

from api.bookkeeping.result_appropriation_repair import (
  HistoricalResultRepairAssessment,
  HistoricalResultRepairSnapshot,
  classify_historical_result_repair,
  get_historical_result_repair_scope_error,
)


def _double(value: Any) -> Any:
  return float(value) if isinstance(value, Decimal | int) and not isinstance(value, bool) else value


def _snapshot(raw: dict[str, Any]) -> HistoricalResultRepairSnapshot:
  return HistoricalResultRepairSnapshot(
    company_id=raw["companyId"],
    period_id=raw["periodId"],
    period_name=raw["periodName"],
    period_start=raw["periodStart"],
    entity_type=raw["entityType"],
    is_closed=raw["isClosed"],
    locked_at=raw["lockedAt"],
    opening_balance_entry_id=raw["openingBalanceEntryId"],
    opening_balance_entry_valid=raw["openingBalanceEntryValid"],
    opening_balance_voucher_label=raw["openingBalanceVoucherLabel"],
    required_accounts_active=raw["requiredAccountsActive"],
    existing_posted_appropriation=raw["existingPostedAppropriation"],
    result_account_lines=[
      {"journal_entry_id": ln["journal_entry_id"], "debit_amount": _double(ln["debit_amount"]), "credit_amount": _double(ln["credit_amount"])}
      for ln in raw["resultAccountLines"]
    ],
  )


def _ts_shape(result: HistoricalResultRepairAssessment) -> dict[str, Any]:
  plan = result.plan
  return {
    "companyId": result.company_id,
    "periodId": result.period_id,
    "periodName": result.period_name,
    "periodStart": result.period_start,
    "openingNet": result.opening_net,
    "currentNet": result.current_net,
    "nonOpeningActivityEntries": result.non_opening_activity_entries,
    "status": result.status,
    "reason": result.reason,
    "plan": None
    if plan is None
    else {
      "companyId": plan.company_id,
      "periodId": plan.period_id,
      "periodName": plan.period_name,
      "periodStart": plan.period_start,
      "openingNet": plan.opening_net,
      "currentNet": plan.current_net,
      "amount": plan.amount,
      "direction": plan.direction,
      "lines": plan.lines,
      "openingBalanceEntryId": plan.opening_balance_entry_id,
      "openingBalanceVoucherLabel": plan.opening_balance_voucher_label,
    },
  }


def _classify(raw: dict[str, Any]) -> dict[str, Any]:
  return _ts_shape(classify_historical_result_repair(_snapshot(raw)))


def _scope_error(raw: dict[str, Any]) -> str | None:
  return get_historical_result_repair_scope_error(
    commit=raw["commit"], company_id=raw.get("companyId"), period_id=raw.get("periodId"), user_id=raw.get("userId")
  )


def test_classify_historical_result_repair_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_classify, parity_fixture("bookkeeping/api11_classify_historical_result_repair.expected.json.gz"))


def test_repair_scope_error_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_scope_error, parity_fixture("bookkeeping/api11_repair_scope_error.expected.json.gz"))
