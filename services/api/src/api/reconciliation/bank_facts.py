"""Port of the `get_bank_reconciliation_facts` RPC (20261023094100, latest body at f55bc8614; db_objects:
reconciliation, python_service) with its helpers `account_ib_in_currency`, `account_currency_balance` and
`account_line_amounts_from_bank_rows`: every set the bank status bridge is built from, for one account and window.
Ported early by reconciliation.delta.04, whose getReconciliationStatus reads it.

The RPC had two bodies with one answer: a SEK account of a company whose ledger index is built (ledger_account_days,
ledger_account_entries) reads the index, any other the lines. Both are kept where they differ (the ledger balance and
a linked row's anchors); the candidate verifikat come from api.reconciliation.candidates, which picks its own side.

Tenancy: the function was SECURITY INVOKER, so RLS filtered every table it read. A signed-in caller who is no member of
the company reads an empty company here; the trusted server path (no user) reads every company.
"""

from datetime import date
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.account_ib_floor import account_ib_floor
from api.reconciliation import candidates, db

type Row = dict[str, Any]


class LedgerFacts(TypedDict):
  balance: Decimal
  # None: a foreign account's IB that states no amount in its currency and that the ledger before it cannot answer.
  # `balance` is then the movement alone.
  opening_balance: Decimal | None
  correction_adjustment: Decimal
  unconvertible_line_count: int


class BankSideFacts(TypedDict):
  count: int
  total: Decimal
  inflow: Decimal
  outflow: Decimal
  ignored_count: int
  ignored_total: Decimal
  matched_count: int
  unmatched_count: int
  unmatched_total: Decimal
  history_start: str | None


class BankSaldoFacts(TypedDict):
  """What the cash account last reported; `balance_date` is balance_updated_at's Stockholm date and `rows_total` the
  non-ignored bank rows from the window's start through it."""

  balance: Decimal | None
  balance_updated_at: str | None
  balance_date: str | None
  rows_total: Decimal | None


class BankReconciliationFacts(TypedDict):
  ib_floor: str | None
  effective_from: str | None
  gl: LedgerFacts
  bank: BankSideFacts
  # Distinct cash accounts among the rows read on their own date; set only on an unscoped call.
  read_window_cash_accounts: int | None
  saldo: BankSaldoFacts | None
  candidates: list[Row]
  # Per candidate verifikat, its amount in the account's currency (None: not expressible). Foreign accounts only.
  entry_amounts: dict[str, Decimal | None] | None


_NOBODY = str(UUID(int=0))


async def readable_company(session: AsyncSession, company_id: Any) -> tuple[str, bool]:
  """The company the invoker functions' RLS let the caller read (one with no rows when it is not theirs), and whether
  its ledger index is built (ledger_account_days_ready)."""
  access = await db.one(
    session,
    """
    SELECT app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:c AS uuid)) AS allowed,
           EXISTS (SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = CAST(:c AS uuid)) AS days_ready
    """,
    {"c": str(company_id)},
  )
  assert access is not None
  return (str(company_id) if access["allowed"] else _NOBODY), bool(access["days_ready"])


# ledgerLineAmountIn (api.bookkeeping.ledger_line_amount) on numeric.
_FOREIGN_AMOUNT = """
  CASE
    WHEN l.currency IS DISTINCT FROM CAST(:currency AS text)
         OR l.amount_in_currency IS NULL
         OR l.amount_in_currency = 'NaN'::numeric THEN NULL
    WHEN coalesce(l.debit_amount, 0) > 0 THEN abs(l.amount_in_currency)
    WHEN coalesce(l.credit_amount, 0) > 0 THEN -abs(l.amount_in_currency)
    ELSE 0
  END
"""
_AMOUNT = f"""
  CASE WHEN CAST(:currency AS text) = 'SEK' THEN coalesce(l.debit_amount, 0) - coalesce(l.credit_amount, 0) ELSE {_FOREIGN_AMOUNT} END
"""

