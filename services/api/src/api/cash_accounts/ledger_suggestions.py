"""The reads behind a ledger-account suggestion (crm#1066; port of src/lib/cash-accounts/ledger-suggestions.ts, ported
early by banking.api.10): the company's cash accounts and bank connections, the evidence from the books
(cash_account_ledger_evidence), the decision (ledger_evidence), and for each suggested change the names, the count of
transactions already booked, and the bank picker's own save request that would make it.

Read only. Nothing here writes cash_accounts.ledger_account: the request in `selection` is sent by the client to PATCH
/accounts of the bank extension, the same request the picker sends, so save_bank_account_selection and its named refusals
stay the single writer.

The two SQL functions (python_service) are their bodies statement for statement; the caller's company gate replaces RLS.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.cash_accounts.ledger_evidence import LedgerMove, LedgerSuggestion, suggest_ledger_changes
from api.cash_accounts.ledger_slots import physical_account_key
from api.cash_accounts.mirror_card_account import is_synced_account
from api.cash_accounts.selection_refusal import iban_last4
from api.common.zod import js_trim

_LEDGER_EVIDENCE = text("""
    WITH accounts AS MATERIALIZED (
      SELECT ca.id, ca.currency, ca.balance
      FROM public.cash_accounts ca
      WHERE ca.company_id = CAST(:company_id AS uuid)
        AND ca.enabled
        AND ca.bank_connection_id IS NOT NULL
    ),
    -- Every bank row of those accounts per account and day, read once.
    row_days AS MATERIALIZED (
      SELECT
        a.id AS cash_account_id,
        a.currency,
        a.balance,
        t.date AS day,
        sum(t.amount) AS net,
        bool_and(COALESCE(t.currency = a.currency, false)) AS in_currency,
        -- The day's unbooked rows: what the verifikat matcher would try.
        array_agg(round(t.amount, 2)) FILTER (
          WHERE t.journal_entry_id IS NULL
            AND t.is_ignored = false
            AND t.currency = a.currency
            AND t.amount <> 0
        ) AS unbooked
      FROM accounts a
      JOIN public.transactions t
        ON t.company_id = CAST(:company_id AS uuid)
       AND t.cash_account_id = a.id
      GROUP BY a.id, a.currency, a.balance, t.date
    ),
    -- 'transactions'.
    overlap AS (
      SELECT d.cash_account_id, day_lines.account_number AS ledger_account, sum(day_lines.hits)\\:\\:integer AS hits
      FROM row_days d
      CROSS JOIN LATERAL (
        -- The day's distinct (ledger account, amount) pairs that some unbooked
        -- row of the day carries, each worth the number of rows with that
        -- amount.
        SELECT k.account_number, sum(cardinality(array_positions(d.unbooked, k.amount))) AS hits
        FROM (
          SELECT DISTINCT line.account_number, line.amount
          FROM (
            SELECT
              je.id AS journal_entry_id,
              jel.account_number,
              round(
                CASE
                  WHEN d.currency = 'SEK' THEN COALESCE(jel.debit_amount, 0) - COALESCE(jel.credit_amount, 0)
                  WHEN jel.currency = d.currency AND jel.amount_in_currency IS NOT NULL THEN
                    CASE
                      WHEN COALESCE(jel.debit_amount, 0) > 0 THEN abs(jel.amount_in_currency)
                      WHEN COALESCE(jel.credit_amount, 0) > 0 THEN -abs(jel.amount_in_currency)
                    END
                END, 2) AS amount
            FROM public.journal_entries je
            JOIN public.journal_entry_lines jel
              ON jel.journal_entry_id = je.id
             AND jel.account_number >= '1900'
             AND jel.account_number < '2000'
             AND jel.account_number ~ '^19[0-9]{2}$'
            WHERE je.company_id = CAST(:company_id AS uuid)
              AND je.entry_date = d.day
              AND je.status = 'posted'
              AND je.source_type NOT IN ('opening_balance', 'storno')
          ) line
          WHERE line.amount = ANY (d.unbooked)
            -- A line a bank row linked to its verifikat, by its pointer or
            -- through transaction_voucher_links, carries with the same signed
            -- amount is taken: an open row that fits it is the same movement
            -- delivered twice, or a coincidence, and says nothing about where
            -- the account belongs. The other leg of a transfer between own
            -- accounts has the opposite sign and still counts.
            AND NOT EXISTS (
              SELECT 1
              FROM public.transactions linked
              WHERE linked.journal_entry_id = line.journal_entry_id
                AND linked.company_id = CAST(:company_id AS uuid)
                AND round(linked.amount, 2) = line.amount
            )
            AND NOT EXISTS (
              SELECT 1
              FROM public.transaction_voucher_links l
              JOIN public.transactions linked
                ON linked.id = l.transaction_id
               AND linked.company_id = CAST(:company_id AS uuid)
              WHERE l.journal_entry_id = line.journal_entry_id
                AND l.company_id = CAST(:company_id AS uuid)
                AND round(linked.amount, 2) = line.amount
            )
        ) k
        WHERE k.amount = ANY (d.unbooked)
        GROUP BY k.account_number
      ) day_lines
      WHERE d.unbooked IS NOT NULL
      GROUP BY d.cash_account_id, day_lines.account_number
    ),
    -- 'balance', from here on. SEK accounts with a stored balance and every
    -- bank row in SEK.
    bank AS MATERIALIZED (
      SELECT d.cash_account_id, d.balance, min(d.day) AS first_day, max(d.day) AS last_day
      FROM row_days d
      WHERE d.currency = 'SEK'
        AND d.balance IS NOT NULL
      GROUP BY d.cash_account_id, d.balance
      HAVING bool_and(d.in_currency)
    ),
    -- The ledger per day, in SEK (the unit of the debit and credit columns),
    -- over all history up to the last bank row. The opening balances of each
    -- day are kept apart for the floor rule below.
    --
    -- A company whose ledger summaries are built (ledger_account_days_ready,
    -- 20261023093900) reads them: one row per 19xx account and day, the
    -- posted and reversed lines already summed, instead of every 19xx line of
    -- the history. The posted opening balances, which the summaries do not
    -- tell apart, come from the journal (a partial index on source_type holds
    -- them): a handful of verifikat. Whether a day holds a posted line
    -- (has_posted) is left NULL here and asked in candidates, only for the
    -- latest days. Any other company keeps the line read.
    ledger_days AS MATERIALIZED (
      SELECT
        u.account_number,
        u.entry_date,
        sum(u.net) AS net,
        NULL\\:\\:boolean AS has_posted,
        sum(u.opening_entries) AS opening_entries,
        sum(u.opening_net) AS opening_net
      FROM (
        SELECT
          d.account_number,
          d.entry_date,
          d.debit - d.credit AS net,
          0 AS opening_entries,
          NULL\\:\\:numeric AS opening_net
        FROM (SELECT max(b.last_day) AS last_day FROM bank b) span
        JOIN public.ledger_account_days d
          ON d.company_id = CAST(:company_id AS uuid)
         AND d.entry_date <= span.last_day
         AND d.account_number >= '1900'
         AND d.account_number < '2000'
         AND d.account_number ~ '^19[0-9]{2}$'
        UNION ALL
        SELECT
          jel.account_number,
          je.entry_date,
          0,
          count(DISTINCT je.id),
          sum(COALESCE(jel.debit_amount, 0) - COALESCE(jel.credit_amount, 0))
        FROM (SELECT max(b.last_day) AS last_day FROM bank b) span
        JOIN public.journal_entries je
          ON je.company_id = CAST(:company_id AS uuid)
         AND je.entry_date <= span.last_day
         AND je.status = 'posted'
         AND je.source_type = 'opening_balance'
        JOIN public.journal_entry_lines jel
          ON jel.journal_entry_id = je.id
         AND jel.account_number >= '1900'
         AND jel.account_number < '2000'
         AND jel.account_number ~ '^19[0-9]{2}$'
        GROUP BY jel.account_number, je.entry_date
      ) u
      WHERE EXISTS (SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = CAST(:company_id AS uuid))
      GROUP BY u.account_number, u.entry_date
      UNION ALL
      SELECT
        jel.account_number,
        je.entry_date,
        sum(COALESCE(jel.debit_amount, 0) - COALESCE(jel.credit_amount, 0)) AS net,
        bool_or(je.status = 'posted') AS has_posted,
        count(DISTINCT je.id) FILTER (
          WHERE je.status = 'posted' AND je.source_type = 'opening_balance'
        ) AS opening_entries,
        sum(COALESCE(jel.debit_amount, 0) - COALESCE(jel.credit_amount, 0)) FILTER (
          WHERE je.status = 'posted' AND je.source_type = 'opening_balance'
        ) AS opening_net
      FROM (SELECT max(b.last_day) AS last_day FROM bank b) span
      CROSS JOIN LATERAL (
        SELECT e.id, e.entry_date, e.status, e.source_type
        FROM public.journal_entries e
        WHERE e.company_id = CAST(:company_id AS uuid)
          AND e.status IN ('posted', 'reversed')
          AND e.entry_date <= span.last_day
      ) je
      JOIN public.journal_entry_lines jel
        ON jel.journal_entry_id = je.id
       AND jel.account_number >= '1900'
       AND jel.account_number < '2000'
       AND jel.account_number ~ '^19[0-9]{2}$'
      WHERE NOT EXISTS (SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = CAST(:company_id AS uuid))
      GROUP BY jel.account_number, je.entry_date
    ),
    -- Opening balances that restate the years before them, as
    -- findOpeningBalanceFloor reads them: posted, on the first day of a fiscal
    -- year, and not two or more on one day that cancel on the account.
    opening_floors AS MATERIALIZED (
      SELECT d.account_number, d.entry_date AS day
      FROM ledger_days d
      WHERE d.opening_entries > 0
        AND NOT (d.opening_entries >= 2 AND round(d.opening_net, 2) = 0)
        AND EXISTS (
          SELECT 1
          FROM public.fiscal_periods fp
          WHERE fp.company_id = CAST(:company_id AS uuid)
            AND fp.period_start = d.entry_date
        )
    ),
    candidates AS (
      SELECT DISTINCT b.cash_account_id, b.balance, g.account_number AS ledger_account, c.day
      FROM bank b
      CROSS JOIN (SELECT DISTINCT d.account_number FROM ledger_days d) g
      CROSS JOIN LATERAL (
        SELECT b.first_day - 1 AS day
        UNION ALL
        SELECT b.first_day
        UNION ALL
        -- The latest day a posted line moved the account. A summary day mixes
        -- posted and reversed lines, so for those the journal is asked, newest
        -- day first, until one has a posted line on the account: usually the
        -- first one asked.
        (
          SELECT p.entry_date
          FROM (
            SELECT d.entry_date, d.has_posted
            FROM ledger_days d
            WHERE d.account_number = g.account_number
              AND d.entry_date <= b.last_day
            ORDER BY d.entry_date DESC
            OFFSET 0
          ) p
          WHERE COALESCE(p.has_posted, EXISTS (
            SELECT 1
            FROM public.journal_entries je
            JOIN public.journal_entry_lines jel
              ON jel.journal_entry_id = je.id
             AND jel.account_number = g.account_number
            WHERE je.company_id = CAST(:company_id AS uuid)
              AND je.entry_date = p.entry_date
              AND je.status = 'posted'
          ))
          LIMIT 1
        )
      ) c
      WHERE c.day IS NOT NULL
    ),
    balance_match AS (
      SELECT c.cash_account_id, c.ledger_account, min(c.day) AS balance_date
      FROM candidates c
      CROSS JOIN LATERAL (
        SELECT max(f.day) AS day
        FROM opening_floors f
        WHERE f.account_number = c.ledger_account
          AND f.day <= c.day
      ) ledger_floor
      CROSS JOIN LATERAL (
        SELECT COALESCE(sum(d.net), 0) AS balance
        FROM ledger_days d
        WHERE d.account_number = c.ledger_account
          AND d.entry_date <= c.day
          AND (ledger_floor.day IS NULL OR d.entry_date >= ledger_floor.day)
      ) ledger
      CROSS JOIN LATERAL (
        SELECT COALESCE(sum(d.net), 0) AS moved
        FROM row_days d
        WHERE d.cash_account_id = c.cash_account_id
          AND d.day > c.day
      ) later
      WHERE round(ledger.balance, 2) <> 0
        AND round(c.balance - later.moved, 2) = round(ledger.balance, 2)
      GROUP BY c.cash_account_id, c.ledger_account
    )
    SELECT o.cash_account_id, 'transactions'\\:\\:text, o.ledger_account, o.hits, NULL\\:\\:date
    FROM overlap o
    UNION ALL
    SELECT m.cash_account_id, 'balance'\\:\\:text, m.ledger_account, NULL\\:\\:integer, m.balance_date
    FROM balance_match m
    ORDER BY 1, 2, 3
