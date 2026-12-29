"""The till's card and Swish money not yet in the bank, for a monthly check in one look (port of
src/lib/pos-sales/clearing-balance.ts): the ledger balance of the accounts card and Swish clear on (1686 by default), and beside it
the card and Swish of the days not booked yet, which the ledger cannot see. Once every day is booked and every payout booked
against the account, what is left on it is what is still on its way; a large or a negative figure is a payout booked as sales, or a
day booked twice.

The balance is read the way the balance sheet reads it (the trial balance, ingående balans included) as of a date, in the fiscal
year covering it.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping.bank_leg import is_cash_ledger
from api.common.dates import today_iso_stockholm
from api.logging import Logger
from api.money import round_ore
from api.reports import trial_balance
from api.webshop_orders.pos_settings import resolve_pos_sales_settings
from api.webshop_orders.pos_types import to_number

_log: Logger = structlog.get_logger("pos-sales.clearing-balance")

_CLEARING_KINDS = ("card", "swish")
_READ_FAILED: dict[str, Any] = {"ok": False, "code": "POS_READ_FAILED"}


async def get_pos_clearing_balance(session: AsyncSession, company_id: UUID | str, *, as_of: str | None = None, log: Logger = _log) -> dict[str, Any]:
  """getPosClearingBalance: `{ok: True, data}` with
  - accounts: the accounts card and Swish book to, over every connection; cash ledgers are not clearing accounts;
  - ledger_balance: debit minus credit on them as of `as_of`; None when no fiscal year covers it;
  - unbooked_days, unbooked_amount: the days up to `as_of` not booked yet that took card or Swish, and that money, tips included:
    not in ledger_balance until the days are booked."""
  as_of = as_of or today_iso_stockholm()
  scope: dict[str, Any] = {"c": str(company_id), "as_of": date.fromisoformat(as_of)}
  connections = await attempt(session, "SELECT id, settings FROM pos_connections WHERE company_id = CAST(:c AS uuid)", {"c": scope["c"]})
  if connections.error is not None:
    log.error("pos connections read failed", error=db_message(connections.error))
    return dict(_READ_FAILED)
  if not connections.rows:
    return {"ok": False, "code": "POS_CONNECTION_NOT_FOUND", "details": {"connection_id": None}}

  # Per connection, the kinds that book to a clearing account, and the accounts.
  kinds_by_connection: dict[Any, set[str]] = {}
  accounts: set[str] = set()
  for connection in connections.rows:
    tender_accounts = resolve_pos_sales_settings(connection["settings"])["tender_accounts"]
    clearing = {kind: account for kind in _CLEARING_KINDS if (account := tender_accounts[kind]) and not is_cash_ledger(account)}
    kinds_by_connection[connection["id"]] = set(clearing)
    accounts.update(clearing.values())

  days = await attempt(
    session,
    """SELECT connection_id, tenders FROM pos_sales_days
        WHERE company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL AND status IN ('ready', 'needs_review') AND business_date <= :as_of""",
    scope,
  )
  periods = await attempt(
    session,
    """SELECT id FROM fiscal_periods WHERE company_id = CAST(:c AS uuid) AND period_start <= :as_of AND period_end >= :as_of
        ORDER BY period_start DESC LIMIT 1""",
    scope,
  )
  if (failed := days.error or periods.error) is not None:
    log.error("pos clearing balance read failed", error=db_message(failed))
    return dict(_READ_FAILED)

  unbooked = []
  for day in days.rows:
    kinds = kinds_by_connection.get(day["connection_id"], set())
    tenders = day["tenders"] if isinstance(day["tenders"], list) else []
    unbooked.append(sum((to_number(tender["amount"]) for tender in tenders if tender["kind"] in kinds), Decimal(0)))

  period_id = str(periods.first["id"]) if periods.first else None
  # Nothing clears anywhere when every kind books straight to a cash ledger.
  ledger_balance = None if accounts else Decimal(0)
  if period_id and accounts:
    try:
      async with session.begin_nested():
        # The chart only labels the rows; the amounts never depend on it.
        balance = await trial_balance.generate_trial_balance(session, scope["c"], period_id, closing_entry="include", to_date=as_of, chart=[])
    except Exception as err:
      log.error("pos clearing balance trial balance failed", error=repr(err), fiscalPeriodId=period_id)  # noqa: TRY400
      return dict(_READ_FAILED)
    clearing_rows = [row for row in balance["rows"] if row["account_number"] in accounts]
    ledger_balance = round_ore(sum((row["closing_debit"] - row["closing_credit"] for row in clearing_rows), Decimal(0)))

  return {
    "ok": True,
    "data": {
      "as_of": as_of,
      "accounts": sorted(accounts),
      "ledger_balance": ledger_balance,
      "fiscal_period_id": period_id,
      "unbooked_days": sum(1 for amount in unbooked if amount != 0),
      "unbooked_amount": round_ore(sum(unbooked, Decimal(0))),
    },
  }
