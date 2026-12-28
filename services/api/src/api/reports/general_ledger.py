"""The huvudbok (port of src/lib/reports/general-ledger.ts): the full ledger, the overview the view opens with and one account's lines
a page at a time, in ledger order or arranged."""

import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.trial_balance_aggregates import get_trial_balance_aggregates
from api.common.db_error import db_error
from api.common.invariants.uuid import is_uuid
from api.money import js_round2, round_ore
from api.reports.general_ledger_rows import LedgerRowSort, arrange_ledger_rows
from api.reports.opening_balances import get_opening_balances

_ZERO = Decimal(0)

GENERAL_LEDGER_INLINE_LINES = 2000
"""At most this many lines in the whole overview come with it, so a small ledger reads as one page."""
GENERAL_LEDGER_PAGE_SIZE = 500
"""Lines per account page."""
_MOST_LINES_PER_READ = 5000
"""The most lines get_general_ledger_account_page returns: how an account is read when it is collected for an arrangement."""

type LedgerPosition = tuple[str, int, str | None]
"""(entry_date, voucher_number, line id) of the last line read; without the line id, the whole of that voucher number."""


async def generate_general_ledger(
  session: AsyncSession,
  company_id: UUID | str,
  period_id: UUID | str,
  account_from: str | None = None,
  account_to: str | None = None,
  *,
  dimensions: Mapping[str, str] | None = None,
  from_date: str | None = None,
  to_date: str | None = None,
) -> dict[str, Any]:
  """generateGeneralLedger: {accounts: [{account_number, account_name, opening_balance, closing_balance, total_debit,
  total_credit, lines: [{journal_entry_id, source_type, voucher_series, voucher_number, date, description, debit, credit,
  balance, dimensions?}]}], period} of a fiscal period; empty for an unknown one.

  The lines come in one statement, so they are one state of the ledger. The opening balance entry is apart from them. A dimension
  filter scopes the opening balances to the object's own IB lines (#3313); one that resets annually opens at zero. Lines before
  `from_date` roll into the opening balance, so the running balance at the range start is the full year's. Accounts with a balance
  into the range but no lines in it are included."""
  dimensions = dict(dimensions) if dimensions else None
  period = await _period(session, company_id, period_id)
  if period is None:
    return {"accounts": [], "period": {"start": "", "end": ""}}
  opening = await get_opening_balances(session, company_id, period, dimensions=dimensions)
  scope = {
    "company_id": str(company_id),
    "fiscal_period_id": str(period_id),
    "from_date": None,
    "to_date": date.fromisoformat(to_date) if to_date else None,
    "exclude_entry_id": opening["obEntryId"],
  }
  at_start = {account: sums["debit"] - sums["credit"] for account, sums in opening["balances"].items()}
  lines: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
  for row in await _ledger_lines(session, scope, dimensions, account_from, account_to):
    number = row["account_number"]
    if from_date and row["entry_date"].isoformat() < from_date:
      movement = round_ore(row["debit_amount"] or _ZERO) - round_ore(row["credit_amount"] or _ZERO)
      at_start[number] = round_ore(at_start.get(number, _ZERO) + movement)
    else:
      lines[number].append(row)
  numbers = set(lines) | {account for account, balance in at_start.items() if abs(balance) > Decimal("0.005")}
  names = await _account_names(session, company_id)
  accounts = []
  for number in sorted(n for n in numbers if (not account_from or n >= account_from) and (not account_to or n <= account_to)):
    opening_balance = js_round2(at_start.get(number, _ZERO))
    rows = _with_balances(opening_balance, lines[number])
    debit, credit = (sum((row[side] for row in rows), _ZERO) for side in ("debit", "credit"))
    accounts.append(
      {
        "account_number": number,
        "account_name": names.get(number) or f"Konto {number}",
        "opening_balance": opening_balance,
        "lines": rows,
        "closing_balance": js_round2(opening_balance + debit - credit),
        "total_debit": js_round2(debit),
        "total_credit": js_round2(credit),
      }
    )
  return {
    "accounts": accounts,
    "period": {"start": from_date or period["period_start"].isoformat(), "end": to_date or period["period_end"].isoformat()},
  }


