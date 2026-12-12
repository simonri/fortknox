"""Resolve a SOURCE-system voucher reference to the verifikat it became (port of
src/lib/documents/voucher-ref-resolver.ts, ported early by documents.api.01).

The SIE importer renumbers vouchers per target series (source `A31` may land as `A47` here), but it preserves the
source identity on every entry: `journal_entries.source_voucher_series` + `source_voucher_number`, written straight
from #VER. That pair is the only safe join key back to the old system. Matching on our own `voucher_number` instead
silently attaches underlag to the wrong verifikat as soon as the numbers differ: an import written before crm#1599
closed the gap of every voucher it skipped (empty, voided, unbalanced), and an append or a replacement continues the
series.

Two consumers, one resolution truth: the provider migration sweep (Bokio/Fortnox), which knows each attachment's
voucher ref AND its date, and the underlag file import, which only knows what the filename says. Hence
`resolve_dated_ref` when a date narrows the candidates, and `candidates_for_ref` when it does not and the caller must
handle ambiguity itself (an underlag on the wrong verifikat is räkenskapsinformation and cannot be re-pointed).

Rows are dicts with PostgREST's shapes: ids and dates as strings, so a date compares as the ISO text the TS compared.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error
from api.documents import repository


class SourceVoucherRef(TypedDict):
  """A voucher as written in the source system."""

  series: str
  number: int


class DatedSourceVoucherRef(SourceVoucherRef):
  """A source ref plus the date window that narrows it to one fiscal year: `date` is the attachment date (or the
  financial year start when only that is known), `dateTo` the financial year end when the source only pins the
  attachment to a year."""

  date: str
  dateTo: NotRequired[str | None]


class VoucherRow(TypedDict):
  id: str
  fiscal_period_id: str
  entry_date: str
  source_voucher_series: str | None
  source_voucher_number: int | None
  # 'posted' or 'reversed', the only statuses the fetchers read. The registration linker and the provider underlag
  # sweep resolve from live copies alone (is_live_copy): an SIE re-sync leaves the first copy of every verifikat
  # reversed beside the live one. The filename underlag plan lists both for a human to pick and does not read it.
  status: NotRequired[str | None]
  # Display-only, and fetched only by the reads that need them.
  description: NotRequired[str | None]
  voucher_series: NotRequired[str | None]
  voucher_number: NotRequired[int | None]


class FiscalPeriodRow(TypedDict):
  id: str
  period_start: str
  period_end: str
  is_closed: bool
  locked_at: str | None


@dataclass(slots=True)
class VoucherIndex:
  # (period, series, number) -> entry id, for keys that resolve to exactly one verifikat. Keys seen more than once are
  # removed and recorded as ambiguous.
  by_period_key: dict[str, str] = field(default_factory=dict)
  # "series|number" -> every entry carrying it, across all fiscal years.
  by_source_ref: dict[str, list[VoucherRow]] = field(default_factory=dict)
  # number -> every entry carrying it in ANY series, for series-less filenames.
  by_number: dict[int, list[VoucherRow]] = field(default_factory=dict)
  ambiguous_period_keys: set[str] = field(default_factory=set)


def period_id_for_date(periods: Iterable[FiscalPeriodRow], date: str) -> str | None:
  """The fiscal period whose date range contains a given date."""
  for p in periods:
    if p["period_start"] <= date <= p["period_end"]:
      return p["id"]
  return None


def _normalize_series(series: str) -> str:
  """Series comparison is case-insensitive on both sides of the join: `a31.pdf` must still find `A31`."""
  return series.strip().upper()


def voucher_key(period_id: str, series: str, number: int) -> str:
  """fiscal period + series + number: source systems restart voucher numbering every year, so `A31` alone is not
  unique once several years are migrated."""
  return f"{period_id}|{_normalize_series(series)}|{number}"


def source_ref_key(series: str, number: int) -> str:
  """ "series|number", the period-agnostic key."""
  return f"{_normalize_series(series)}|{number}"


def build_voucher_index(vouchers: Iterable[VoucherRow]) -> VoucherIndex:
  index = VoucherIndex()
  for v in vouchers:
    series, number = v["source_voucher_series"], v["source_voucher_number"]
    if series is None or number is None:
      continue
    index.by_source_ref.setdefault(source_ref_key(series, number), []).append(v)
    index.by_number.setdefault(number, []).append(v)
    key = voucher_key(v["fiscal_period_id"], series, number)
    if key in index.by_period_key:
      # Two entries share one source ref inside one fiscal year: neither can be chosen without guessing.
      del index.by_period_key[key]
      index.ambiguous_period_keys.add(key)
    elif key not in index.ambiguous_period_keys:
      index.by_period_key[key] = v["id"]
  return index


def _candidates_in_window(index: VoucherIndex, ref: DatedSourceVoucherRef, date_to: str) -> list[VoucherRow]:
  """The entries carrying a ref whose entry date falls inside its year window."""
  return [v for v in index.by_source_ref.get(source_ref_key(ref["series"], ref["number"]), []) if ref["date"] <= v["entry_date"] <= date_to]


def resolve_dated_ref(index: VoucherIndex, periods: Iterable[FiscalPeriodRow], ref: DatedSourceVoucherRef) -> str | None:
  """Resolve a ref that carries date information; None when it matches nothing or is ambiguous (callers count it as
  unmatched, never guess)."""
  date_to = ref.get("dateTo")
  if date_to:
    # The source pinned the attachment to a financial year, not a day: accept only exactly one verifikat in the window.
    candidates = _candidates_in_window(index, ref, date_to)
    return candidates[0]["id"] if len(candidates) == 1 else None
  period_id = period_id_for_date(periods, ref["date"])
  return index.by_period_key.get(voucher_key(period_id, ref["series"], ref["number"])) if period_id else None


def is_live_copy(row: VoucherRow) -> bool:
  """Whether an entry is the live copy of its source voucher, the only copy a ref may resolve to. Replacing a fiscal
  year by an SIE re-sync reverses every verifikat the previous import brought in (Makulering) and imports the year
  again, so each source ref is then carried twice in that year: by the reversed first copy and by the live second one.
  A reversed copy is never a registration voucher and never takes a provider file; counting it made every re-synced ref
  ambiguous. The fetchers read posted and reversed entries only; a row without a status stays a candidate. The
  Makulering and a rättelse never carry a source ref, so they never enter the index."""
  return row.get("status") != "reversed"


@dataclass(frozen=True, slots=True)
class CopyIndexes:
  """The live and the reversed copies, indexed apart (see is_live_copy)."""

  # Live copies: the only ones a ref resolves to.
  live: VoucherIndex
  # Reversed copies: they only explain why a ref did not resolve.
  reversed: VoucherIndex


def build_copy_indexes(vouchers: Iterable[VoucherRow]) -> CopyIndexes:
  rows = list(vouchers)
  return CopyIndexes(
    live=build_voucher_index([v for v in rows if is_live_copy(v)]),
    reversed=build_voucher_index([v for v in rows if not is_live_copy(v)]),
  )


# Why a dated ref resolved to no live verifikat: no fiscal period covers the ref's date; no migrated verifikat, live or
# reversed, carries the ref there; only reversed copies carry it there (never a target); more than one live verifikat
# carries it there (never guessed).
type UnresolvedRefReason = Literal["no_fiscal_year", "no_verifikat", "only_reversed", "several_posted"]


class LiveRefResolved(TypedDict):
  resolved: Literal[True]
  entryId: str


class LiveRefUnresolved(TypedDict):
  resolved: Literal[False]
  reason: UnresolvedRefReason


type LiveRefResolution = LiveRefResolved | LiveRefUnresolved


def resolve_live_dated_ref(copies: CopyIndexes, periods: list[FiscalPeriodRow], ref: DatedSourceVoucherRef) -> LiveRefResolution:
  """resolve_dated_ref over the live copies, with the reason when it finds none: the one live verifikat that carries
  the ref in its year, whatever reversed copies sit beside it."""
  entry_id = resolve_dated_ref(copies.live, periods, ref)
  if entry_id:
    return {"resolved": True, "entryId": entry_id}

  date_to = ref.get("dateTo")
  if date_to:
    if len(_candidates_in_window(copies.live, ref, date_to)) > 1:
      return {"resolved": False, "reason": "several_posted"}
    return {"resolved": False, "reason": "only_reversed" if _candidates_in_window(copies.reversed, ref, date_to) else "no_verifikat"}

  period_id = period_id_for_date(periods, ref["date"])
  if not period_id:
    return {"resolved": False, "reason": "no_fiscal_year"}
  key = voucher_key(period_id, ref["series"], ref["number"])
  if key in copies.live.ambiguous_period_keys:
    return {"resolved": False, "reason": "several_posted"}
  only_reversed = key in copies.reversed.by_period_key or key in copies.reversed.ambiguous_period_keys
  return {"resolved": False, "reason": "only_reversed" if only_reversed else "no_verifikat"}


def candidates_for_ref(index: VoucherIndex, ref: SourceVoucherRef) -> list[VoucherRow]:
  """Every migrated verifikat carrying a source ref, across all fiscal years."""
  return index.by_source_ref.get(source_ref_key(ref["series"], ref["number"]), [])


def candidates_for_number(index: VoucherIndex, number: int) -> list[VoucherRow]:
  """Candidates for a filename that carried a number but no series (`31.pdf`), across every series: only usable with
  exactly one hit, and a human must still confirm it."""
  return index.by_number.get(number, [])


# Statuses the fetchers read. Posted is the normal case. Reversed stays in the read: the filename underlag plan lists a
# storno'd original for a human to pick, and the callers that resolve from live copies only (is_live_copy) use the
# reversed rows to explain a ref that did not resolve. Draft and cancelled are excluded.
ATTACHABLE_STATUSES = ("posted", "reversed")

_RESOLUTION_COLUMNS = """
  CAST(id AS text) AS id, CAST(fiscal_period_id AS text) AS fiscal_period_id, CAST(entry_date AS text) AS entry_date,
  source_voucher_series, source_voucher_number, status