# account_line_amounts_from_bank_rows(company, account, currency, cash account or NULL, include unassigned): the amount
# in the currency of a line that states none, when one bank row of the account books its verifikat on that side alone.
# It is the figure the engine stamps on a bank line at posting, read through a link made after it.
_LINE_AMOUNTS_FROM_BANK_ROWS = """
  WITH scope AS (
    SELECT ca.id
    FROM public.cash_accounts ca
    WHERE ca.company_id = CAST(:company_id AS uuid)
      AND CASE
            WHEN CAST(:cash_account_id AS uuid) IS NOT NULL THEN ca.id = CAST(:cash_account_id AS uuid)
            ELSE ca.ledger_account = :account_number
          END
  ),
  booked AS (
    -- A row several verifikat book holds a share of each that only kronor say, so it gives none of them its amount.
    SELECT t.amount,
           CASE
             WHEN t.amount_sek IS NOT NULL THEN t.amount_sek
             WHEN t.exchange_rate > 0 THEN t.amount * t.exchange_rate
           END AS kronor,
           (array_agg(DISTINCT a.journal_entry_id))[1] AS journal_entry_id
    FROM public.transactions t
    JOIN public.bank_row_anchors a
      ON a.company_id = t.company_id AND a.transaction_id = t.id
    WHERE CAST(:currency AS text) IS DISTINCT FROM 'SEK'
      AND t.company_id = CAST(:company_id AS uuid)
      AND t.currency = CAST(:currency AS text)
      AND NOT t.is_ignored
      AND t.amount <> 0
      AND (
        t.cash_account_id IN (SELECT s.id FROM scope s)
        OR (CAST(:include_unassigned AS boolean) AND t.cash_account_id IS NULL)
      )
    GROUP BY t.id, t.amount, t.amount_sek, t.exchange_rate
    HAVING count(DISTINCT a.journal_entry_id) = 1
  ),
  sides AS (
    SELECT b.journal_entry_id,
           b.amount > 0 AS debit,
           count(*) AS row_count,
           sum(b.amount) AS amount,
           sum(abs(b.kronor)) AS kronor
    FROM booked b
    GROUP BY b.journal_entry_id, b.amount > 0
  ),
  lines AS (
    SELECT l.id,
           l.journal_entry_id,
           l.currency,
           l.amount_in_currency,
           coalesce(l.debit_amount, 0) > 0 AS debit,
           abs(coalesce(l.debit_amount, 0) - coalesce(l.credit_amount, 0)) AS kronor,
           count(*) OVER (PARTITION BY l.journal_entry_id, coalesce(l.debit_amount, 0) > 0) AS line_count
    FROM public.journal_entry_lines l
    WHERE l.journal_entry_id IN (SELECT s.journal_entry_id FROM sides s)
      AND l.account_number = :account_number
      AND (coalesce(l.debit_amount, 0) > 0 OR coalesce(l.credit_amount, 0) > 0)
  )
  SELECT l.id AS line_id, s.amount
  FROM lines l
  JOIN sides s
    ON s.journal_entry_id = l.journal_entry_id AND s.debit = l.debit
  WHERE s.row_count = 1
    AND l.line_count = 1
    AND coalesce(l.currency, 'SEK') IN ('SEK', CAST(:currency AS text))
    AND (l.amount_in_currency IS NULL OR l.amount_in_currency = 'NaN'::numeric)
    -- The row is the line's movement at another rate, not a share of it: fx_deviation_too_large, inlined. A row with
    -- no kronor cannot be measured against the line.
    AND s.kronor IS NOT NULL
    AND NOT abs(s.kronor - l.kronor) > abs(l.kronor) * 0.10
"""


def _date(value: str | None) -> date | None:
  return date.fromisoformat(value) if value else None


async def _account_ib_in_currency(session: AsyncSession, company: str, account_number: str, currency: str, floor: date) -> Decimal | None:
  """account_ib_in_currency: what the IB of the day `floor` is in the currency. An IB booked in kronor only says what
  stood the day before when it restates that day; one whose kronor the ledger never held brings the balance in from
  outside, and nothing here says what that is: None."""
  ib = await db.one(
    session,
    f"""
    SELECT coalesce(sum(x.kronor), 0) AS kronor, coalesce(sum(x.amount), 0) AS stated, count(*) FILTER (WHERE x.amount IS NULL) AS unstated,
           round(coalesce(sum(x.kronor), 0), 2) AS kronor_ore
      FROM (
        SELECT coalesce(l.debit_amount, 0) - coalesce(l.credit_amount, 0) AS kronor, {_AMOUNT} AS amount
          FROM public.journal_entries e
          JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id AND l.account_number = :account_number
         WHERE e.company_id = CAST(:company_id AS uuid) AND e.source_type = 'opening_balance' AND e.status = 'posted' AND e.entry_date = :floor
      ) x
    """,
    {"company_id": company, "account_number": account_number, "currency": currency, "floor": floor},
  )
  assert ib is not None
  if ib["unstated"] == 0:
    return ib["stated"]
  day_before = date.fromordinal(floor.toordinal() - 1)
  kronor_before = await _account_currency_balance(session, company, account_number, "SEK", day_before)
  if kronor_before is None or ib["kronor_ore"] != await _round_ore(session, kronor_before):
    return None
  return await _account_currency_balance(session, company, account_number, currency, day_before)