async def generate_general_ledger_overview(
  session: AsyncSession,
  company_id: UUID | str,
  period_id: UUID | str,
  account_from: str | None = None,
  account_to: str | None = None,
  *,
  dimensions: dict[str, str] | None = None,
  from_date: str | None = None,
  to_date: str | None = None,
) -> dict[str, Any]:
  """generateGeneralLedgerOverview: per account the balance at the window start, the window's debit and credit, the closing
  balance and the line count, from the ledger's summaries, so the cost does not grow with the number of verifikat. A ledger
  of at most GENERAL_LEDGER_INLINE_LINES lines in range brings them along (lines_included)."""
  dimensions = dimensions or None
  period = await _period(session, company_id, period_id)
  if period is None:
    return {"accounts": [], "period": {"start": "", "end": ""}, "lines_included": True}
  window = {"start": from_date or period["period_start"].isoformat(), "end": to_date or period["period_end"].isoformat()}
  opening = await get_opening_balances(session, company_id, period, dimensions=dimensions)
  first, last = (date.fromisoformat(day) if day else None for day in (from_date, to_date))
  scope = {
    "company_id": str(company_id),
    "fiscal_period_id": str(period_id),
    "from_date": first,
    "to_date": last,
    "exclude_entry_id": opening["obEntryId"],
  }
  try:
    activity = await get_trial_balance_aggregates(
      session, company_id, period_id, "include", first, last, exclude_entry_id=opening["obEntryId"], dimensions=dimensions
    )
  except DBAPIError as error:
    raise db_error(error, "get_trial_balance_aggregates failed") from error
  line_counts = await _ledger_line_counts(session, scope, dimensions)
  names = await _account_names(session, company_id)

  # The IB plus the period's movement before the window.
  at_start: dict[str, Decimal] = defaultdict(Decimal, {account: sums["debit"] - sums["credit"] for account, sums in opening["balances"].items()})
  movement: dict[str, tuple[Decimal, Decimal]] = {}
  for row in activity:
    if row["bucket"] == "rollforward":
      at_start[row["account_number"]] += row["debit"] - row["credit"]
    else:
      movement[row["account_number"]] = (row["debit"], row["credit"])

  # The accounts with lines in the window, and those carrying a balance into it.
  numbers = set(line_counts) | {account for account, balance in at_start.items() if abs(balance) > Decimal("0.005")}
  accounts: list[dict[str, Any]] = []
  for number in sorted(n for n in numbers if (not account_from or n >= account_from) and (not account_to or n <= account_to)):
    opening_balance = round_ore(at_start.get(number, _ZERO))
    debit, credit = movement.get(number, (_ZERO, _ZERO))
    accounts.append(
      {
        "account_number": number,
        "account_name": names.get(number) or f"Konto {number}",
        "opening_balance": opening_balance,
        "closing_balance": round_ore(opening_balance + debit - credit),
        "total_debit": round_ore(debit),
        "total_credit": round_ore(credit),
        "line_count": line_counts.get(number, 0),
      }
    )

  total_lines = sum(account["line_count"] for account in accounts)
  if total_lines > GENERAL_LEDGER_INLINE_LINES:
    return {"accounts": accounts, "period": window, "lines_included": False}
  lines: dict[str, list[dict[str, Any]]] = defaultdict(list)
  if total_lines:
    for row in await _ledger_lines(session, scope, dimensions, account_from, account_to):
      lines[row["account_number"]].append(row)
  for account in accounts:
    account["lines"] = _with_balances(account["opening_balance"], lines.get(account["account_number"], []))
  return {"accounts": accounts, "period": window, "lines_included": True}


