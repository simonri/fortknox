"""Match open Skatteverket rows to verifikat that already book them (extensions/general/skatteverket/lib/skattekonto-match.ts): the bulk
matcher the sync proposes with, the search behind the match dialog and the booking guard, and the dialog's link.

Someone books the tax payment by hand (D 1630 / C 1930), and a day later Skatteverket reports it on the skattekonto. Booking the row
again would count the money twice, so the matcher finds the verifikat instead. It is strict on purpose (exact öre, exact side, not
taken): a false match is silently destructive, a missed one only means the row is booked or linked by hand."""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from itertools import combinations
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import fetch_entry_lines
from api.common.dates import add_days_iso, days_between_iso
from api.common.skatteverket_types import SkattekontoLedgerTwinCombinedWith
from api.common.swedish_months import SWEDISH_MONTH_NAMES
from api.common.zod import compile_js_regex, js_trim
from api.money import round_ore
from api.reconciliation import db
from api.reconciliation.ledger_settlement_store import fetch_live_ledger_settlements
from api.reconciliation.skattekonto_ledger_plan import to_ore
from api.skatteverket.service import resolve_skattekonto_account
from api.skatteverket.skattekonto_cancelled_entries import load_cancelled_entry_ids
from api.skatteverket.skattekonto_link import (
  SkattekontoLinkError,
  SkattekontoLinkErrorCode,
  error_text,
  evaluate_skattekonto_link,
  group_settles_entry,
  link_skattekonto_rows,
  read_entry_for_link,
  read_linked_amounts,
)

DATE_WINDOW_DAYS = 14
# Most events combined against one verifikat (tax + avgift + a correction or two).
MAX_COMBINED_EVENTS = 4
# How far from a row's day an open row may lie and still be tried together with it (crm#1147).
COMPANION_WINDOW_DAYS = DATE_WINDOW_DAYS
MAX_GROUP_EVENTS = 50
"""Most rows one ticked selection links to one verifikat, as link_skattekonto_rows caps it."""
MAX_CANDIDATES = 25
# Rows whose windows lie at most this many days apart share one read.
TWIN_WINDOW_MERGE_GAP_DAYS = 31
# Open events considered in one combination search; bounds the subset search.
MAX_COMBINED_POOL = 10
LIVE_ENTRY_STATUSES = ["draft", "posted"]
"""Only a live verifikat carries an event: a reversed one is gone and a cancelled draft never reached the ledger."""

SWEDISH_MONTH_NUMBERS = {name: number for number, name in enumerate(SWEDISH_MONTH_NAMES, start=1)}
"""The month names exactly as Skatteverket writes them in production transaktionstext."""

type Period = tuple[int, int]

# Production writes "<keyword> <månad> <år>" ("Avdragen skatt maj 2026"); "Arbetsgivardeklaration 202605" is the test environment.
_MONTH_NAME_PERIOD = compile_js_regex(
  rf"(?:arbetsgivardeklaration|arbetsgivaravgift|avdragen skatt|\bagi\b)\s+({'|'.join(SWEDISH_MONTH_NAMES)})\s+(\d{{4}})\b", ignore_case=True
)
_NUMERIC_PERIOD = compile_js_regex(r"arbetsgivardeklaration\s*(\d{4})[-]?(\d{2})", ignore_case=True)
_AGI_KEYWORD = compile_js_regex(r"(arbetsgivardeklaration|arbetsgivaravgift|personalskatt|a-skatt|\bagi\b)", ignore_case=True)
_NUMERIC_FALLBACK = compile_js_regex(r"(\d{4})[-]?(\d{2})\b")


def _valid_period(year: int, month: int) -> Period | None:
  return (year, month) if 2000 <= year <= 2100 and 1 <= month <= 12 else None


def parse_numeric_agi_period(transaktionstext: str) -> Period | None:
  """(year, month) of the numeric form ("Arbetsgivardeklaration 202605", "AGI 2026-05"). Kept apart from parse_agi_period because
  the settlement's combined-row classifier is pinned to it: a month name always means the split tax and avgift rows. The fallback
  takes the first YYYYMM after any AGI keyword, for older texts."""
  primary = _NUMERIC_PERIOD.search(transaktionstext)
  if primary and (period := _valid_period(int(primary[1]), int(primary[2]))):
    return period
  if not _AGI_KEYWORD.search(transaktionstext.lower()):
    return None
  fallback = _NUMERIC_FALLBACK.search(transaktionstext)
  return _valid_period(int(fallback[1]), int(fallback[2])) if fallback else None


def parse_agi_period(transaktionstext: str) -> Period | None:
  """The AGI period a Skatteverket text names, numeric or by month name. Beslut rows ("Beslut 260703 arbetsgivaravgift mars 2026") parse
  to their period on purpose: a match still needs the exact amount and side, and the settlement never uses this."""
  numeric = parse_numeric_agi_period(transaktionstext)
  if numeric:
    return numeric
  named = _MONTH_NAME_PERIOD.search(transaktionstext)
  return _valid_period(int(named[2]), SWEDISH_MONTH_NUMBERS[named[1].lower()]) if named else None