""")

_BOOKED_ROWS = text("""
    WITH anchored AS MATERIALIZED (
      SELECT a.transaction_id, a.journal_entry_id
      FROM public.bank_row_anchors a
      WHERE a.company_id = CAST(:company_id AS uuid)
    ),
    -- The bank rows whose live verifikat books on the cash account's ledger
    -- account. One probe per anchor; the scalar subquery keeps it a probe.
    booked AS MATERIALIZED (
      SELECT x.transaction_id
      FROM anchored x
      WHERE (
        SELECT true
        FROM public.journal_entry_lines jel
        WHERE jel.journal_entry_id = x.journal_entry_id
          AND jel.account_number = (
            SELECT ca.ledger_account
            FROM public.cash_accounts ca
            WHERE ca.company_id = CAST(:company_id AS uuid)
              AND ca.id = CAST(:cash_account_id AS uuid)
          )
        LIMIT 1
      )
    )
    SELECT (count(*) FILTER (WHERE t.id IN (SELECT b.transaction_id FROM booked b)))\\:\\:integer
    FROM public.transactions t
    WHERE t.company_id = CAST(:company_id AS uuid)
      AND t.cash_account_id = CAST(:cash_account_id AS uuid)
""")


async def cash_account_ledger_evidence(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """public.cash_account_ledger_evidence: `{cash_account_id, kind, ledger_account, hits, balance_date}` rows."""
  rows = (await session.execute(_LEDGER_EVIDENCE, {"company_id": str(company_id)})).all()
  return [pg_row(dict(zip(("cash_account_id", "kind", "ledger_account", "hits", "balance_date"), row, strict=True))) for row in rows]


async def cash_account_booked_rows(session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str) -> int:
  """public.cash_account_booked_rows: the account's bank rows whose live verifikat books on its ledger account."""
  return (await session.execute(_BOOKED_ROWS, {"company_id": str(company_id), "cash_account_id": str(cash_account_id)})).scalar() or 0


