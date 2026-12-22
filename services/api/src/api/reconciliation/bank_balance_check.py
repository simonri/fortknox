"""The bank's own balance against the books: what the bank reported at its last balance refresh and the booked balance
of the account the bank account books on, at the end of the bank's day for that balance (port of
src/lib/reconciliation/bank-balance-check.ts, with the `get_bank_balance_facts` RPC it reads, 20261026235930).

The bridge judges an account by its movements inside a window, without the opening balance and without ignored rows, so
a balance that never reached the books, or a real payment that was ignored, never shows there. The difference is split
into what the user can act on:
  - unbooked: bank rows through that day with no verifikat (api.transactions.unbooked's definition);
  - before_history: where the bank stood before its first row (its balance less every row since) against the books the
    day before, typically an opening balance that never reached the books. An ignored row that was a real payment lands
    here too: ignored rows are no movement on the bank side, as in bank_facts;
  - rest: what the books moved on the account since the bank's first row beyond the rows booked against it.
The three parts sum to the difference to the öre. The booked side is the balance sheet's figure (booked_balances_at).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.invariants.iso_date import is_sane_date_string
from api.integrations.js_date import js_date_ms
from api.money import equal_ore, round_ore, to_double
from api.reconciliation import db
from api.reconciliation.bank_facts import readable_company
from api.reconciliation.bank_reconciliation import scope_transactions_to_account
from api.reports import service as reports

type BankBalanceCheckRefusal = Literal["NO_BANK_BALANCE", "FOREIGN_CURRENCY_ACCOUNT", "NO_FISCAL_PERIOD"]


class CountedTotal(TypedDict):
  count: int
  total: Decimal


class BeforeHistory(TypedDict):
  history_start: str
  bank_balance: Decimal
  booked_balance: Decimal
  difference: Decimal


class BankBalanceCheck(TypedDict):
  # The bank's day for its balance (bank_balance_day): both sides are read at its end.
  as_of: str
  # When the balance was fetched (cash_accounts.balance_updated_at); None when it is the balance after the bank's last
  # row through as_of (check_bank_balance with `on`).
  fetched_at: str | None
  # The bank's type for its balance (closingBooked, CLBD, ...); None when it gave no day or the balance is a row's.
  balance_type: str | None
  bank_balance: Decimal
  # Debit minus credit on the account at the end of as_of, as the balance sheet reads it.
  booked_balance: Decimal
  # bank_balance - booked_balance.
  difference: Decimal
  unbooked: CountedTotal
  # None when the bank has no row through as_of, or when no fiscal year holds the day before its first one.
  before_history: BeforeHistory | None
  # Rows ignored through as_of: outside every sum above, counted for review.
  ignored: CountedTotal
  # difference - unbooked.total - before_history.difference.
  rest: Decimal


class BankBalanceCheckResult(TypedDict):
  check: BankBalanceCheck | None
  refusal: BankBalanceCheckRefusal | None


class BankBalanceFacts(TypedDict):
  history_start: str | None
  rows_count: int
  rows_total: Decimal
  unbooked_count: int
  unbooked_total: Decimal
  ignored_count: int
  ignored_total: Decimal


async def get_bank_balance_facts(
  session: AsyncSession, company_id: Any, cash_account_id: str, include_unassigned: bool, currency: str, through: str
) -> BankBalanceFacts:
  """get_bank_balance_facts: the bank side through a day: the first day of the bank's history, the sum of the
  non-ignored rows, the rows without a verifikat and the ignored rows, scoped as get_bank_reconciliation_facts. A
  signed-in caller who is no member reads an empty company (the function was SECURITY INVOKER)."""
  company, _ = await readable_company(session, company_id)
  found = await db.one(
    session,
    """
    WITH open_rows AS MATERIALIZED (
      SELECT o.id FROM public.open_bank_rows o WHERE o.company_id = CAST(:company_id AS uuid)
    ),
    scoped AS (
      -- `unbooked` is in the select list on purpose: an uncorrelated IN here is a hashed subplan, built once. As a join
      -- it re-ran the view per row.
      SELECT t.date, t.amount, t.is_ignored, (t.id IN (SELECT r.id FROM open_rows r)) AS unbooked
      FROM public.transactions t
      WHERE t.company_id = CAST(:company_id AS uuid)
        AND t.currency = CAST(:currency AS text)
        AND (t.cash_account_id = CAST(:cash_account_id AS uuid) OR (CAST(:include_unassigned AS boolean) AND t.cash_account_id IS NULL))
        AND t.date <= :through
    )
    SELECT min(s.date) FILTER (WHERE NOT s.is_ignored) AS history_start,
           count(*) FILTER (WHERE NOT s.is_ignored) AS rows_count,
           coalesce(sum(s.amount) FILTER (WHERE NOT s.is_ignored), 0) AS rows_total,
           count(*) FILTER (WHERE s.unbooked) AS unbooked_count,
           coalesce(sum(s.amount) FILTER (WHERE s.unbooked), 0) AS unbooked_total,
           count(*) FILTER (WHERE s.is_ignored) AS ignored_count,
           coalesce(sum(s.amount) FILTER (WHERE s.is_ignored), 0) AS ignored_total
      FROM scoped s
    """,
    {
      "company_id": company,
      "cash_account_id": cash_account_id,
      "include_unassigned": include_unassigned,
      "currency": currency,
      "through": date.fromisoformat(through),
    },
  )
  assert found is not None
  return found  # ty: ignore[invalid-return-type]


def _less(a: Any, *others: Any) -> Decimal:
  """`ore(a - b - ...)` in doubles, with the -0 a tiny negative rounds to read as 0."""
  value = to_double(a)
  for other in others:
    value -= to_double(other)
  return round_ore(value) or Decimal(0)


def _same_instant(a: str, b: str) -> bool:
  """`Date.parse(a) === Date.parse(b)`: an unreadable instant equals nothing."""
  at = js_date_ms(a)
  return at is not None and at == js_date_ms(b)


def bank_balance_day(balance_updated_at: str, reference: Any) -> tuple[str, str | None]:
  """bankBalanceDay: the day a bank balance belongs to, and its type. The bank's own day when the stored reference came
  with this very balance (its fetched_at is the row's balance_updated_at) and is a real day no later than the fetch;
  otherwise the Stockholm day of the fetch. A closingBooked balance is the close of its day, often yesterday: read on
  the fetch day, the rows booked since would count on the book side only."""
  fetched_ms = js_date_ms(balance_updated_at)
  if fetched_ms is None:
    raise ValueError(f"Invalid balance_updated_at: {balance_updated_at!r}")
  fetch_day = today_iso_stockholm(datetime.fromtimestamp(fetched_ms / 1000, UTC))
  if isinstance(reference, Mapping):
    day, fetched_at, type_ = reference.get("date"), reference.get("fetched_at"), reference.get("type")
    if isinstance(day, str) and is_sane_date_string(day) and day <= fetch_day and isinstance(fetched_at, str) and _same_instant(fetched_at, balance_updated_at):
      return day, type_ if isinstance(type_, str) else None
  return fetch_day, None


@dataclass(frozen=True)
class _BankBalanceClaim:
  """A balance the bank stated and the day it belongs to."""

  balance: Decimal
  date: str
  type: str | None = None
  fetched_at: str | None = None


def _reported_balance(account: Mapping[str, Any]) -> _BankBalanceClaim | None:
  """The balance the bank reported at its last refresh, on its own day; None without one."""
  balance, updated_at = account.get("balance"), account.get("balance_updated_at")
  if balance is None or updated_at is None:
    return None
  day, type_ = bank_balance_day(updated_at, account.get("balance_reference"))
  return _BankBalanceClaim(_less(db.num(balance)), day, type_, updated_at)


@dataclass(frozen=True)
class _DayChain:
  """The chain of one day's rows. `end` is the balance after the day's last row. `closed` is a day whose every balance
  after a row is another row's start: it nets to zero and ends where it began, which its rows alone cannot place;
  `starts` are the balances it may have begun from."""

  end: Decimal | None = None
  closed: bool = False
  starts: list[Decimal] = field(default_factory=list)


def _day_chain(rows: Sequence[Mapping[str, Any]]) -> _DayChain:
  if not rows or any(row.get("balance_after") is None for row in rows):
    return _DayChain()
  afters = [_less(db.num(row["balance_after"])) for row in rows]
  starts = [_less(after, db.num(row["amount"])) for after, row in zip(afters, rows, strict=True)]
  befores = list(starts)
  ends: list[Decimal] = []
  for after in afters:
    at = next((i for i, before in enumerate(befores) if equal_ore(before, after)), None)
    if at is None:
      ends.append(after)
    else:
      del befores[at]
  if not ends:
    return _DayChain(closed=True, starts=starts)
  return _DayChain(end=ends[0] if all(equal_ore(end, ends[0]) for end in ends) else None, starts=starts)


def day_end_balance(rows: Sequence[Mapping[str, Any]]) -> Decimal | None:
  """dayEndBalance: the bank's balance at the end of one day from that day's rows ({amount, balance_after}). The rows of
  a day carry no order of their own, so the last one is found by the chain: the balance before each row is the balance
  after another row of the day, except for the first row's; the one balance after that no row starts from is the day's
  end. None when a row has no balance_after or the rows do not lead to one end (a row missing, or a day that nets to
  zero, whose rows alone cannot tell where it ended)."""
  return _day_chain(rows).end


CLOSED_DAYS_MAX = 5
"""At most this many days in a row that net to zero are passed over to the day before (_row_balance_on)."""


async def _row_balance_on(
  session: AsyncSession, company_id: Any, account: Mapping[str, Any], currency: str, on: str, reported_day: str | None
) -> _BankBalanceClaim | None:
  """rowBalanceOn: the bank's balance at the end of `on` from its rows: the day-end balance of the last day through it
  that has a row. A day that nets to zero ends where it began, so its end is the end of the day before it with rows,
  provided that is one of the balances the day may have begun from. Claimed only when the bank's history reaches `on`:
  a row on that day or later, or a balance the bank reported for that day or later. Otherwise rows still to come could
  move it, and there is no balance for the day."""
  scope_sql, scope_params = scope_transactions_to_account(account["id"], currency, bool(account.get("is_primary")))

  async def read(select: str, condition: str, day: str) -> list[dict[str, Any]]:
    found, error = await db.attempt(
      session,
      lambda: db.rows(
        session,
        f"SELECT {select} FROM transactions WHERE company_id = CAST(:c AS uuid) AND {scope_sql} AND {condition}",
        {"c": str(company_id), **scope_params, "day": date.fromisoformat(day)},
      ),
    )
    if error is not None or found is None:
      raise RuntimeError(f"Kunde inte läsa bankens transaktioner: {error}") from error
    return found

  last_day: str | None = (await read("max(date) AS date", "date <= :day", on))[0]["date"]
  if last_day is None:
    return None
  if last_day < on and not (reported_day is not None and reported_day >= on) and not await read("date", "date > :day LIMIT 1", on):
    return None

  # Days passed over because they net to zero: the end found before them must be one of the balances each of them may
  # have begun from.
  closed_starts: list[list[Decimal]] = []
  day = last_day
  for _ in range(CLOSED_DAYS_MAX + 1):
    chain = _day_chain(await read("amount, balance_after", "date = :day", day))
    if chain.end is not None:
      end = chain.end
      fits = all(any(equal_ore(start, end) for start in starts) for starts in closed_starts)
      return _BankBalanceClaim(end, on) if fits else None
    if not chain.closed:
      return None
    closed_starts.append(chain.starts)
    before: str | None = (await read("max(date) AS date", "date < :day", day))[0]["date"]
    if before is None:
      return None
    day = before
  return None


async def booked_balances_at(session: AsyncSession, company_id: Any, fiscal_period_id: str, on: str) -> dict[str, Decimal]:
  """bookedBalancesAt: booked balance (debit minus credit) of every account at the end of `on`, as the balance sheet
  reads it: the fiscal period's opening balance plus its posted and reversed verifikat through the day, closing entry
  included."""
  tb = await reports.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include", to_date=on)
  return {r["account_number"]: _less(r["closing_debit"], r["closing_credit"]) for r in tb["rows"]}


async def _booked_balance_on(session: AsyncSession, company_id: Any, periods: Sequence[Mapping[str, Any]], account_number: str, on: str) -> Decimal | None:
  """bookedBalanceOn: 0 before the company's first fiscal year (nothing can be booked there), None when the day falls
  outside every fiscal year after it."""
  period = next((p for p in periods if p["period_start"] <= on <= p["period_end"]), None)
  if period is None:
    first = min((p["period_start"] for p in periods), default=None)
    return Decimal(0) if first is not None and on < first else None
  return (await booked_balances_at(session, company_id, period["id"], on)).get(account_number, Decimal(0))


async def _read(session: AsyncSession, what: str, sql: str, company_id: Any) -> list[dict[str, Any]]:
  found, error = await db.attempt(session, lambda: db.rows(session, sql, {"c": str(company_id)}))
  if error is not None or found is None:
    raise RuntimeError(f"Kunde inte läsa {what}: {error}") from error
  return found


async def _fiscal_periods(session: AsyncSession, company_id: Any) -> list[dict[str, Any]]:
  return await _read(session, "räkenskapsår", "SELECT id, period_start, period_end FROM fiscal_periods WHERE company_id = CAST(:c AS uuid)", company_id)


async def booked_balance_on_day(session: AsyncSession, company_id: Any, account_number: str, on: str) -> Decimal | None:
  """bookedBalanceOnDay: the booked balance on one account at the end of a day, read as the check reads its booked side.
  For a day the bank has no balance for, so the books can still be held against a statement. None when no fiscal year
  holds the day (0 before the company's first)."""
  return await _booked_balance_on(session, company_id, await _fiscal_periods(session, company_id), account_number, on)


def _refused(refusal: BankBalanceCheckRefusal) -> BankBalanceCheckResult:
  return {"check": None, "refusal": refusal}


async def check_bank_balance(session: AsyncSession, company_id: Any, account: Mapping[str, Any], *, on: str | None = None) -> BankBalanceCheckResult:
  """checkBankBalance: the balance check for one bank cash account (id, ledger_account, currency, is_primary, balance,
  balance_updated_at, balance_reference). Refuses, rather than guesses, when there is no balance from the bank, when
  the account is kept in another currency than the ledger, or when no fiscal year holds the bank's day. Raises on a
  failed read: a balance read that failed is no balance claim.

  With `on`, both sides are read at the end of that day instead of the bank's own day: the bank's side is the balance it
  reported for that very day, else the balance after its last row through it. A sign-off through a date reads it
  there."""
  currency = "SEK" if account.get("currency") is None else account["currency"]
  reported = _reported_balance(account)
  claim = (
    reported
    if on is None or (reported is not None and reported.date == on)
    else await _row_balance_on(session, company_id, account, currency, on, reported.date if reported else None)
  )
  if claim is None:
    return _refused("NO_BANK_BALANCE")
  as_of = claim.date

  company = await _read(session, "bolaget", "SELECT ledger_currency FROM companies WHERE id = CAST(:c AS uuid)", company_id)
  periods = await _fiscal_periods(session, company_id)
  facts, error = await db.attempt(session, lambda: get_bank_balance_facts(session, company_id, account["id"], bool(account.get("is_primary")), currency, as_of))
  if error is not None or facts is None:
    raise RuntimeError(f"Kunde inte läsa bankens transaktioner: {error}") from error

  ledger_currency = company[0]["ledger_currency"] if company else None
  if not ledger_currency or currency != ledger_currency:
    return _refused("FOREIGN_CURRENCY_ACCOUNT")
  if not any(p["period_start"] <= as_of <= p["period_end"] for p in periods):
    return _refused("NO_FISCAL_PERIOD")

  # A fiscal year holds as_of (checked above), so the balance is a number.
  booked = await _booked_balance_on(session, company_id, periods, account["ledger_account"], as_of) or Decimal(0)
  difference = _less(claim.balance, booked)
  unbooked: CountedTotal = {"count": facts["unbooked_count"], "total": _less(facts["unbooked_total"])}

  before_history: BeforeHistory | None = None
  history_start = facts["history_start"]
  if history_start:
    booked_before = await _booked_balance_on(session, company_id, periods, account["ledger_account"], add_days_iso(history_start, -1))
    if booked_before is not None:
      bank_before = _less(claim.balance, facts["rows_total"])
      before_history = {
        "history_start": history_start,
        "bank_balance": bank_before,
        "booked_balance": booked_before,
        "difference": _less(bank_before, booked_before),
      }

  return {
    "refusal": None,
    "check": {
      "as_of": as_of,
      "fetched_at": claim.fetched_at,
      "balance_type": claim.type,
      "bank_balance": claim.balance,
      "booked_balance": booked,
      "difference": difference,
      "unbooked": unbooked,
      "before_history": before_history,
      "ignored": {"count": facts["ignored_count"], "total": _less(facts["ignored_total"])},
      "rest": _less(difference, unbooked["total"], before_history["difference"] if before_history else 0),
    },
  }