@dataclass(frozen=True, slots=True)
class OpenRow:
  """An open Skatteverket row. A positive amount is money into the skattekonto: a debit on its ledger account."""

  id: str
  transaktionsdatum: str
  belopp_skatteverket: Decimal
  transaktionstext: str | None = None
  journal_entry_id: str | None = None

  @property
  def side(self) -> Literal["debit", "credit"]:
    return "debit" if self.belopp_skatteverket > 0 else "credit"

  def as_companion(self) -> SkattekontoLedgerTwinCombinedWith:
    return {
      "id": self.id,
      "transaktionsdatum": self.transaktionsdatum,
      "transaktionstext": self.transaktionstext or "",
      "belopp_skatteverket": self.belopp_skatteverket,
    }


def open_row(row: Mapping[str, Any]) -> OpenRow:
  """A skattekonto_transactions row as the matcher reads it."""
  return OpenRow(row["id"], row["transaktionsdatum"], db.num(row["belopp_skatteverket"]), row["transaktionstext"], row.get("journal_entry_id"))


@dataclass(frozen=True, slots=True)
class MatchCandidate:
  journal_entry_id: str
  voucher_number: int | None
  voucher_series: str | None
  entry_date: str
  description: str
  status: str
  matched_amount: Decimal
  matched_side: Literal["debit", "credit"]
  # The text's AGI period names the salary run the verifikat came from. None on a ticked selection, which has no one text.
  matched_via_agi_period: bool | None = None
  # No single line equals the amount, but the entry's lines on the account net to it. Only a bulk suggestion says False.
  matched_via_entry_total: bool | None = None
  # The other open rows this row settles the verifikat together with; linking links all of them.
  combined_with: tuple[OpenRow, ...] = ()
  # The absolute net of this row and combined_with.
  combined_total: Decimal | None = None
  # Rows already linked to the verifikat, which this row keeps settling.
  joins_linked_count: int = 0

  def as_dict(self) -> dict[str, Any]:
    """SkattekontoMatchCandidate, the routes' JSON: an optional field only when it is set."""
    out: dict[str, Any] = {
      "journal_entry_id": self.journal_entry_id,
      "voucher_number": self.voucher_number,
      "voucher_series": self.voucher_series,
      "entry_date": self.entry_date,
      "description": self.description,
      "status": self.status,
      "matched_amount": self.matched_amount,
      "matched_side": self.matched_side,
    }
    if self.matched_via_agi_period is not None:
      out["matched_via_agi_period"] = self.matched_via_agi_period
    if self.matched_via_entry_total is not None:
      out["matched_via_entry_total"] = self.matched_via_entry_total
    if self.combined_with:
      out |= {"combined_with": [row.as_companion() for row in self.combined_with], "combined_total": self.combined_total}
    if self.joins_linked_count:
      out["joins_linked_count"] = self.joins_linked_count
    return out


@dataclass(slots=True)
class _EntryView:
  """The skattekonto lines of one candidate entry plus the amounts of the rows already linked to it."""

  entry: dict[str, Any]
  lines: list[dict[str, Any]] = field(default_factory=list)
  linked: list[Decimal] = field(default_factory=list)

  def candidate(self, row: OpenRow, *, agi_entry_ids: Collection[str] | None) -> MatchCandidate:
    entry = self.entry
    return MatchCandidate(
      journal_entry_id=entry["id"],
      voucher_number=entry["voucher_number"],
      voucher_series=entry["voucher_series"],
      entry_date=entry["entry_date"],
      description=entry["description"],
      status=entry["status"],
      matched_amount=round_ore(abs(row.belopp_skatteverket)),
      matched_side=row.side,
      matched_via_agi_period=None if agi_entry_ids is None else entry["id"] in agi_entry_ids,
    )


async def _load_agi_entry_index(session: AsyncSession, company_id: UUID | str, periods: set[Period]) -> dict[Period, set[str]]:
  """The verifikat of the salary runs each period's AGI declares: salary, avgifter and vacation. A failed read only loses the boost."""
  if not periods:
    return {}
  declarations = await db.guarded(
    session,
    lambda: db.rows(
      session,
      """
      SELECT a.period_year, a.period_month, s.salary_entry_id, s.avgifter_entry_id, s.vacation_entry_id
        FROM agi_declarations a JOIN salary_runs s ON s.id = a.salary_run_id AND s.company_id = a.company_id
       WHERE a.company_id = CAST(:c AS uuid) AND a.period_year = ANY(:years) AND a.period_month = ANY(:months)
      """,
      {"c": str(company_id), "years": [year for year, _ in periods], "months": [month for _, month in periods]},
    ),
    [],
  )
  index: dict[Period, set[str]] = {}
  for row in declarations:
    period = (row["period_year"], row["period_month"])
    entry_ids = {row[column] for column in ("salary_entry_id", "avgifter_entry_id", "vacation_entry_id") if row[column]}
    if period in periods and entry_ids:
      index.setdefault(period, set()).update(entry_ids)
  return index


def _build_entry_views(lines: Sequence[Mapping[str, Any]], linked_rows: Sequence[Mapping[str, Any]], excluded: set[str], account: str) -> dict[str, _EntryView]:
  views: dict[str, _EntryView] = {}
  for line in lines:
    entry = line["journal_entries"]
    if entry["id"] in excluded:
      continue
    views.setdefault(entry["id"], _EntryView(entry)).lines.append(
      {"account_number": account, "debit_amount": round_ore(db.num(line["debit_amount"])), "credit_amount": round_ore(db.num(line["credit_amount"]))}
    )
  for row in linked_rows:
    if view := views.get(row["journal_entry_id"]):
      view.linked.append(db.num(row["belopp_skatteverket"]))
  return views


