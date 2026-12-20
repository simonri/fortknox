"""Port of src/lib/bookkeeping/__tests__/settlement-ledger.fake.ts: a company's vouchers for the coverage tests
(ledger-coverage, bookkeeping.api.15; feed-row-coverage, bookkeeping.api.14).

Answers fetch_entry_lines by evaluating the filters the code sends (eq, gte, in_), as Postgres would, so a test states
vouchers and reads the coverage instead of restating the query. A filter it does not know fails the test rather than
being skipped.
"""

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, NotRequired, TypedDict

from api.bookkeeping.entry_lines import QueryFilter


class FakeVoucher(TypedDict):
  """`voucher_series` defaults to 'A', `company_id` to 'company-1', `status` to 'posted', `source_type` to 'manual' and
  `accounts`, the accounts it has lines on, to ['1686']. `bank_booking_context` lists the bank or feed rows the voucher
  was made to book ({transaction_id, settlement_account}): [] by default, written by hand; bulk book and categorize
  fill it."""

  id: str
  entry_date: str
  voucher_number: int
  voucher_series: NotRequired[str]
  company_id: NotRequired[str]
  status: NotRequired[str]
  source_type: NotRequired[str]
  bank_booking_context: NotRequired[list[dict[str, str]]]
  accounts: NotRequired[list[str]]


def _text(value: Any) -> str:
  """JSON text of an object or array (compact, as JSON.stringify), else the value as text."""
  if isinstance(value, (Mapping, list, tuple)):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
  return str(value)


class _Filter:
  def __init__(self, row: Mapping[str, Any]) -> None:
    self._row = row
    self.ok = True

  def eq(self, column: str, value: Any) -> "_Filter":
    self.ok &= _text(self._row.get(column)) == _text(value)
    return self

  def gte(self, column: str, value: Any) -> "_Filter":
    self.ok &= _text(self._row.get(column)) >= _text(value)
    return self

  def in_(self, column: str, values: Sequence[Any]) -> "_Filter":
    self.ok &= _text(self._row.get(column)) in [_text(v) for v in values]
    return self

  def __getattr__(self, op: str) -> Any:
    raise AssertionError(f"settlement_ledger_fake: no {op} filter")


def _matches(query_filter: QueryFilter | None, row: Mapping[str, Any]) -> bool:
  if query_filter is None:
    return True
  query = _Filter(row)
  query_filter(query)  # type: ignore[arg-type]
  return query.ok


def fake_ledger(vouchers: Sequence[FakeVoucher]) -> Callable[..., Awaitable[list[dict[str, Any]]]]:
  """fetch_entry_lines over `vouchers`: their lines that pass the entry and line filters."""

  async def fetch_entry_lines(
    _session: Any,
    *,
    line_columns: str,
    filter_entries: QueryFilter,
    entry_columns: str | None = None,
    filter_lines: QueryFilter | None = None,
    attach_entries_as: str | None = "journal_entries",
  ) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    for voucher in vouchers:
      entry: dict[str, Any] = {
        "company_id": "company-1",
        "status": "posted",
        "source_type": "manual",
        "bank_booking_context": [],
        "voucher_series": "A",
        **voucher,
      }
      if not _matches(filter_entries, entry):
        continue
      for account_number in voucher.get("accounts", ["1686"]):
        line: dict[str, Any] = {"account_number": account_number}
        if not _matches(filter_lines, line):
          continue
        if attach_entries_as is not None:
          line[attach_entries_as] = {k: entry[k] for k in ("id", "entry_date", "voucher_series", "voucher_number")}
        lines.append(line)
    return lines

  return fetch_entry_lines
