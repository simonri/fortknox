"""Parity of the daily takings voucher with Accounted (recorded by docs/port/tools/parity/record_webshops_pos_evaluate.py): the
lines, the rounding, the status and the review reasons of 4,000 seeded days and settings, with repeated tenders and VAT groups,
unmapped accounts, refunds and differences at the max_rounding edge."""

import json
from decimal import Decimal
from typing import Any

from api.webshop_orders.pos_evaluate import PosReviewReason, build_pos_day_entry, evaluate_pos_day
from api.webshop_orders.pos_settings import resolve_pos_sales_settings


def _stored(reasons: list[PosReviewReason]) -> Any:
  """The reasons as pos_sales_days.review_reasons holds them: JSON numbers, read back digit for digit."""
  return json.loads(json.dumps(reasons), parse_float=Decimal)


def pos_day_vouchers(day: dict[str, Any], stored: dict[str, Any]) -> dict[str, Any]:
  settings = resolve_pos_sales_settings(stored)
  entry = build_pos_day_entry(day, settings)
  evaluation = evaluate_pos_day(day, settings)
  return {
    "entry": {"lines": entry.lines, "roundingAmount": entry.rounding_amount, "problems": _stored(entry.problems)},
    "evaluation": {"status": evaluation.status, "reasons": _stored(evaluation.reasons), "acknowledgeable": evaluation.acknowledgeable},
  }


def test_pos_day_vouchers_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(pos_day_vouchers, parity_fixture("webshops/posDayVouchers.expected.json.gz"))