async def _load_excluded_entry_ids(session: AsyncSession, company_id: UUID | str, from_: str, to: str, account: str) -> set[str]:
  """Never a candidate: cancelled verifikat, and those in a live settlement on the account. A settlement (one event spread over several
  verifikat, or verifikat settled against each other) already explains its members, though most carry no link; proposing one would break
  it. Raises on a failed read."""
  cancelled = await load_cancelled_entry_ids(session, company_id, from_, to, account)
  settlements = await fetch_live_ledger_settlements(session, company_id, account)
  return cancelled | {member.journal_entry_id for member in settlements}


async def _read_linked_rows(session: AsyncSession, company_id: UUID | str, entry_ids: Sequence[str]) -> list[dict[str, Any]]:
  """The Skatteverket rows already linked to these verifikat, with their amounts. Raises on a failed read."""
  async with session.begin_nested():
    return await db.rows(
      session,
      """
      SELECT journal_entry_id, belopp_skatteverket FROM skattekonto_transactions
       WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[])) ORDER BY id
      """,
      {"c": str(company_id), "ids": list(entry_ids)},
    )


async def _load_entry_views(session: AsyncSession, company_id: UUID | str, from_: str, to: str, account: str) -> dict[str, _EntryView]:
  """The live verifikat on the account in the window, with the rows linked to each. Raises on a failed read: without the links, or the
  storno and settlement checks, no candidate is safe."""
  lines = await fetch_entry_lines(
    session,
    entry_columns="id, voucher_number, voucher_series, entry_date, description, status, company_id",
    line_columns="debit_amount, credit_amount",
    filter_entries=lambda q: q.eq("company_id", company_id).gte("entry_date", from_).lte("entry_date", to).in_("status", LIVE_ENTRY_STATUSES),
    filter_lines=lambda q: q.eq("account_number", account),
  )
  entry_ids = list(dict.fromkeys(line["journal_entries"]["id"] for line in lines))
  if not entry_ids:
    return {}
  linked = await _read_linked_rows(session, company_id, entry_ids)
  return _build_entry_views(lines, linked, await _load_excluded_entry_ids(session, company_id, from_, to, account), account)


def _shared_period_start(rows: Sequence[OpenRow]) -> str | None:
  """The first day of the AGI period every row names, None when they disagree or one names none."""
  periods = {parse_agi_period(row.transaktionstext) if row.transaktionstext else None for row in rows}
  period = periods.pop() if len(periods) == 1 else None
  return f"{period[0]}-{period[1]:02d}-01" if period else None


def combined_match_window(event_date: str, rows: Sequence[OpenRow]) -> tuple[str, str]:
  """The entry dates a combined match accepts: 14 days around the event, widened back to the declaration month when every row names the
  same one. An AGI liability is commonly booked in the salary month and drawn on the 12th of the next."""
  base = add_days_iso(event_date, -DATE_WINDOW_DAYS)
  return min(base, _shared_period_start(rows) or base), add_days_iso(event_date, DATE_WINDOW_DAYS)


def group_match_window(rows: Sequence[OpenRow]) -> tuple[str, str]:
  """combined_match_window for rows of any dates: from the earliest row's start to 14 days after the latest. One rule for a ticked
  selection and for the groups the single-row search builds, so the same rows are never judged by two (crm#1147)."""
  dates = [row.transaktionsdatum for row in rows]
  return combined_match_window(min(dates), rows)[0], add_days_iso(max(dates), DATE_WINDOW_DAYS)


def _amounts(rows: Sequence[OpenRow]) -> list[Decimal]:
  return [row.belopp_skatteverket for row in rows]


def _mixes_signs(amounts: Sequence[Decimal]) -> bool:
  return any(amount > 0 for amount in amounts) and any(amount < 0 for amount in amounts)


def _has_zero_sum_part(amounts: Sequence[Decimal]) -> bool:
  """Does a proper part of the group net to zero? Then the rest settles the verifikat without it, and the group is never the
  verifikat's explanation: an inbetalning and the debit it paid, next to the event the verifikat really carries."""
  ore = [to_ore(amount) for amount in amounts]
  return any(sum(part) == 0 for size in range(1, len(ore)) for part in combinations(ore, size))


def _unambiguous_combined_matches(
  pool: Sequence[OpenRow], views: Sequence[_EntryView], can_take: Callable[[_EntryView], bool], account: str
) -> list[tuple[tuple[OpenRow, ...], _EntryView]]:
  """The groups of 2 to MAX_COMBINED_EVENTS rows of one day whose amounts together settle a verifikat, dropping every group that shares a
  row or its verifikat with another."""
  # A group's window never reaches past the widest window of one of its rows.
  windows = [combined_match_window(row.transaktionsdatum, [row]) for row in pool]
  from_, to = min(window[0] for window in windows), max(window[1] for window in windows)
  reachable = [view for view in views if can_take(view) and from_ <= view.entry["entry_date"] <= to]
  found: list[tuple[tuple[OpenRow, ...], _EntryView]] = []
  for size in range(2, min(MAX_COMBINED_EVENTS, len(pool)) + 1):
    for group in combinations(pool, size):
      amounts = _amounts(group)
      if _has_zero_sum_part(amounts):
        continue
      start, end = combined_match_window(group[0].transaktionsdatum, group)
      found.extend((group, view) for view in reachable if start <= view.entry["entry_date"] <= end and group_settles_entry(view.lines, amounts, account).ok)

  def contested(index: int) -> bool:
    group, view = found[index]
    ids = {row.id for row in group}
    return any(
      other != index and (other_view.entry["id"] == view.entry["id"] or any(row.id in ids for row in other_group))
      for other, (other_group, other_view) in enumerate(found)
    )

  return [match for index, match in enumerate(found) if not contested(index)]


