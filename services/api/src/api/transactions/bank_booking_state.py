"""Bank-booking locks and context (ports of the SQL helpers lock_cash_account_booking_state and
capture_bank_booking_context; db_objects: banking, python_service, helpers of bulk_book_transactions and the other
bank-booking RPCs; ported by banking.api.02 with bulk_book_transactions).

The bank booking context is the per-transaction record a verifikat that books bank rows carries
(journal_entries.bank_booking_context): which ledger account each row settled on, so the guard triggers and the
storno paths can tell a moved settlement from a legitimate one.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class RpcError(Exception):
  """A RAISE EXCEPTION of a ported banking function: its message and SQLSTATE (PostgREST's error.message / .code)."""

  def __init__(self, message: str, code: str = "P0001") -> None:
    super().__init__(message)
    self.message = message
    self.code = code
    self.sqlstate = code


async def lock_cash_account_booking_state(session: AsyncSession, company_id: UUID | str) -> None:
  """lock_cash_account_booking_state(p_company_id): the company's cash-account lock (kept SQL lock_cash_account_company),
  then its bank connections and cash accounts FOR SHARE in id order, so a booking sees a stable settlement topology."""
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": str(company_id)})
  await session.execute(text("SELECT 1 FROM bank_connections WHERE company_id = :c ORDER BY id FOR SHARE"), {"c": str(company_id)})
  await session.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = :c ORDER BY id FOR SHARE"), {"c": str(company_id)})


async def capture_bank_booking_context(session: AsyncSession, company_id: UUID | str, transaction_ids: Sequence[Any]) -> list[dict[str, Any]]:
  """capture_bank_booking_context(p_company_id, p_transaction_ids): one entry per transaction (id order, locked FOR
  UPDATE) {transaction_id, cash_account_id, date, amount, currency, settlement_account}. A row on a cash account
  settles on that account's ledger (which must exist in the row's currency, else BANK_BOOKING_CASH_ACCOUNT_MISSING); a
  row without one on the company's only enabled account in its currency, else 1930. Raises
  BANK_BOOKING_CONTEXT_INVALID for an empty, null-bearing or duplicated id list and BANK_BOOKING_SOURCE_CHANGED when a
  row is missing."""
  await lock_cash_account_booking_state(session, company_id)
  ids = [None if i is None else str(i) for i in transaction_ids]
  if not ids or None in ids or len(ids) != len(set(ids)):
    raise RpcError("BANK_BOOKING_CONTEXT_INVALID", "22023")
  rows = (
    (
      await session.execute(
        text("SELECT * FROM transactions WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[])) ORDER BY id FOR UPDATE"),
        {"c": str(company_id), "ids": ids},
      )
    )
    .mappings()
    .all()
  )
  context: list[dict[str, Any]] = []
  for tx in rows:
    currency = tx["currency"] if tx["currency"] is not None else "SEK"
    if tx["cash_account_id"] is not None:
      ledger = (
        await session.execute(
          text("SELECT ledger_account FROM cash_accounts WHERE company_id = :c AND id = :id AND currency = :cur"),
          {"c": str(company_id), "id": tx["cash_account_id"], "cur": currency},
        )
      ).first()
      if ledger is None:
        raise RpcError("BANK_BOOKING_CASH_ACCOUNT_MISSING", "23514")
      settlement = ledger[0]
    else:
      count, smallest = (
        await session.execute(
          text("SELECT count(*), min(ledger_account) FROM cash_accounts WHERE company_id = :c AND enabled AND kind = 'bank' AND currency = :cur"),
          {"c": str(company_id), "cur": currency},
        )
      ).one()
      settlement = smallest if count == 1 else "1930"
    context.append(
      {
        "transaction_id": str(tx["id"]),
        "cash_account_id": None if tx["cash_account_id"] is None else str(tx["cash_account_id"]),
        "date": tx["date"].isoformat(),
        # A JSON number, as jsonb_build_object wrote the numeric (guard_bank_booking_context checks the type).
        "amount": float(tx["amount"]),
        "currency": currency,
        "settlement_account": settlement,
      }
    )
  if len(context) != len(ids):
    raise RpcError("BANK_BOOKING_SOURCE_CHANGED", "PT409")
  return context
