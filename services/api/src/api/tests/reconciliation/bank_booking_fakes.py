"""TS-behavior fakes for banking's bank-booking helpers, which match_batch_allocate calls before it books
(lock_cash_account_booking_state, capture_bank_booking_context; db_objects banking, python_service). Each replaces its
stub in api.transactions.bank_booking_state only while the stub's body still raises PortStub (fake_if_stubbed), so the
cases run banking's real port once it lands. Each is the SQL helper translated statement for statement (the latest
bodies in accounted_public_schema.sql: 20260921180432's settlement account).
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

import pytest
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.transactions import bank_booking_state
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class BankBookingError(Exception):
  """A RAISE EXCEPTION of the SQL helper: its message and SQLSTATE."""

  def __init__(self, message: str, code: str) -> None:
    super().__init__(message)
    self.code = code


async def lock_cash_account_booking_state(session: AsyncSession, company_id: UUID | str) -> None:
  await session.execute(text("SELECT public.lock_cash_account_company(CAST(:c AS uuid))"), {"c": str(company_id)})
  await session.execute(text("SELECT 1 FROM bank_connections WHERE company_id = CAST(:c AS uuid) ORDER BY id FOR SHARE"), {"c": str(company_id)})
  await session.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = CAST(:c AS uuid) ORDER BY id FOR SHARE"), {"c": str(company_id)})


async def capture_bank_booking_context(session: AsyncSession, company_id: UUID | str, transaction_ids: Sequence[Any]) -> list[dict[str, Any]]:
  await lock_cash_account_booking_state(session, company_id)
  ids = [None if i is None else str(i) for i in transaction_ids]
  if not ids or None in ids or len(ids) != len(set(ids)):
    raise BankBookingError("BANK_BOOKING_CONTEXT_INVALID", "22023")
  rows = (
    (
      await session.execute(
        text("SELECT * FROM transactions WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) ORDER BY id FOR UPDATE"),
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
          text("SELECT ledger_account FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND id = :id AND currency = :cur"),
          {"c": str(company_id), "id": tx["cash_account_id"], "cur": currency},
        )
      ).first()
      if ledger is None:
        raise BankBookingError("BANK_BOOKING_CASH_ACCOUNT_MISSING", "23514")
      settlement = ledger[0]
    else:
      count, smallest = (
        await session.execute(
          text("SELECT count(*), min(ledger_account) FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND enabled AND currency = :cur"),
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
    raise BankBookingError("BANK_BOOKING_SOURCE_CHANGED", "PT409")
  return context


@pytest.fixture
def bank_booking(monkeypatch: pytest.MonkeyPatch) -> None:
  """Install the fakes while banking's helpers are stubs."""
  fake_if_stubbed(monkeypatch, bank_booking_state, "lock_cash_account_booking_state", lock_cash_account_booking_state)
  fake_if_stubbed(monkeypatch, bank_booking_state, "capture_bank_booking_context", capture_bank_booking_context)