async def find_match_suggestions_bulk(
  session: AsyncSession, company_id: UUID | str, rows: Sequence[OpenRow], account: str | None = None
) -> dict[str, MatchCandidate] | None:
  """The one verifikat to propose for each open row, by row id: findMatchSuggestionsBulkOrNull. None when a read it needs failed; an empty
  answer means no row has a candidate. A caller that stores the answer must tell the two apart, or a failed read clears every proposal.

  1. A text naming an AGI period prefers the verifikat of that period's salary run.
  2. Otherwise only an unambiguous exact match: a single candidate. An entry with links qualifies only while the whole group still
     settles it.
  3. Rows of one day are combined, 2 to MAX_COMBINED_EVENTS against one verifikat. First those of one sign ("Avdragen skatt" +
     "Arbetsgivaravgift"), then groups of both signs (an inbetalning booked net of what it paid), which must hold no part netting to
     zero and no row that settles a verifikat alone.
  4. Identical rows (same date, amount and text) with the same candidates nobody else wants are assigned one to one: which of them
     links where changes nothing in the ledger."""
  unmatched = [row for row in rows if not row.journal_entry_id]
  if not unmatched:
    return {}
  try:
    account = account or await resolve_skattekonto_account(session, company_id)
    from_ = min(combined_match_window(row.transaktionsdatum, [row])[0] for row in unmatched)
    to = add_days_iso(max(row.transaktionsdatum for row in unmatched), DATE_WINDOW_DAYS)
    views = await _load_entry_views(session, company_id, from_, to, account)
  except Exception:
    # Without the links, or the storno and settlement checks, no candidate is safe to propose.
    return None

  period_by_row = {row.id: period for row in unmatched if row.transaktionstext and (period := parse_agi_period(row.transaktionstext))}
  agi_index = await _load_agi_entry_index(session, company_id, set(period_by_row.values()))
  return _Assignment(unmatched, views, {row_id: agi_index.get(period) for row_id, period in period_by_row.items()}, account).run()