"""


def _rows(fetched: repository.Fetched) -> list[dict[str, Any]]:
  # fetchAllRows threw `dbError(error, null)` on a page's error: the driver's message, its code kept.
  if fetched.error is not None:
    raise db_error(fetched.error, None)
  return fetched.rows


async def fetch_source_ref_vouchers(session: AsyncSession, company_id: UUID | str) -> list[VoucherRow]:
  """All attachable entries that carry a source voucher ref, resolution columns only, in a stable id order."""
  fetched = await repository.fetch(
    session,
    f"""
      SELECT {_RESOLUTION_COLUMNS} FROM journal_entries
      WHERE company_id = :c AND source_voucher_number IS NOT NULL AND status = ANY(:statuses)
      ORDER BY id ASC
    """,
    {"c": str(company_id), "statuses": list(ATTACHABLE_STATUSES)},
  )
  return _rows(fetched)  # type: ignore[return-value]


async def fetch_vouchers_for_numbers(
  session: AsyncSession, company_id: UUID | str, numbers: Iterable[int], fiscal_period_id: str | None = None
) -> list[VoucherRow]:
  """Only the entries that could match one of `numbers`, with the display columns (the plan a user approves reads
  them). Series is filtered in memory afterwards. `fiscal_period_id` narrows the read at the DB as an OPTIMIZATION,
  not the enforcement: build_underlag_plan re-filters the rows in memory. PostgREST's URL-length chunking is one
  query here."""
  unique = list(dict.fromkeys(numbers))
  if not unique:
    return []
  period_filter = "AND fiscal_period_id = CAST(:p AS uuid)" if fiscal_period_id else ""
  fetched = await repository.fetch(
    session,
    f"""
      SELECT {_RESOLUTION_COLUMNS}, description, voucher_series, voucher_number FROM journal_entries
      WHERE company_id = :c AND source_voucher_number = ANY(:numbers) AND status = ANY(:statuses) {period_filter}
      ORDER BY id ASC
    """,
    {"c": str(company_id), "numbers": unique, "statuses": list(ATTACHABLE_STATUSES), **({"p": fiscal_period_id} if fiscal_period_id else {})},
  )
  return _rows(fetched)  # type: ignore[return-value]


async def has_source_ref_vouchers(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> bool:
  """Whether a fiscal year holds any SIE-imported entry carrying a source ref: tells "the filenames are wrong" from
  "this year was never imported from SIE"."""
  fetched = await repository.fetch(
    session,
    """
      SELECT count(*) AS n FROM journal_entries
      WHERE company_id = :c AND fiscal_period_id = CAST(:p AS uuid) AND source_voucher_number IS NOT NULL
    """,
    {"c": str(company_id), "p": fiscal_period_id},
  )
  if fetched.error is not None:
    raise RuntimeError(f"Failed to count migrated vouchers: {fetched.error.get('message')}")
  return (fetched.first or {}).get("n", 0) > 0


async def fetch_fiscal_periods(session: AsyncSession, company_id: UUID | str) -> list[FiscalPeriodRow]:
  fetched = await repository.fetch(
    session,
    """
      SELECT CAST(id AS text) AS id, CAST(period_start AS text) AS period_start, CAST(period_end AS text) AS period_end,
             is_closed, CAST(locked_at AS text) AS locked_at
      FROM fiscal_periods WHERE company_id = :c ORDER BY id ASC
    """,
    {"c": str(company_id)},
  )
  return _rows(fetched)  # type: ignore[return-value]


def voucher_label(entry: dict[str, Any]) -> str | None:
  """Our own label for a verifikat (`A47`), as opposed to the source label."""
  series, number = entry.get("voucher_series"), entry.get("voucher_number")
  return f"{series}{number}" if series and number is not None else None


def source_voucher_label(entry: dict[str, Any]) -> str | None:
  """The label the source system used (`A31`), which is what filenames carry."""
  series, number = entry.get("source_voucher_series"), entry.get("source_voucher_number")
  return f"{series}{number}" if series and number is not None else None
