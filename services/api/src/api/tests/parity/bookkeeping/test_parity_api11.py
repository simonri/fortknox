"""bookkeeping.api.11 against Accounted, recorded by docs/port/tools/parity/record_bookkeeping_api11.py:
api.bookkeeping.result_appropriation_repair's classify_historical_result_repair over seeded snapshots (the result in
the TS's camelCase shape) and get_historical_result_repair_scope_error over every flag combination; and
api.bookkeeping.prior_result's six prior-result-guard.ts exports (ported early by bookkeeping.api.01).

The amounts are the TS's doubles: recorded numbers go in as floats, strings and nulls as PostgREST returned them, and
a double the port returns is compared on its shortest round-trip digits, the form JS wrote it in.
"""

from decimal import Decimal
from typing import Any

from api.bookkeeping.prior_result import (
  CarryEntry,
  moved_off_carry,
  over_disposed_amount,
  over_moved_carry,
  remaining_carry,
  result_account_leftover,
  result_account_residual,
)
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


# ── prior-result-guard.ts ──────────────────────────────────────────────────────────────────────────────────────────


def _js_number(value: Any) -> Any:
  """A port's double as the recorded number: its shortest round-trip digits, as JS wrote them (sign of zero kept)."""
  if isinstance(value, float):
    return Decimal(repr(value))
  if isinstance(value, dict):
    return {k: _js_number(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_js_number(v) for v in value]
  return value


def _rows(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{"account_number": r["account_number"], "closing_debit": _double(r["closing_debit"]), "closing_credit": _double(r["closing_credit"])} for r in raw]


def _entries(raw: list[dict[str, Any]]) -> list[CarryEntry]:
  return [
    CarryEntry(
      source_type=e["sourceType"],
      voucher=e["voucher"],
      lines=[
        {"account_number": ln["account_number"], "debit_amount": _double(ln["debit_amount"]), "credit_amount": _double(ln["credit_amount"])}
        for ln in e["lines"]
      ],
    )
    for e in raw
  ]


def test_result_account_leftover_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda rows, account: _js_number(result_account_leftover(_rows(rows), account)),
    parity_fixture("bookkeeping/api11_result_account_leftover.expected.json.gz"),
  )


def test_result_account_residual_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda rows, account: _js_number(result_account_residual(_rows(rows), account)),
    parity_fixture("bookkeeping/api11_result_account_residual.expected.json.gz"),
  )


def test_remaining_carry_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda ib, hand: _js_number(remaining_carry(_double(ib), _double(hand))),
    parity_fixture("bookkeeping/api11_remaining_carry.expected.json.gz"),
  )


def test_over_moved_carry_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda ib, hand: _js_number(over_moved_carry(_double(ib), _double(hand))),
    parity_fixture("bookkeeping/api11_over_moved_carry.expected.json.gz"),
  )


def test_over_disposed_amount_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda over, residual: _js_number(over_disposed_amount(_double(over), _double(residual))),
    parity_fixture("bookkeeping/api11_over_disposed_amount.expected.json.gz"),
  )


def test_moved_off_carry_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda entries, account, disposition, ib: _js_number(moved_off_carry(_entries(entries), account, disposition, _double(ib))),
    parity_fixture("bookkeeping/api11_moved_off_carry.expected.json.gz"),
  )