async def generate_general_ledger_account_page(
  session: AsyncSession,
  company_id: UUID | str,
  period_id: UUID | str,
  account_number: str,
  *,
  dimensions: Mapping[str, str] | None = None,
  from_date: str | None = None,
  to_date: str | None = None,
  after: LedgerPosition | None = None,
  limit: int = GENERAL_LEDGER_PAGE_SIZE,
) -> dict[str, Any]:
  """generateGeneralLedgerAccountPage: {lines, next}: the lines and balances generate_general_ledger shows for the account, a page
  at a time from `after` on. `next` is the last line's {date, voucher_number, line_id}, or None when the page ends the account."""
  dimensions = dict(dimensions) if dimensions else None
  period = await _period(session, company_id, period_id)
  if period is None:
    return {"lines": [], "next": None}
  opening = await get_opening_balances(session, company_id, period, dimensions=dimensions)
  page = await get_general_ledger_account_page(
    session,
    company_id,
    period_id,
    account_number,
    limit=limit,
    from_date=from_date,
    to_date=to_date,
    exclude_entry_id=opening["obEntryId"],
    dimensions=dimensions,
    after=after,
  )
  ib = opening["balances"].get(account_number, {"debit": _ZERO, "credit": _ZERO})
  # The IB plus every earlier line of the period, before the window and before the cursor.
  start = round_ore(ib["debit"] - ib["credit"] + page["before_debit"] - page["before_credit"])
  rows = page["lines"]
  last = rows[-1] if rows and len(rows) >= limit else None
  return {
    "lines": _with_balances(start, rows),
    "next": {"date": last["entry_date"], "voucher_number": last["voucher_number"], "line_id": last["line_id"]} if last else None,
  }


async def generate_general_ledger_arranged_page(
  session: AsyncSession,
  company_id: UUID | str,
  period_id: UUID | str,
  account_number: str,
  *,
  dimensions: Mapping[str, str] | None = None,
  from_date: str | None = None,
  to_date: str | None = None,
  sort: LedgerRowSort | None = None,
  search: str | None = None,
  offset: int = 0,
  limit: int = GENERAL_LEDGER_PAGE_SIZE,
) -> dict[str, Any]:
  """generateGeneralLedgerArrangedPage: {lines, line_count, next_offset, matched}: one account's lines sorted on something else than
  ledger order, or narrowed by a search, from `offset` on. `line_count` and `matched` (the found lines' debit and credit, None
  without a search) are over every page. No index answers either, so the account is read to its end, and each line keeps the
  balance it has in ledger order."""
  lines: list[dict[str, Any]] = []
  after: LedgerPosition | None = None
  while True:
    page = await generate_general_ledger_account_page(
      session,
      company_id,
      period_id,
      account_number,
      dimensions=dimensions,
      from_date=from_date,
      to_date=to_date,
      after=after,
      limit=_MOST_LINES_PER_READ,
    )
    lines += page["lines"]
    if page["next"] is None:
      break
    after = (page["next"]["date"], page["next"]["voucher_number"], page["next"]["line_id"])
  arranged = arrange_ledger_rows(lines, sort=sort, search=search)
  end = offset + limit
  return {
    "lines": arranged.rows[offset:end],
    "line_count": len(arranged.rows),
    "next_offset": end if end < len(arranged.rows) else None,
    "matched": arranged.matched,
  }


async def _period(session: AsyncSession, company_id: UUID | str, period_id: UUID | str) -> Mapping[str, Any] | None:
  if not is_uuid(str(period_id)):
    return None
  rows = await session.execute(
    text("SELECT period_start, period_end, opening_balance_entry_id FROM fiscal_periods WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid)"),
    {"p": str(period_id), "c": str(company_id)},
  )
  return rows.mappings().one_or_none()


