"""One account's huvudbok lines in another order, or narrowed by a search (port of src/lib/reports/general-ledger-rows.ts).

The lines arrive in ledger order (bokföringsdatum, verifikat number, line), each with the account's balance after it. They are only
filtered and reordered here: no amount or balance is computed, so a line carries the same numbers in every arrangement. The huvudbok
view arranges the lines it already holds with the web's copy, so the two give the same lines for the same sort and search."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, NamedTuple, cast

from api.bookkeeping.verifikat_search import VerifikatSearch, read_verifikat_search
from api.common.zod import js_trim
from api.money import equal_ore, sum_ore

type LedgerRowSortColumn = Literal["date", "voucher", "debit", "credit"]
_COLUMNS = ("date", "voucher", "debit", "credit")


class LedgerRowSort(NamedTuple):
  column: LedgerRowSortColumn
  ascending: bool


# Ledger order: oldest first, the order the running balance runs in.
LEDGER_ROW_ORDER = LedgerRowSort("date", True)


class ArrangedLedgerRows[T](NamedTuple):
  rows: list[T]
  # With a search: the debit and credit of the rows it found. None without one: the account's own totals describe every row.
  matched: dict[str, Decimal] | None


def parse_ledger_row_sort(token: str | None) -> LedgerRowSort | None:
  """parseLedgerRowSort: "date_desc" as a sort, or None when the token names none."""
  column, _, direction = (token or "").partition("_")
  if column not in _COLUMNS or direction not in ("asc", "desc"):
    return None
  return LedgerRowSort(cast(LedgerRowSortColumn, column), direction == "asc")


def ledger_row_sort_token(sort: LedgerRowSort) -> str:
  return f"{sort.column}_{'asc' if sort.ascending else 'desc'}"


def is_ledger_row_order(sort: LedgerRowSort) -> bool:
  return sort == LEDGER_ROW_ORDER


def ledger_balance_runs(sort: LedgerRowSort, search: str | None) -> bool:
  """ledgerBalanceRuns: whether the balances read as a running balance: in date order, either direction, with every row present."""
  return sort.column == "date" and not js_trim(search or "")


def matches_ledger_row_search(row: Mapping[str, Any], search: str, needle: VerifikatSearch | None = None) -> bool:
  """matchesLedgerRowSearch: the row's text holds the needle, or the needle is its verifikat's label ("A71"), its debit or credit
  ("12 500 kr") or its bokföringsdatum ("2026-03-15", "2026-03"), as the verifikat list's search reads it."""
  needle = needle or read_verifikat_search(search)
  if js_trim(search).lower() in row["description"].lower():
    return True
  if needle.voucher and (row["voucher_series"].upper(), row["voucher_number"]) == needle.voucher:
    return True
  if needle.amount is not None and (equal_ore(row["debit"], needle.amount) or equal_ore(row["credit"], needle.amount)):
    return True
  return needle.dates is not None and needle.dates[0] <= row["date"] <= needle.dates[1]


def arrange_ledger_rows[T: Mapping[str, Any]](rows: Sequence[T], *, sort: LedgerRowSort | None = None, search: str | None = None) -> ArrangedLedgerRows[T]:
  """arrangeLedgerRows: `rows` (in ledger order) narrowed by `search` and put in `sort` order."""
  needle_text = js_trim(search or "")
  sort = sort or LEDGER_ROW_ORDER
  if not needle_text:
    return ArrangedLedgerRows(_sorted(rows, sort), None)
  needle = read_verifikat_search(needle_text)
  found = [row for row in rows if matches_ledger_row_search(row, needle_text, needle)]
  return ArrangedLedgerRows(_sorted(found, sort), {side: sum_ore(row[side] for row in found) for side in ("debit", "credit")})


def _sorted[T: Mapping[str, Any]](rows: Sequence[T], sort: LedgerRowSort) -> list[T]:
  if sort.column == "date":
    # Newest first is ledger order backwards, ties included: only the exact reverse still reads as a running balance.
    return list(rows) if sort.ascending else list(reversed(rows))
  # Elsewhere rows that tie keep their ledger order in both directions (`reverse` is stable).
  if sort.column == "voucher":
    return sorted(rows, key=lambda row: (row["voucher_series"], row["voucher_number"]), reverse=not sort.ascending)
  side = sort.column
  # A row with nothing on the side has an empty cell there: last in both directions, in ledger order.
  filled = sorted((row for row in rows if row[side] > 0), key=lambda row: row[side], reverse=not sort.ascending)
  return [*filled, *(row for row in rows if not row[side] > 0)]
