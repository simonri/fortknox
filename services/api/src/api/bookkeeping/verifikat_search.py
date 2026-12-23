"""What a search over verifikat reads in its needle besides plain text (port of src/lib/bookkeeping/verifikat-search.ts,
bookkeeping.api.16, ported early by bookkeeping.delta.04 for the journal list route).

One reading for the boxes that search verifikat, so "A71", "12 500 kr" and "2026-03-15" mean the same thing in each.
Every reading is an addition to the text match, never a replacement: a needle that is also an amount still finds the
verifikat that mention its digits. A needle can be several things at once ("1930" is an account number and 1 930 kr),
and then all of them apply.

applyVerifikatSearch/verifikatSearchJoins built PostgREST filters over filtered joins of the lines; here
`verifikat_search_sql` builds the same arms as one SQL condition with EXISTS probes of the lines.
"""

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from api.auth.like_pattern import escape_like_pattern
from api.bookkeeping.voucher_series_resolver import parse_voucher
from api.common.dates import add_days_iso, add_months_iso
from api.common.invariants.account_number import is_account_number
from api.common.invariants.iso_date import is_sane_date_string
from api.common.zod import compile_js_regex, js_trim
from api.money import parse_amount_term

# Past this an amount is no longer the digits that were typed (a double stops holding whole öre near 9e13).
MAX_SEARCH_AMOUNT = Decimal("1e13")

_MONTH = compile_js_regex(r"^\d{4}-\d{2}$")


@dataclass(frozen=True, slots=True)
class VerifikatSearch:
  # A voucher label: "A209", "a 209", "A-209".
  voucher: tuple[str, int] | None
  # A four-digit account number, as text.
  account: str | None
  # An amount above zero, as its magnitude in kronor to the öre (parseAmountTerm).
  amount: Decimal | None
  # A bokföringsdatum, first and last day inclusive: one day or a whole month. A bare year is not a date here.
  dates: tuple[str, str] | None


def _read_amount(needle: str) -> Decimal | None:
  amount = parse_amount_term(needle)
  # Zero is not an amount to look for: every line has one side at zero.
  return amount if amount is not None and amount > 0 and amount < MAX_SEARCH_AMOUNT else None


def _read_dates(needle: str) -> tuple[str, str] | None:
  if is_sane_date_string(needle):
    return (needle, needle)
  if not _MONTH.search(needle):
    return None
  first = f"{needle}-01"
  if not is_sane_date_string(first):
    return None
  return (first, add_days_iso(add_months_iso(first, 1), -1))


def read_verifikat_search(search: str) -> VerifikatSearch:
  needle = js_trim(search)
  return VerifikatSearch(
    voucher=parse_voucher(needle),
    account=needle if is_account_number(needle) else None,
    amount=_read_amount(needle),
    dates=_read_dates(needle),
  )


def is_bounded_verifikat_scope(period_id: str | None) -> bool:
  """isBoundedVerifikatScope: an amount is looked up on the lines, one probe per verifikat of the set, so it is read
  only inside one fiscal period. A date range is not a bound."""
  return bool(period_id)


def read_verifikat_query_search(search: str, *, period_id: str | None) -> VerifikatSearch:
  """readVerifikatQuerySearch: what read_verifikat_search reads, without the amount when the query is not bounded."""
  needle = read_verifikat_search(search)
  return needle if is_bounded_verifikat_scope(period_id) else replace(needle, amount=None)


def verifikat_search_readings(needle: VerifikatSearch) -> list[str]:
  """What a needle is read as, for a log line: the readings, never the needle. The text match always applies."""
  return [
    "text",
    *(["voucher"] if needle.voucher else []),
    *(["account"] if needle.account else []),
    *(["amount"] if needle.amount is not None else []),
    *(["date"] if needle.dates else []),
  ]


def _text_pattern(search: str) -> str:
  """The ILIKE pattern of the text match, wildcards escaped and the needle capped (escapeLikePattern). PostgREST reads
  `*` in a like pattern as `%`, so "A*B" matches "A%B" there, and so here."""
  return f"%{escape_like_pattern(js_trim(search))}%".replace("*", "%")


def verifikat_search_params(search: str | None, needle: VerifikatSearch | None) -> dict[str, Any]:
  """verifikatSearchParams: the search as list_verifikat_by_amount's keyword arguments, each reading its own
  parameter, None when the needle is not read that way. No search: every parameter None."""
  if not search or not needle:
    return {
      "search_pattern": None,
      "search_voucher_series": None,
      "search_voucher_number": None,
      "search_account": None,
      "search_amount": None,
      "search_date_from": None,
      "search_date_to": None,
    }
  return {
    "search_pattern": _text_pattern(search),
    "search_voucher_series": needle.voucher[0] if needle.voucher else None,
    "search_voucher_number": needle.voucher[1] if needle.voucher else None,
    "search_account": needle.account,
    "search_amount": needle.amount,
    "search_date_from": needle.dates[0] if needle.dates else None,
    "search_date_to": needle.dates[1] if needle.dates else None,
  }


def verifikat_search_sql(search: str, needle: VerifikatSearch, alias: str = "journal_entries") -> tuple[str, dict[str, Any]]:
  """applyVerifikatSearch: the condition narrowing a journal_entries query to the verifikat a search finds: the ones
  that mention the needle in their text, plus the ones that ARE what the needle names (its voucher label, a line on its
  account, a line of its amount, its bokföringsdatum). Every reading is an arm next to the text match."""
  params: dict[str, Any] = {"vs_pattern": _text_pattern(search)}
  arms = [f"{alias}.description ILIKE :vs_pattern"]
  if needle.voucher:
    arms.append(f"({alias}.voucher_series = :vs_series AND {alias}.voucher_number = :vs_number)")
    params["vs_series"], params["vs_number"] = needle.voucher
  if needle.account:
    arms.append(f"EXISTS (SELECT 1 FROM journal_entry_lines vs_l WHERE vs_l.journal_entry_id = {alias}.id AND vs_l.account_number = :vs_account)")
    params["vs_account"] = needle.account
  # A line carries one side, so its amount is its debit or its credit.
  if needle.amount is not None:
    arms.append(
      f"EXISTS (SELECT 1 FROM journal_entry_lines vs_l WHERE vs_l.journal_entry_id = {alias}.id "
      + "AND (vs_l.debit_amount = :vs_amount OR vs_l.credit_amount = :vs_amount))"
    )
    params["vs_amount"] = needle.amount
  if needle.dates:
    start, end = needle.dates
    arms.append(
      f"{alias}.entry_date = CAST(CAST(:vs_from AS text) AS date)"
      if start == end
      else f"({alias}.entry_date >= CAST(CAST(:vs_from AS text) AS date) AND {alias}.entry_date <= CAST(CAST(:vs_to AS text) AS date))"
    )
    params["vs_from"], params["vs_to"] = start, end
  return f"({' OR '.join(arms)})", params