async def _account_names(session: AsyncSession, company_id: UUID | str) -> dict[str, str]:
  chart = await session.execute(text("SELECT account_number, account_name FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
  return {row.account_number: row.account_name for row in chart}


def _with_balances(start: Decimal, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """The rows as huvudbok lines, with the running balance from `start`."""
  lines, running = [], start
  for row in rows:
    debit, credit = round_ore(row["debit_amount"] or _ZERO), round_ore(row["credit_amount"] or _ZERO)
    running += debit - credit
    lines.append(
      {
        "date": str(row["entry_date"]),
        "voucher_series": row["voucher_series"] or "A",
        "voucher_number": row["voucher_number"],
        "journal_entry_id": str(row["journal_entry_id"]),
        "description": row["description"] or "",
        "source_type": row["source_type"] or "",
        "debit": debit,
        "credit": credit,
        "balance": round_ore(running),
        **({"dimensions": row["dimensions"]} if row["dimensions"] else {}),
      }
    )
  return lines


# The RPCs were SECURITY INVOKER: a signed-in non-member read nothing.
_MEMBER = "(app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:company_id AS uuid)))"
_IN_WINDOW = """
  (CAST(:from_date AS date) IS NULL OR {t}.entry_date >= CAST(:from_date AS date))
  AND (CAST(:to_date AS date) IS NULL OR {t}.entry_date <= CAST(:to_date AS date))
"""
_POSTED_LINES = f"""
  FROM public.journal_entries e
  JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
  WHERE e.company_id = CAST(:company_id AS uuid)
    AND {_MEMBER}
    AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
    AND e.status IN ('posted', 'reversed')
    AND (CAST(:exclude_entry_id AS uuid) IS NULL OR e.id <> CAST(:exclude_entry_id AS uuid))
    AND {_IN_WINDOW.format(t="e")}
    AND (CAST(:dimensions AS jsonb) IS NULL OR l.dimensions @> CAST(:dimensions AS jsonb))
"""
_COUNTS_FROM_LINES = text(f"SELECT l.account_number, count(*) AS n {_POSTED_LINES} GROUP BY l.account_number")
_SUMMARIES_READY = text(f"SELECT EXISTS (SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = CAST(:company_id AS uuid)) AND {_MEMBER}")
# The left-out entry is in the stored days: its own lines are taken back out.
_COUNTS_FROM_DAYS = text(f"""
  SELECT d.account_number, sum(d.line_count) AS n
  FROM (
    SELECT a.account_number, a.entry_date, a.line_count
    FROM public.ledger_account_days a
    WHERE CAST(:dim_no AS text) IS NULL
      AND a.company_id = CAST(:company_id AS uuid)
      AND a.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
    UNION ALL
    SELECT m.account_number, m.entry_date, m.line_count
    FROM public.ledger_dimension_days m
    WHERE m.company_id = CAST(:company_id AS uuid)
      AND m.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
      AND m.dim_no = CAST(:dim_no AS text)
      AND m.code = CAST(:code AS text)
    UNION ALL
    SELECT l.account_number, e.entry_date, -1
    FROM public.journal_entries e
    JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE e.id = CAST(:exclude_entry_id AS uuid)
      AND e.company_id = CAST(:company_id AS uuid)
      AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
      AND e.status IN ('posted', 'reversed')
      AND (CAST(:dim_no AS text) IS NULL OR l.dimensions ->> CAST(:dim_no AS text) = CAST(:code AS text))
  ) d
  WHERE {_IN_WINDOW.format(t="d")}
  GROUP BY d.account_number
  HAVING sum(d.line_count) > 0
""")
_LINES = text(f"""
  SELECT l.account_number, l.debit_amount, l.credit_amount, l.dimensions, e.id AS journal_entry_id, e.entry_date, e.voucher_series,
         e.voucher_number, e.description, e.source_type
  {_POSTED_LINES}
    AND (CAST(:account_from AS text) IS NULL OR l.account_number >= CAST(:account_from AS text))
    AND (CAST(:account_to AS text) IS NULL OR l.account_number <= CAST(:account_to AS text))
  ORDER BY l.account_number, e.entry_date, e.voucher_number, l.id
""")


async def _ledger_line_counts(session: AsyncSession, scope: Mapping[str, Any], dimensions: dict[str, str] | None) -> dict[str, int]:
  """The get_ledger_line_counts RPC: account -> posted lines in the window. From the day summaries once they are built for the
  company and the filter is at most one value, from the lines otherwise."""
  try:
    if len(dimensions or {}) <= 1 and (await session.execute(_SUMMARIES_READY, {"company_id": scope["company_id"]})).scalar_one():
      dim_no, code = next(iter((dimensions or {}).items()), (None, None))
      rows = await session.execute(_COUNTS_FROM_DAYS, {**scope, "dim_no": dim_no, "code": code})
    else:
      rows = await session.execute(_COUNTS_FROM_LINES, {**scope, "dimensions": json.dumps(dimensions) if dimensions else None})
  except DBAPIError as error:
    raise db_error(error, "get_ledger_line_counts failed") from error
  return {row.account_number: int(row.n) for row in rows}


async def _ledger_lines(
  session: AsyncSession, scope: Mapping[str, Any], dimensions: dict[str, str] | None, account_from: str | None, account_to: str | None
) -> list[Mapping[str, Any]]:
  """The get_general_ledger_lines RPC: the window's lines in report order (account, date, voucher number, line)."""
  params = {**scope, "dimensions": json.dumps(dimensions) if dimensions else None, "account_from": account_from or None, "account_to": account_to or None}
  try:
    return list((await session.execute(_LINES, params)).mappings())
  except DBAPIError as error:
    raise db_error(error, "get_general_ledger_lines failed") from error


_PAST_EVERY_LINE = "ffffffff-ffff-ffff-ffff-ffffffffffff"


def _account_lines(condition: str) -> str:
  return f"""
  FROM public.journal_entries e
  JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
  WHERE e.company_id = CAST(:company_id AS uuid)
    AND {_MEMBER}
    AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
    AND e.status IN ('posted', 'reversed')
    AND (CAST(:exclude_entry_id AS uuid) IS NULL OR e.id <> CAST(:exclude_entry_id AS uuid))
    AND l.account_number = :account_number
    AND (CAST(:dimensions AS jsonb) IS NULL OR l.dimensions @> CAST(:dimensions AS jsonb))
    AND {condition}
"""


_AFTER = "(CAST(:after_date AS date), CAST(:after_voucher AS integer), CAST(:after_line_id AS uuid))"
_BEFORE_PAGE = text(f"""
  SELECT coalesce(sum(l.debit_amount), 0) AS debit, coalesce(sum(l.credit_amount), 0) AS credit
  {
  _account_lines(f"""CASE WHEN CAST(:after_date AS date) IS NOT NULL THEN (e.entry_date, e.voucher_number, l.id) <= {_AFTER}
                           ELSE e.entry_date < CAST(:from_date AS date) END""")
}
""")
_PAGE = text(f"""
  SELECT l.id AS line_id, l.account_number, l.debit_amount, l.credit_amount, l.dimensions, e.id AS journal_entry_id, e.entry_date,
         e.voucher_series, e.voucher_number, e.description, e.source_type
  {_account_lines(f"{_IN_WINDOW.format(t='e')} AND (CAST(:after_date AS date) IS NULL OR (e.entry_date, e.voucher_number, l.id) > {_AFTER})")}
  ORDER BY e.entry_date, e.voucher_number, l.id
  LIMIT :limit
""")


def _page_line(line: Mapping[str, Any]) -> dict[str, Any]:
  ids = {key: str(line[key]) for key in ("line_id", "journal_entry_id")}
  return {**line, **ids, "entry_date": line["entry_date"].isoformat()}


async def get_general_ledger_account_page(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  account_number: str,
  *,
  limit: int,
  from_date: str | None = None,
  to_date: str | None = None,
  exclude_entry_id: UUID | str | None = None,
  dimensions: Mapping[str, str] | None = None,
  after: LedgerPosition | None = None,
) -> dict[str, Any]:
  """The get_general_ledger_account_page RPC: {before_debit, before_credit, lines}, one account's lines in report order (entry
  date, voucher number, line) after the position `after`, at most `limit` (1 to _MOST_LINES_PER_READ), and what the account moved in the period
  before the page, before `from_date` included. The RPC walks a built company's summaries to the same answer."""
  after_date, after_voucher, after_line = after or (None, None, None)
  params = {
    "company_id": str(company_id),
    "fiscal_period_id": str(fiscal_period_id),
    "account_number": account_number,
    "from_date": date.fromisoformat(from_date) if from_date else None,
    "to_date": date.fromisoformat(to_date) if to_date else None,
    "exclude_entry_id": str(exclude_entry_id) if exclude_entry_id else None,
    "dimensions": json.dumps(dimensions) if dimensions else None,
    "after_date": date.fromisoformat(after_date) if after_date else None,
    "after_voucher": after_voucher,
    "after_line_id": (after_line or _PAST_EVERY_LINE) if after_date else None,
    "limit": min(max(limit, 1), _MOST_LINES_PER_READ),
  }
  try:
    before = (await session.execute(_BEFORE_PAGE, params)).mappings().one()
    lines = (await session.execute(_PAGE, params)).mappings()
    return {
      "before_debit": before["debit"],
      "before_credit": before["credit"],
      "lines": [_page_line(line) for line in lines],
    }
  except DBAPIError as error:
    raise db_error(error, "get_general_ledger_account_page failed") from error