class _Assignment:
  """The one-to-one assignment across rows: two rows that each see exactly one candidate must not both be proposed the same verifikat."""

  def __init__(self, rows: Sequence[OpenRow], views: dict[str, _EntryView], agi_entry_ids: Mapping[str, set[str] | None], account: str) -> None:
    self.rows = sorted(rows, key=lambda row: (row.transaktionsdatum, row.id))
    self.views = list(views.values())
    self.agi_entry_ids = agi_entry_ids
    self.account = account
    self.candidates = {row.id: self._candidates_of(row) for row in self.rows}
    self.suggestions: dict[str, MatchCandidate] = {}
    self.used: set[str] = set()

  def run(self) -> dict[str, MatchCandidate]:
    self._assign_single()
    self._assign_combined(mixed=False)
    self._assign_combined(mixed=True)
    self._assign_interchangeable()
    return self.suggestions

  def _candidates_of(self, row: OpenRow) -> list[MatchCandidate]:
    from_, to = add_days_iso(row.transaktionsdatum, -DATE_WINDOW_DAYS), add_days_iso(row.transaktionsdatum, DATE_WINDOW_DAYS)
    matches = []
    for view in self.views:
      if not from_ <= view.entry["entry_date"] <= to:
        continue
      settles = group_settles_entry(view.lines, [*view.linked, row.belopp_skatteverket], self.account)
      if settles.ok:
        candidate = view.candidate(row, agi_entry_ids=self.agi_entry_ids.get(row.id) or ())
        matches.append(replace(candidate, matched_via_entry_total=settles.via == "entry_total", joins_linked_count=len(view.linked)))
    # Nearest date first, so the assignment is deterministic.
    return sorted(matches, key=lambda match: (abs(days_between_iso(row.transaktionsdatum, match.entry_date)), match.journal_entry_id))

  def _free(self, row: OpenRow) -> list[MatchCandidate]:
    return [match for match in self.candidates[row.id] if match.journal_entry_id not in self.used]

  def _open(self) -> list[OpenRow]:
    return [row for row in self.rows if row.id not in self.suggestions]

  def _pick(self, row: OpenRow) -> MatchCandidate | None:
    free = self._free(row)
    of_period = [match for match in free if match.matched_via_agi_period]
    if len(of_period) == 1:
      return of_period[0]
    # A split-line match never outranks a single-line one.
    exact = [match for match in free if not match.matched_via_entry_total]
    if len(exact) == 1:
      return exact[0]
    return free[0] if not exact and len(free) == 1 else None

  def _assign_single(self) -> None:
    # Rows whose AGI period is known are the best informed and go first.
    for with_period in (True, False):
      for row in self._open():
        if bool(self.agi_entry_ids.get(row.id)) == with_period and (chosen := self._pick(row)):
          self.suggestions[row.id] = chosen
          self.used.add(chosen.journal_entry_id)

  def _assign_combined(self, *, mixed: bool) -> None:
    """One day at a time in date order, so an earlier group's verifikat is taken before a later group's wider window sees it."""
    pools: dict[tuple[str, bool], list[OpenRow]] = {}
    for row in self._open():
      if row.belopp_skatteverket:
        pools.setdefault((row.transaktionsdatum, not mixed and row.belopp_skatteverket > 0), []).append(row)
    for pool in pools.values():
      # A day of one sign was searched in full by the first round.
      if not 2 <= len(pool) <= MAX_COMBINED_POOL or (mixed and not _mixes_signs(_amounts(pool))):
        continue
      for group, view in _unambiguous_combined_matches(pool, self.views, self._can_take, self.account):
        if mixed and (not _mixes_signs(_amounts(group)) or any(self.candidates[row.id] for row in group)):
          continue
        total = abs(round_ore(sum(_amounts(group), Decimal(0))))
        for row in group:
          candidate = view.candidate(row, agi_entry_ids=self.agi_entry_ids.get(row.id) or ())
          self.suggestions[row.id] = replace(candidate, combined_with=tuple(other for other in group if other is not row), combined_total=total)
        self.used.add(view.entry["id"])

  def _can_take(self, view: _EntryView) -> bool:
    return view.entry["id"] not in self.used and not view.linked

  def _assign_interchangeable(self) -> None:
    """Last, so it only fills rows every earlier pass left. Rows that see more verifikat than there are identical rows stay ambiguous;
    more rows than verifikat leaves the surplus, events the ledger lacks, unproposed."""
    identical: dict[tuple[str, int, str], list[OpenRow]] = {}
    for row in self._open():
      identical.setdefault((row.transaktionsdatum, to_ore(row.belopp_skatteverket), js_trim(row.transaktionstext or "").lower()), []).append(row)
    for group in identical.values():
      shared = self._free(group[0])
      if len(group) < 2 or not 2 <= len(shared) <= len(group):
        continue
      # A split-line or joined verifikat is never interchangeable.
      if any(match.matched_via_entry_total or match.joins_linked_count for match in shared):
        continue
      shared_ids = {match.journal_entry_id for match in shared}
      if any({match.journal_entry_id for match in self._free(row)} != shared_ids for row in group):
        continue
      group_ids = {row.id for row in group}
      if any(match.journal_entry_id in shared_ids for row in self._open() if row.id not in group_ids for match in self._free(row)):
        continue
      for row, entry in zip(group, shared, strict=False):
        self.suggestions[row.id] = next(match for match in self._free(row) if match.journal_entry_id == entry.journal_entry_id)
      self.used |= shared_ids


class SkattekontoMatchError(Exception):
  """A row, a selection or a candidate the match flow refuses."""

  def __init__(self, message: str, code: SkattekontoLinkErrorCode) -> None:
    super().__init__(message)
    self.message = message
    self.code = code


_ROW_COLUMNS = "id, transaktionsdatum, transaktionstext, belopp_skatteverket, journal_entry_id, is_ignored, status"


def _search_failed(err: Exception) -> RuntimeError:
  return RuntimeError(f"Kunde inte söka kandidater: {error_text(err)}")


async def _read_rows(session: AsyncSession, company_id: UUID | str, ids: Sequence[str]) -> list[dict[str, Any]]:
  return await db.rows(
    session,
    f"SELECT {_ROW_COLUMNS} FROM skattekonto_transactions WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) ORDER BY id",
    {"c": str(company_id), "ids": list(ids)},
  )


async def _read_open_row(session: AsyncSession, company_id: UUID | str, transaction_id: str) -> dict[str, Any]:
  """The row, unless it is gone or already linked."""
  row = next(iter(await db.guarded(session, lambda: _read_rows(session, company_id, [transaction_id]), [])), None)
  if row is None:
    raise SkattekontoMatchError("Skattekonto-transaktionen hittades inte.", "TRANSACTION_NOT_FOUND")
  if row["journal_entry_id"]:
    raise SkattekontoMatchError("Transaktionen är redan kopplad till ett verifikat.", "ALREADY_BOOKED")
  return row


async def find_match_candidates(session: AsyncSession, company_id: UUID | str, transaction_id: str, account: str | None = None) -> list[MatchCandidate]:
  """The verifikat that look like the ledger side of one row, at most 25 (find_ledger_twin_candidates)."""
  row = open_row(await _read_open_row(session, company_id, transaction_id))
  return (await find_ledger_twin_candidates(session, company_id, [row], account))[row.id][:MAX_CANDIDATES]