async def _round_ore(session: AsyncSession, value: Decimal) -> Decimal:
  """SQL round(numeric, 2)."""
  found = await db.one(session, "SELECT round(CAST(:v AS numeric), 2) AS v", {"v": value})
  assert found is not None
  return found["v"]


async def _account_currency_balance(session: AsyncSession, company: str, account_number: str, currency: str, through: date) -> Decimal | None:
  """account_currency_balance: the account's balance through a day in the currency, over posted and reversed lines from
  the latest IB on. None when a line has no amount in it and no bank row of the account says one."""
  ib = await account_ib_floor(session, UUID(company), account_number, through)
  params = {
    "company_id": company,
    "account_number": account_number,
    "currency": currency,
    "floor": ib.floor_date if ib else None,
    "through": through,
    "ib_entries": [str(i) for i in ib.entry_ids] if ib else [],
  }
  window = """
    e.company_id = CAST(:company_id AS uuid)
    AND e.status IN ('posted', 'reversed')
    AND e.entry_date >= coalesce(CAST(:floor AS date), '-infinity'::date)
    AND e.entry_date <= :through
    AND NOT e.id = ANY (CAST(:ib_entries AS uuid[]))
  """
  moved = await db.one(
    session,
    f"""
    SELECT coalesce(sum(x.amount), 0) AS movement, count(*) FILTER (WHERE x.amount IS NULL) AS unconvertible
      FROM (
        SELECT {_AMOUNT} AS amount
          FROM public.journal_entries e
          JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id AND l.account_number = :account_number
         WHERE {window}
      ) x
    """,
    params,
  )
  assert moved is not None
  movement, unconvertible = moved["movement"], moved["unconvertible"]
  if currency != "SEK" and unconvertible > 0:
    # The rows the status reads for the account: those of the cash accounts kept on it, and the unassigned ones when it
    # is the primary account (toScope, cash_account_scope.py).
    primary = await db.one(
      session,
      "SELECT 1 AS found FROM public.cash_accounts WHERE company_id = CAST(:c AS uuid) AND ledger_account = :acct AND is_primary LIMIT 1",
      {"c": company, "acct": account_number},
    )
    said = await db.one(
      session,
      f"""
      SELECT coalesce(sum(b.amount), 0) AS amount, count(*) AS lines
        FROM ({_LINE_AMOUNTS_FROM_BANK_ROWS}) b
        JOIN public.journal_entry_lines l ON l.id = b.line_id
        JOIN public.journal_entries e ON e.id = l.journal_entry_id
       WHERE {window}
      """,
      {**params, "cash_account_id": None, "include_unassigned": primary is not None},
    )
    assert said is not None
    movement, unconvertible = movement + said["amount"], unconvertible - said["lines"]
  if unconvertible > 0:
    return None
  if ib is None:
    return movement
  opening = await _account_ib_in_currency(session, company, account_number, currency, ib.floor_date)
  return None if opening is None else opening + movement


async def _indexed_ledger(session: AsyncSession, params: dict[str, Any]) -> LedgerFacts:
  """The ledger side of a SEK account from the day sums; the IB and the storno and rättelse verifikat line by line."""
  found = await db.one(
    session,
    """
    SELECT
      (
        SELECT coalesce(sum(d.debit - d.credit), 0)
        FROM public.ledger_account_days d
        WHERE d.company_id = CAST(:company_id AS uuid)
          AND d.fiscal_period_id IN (SELECT fp.id FROM public.fiscal_periods fp WHERE fp.company_id = CAST(:company_id AS uuid))
          AND d.account_number = :account_number
          AND d.entry_date >= coalesce(CAST(:lo AS date), '-infinity'::date)
          AND d.entry_date <= coalesce(CAST(:hi AS date), 'infinity'::date)
      ) AS balance,
      coalesce(sum(x.amount) FILTER (
        WHERE x.source_type = 'opening_balance' AND x.status = 'posted' AND x.entry_date = CAST(:ib_floor AS date)
      ), 0) AS opening_balance,
      coalesce(sum(x.amount) FILTER (WHERE x.source_type IN ('storno', 'correction')), 0) AS correction_adjustment
    FROM (
      SELECT e.status, e.source_type, e.entry_date, coalesce(l.debit_amount, 0) - coalesce(l.credit_amount, 0) AS amount
      FROM public.journal_entries e
      JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id AND l.account_number = :account_number
      WHERE e.company_id = CAST(:company_id AS uuid)
        AND e.source_type IN ('opening_balance', 'storno', 'correction')
        AND e.status IN ('posted', 'reversed')
        AND e.entry_date >= coalesce(CAST(:lo AS date), '-infinity'::date)
        AND e.entry_date <= coalesce(CAST(:hi AS date), 'infinity'::date)
    ) x
    """,
    params,
  )
  assert found is not None
  return {
    "balance": found["balance"],
    "opening_balance": found["opening_balance"],
    "correction_adjustment": found["correction_adjustment"],
    "unconvertible_line_count": 0,
  }


