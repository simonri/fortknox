"""lib/bookkeeping/errors.ts at f55bc8614 (bookkeeping.delta.20) against Node, recorded by
docs/port/tools/parity/record_bookkeeping_errors.py from bookkeeping_errors_head_oracle.ts: each typed error class's
name, message, own fields and isBookkeepingError, bookkeeping_error_response's status and body, and the RPC refusal
lookups, sie_source_voucher_taken and is_bank_booking_context_refusal."""

import json
from decimal import Decimal
from typing import Any

from api.bookkeeping import service as bookkeeping
from api.common.js_error import UNDEFINED


def _build(class_name: str, args: list[Any]) -> Exception:
  return getattr(bookkeeping, class_name)(*args)


def _fields(err: Exception) -> dict[str, Any]:
  """Object.entries: the own enumerable properties, an undefined one included; private Python state left out. The
  recorded null cause/pgCode reads as None: BookkeepingDatabaseError stores Python's None as the TS's undefined, which
  is what its TS callers pass (`error?.message`, `error?.code`)."""
  fields = {k: v for k, v in vars(err).items() if not k.startswith("_")}
  if isinstance(err, bookkeeping.BookkeepingDatabaseError):
    fields.update({k: None for k in ("cause", "pgCode") if fields.get(k) is UNDEFINED})
  return fields


def _instance(class_name: str, args: list[Any]) -> dict[str, Any]:
  err = _build(class_name, args)
  return {"name": err.name, "message": str(err), "fields": _fields(err), "isBookkeepingError": bookkeeping.is_bookkeeping_error(err)}  # type: ignore[attr-defined]


def _response(class_name: str, args: list[Any]) -> Any:
  res = bookkeeping.bookkeeping_error_response(_build(class_name, args))
  return None if res is None else {"status": res.status_code, "body": json.loads(res.body, parse_float=Decimal)}


def test_error_instances_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_instance, parity_fixture("bookkeeping/errors_instances.expected.json.gz"))


def test_error_responses_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_response, parity_fixture("bookkeeping/errors_responses.expected.json.gz"))


def test_value_adjustment_block_from_rpc_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(bookkeeping.value_adjustment_block_from_rpc, parity_fixture("bookkeeping/errors_valueAdjustmentBlockFromRpc.expected.json.gz"))


def test_k3_transition_block_from_rpc_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(bookkeeping.k3_transition_block_from_rpc, parity_fixture("bookkeeping/errors_k3TransitionBlockFromRpc.expected.json.gz"))


def test_contract_revenue_refusal_from_rpc_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(bookkeeping.contract_revenue_refusal_from_rpc, parity_fixture("bookkeeping/errors_contractRevenueRefusalFromRpc.expected.json.gz"))


def _sie(error: dict[str, Any]) -> Any:
  err = bookkeeping.sie_source_voucher_taken(error)
  return None if err is None else {"message": str(err), "fields": _fields(err)}


def test_sie_source_voucher_taken_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_sie, parity_fixture("bookkeeping/errors_sie_source_voucher_taken.expected.json.gz"))


def test_is_bank_booking_context_refusal_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(bookkeeping.is_bank_booking_context_refusal, parity_fixture("bookkeeping/errors_is_bank_booking_context_refusal.expected.json.gz"))
