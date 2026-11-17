"""Detect a transfer between two of the company's own cash accounts (port of lib/bookkeeping/own-account-detector.ts).

IBAN-based: the transaction's counterparty IBAN is looked up among the company's cash accounts (banking's
find_pairable_cash_account_by_iban, which refuses the transaction's own IBAN, disabled and orphaned rows, and an
ambiguous match). No amount-only fallback: a false positive at an FX boundary would book an external payment as an
own-account move.
"""

import re
from collections.abc import Mapping
from datetime import date
from typing import Any, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.cash_accounts import service as cash_accounts
from api.common.dates import add_days_iso
from api.money import from_double, to_double

log = structlog.get_logger("own-account-detector")

_CASH_LEDGER = re.compile(r"19[0-9]{2}")


class OwnAccountTransfer(TypedDict):
  counterCashAccountId: str
  """The cash account the OTHER leg of this transfer belongs to."""
  counterLedgerAccount: str
  """BAS ledger account of the counter account (debit/credit target)."""
  counterCurrency: str
  """Currency of the counter account (informational: the pairing key was the IBAN)."""
  pairTransactionId: str | None
  """The other leg's transaction when it has already been ingested, else None."""


def _upper(value: Any) -> str | None:
  return value.upper() if isinstance(value, str) else None


async def detect_own_account_transfer(session: AsyncSession, company_id: UUID | str, transaction: Mapping[str, Any]) -> OwnAccountTransfer | None:
  """detectOwnAccountTransfer: the counter cash account (and the other leg, when ingested) of a transfer between the
  company's own accounts, or None (no counterparty IBAN, no pairable account, or a non-cash ledger)."""
  raw_iban = transaction.get("counterparty_iban")
  cp_iban = raw_iban.strip() if isinstance(raw_iban, str) else None
  if not cp_iban:
    return None

  counter_account = await cash_accounts.find_pairable_cash_account_by_iban(
    session, company_id, cp_iban, {"excludeCashAccountId": transaction.get("cash_account_id")}
  )
  if not counter_account:
    return None

  # Defense in depth: never route to a non-cash BAS account.
  if not _CASH_LEDGER.fullmatch(str(counter_account["ledger_account"])):
    log.warning("counter account has non-cash ledger code: refusing to pair", companyId=str(company_id), counterLedger=counter_account["ledger_account"])
    return None

  # The other leg: same company, the counter account's connection, opposite sign, +-2 days, unmatched. Same currency
  # tightens to the exact opposite amount; cross-currency takes the loose window and the closest magnitude.
  amount = to_double(transaction["amount"])
  tx_date = str(transaction["date"])[:10]
  date_from = date.fromisoformat(add_days_iso(tx_date, -2))
  date_to = date.fromisoformat(add_days_iso(tx_date, 2))
  same_currency = _upper(transaction.get("currency")) == _upper(counter_account.get("currency"))

  where = [
    "company_id = :company_id",
    "journal_entry_id IS NULL",
    "date >= :date_from",
    "date <= :date_to",
    "id <> CAST(:id AS uuid)",
  ]
  params: dict[str, Any] = {"company_id": str(company_id), "date_from": date_from, "date_to": date_to, "id": str(transaction["id"])}
  if counter_account.get("bank_connection_id"):
    where.append("bank_connection_id = CAST(:bank_connection_id AS uuid)")
    params["bank_connection_id"] = str(counter_account["bank_connection_id"])
  if same_currency:
    where.append("amount = :opposite")
    params["opposite"] = -_as_amount(transaction["amount"])
  else:
    where.append("amount < 0" if amount > 0 else "amount > 0")

  pair_candidates: list[dict[str, Any]] = []
  try:
    async with session.begin_nested():
      result = await session.execute(text(f"SELECT id, amount, date FROM transactions WHERE {' AND '.join(where)} LIMIT 5"), params)
      pair_candidates = [dict(row) for row in result.mappings()]
  except DBAPIError as e:
    log.warning("pair candidate lookup failed", companyId=str(company_id), transactionId=str(transaction["id"]), error=pg_error_message(e))

  candidates = [c for c in pair_candidates if str(c["id"]) != str(transaction["id"])]
  pair: dict[str, Any] | None = None
  if candidates:
    if same_currency:
      pair = candidates[0]
    else:
      target = abs(amount)
      for c in candidates:
        if pair is None:
          pair = c
          continue
        c_abs = abs(to_double(c["amount"] or 0))
        best_abs = abs(to_double(pair["amount"] or 0))
        if abs(c_abs - target) < abs(best_abs - target):
          pair = c

  return {
    "counterCashAccountId": str(counter_account["id"]),
    "counterLedgerAccount": counter_account["ledger_account"],
    "counterCurrency": counter_account.get("currency"),  # type: ignore[typeddict-item]
    "pairTransactionId": str(pair["id"]) if pair else None,
  }


def _as_amount(value: Any) -> Any:
  """The transaction amount as a SQL numeric parameter (a float is passed through its shortest digits)."""
  return from_double(value) if isinstance(value, float) else value