# The counted lines of the window, less the IB at the floor: the comparison with the bank is over the movement after it,
# so an IB line with no amount in the currency is not a line the comparison lacks.
_COUNTED = """
  e.company_id = CAST(:company_id AS uuid)
  AND e.status IN ('posted', 'reversed')
  AND e.entry_date >= coalesce(CAST(:lo AS date), '-infinity'::date)
  AND e.entry_date <= coalesce(CAST(:hi AS date), 'infinity'::date)
  AND NOT coalesce(e.source_type = 'opening_balance' AND e.status = 'posted' AND e.entry_date = CAST(:ib_floor AS date), false)
"""


async def _line_ledger(session: AsyncSession, params: dict[str, Any], company: str, account_number: str, currency: str, ib_floor: date | None) -> LedgerFacts:
  """The ledger side from the lines: posted and reversed, the set the balansräkning sums, each in the account's
  currency."""
  found = await db.one(
    session,
    f"""
    SELECT coalesce(sum(x.amount), 0) AS movement,
           coalesce(sum(x.amount) FILTER (WHERE x.source_type IN ('storno', 'correction')), 0) AS correction,
           count(*) FILTER (WHERE x.amount IS NULL) AS unconvertible
      FROM (
        SELECT e.source_type, {_AMOUNT} AS amount
          FROM public.journal_entries e
          JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id AND l.account_number = :account_number
         WHERE {_COUNTED}
      ) x
    """,
    params,
  )
  assert found is not None
  movement, correction, unconvertible = found["movement"], found["correction"], found["unconvertible"]
  if currency != "SEK" and unconvertible > 0:
    said = await db.one(
      session,
      f"""
      SELECT coalesce(sum(b.amount), 0) AS amount,
             coalesce(sum(b.amount) FILTER (WHERE e.source_type IN ('storno', 'correction')), 0) AS correction,
             count(*) AS lines
        FROM ({_LINE_AMOUNTS_FROM_BANK_ROWS}) b
        JOIN public.journal_entry_lines l ON l.id = b.line_id
        JOIN public.journal_entries e ON e.id = l.journal_entry_id
       WHERE {_COUNTED}
      """,
      params,
    )
    assert said is not None
    movement += said["amount"]
    correction += said["correction"]
    unconvertible -= said["lines"]
  opening = Decimal(0) if ib_floor is None else await _account_ib_in_currency(session, company, account_number, currency, ib_floor)
  return {
    "balance": movement + (opening or Decimal(0)),
    "opening_balance": opening,
    "correction_adjustment": correction,
    "unconvertible_line_count": unconvertible,
  }


# The verifikat with a line on the account that a row's anchor can be: from the index, or probed among the linked ones.
INDEXED_ENTRIES = """
  SELECT a.journal_entry_id AS id, a.entry_date
  FROM public.ledger_account_entries a
  WHERE a.company_id = CAST(:company_id AS uuid)
    AND a.fiscal_period_id IN (SELECT fp.id FROM public.fiscal_periods fp WHERE fp.company_id = CAST(:company_id AS uuid))
    AND a.account_number = :account_number
"""
LINKED_ENTRIES = """
  SELECT e.id, e.entry_date
  FROM public.journal_entries e
  WHERE e.id IN (
      SELECT tx.journal_entry_id FROM tx WHERE tx.journal_entry_id IS NOT NULL
      UNION
      SELECT k.journal_entry_id FROM links k
    )
    AND e.company_id = CAST(:company_id AS uuid)
    AND e.status IN ('posted', 'reversed')
    AND EXISTS (
      SELECT 1 FROM public.journal_entry_lines l
      WHERE l.journal_entry_id = e.id AND l.account_number = :account_number
    )
"""