async def find_group_match_candidates(
  session: AsyncSession, company_id: UUID | str, transaction_ids: Sequence[str], account: str | None = None
) -> list[MatchCandidate]:
  """The verifikat several rows the user ticked settle together with whatever is linked to them already, at most 25, nearest the earliest
  row first. The selection is the user's own, so its rows may have either sign and any dates."""
  ids = list(dict.fromkeys(transaction_ids))
  if not 2 <= len(ids) <= MAX_GROUP_EVENTS:
    raise SkattekontoMatchError(f"Välj mellan 2 och {MAX_GROUP_EVENTS} händelser.", "INVALID_CANDIDATE")
  found = await db.guarded(session, lambda: _read_rows(session, company_id, ids), [])
  if len(found) != len(ids):
    raise SkattekontoMatchError("Någon av skattekonto-transaktionerna hittades inte.", "TRANSACTION_NOT_FOUND")
  if any(row["journal_entry_id"] for row in found):
    raise SkattekontoMatchError("En av transaktionerna är redan kopplad till ett verifikat.", "ALREADY_BOOKED")
  if any(row["is_ignored"] for row in found):
    raise SkattekontoMatchError("En av transaktionerna är ignorerad. Återställ den innan du kopplar.", "ROW_IGNORED")
  if any(row["status"] != "booked" for row in found):
    raise SkattekontoMatchError("En kommande händelse kan inte kopplas ännu.", "INVALID_CANDIDATE")

  rows = [open_row(row) for row in found]
  account = account or await resolve_skattekonto_account(session, company_id)
  try:
    async with session.begin_nested():
      views = await _load_entry_views(session, company_id, *group_match_window(rows), account)
  except Exception as err:
    raise _search_failed(err) from err
  # The selection as one event, for the candidate's amount and side.
  whole = OpenRow("", min(row.transaktionsdatum for row in rows), round_ore(sum(_amounts(rows), Decimal(0))))
  candidates = []
  for view in views.values():
    settles = group_settles_entry(view.lines, [*view.linked, *_amounts(rows)], account)
    if settles.ok:
      candidate = view.candidate(whole, agi_entry_ids=None)
      candidates.append(replace(candidate, matched_via_entry_total=settles.via == "entry_total" or None, joins_linked_count=len(view.linked)))
  candidates.sort(key=lambda match: (abs(days_between_iso(match.entry_date, whole.transaktionsdatum)), -(match.voucher_number or 0)))
  return candidates[:MAX_CANDIDATES]


async def find_ledger_twin_candidates_for_ids(
  session: AsyncSession, company_id: UUID | str, ids: Sequence[str], account: str | None = None
) -> dict[str, list[MatchCandidate]]:
  """find_ledger_twin_candidates for the open rows among `ids`. A booked, ignored or unknown id is left out: the booking answers for it."""
  if not ids:
    return {}
  try:
    async with session.begin_nested():
      rows = await _read_rows(session, company_id, ids)
  except Exception as err:
    raise _search_failed(err) from err
  return await find_ledger_twin_candidates(
    session, company_id, [open_row(row) for row in rows if not row["journal_entry_id"] and not row["is_ignored"]], account
  )


async def find_ledger_twin_candidates(
  session: AsyncSession, company_id: UUID | str, probes: Sequence[OpenRow], account: str | None = None
) -> dict[str, list[MatchCandidate]]:
  """Every verifikat that already carries each row's event, exact to the öre: the match dialog's list and the booking guard's "the
  ledger already has this", so a refused booking always points at something the dialog can link.

  A verifikat counts when the row settles its movement on the account alone or together with the rows already linked to it (14 days
  either way), or together with other open rows: same-day rows of its sign, else the day's one mixed-sign group, else rows of its sign
  up to 14 days away. A verifikat that already carries links takes such a group only when the two explain its whole movement.

  Every probe gets an entry, the AGI period's verifikat first, then the nearest date, then the highest number. Raises when a read
  fails: without the links or the storno check no answer is safe."""
  out: dict[str, list[MatchCandidate]] = {probe.id: [] for probe in probes}
  if not probes:
    return out
  account = account or await resolve_skattekonto_account(session, company_id)
  try:
    async with session.begin_nested():
      # One read per cluster of nearby rows: two rows years apart never pull in every verifikat between them.
      for cluster in cluster_probes_by_window(probes):
        out.update(await _search_window(session, company_id, cluster, account))
  except Exception as err:
    raise _search_failed(err) from err
  return out


def _probe_window(probe: OpenRow) -> tuple[str, str]:
  """The entry dates any candidate of the row can have. Grouped with a row up to 14 days away the group's window reaches 14 days past
  that row."""
  reach = COMPANION_WINDOW_DAYS + DATE_WINDOW_DAYS
  own = combined_match_window(probe.transaktionsdatum, [probe])[0]
  return min(own, add_days_iso(probe.transaktionsdatum, -reach)), add_days_iso(probe.transaktionsdatum, reach)


def cluster_probes_by_window(probes: Sequence[OpenRow]) -> list[list[OpenRow]]:
  """Split the rows into groups whose windows overlap or lie within a short gap of each other."""
  clusters: list[list[OpenRow]] = []
  reach = ""
  for probe in sorted(probes, key=lambda probe: _probe_window(probe)[0]):
    from_, to = _probe_window(probe)
    if not clusters or from_ > add_days_iso(reach, TWIN_WINDOW_MERGE_GAP_DAYS):
      clusters.append([])
      reach = to
    clusters[-1].append(probe)
    reach = max(reach, to)
  return clusters


