"""`api.bookkeeping.validate_period_duration` against `src/lib/bookkeeping/validate-period-duration.ts`, recorded from
Node (docs/port/tools/parity/record_bookkeeping_periods.py)."""

from collections.abc import Sequence
from typing import Any

from api.bookkeeping.validate_period_duration import check_period_duration, months_between, validate_period_duration


def _options(args: list[Any]) -> Sequence[Any]:
  # (start, end, options?) → start, end; isFirstPeriod is the keyword argument (see the wrappers below).
  return [args[0], args[1], bool(args[2].get("isFirstPeriod")) if len(args) > 2 and args[2] else False]


def _check(start: str, end: str, is_first_period: bool) -> dict[str, Any] | None:
  issue = check_period_duration(start, end, is_first_period=is_first_period)
  if issue is None:
    return None
  # The TS object carries `months` only for exceeds_18_months.
  out: dict[str, Any] = {"rule": issue.rule, "message": issue.message}
  if issue.months is not None:
    out["months"] = issue.months
  return out


def _validate(start: str, end: str, is_first_period: bool) -> str | None:
  return validate_period_duration(start, end, is_first_period=is_first_period)


def test_check_period_duration_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_check, parity_fixture("bookkeeping/check_period_duration.expected.json.gz"), args=_options)


def test_validate_period_duration_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_validate, parity_fixture("bookkeeping/validate_period_duration.expected.json.gz"), args=_options)


def test_months_between_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(months_between, parity_fixture("bookkeeping/months_between.expected.json.gz"))