BANK_ROWS_IN_SCOPE = """
  t.company_id = CAST(:company_id AS uuid)
  AND t.currency = CAST(:currency AS text)
  AND (
    CAST(:cash_account_id AS uuid) IS NULL
    OR t.cash_account_id = CAST(:cash_account_id AS uuid)
    OR (CAST(:include_unassigned AS boolean) AND t.cash_account_id IS NULL)
  )
"""


async def _bank_side(session: AsyncSession, params: dict[str, Any], indexed: bool) -> BankSideFacts:
  """The bank rows of the window: an unlinked row on its own date, a linked one on the latest of the verifikat with a
  line on the account that it is linked to or points at."""
  found = await db.one(
    session,
    f"""
    WITH links AS MATERIALIZED (
      SELECT l.transaction_id, l.journal_entry_id
      FROM public.transaction_voucher_links l
      WHERE l.company_id = CAST(:company_id AS uuid)
    ),
    unbooked AS MATERIALIZED (
      SELECT u.id FROM public.unbooked_bank_rows u WHERE u.company_id = CAST(:company_id AS uuid)
    ),
    tx AS MATERIALIZED (
      SELECT t.id, t.date, t.amount, t.journal_entry_id, t.is_ignored FROM public.transactions t WHERE {BANK_ROWS_IN_SCOPE}
    ),
    entries AS MATERIALIZED ({INDEXED_ENTRIES if indexed else LINKED_ENTRIES}),
    link_anchor AS (
      SELECT u.transaction_id, max(x.entry_date) AS entry_date
      FROM (
        SELECT k.transaction_id, k.journal_entry_id FROM links k
        UNION ALL
        SELECT t.id, t.journal_entry_id FROM tx t WHERE t.journal_entry_id IS NOT NULL
      ) u
      JOIN entries x ON x.id = u.journal_entry_id
      GROUP BY u.transaction_id
    ),
    counted AS (
      SELECT tx.amount, tx.is_ignored,
             ub.id IS NULL AS linked,
             CASE WHEN ub.id IS NULL THEN coalesce(la.entry_date, tx.date) ELSE tx.date END AS anchor_date
      FROM tx
      LEFT JOIN unbooked ub ON ub.id = tx.id
      LEFT JOIN link_anchor la ON la.transaction_id = tx.id
    )
    SELECT count(*) FILTER (WHERE NOT m.is_ignored) AS count,
           coalesce(sum(m.amount) FILTER (WHERE NOT m.is_ignored), 0) AS total,
           coalesce(sum(greatest(m.amount, 0)) FILTER (WHERE NOT m.is_ignored), 0) AS inflow,
           coalesce(sum(least(m.amount, 0)) FILTER (WHERE NOT m.is_ignored), 0) AS outflow,
           count(*) FILTER (WHERE m.is_ignored) AS ignored_count,
           coalesce(sum(m.amount) FILTER (WHERE m.is_ignored), 0) AS ignored_total,
           count(*) FILTER (WHERE NOT m.is_ignored AND m.linked) AS matched_count,
           count(*) FILTER (WHERE NOT m.is_ignored AND NOT m.linked) AS unmatched_count,
           coalesce(sum(m.amount) FILTER (WHERE NOT m.is_ignored AND NOT m.linked), 0) AS unmatched_total,
           (SELECT min(tx.date) FROM tx) AS history_start
      FROM counted m
     WHERE m.anchor_date >= coalesce(CAST(:lo AS date), '-infinity'::date)
       AND m.anchor_date <= coalesce(CAST(:hi AS date), 'infinity'::date)
    """,
    params,
  )
  assert found is not None
  return found  # ty: ignore[invalid-return-type]