async def _read_open_rows_by_date(session: AsyncSession, company_id: UUID | str, probes: Sequence[OpenRow]) -> dict[str, list[OpenRow]]:
  dates = [probe.transaktionsdatum for probe in probes]
  rows = await db.rows(
    session,
    f"""
    SELECT {_ROW_COLUMNS} FROM skattekonto_transactions
     WHERE company_id = CAST(:c AS uuid) AND transaktionsdatum BETWEEN CAST(CAST(:from_ AS text) AS date) AND CAST(CAST(:to AS text) AS date)
       AND status = 'booked' AND NOT is_ignored AND journal_entry_id IS NULL
     ORDER BY id
    """,
    {"c": str(company_id), "from_": add_days_iso(min(dates), -COMPANION_WINDOW_DAYS), "to": add_days_iso(max(dates), COMPANION_WINDOW_DAYS)},
  )
  by_date: dict[str, list[OpenRow]] = {}
  for row in rows:
    by_date.setdefault(row["transaktionsdatum"], []).append(open_row(row))
  return by_date


def _mixed_group_companions(
  probes: Sequence[OpenRow], open_by_date: Mapping[str, Sequence[OpenRow]], views: Sequence[_EntryView], account: str
) -> dict[tuple[str, str], tuple[OpenRow, ...]]:
  """The mixed-sign groups of the probes' days, by the proposal pass's rules (find_match_suggestions_bulk): (row id, verifikat id) to the
  group's other rows."""

  def settles_alone(row: OpenRow) -> bool:
    # Booked separately, so never part of a net line.
    from_, to = add_days_iso(row.transaktionsdatum, -DATE_WINDOW_DAYS), add_days_iso(row.transaktionsdatum, DATE_WINDOW_DAYS)
    return any(
      from_ <= view.entry["entry_date"] <= to and group_settles_entry(view.lines, [*view.linked, row.belopp_skatteverket], account).ok for view in views
    )

  out: dict[tuple[str, str], tuple[OpenRow, ...]] = {}
  for day in dict.fromkeys(probe.transaktionsdatum for probe in probes):
    of_day = [*open_by_date.get(day, ()), *(probe for probe in probes if probe.transaktionsdatum == day)]
    pool = list({row.id: row for row in of_day if row.belopp_skatteverket}.values())
    if not 2 <= len(pool) <= MAX_COMBINED_POOL or not _mixes_signs(_amounts(pool)):
      continue
    for group, view in _unambiguous_combined_matches(pool, views, lambda view: not view.linked, account):
      if _mixes_signs(_amounts(group)) and not any(settles_alone(row) for row in group):
        out |= {(row.id, view.entry["id"]): tuple(other for other in group if other.id != row.id) for row in group}
  return out


@dataclass(frozen=True, slots=True)
class _CompanionGroup:
  """Open rows tried together with one searched row."""

  rows: tuple[OpenRow, ...]
  window: tuple[str, str]
  # The searched row's amount first.
  amounts: list[Decimal]

  def settles(self, view: _EntryView, account: str) -> bool:
    if not self.window[0] <= view.entry["entry_date"] <= self.window[1]:
      return False
    if not view.linked:
      return group_settles_entry(view.lines, self.amounts, account).ok
    # The sum rule is not enough here: with fixed salaries last month's fully linked voucher plus this month's identical rows also sum
    # to one of its lines, and that voucher has nothing left for them.
    joined = evaluate_skattekonto_link(view.lines, view.linked, self.amounts, account=account)
    return joined["ok"] and joined["remainder"] == 0


def _companion_groups(probe: OpenRow, open_by_date: Mapping[str, Sequence[OpenRow]]) -> tuple[list[_CompanionGroup], list[_CompanionGroup]]:
  """The groups of open same-sign rows to try with the row, smallest first: those of its own day, and those that borrow another day's."""

  def same_sign(day: str) -> list[OpenRow]:
    rows = open_by_date.get(day, ())
    return [row for row in rows if row.id != probe.id and row.belopp_skatteverket * probe.belopp_skatteverket > 0]

  def groups(pool: Sequence[OpenRow]) -> list[tuple[OpenRow, ...]]:
    return [group for size in range(1, MAX_COMBINED_EVENTS) for group in combinations(pool, size)]

  def as_group(rows: tuple[OpenRow, ...]) -> _CompanionGroup:
    return _CompanionGroup(rows, group_match_window([probe, *rows]), _amounts([probe, *rows]))

  day = probe.transaktionsdatum
  own = same_sign(day)[:MAX_COMBINED_POOL]
  # The day's own rows keep their slots, then the nearest day first, the earlier one on a tie.
  nearby = [add_days_iso(day, offset * sign) for offset in range(1, COMPANION_WINDOW_DAYS + 1) for sign in (-1, 1)]
  wide = [*own, *(row for other in nearby for row in same_sign(other))][:MAX_COMBINED_POOL]
  borrowing = [group for group in groups(wide) if any(row.transaktionsdatum != day for row in group)] if len(wide) > len(own) else []
  return [as_group(group) for group in groups(own)], [as_group(group) for group in borrowing]