@dataclass(frozen=True, slots=True)
class LedgerSuggestionsResult:
  """`connection_found` is False only when a connection was asked for and the company has no such connection."""

  connection_found: bool
  suggestions: list[dict[str, Any]]


def _stored_accounts(connection: Mapping[str, Any] | None) -> list[dict[str, Any]]:
  data = connection.get("accounts_data") if connection is not None else None
  if not isinstance(data, list):
    return []
  return [entry for entry in data if isinstance(entry, dict) and isinstance(entry.get("uid"), str)]


def _stored_account_for(row: Mapping[str, Any], stored: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
  """The cash account's entry in its connection's account list: by uid, and by IBAN and currency when a re-authorization
  gave the account a new uid that the cash row has not caught up with (the selection save pairs them the same way)."""
  if row["external_uid"]:
    by_uid = next((entry for entry in stored if entry["uid"] == row["external_uid"]), None)
    if by_uid is not None:
      return by_uid
  physical = physical_account_key(row)
  if not physical:
    return None

  def key(entry: Mapping[str, Any]) -> str | None:
    currency = entry.get("currency")
    return physical_account_key({"iban": entry.get("iban"), "currency": row["currency"] if currency is None else currency})

  by_iban = [entry for entry in stored if key(entry) == physical]
  return by_iban[0] if len(by_iban) == 1 else None


def _account_label(row: Mapping[str, Any], connection: Mapping[str, Any] | None) -> str:
  tail = iban_last4(row["iban"])
  if tail:
    return f"••{tail}"
  bank_name = connection.get("bank_name") if connection is not None else None
  return js_trim(row["name"] or "") or js_trim(bank_name or "") or row["ledger_account"]


def _selection_for(
  moves: Sequence[LedgerMove], entries: Mapping[str, Mapping[str, Any] | None], connections: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any] | None:
  """The picker's save request for a suggestion whose accounts all sit in one bank connection: the accounts that sync now
  stay switched on, and only the suggested accounts get a mapping, which leaves every other account's ledger account
  untouched. None when one save cannot make the change."""
  if len({move.connection_id for move in moves}) != 1:
    return None
  connection = connections.get(moves[0].connection_id)
  if connection is None:
    return None
  mappings = []
  for move in moves:
    entry = entries.get(move.cash_account_id)
    # Not in the connection's list, or switched off there while the cash row says on: the request could not describe the
    # account truthfully.
    if entry is None or not is_synced_account(entry):
      return None
    mappings.append({"uid": entry["uid"], "ledger_account": move.to})
  return {
    "connection_id": connection["id"],
    "enabled_uids": [entry["uid"] for entry in _stored_accounts(connection) if is_synced_account(entry)],
    "account_mappings": mappings,
  }


def _suggestion_id(suggestion: LedgerSuggestion) -> str:
  return f"{suggestion.kind}:{'|'.join(sorted(f'{move.cash_account_id}>{move.to}' for move in suggestion.moves))}"


async def load_ledger_suggestions(session: AsyncSession, company_id: UUID, *, connection_id: str | None = None) -> LedgerSuggestionsResult:
  """loadLedgerSuggestions: the ledger-account suggestions for a company, or for one of its bank connections when
  `connection_id` is given (every suggestion that involves an account of that connection)."""
  connection_rows = await session.execute(text("SELECT id, bank_name, status, accounts_data FROM bank_connections WHERE company_id = :c"), {"c": company_id})
  connections = {str(row["id"]): pg_row(row) for row in connection_rows.mappings()}
  if connection_id and connection_id not in connections:
    return LedgerSuggestionsResult(connection_found=False, suggestions=[])

  cash_rows = await session.execute(
    text("SELECT id, ledger_account, bank_connection_id, enabled, external_uid, iban, name, currency FROM cash_accounts WHERE company_id = :c"),
    {"c": company_id},
  )
  cash = {str(row["id"]): pg_row(row) for row in cash_rows.mappings()}
  accounts = [{**row, "connection_status": connections.get(row["bank_connection_id"] or "", {}).get("status")} for row in cash.values()]
  # The evidence is only about enabled accounts a bank connection syncs onto: a company without one costs no ledger read
  # at all.
  if not any(a["bank_connection_id"] is not None and a["enabled"] is not False and a["connection_status"] != "revoked" for a in accounts):
    return LedgerSuggestionsResult(connection_found=True, suggestions=[])

  evidence = await cash_account_ledger_evidence(session, company_id)
  decided = [s for s in suggest_ledger_changes(accounts, evidence) if not connection_id or any(m.connection_id == connection_id for m in s.moves)]
  if not decided:
    return LedgerSuggestionsResult(connection_found=True, suggestions=[])

  moves = [move for suggestion in decided for move in suggestion.moves]
  chart = await session.execute(
    text("SELECT account_number, account_name FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(:n)"),
    {"c": company_id, "n": sorted({ledger for move in moves for ledger in (move.from_, move.to)})},
  )
  ledger_names = {row.account_number: js_trim(row.account_name or "") or None for row in chart}
  booked_rows = {move.cash_account_id: await cash_account_booked_rows(session, company_id, move.cash_account_id) for move in moves}
  entries = {move.cash_account_id: _stored_account_for(cash[move.cash_account_id], _stored_accounts(connections.get(move.connection_id))) for move in moves}

  def view(suggestion: LedgerSuggestion) -> dict[str, Any]:
    selection = _selection_for(suggestion.moves, entries, connections)
    return {
      "id": _suggestion_id(suggestion),
      "kind": suggestion.kind,
      "accounts": [
        {
          "cash_account_id": move.cash_account_id,
          "connection_id": move.connection_id,
          "uid": (entries[move.cash_account_id] or {}).get("uid"),
          "label": _account_label(cash[move.cash_account_id], connections.get(move.connection_id)),
          "from_ledger": move.from_,
          "from_ledger_name": ledger_names.get(move.from_),
          "to_ledger": move.to,
          "to_ledger_name": ledger_names.get(move.to),
          "basis": move.basis,
          "hits": move.hits,
          "balance_date": move.balance_date,
          "booked_rows": booked_rows[move.cash_account_id],
        }
        for move in suggestion.moves
      ],
      "selection": selection,
      "one_click": selection is not None and connections[selection["connection_id"]]["status"] == "active",
      "two_connections": len({move.connection_id for move in suggestion.moves}) > 1,
    }

  return LedgerSuggestionsResult(connection_found=True, suggestions=[view(suggestion) for suggestion in decided])