async def _saldo(session: AsyncSession, params: dict[str, Any]) -> BankSaldoFacts | None:
  """The bank's saldo inputs (crm#1221): the balance the cash account last reported and the rows through its day."""
  return await db.one(  # ty: ignore[invalid-return-type]
    session,
    """
    SELECT s.balance, s.balance_updated_at, s.balance_date,
           CASE WHEN s.balance_date IS NULL THEN NULL ELSE (
             SELECT coalesce(sum(t.amount), 0)
             FROM public.transactions t
             WHERE t.company_id = CAST(:company_id AS uuid)
               AND t.currency = CAST(:currency AS text)
               AND (t.cash_account_id = CAST(:cash_account_id AS uuid) OR (CAST(:include_unassigned AS boolean) AND t.cash_account_id IS NULL))
               AND NOT t.is_ignored
               AND t.date >= coalesce(CAST(:read_lo AS date), '-infinity'::date)
               AND t.date <= s.balance_date
           ) END AS rows_total
      FROM (
        SELECT ca.balance, ca.balance_updated_at, (ca.balance_updated_at AT TIME ZONE 'Europe/Stockholm')::date AS balance_date
        FROM public.cash_accounts ca
        WHERE ca.company_id = CAST(:company_id AS uuid) AND ca.id = CAST(:cash_account_id AS uuid)
      ) s
    """,
    params,
  )


async def get_bank_reconciliation_facts(
  session: AsyncSession,
  company_id: Any,
  account_number: str,
  currency: str,
  cash_account_id: str | None,
  include_unassigned: bool,
  date_from: str | None,
  date_to: str | None,
) -> BankReconciliationFacts:
  """The RPC's answer over the window floored at the opening balance: everything before it is history the IB restates,
  on both sides (issue #751). A failed read raises."""
  company, days_ready = await readable_company(session, company_id)
  indexed = currency == "SEK" and days_ready

  read_lo, hi = _date(date_from), _date(date_to)
  ib = await account_ib_floor(session, UUID(company), account_number, hi)
  ib_floor = ib.floor_date if ib and (read_lo is None or ib.floor_date >= read_lo) else None
  lo = max((d for d in (read_lo, ib_floor) if d is not None), default=None)
  params: dict[str, Any] = {
    "company_id": company,
    "account_number": account_number,
    "currency": currency,
    "cash_account_id": cash_account_id or None,
    "include_unassigned": include_unassigned,
    "read_lo": read_lo,
    "lo": lo,
    "hi": hi,
    "ib_floor": ib_floor,
  }

  gl = await _indexed_ledger(session, params) if indexed else await _line_ledger(session, params, company, account_number, currency, ib_floor)
  bank = await _bank_side(session, params, indexed)
  candidate_lines = await candidates.read_candidate_lines(session, company, account_number, lo, hi, include_matched=False)

  cash_accounts: int | None = None
  saldo: BankSaldoFacts | None = None
  if params["cash_account_id"] is None:
    # Rows read on their own date across several cash accounts: only an unscoped call can pool them (#1290).
    pooled = await db.one(
      session,
      """
      SELECT count(DISTINCT t.cash_account_id) AS n FROM public.transactions t
       WHERE t.company_id = CAST(:company_id AS uuid) AND t.currency = CAST(:currency AS text)
         AND t.date >= coalesce(CAST(:read_lo AS date), '-infinity'::date) AND t.date <= coalesce(CAST(:hi AS date), 'infinity'::date)
      """,
      params,
    )
    assert pooled is not None
    cash_accounts = pooled["n"]
  else:
    saldo = await _saldo(session, params)

  # A foreign account's candidate lines carry no amount in its currency: each candidate verifikat's own from its lines.
  entry_amounts: dict[str, Decimal | None] | None = None
  if currency != "SEK" and candidate_lines:
    found = await db.rows(
      session,
      f"""
      SELECT x.journal_entry_id, CASE WHEN bool_or(x.amount IS NULL) THEN NULL ELSE sum(x.amount) END AS amount
        FROM (
          SELECT l.journal_entry_id, {_FOREIGN_AMOUNT} AS amount FROM public.journal_entry_lines l
           WHERE l.account_number = :account_number AND l.journal_entry_id = ANY (CAST(:ids AS uuid[]))
        ) x
       GROUP BY x.journal_entry_id
      """,
      {"account_number": account_number, "currency": currency, "ids": list(dict.fromkeys(line["journal_entry_id"] for line in candidate_lines))},
    )
    entry_amounts = {row["journal_entry_id"]: row["amount"] for row in found}

  return {
    "ib_floor": ib_floor.isoformat() if ib_floor else None,
    "effective_from": lo.isoformat() if lo else None,
    "gl": gl,
    "bank": bank,
    "read_window_cash_accounts": cash_accounts,
    "saldo": saldo,
    "candidates": candidate_lines,
    "entry_amounts": entry_amounts,
  }