async def _search_window(session: AsyncSession, company_id: UUID | str, probes: Sequence[OpenRow], account: str) -> dict[str, list[MatchCandidate]]:
  """find_ledger_twin_candidates for one cluster, over one read of its joint window."""
  windows = [_probe_window(probe) for probe in probes]
  views = list((await _load_entry_views(session, company_id, min(w[0] for w in windows), max(w[1] for w in windows), account)).values())
  if not views:
    return {}
  period_by_probe = {probe.id: period for probe in probes if probe.transaktionstext and (period := parse_agi_period(probe.transaktionstext))}
  agi_index = await _load_agi_entry_index(session, company_id, set(period_by_probe.values()))
  open_by_date = await _read_open_rows_by_date(session, company_id, probes)
  mixed = _mixed_group_companions(probes, open_by_date, views, account)

  out: dict[str, list[MatchCandidate]] = {}
  for probe, (reach_from, reach_to) in zip(probes, windows, strict=True):
    from_, to = add_days_iso(probe.transaktionsdatum, -DATE_WINDOW_DAYS), add_days_iso(probe.transaktionsdatum, DATE_WINDOW_DAYS)
    same_day, borrowing = _companion_groups(probe, open_by_date)
    agi_entry_ids = agi_index.get(period_by_probe[probe.id], ()) if probe.id in period_by_probe else ()
    candidates: list[MatchCandidate] = []
    for view in views:
      if not reach_from <= view.entry["entry_date"] <= reach_to:
        continue
      candidate = replace(view.candidate(probe, agi_entry_ids=agi_entry_ids), joins_linked_count=len(view.linked))
      if from_ <= view.entry["entry_date"] <= to:
        settles = group_settles_entry(view.lines, [*view.linked, probe.belopp_skatteverket], account)
        if settles.ok:
          candidates.append(replace(candidate, matched_via_entry_total=settles.via == "entry_total" or None))
          continue
      group = (
        next((group.rows for group in same_day if group.settles(view, account)), None)
        or mixed.get((probe.id, view.entry["id"]))
        or next((group.rows for group in borrowing if group.settles(view, account)), None)
      )
      if group:
        total = abs(round_ore(sum(_amounts([probe, *group]), Decimal(0))))
        candidates.append(replace(candidate, combined_with=group, combined_total=total))
    candidates.sort(
      key=lambda match: (not match.matched_via_agi_period, abs(days_between_iso(match.entry_date, probe.transaktionsdatum)), -(match.voucher_number or 0))
    )
    out[probe.id] = candidates
  return out


_LINK_TO_MATCH_CODE: dict[SkattekontoLinkErrorCode, SkattekontoLinkErrorCode] = {"LINK_RACE": "ENTRY_ALREADY_LINKED"}
_MATCH_CODES = frozenset({"TRANSACTION_NOT_FOUND", "ALREADY_BOOKED", "ROW_IGNORED", "ENTRY_NOT_FOUND", "ENTRY_ALREADY_LINKED", "INVALID_CANDIDATE"})


async def match_skattekonto_to_entry(
  session: AsyncSession,
  company_id: UUID | str,
  transaction_id: str,
  journal_entry_id: str,
  also_transaction_ids: Sequence[str] = (),
  account: str | None = None,
) -> None:
  """Link a row to the verifikat the user picked, checked again here: together with the rows already on it, it must settle the verifikat.
  `also_transaction_ids`: the other rows of a combined candidate, linked all or nothing."""
  others = [other for other in dict.fromkeys(also_transaction_ids) if other != transaction_id]
  if others:
    try:
      await link_skattekonto_rows(session, company_id, [transaction_id, *others], journal_entry_id, account=account)
    except SkattekontoLinkError as err:
      code = _LINK_TO_MATCH_CODE.get(err.code, err.code)
      raise SkattekontoMatchError(err.message, code if code in _MATCH_CODES else "INVALID_CANDIDATE") from err
    return

  row = await _read_open_row(session, company_id, transaction_id)
  if row["is_ignored"]:
    raise SkattekontoMatchError("Transaktionen är ignorerad. Återställ den innan du bokför.", "ROW_IGNORED")
  entry = await read_entry_for_link(session, company_id, journal_entry_id)
  if entry is None:
    raise SkattekontoMatchError("Verifikatet hittades inte.", "ENTRY_NOT_FOUND")
  if entry["status"] == "reversed":
    raise SkattekontoMatchError("Verifikatet är makulerat och kan inte matchas.", "INVALID_CANDIDATE")
  linked = [db.num(held["belopp_skatteverket"]) for held in await read_linked_amounts(session, company_id, journal_entry_id)]
  account = account or await resolve_skattekonto_account(session, company_id)
  if not group_settles_entry(entry["lines"], [*linked, db.num(row["belopp_skatteverket"])], account).ok:
    if linked:
      raise SkattekontoMatchError("Verifikatet är redan kopplat till en annan skattekonto-transaktion.", "ENTRY_ALREADY_LINKED")
    raise SkattekontoMatchError(f"Verifikatet saknar en matchande rad på {account}.", "INVALID_CANDIDATE")
  _, error = await db.attempt(
    session,
    lambda: db.execute(
      session,
      """
      UPDATE skattekonto_transactions SET journal_entry_id = CAST(:je AS uuid)
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL
      """,
      {"id": transaction_id, "c": str(company_id), "je": journal_entry_id},
    ),
  )
  if error is not None:
    raise RuntimeError(f"Kunde inte koppla transaktionen: {error_text(error)}") from error
