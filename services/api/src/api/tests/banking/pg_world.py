"""Shared helpers for the banking pg suites (ports of Accounted's tests/pg/bank-*.pg.test.ts and friends).

Accounted's suites called the SQL RPCs on a pooled client inside BEGIN/ROLLBACK. Here they call the Python ports
(and the kept SQL guards fire as before) inside the test's `session`, whose outer transaction is rolled back.

- `refusal(session, call)` runs the call in a savepoint, as the TS's `SAVEPOINT ... ROLLBACK TO SAVEPOINT` did, and
  answers the `{code, message}` the TS matched: the port's CashAccountRpcError (SQLSTATE and raised name) or the
  database's own error (a kept trigger, a cast).
- `subset` is vitest's toMatchObject.
- The races need transactions that really commit on two connections: `scratch_engine_for` builds the module's scratch
  database (api.tests.fixtures.scratch), `wait_blocked` observes a real lock wait as the TS's waitForBlock did.

Accounted's caller roles become session contexts (DECISIONS 2026-11-15 JWT role mapping): an `authenticated` caller
is `as_user` (app.user_id set), the `service_role` is the context without a user (`as_service`).
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID, uuid4

from api.auth.bank_session_revocation import BankSessionRevocationError
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.rows import pg_error_detail
from api.cash_accounts.manage import CashAccountRpcError
from api.cash_accounts.primary import CashAccountPrimaryError
from api.common.db import DBContext, set_session_context
from api.common.db.postgres import create_async_engine
from api.transactions.bank_booking_state import RpcError as BankingRpcError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

# The ports' RAISE ... USING ERRCODE (CashAccountRpcError, CashAccountPrimaryError, BankSessionRevocationError, journal_rpc's
# and bank_booking_state's RpcError) and the database's own errors.
REFUSALS = (CashAccountRpcError, CashAccountPrimaryError, BankSessionRevocationError, RpcError, BankingRpcError, DBAPIError)


@dataclass(frozen=True, slots=True)
class Refused:
  code: str | None
  message: str
  detail: str | None = field(default=None, compare=False)


def refused_from(error: BaseException) -> Refused:
  if isinstance(error, CashAccountRpcError):
    return Refused(error.code, str(error), error.detail)
  if isinstance(error, RpcError):
    return Refused(error.code, str(error), error.details or pg_error_detail(error))
  if isinstance(error, CashAccountPrimaryError | BankSessionRevocationError):
    return Refused(error.sqlstate, str(error))
  if isinstance(error, DBAPIError):
    cause = error.orig.__cause__ if error.orig is not None else None
    return Refused(getattr(cause, "sqlstate", None), str(cause) if cause is not None else str(error), pg_error_detail(error))
  code = getattr(error, "code", None) or getattr(error, "sqlstate", None)
  return Refused(code if isinstance(code, str) else None, str(error))


async def refusal(session: AsyncSession, call: Awaitable[Any]) -> Refused:
  """The call must be refused; it runs in a savepoint, so the test carries on after it with nothing it wrote."""
  try:
    async with session.begin_nested():
      await call
  except REFUSALS as e:
    return refused_from(e)
  raise AssertionError("expected the call to be refused")


async def pending_refusal(task: Awaitable[Any]) -> Refused:
  """The refusal a racing call (on its own connection) ended with."""
  try:
    await task
  except REFUSALS as e:
    return refused_from(e)
  raise AssertionError("expected the racing call to be refused")


def subset(actual: Any, expected: Any) -> bool:
  """toMatchObject: every expected key (recursively) equals the actual's; lists match element-wise and in length."""
  if isinstance(expected, dict):
    return isinstance(actual, dict) and all(k in actual and subset(actual[k], v) for k, v in expected.items())
  if isinstance(expected, list):
    return isinstance(actual, list) and len(actual) == len(expected) and all(subset(a, e) for a, e in zip(actual, expected, strict=True))
  return actual == expected


async def as_user(session: AsyncSession, user_id: UUID | str, company_id: UUID | None = None) -> None:
  """An `authenticated` caller with `sub = user_id` for the rest of the transaction."""
  await set_session_context(session, DBContext(user_id=UUID(str(user_id)), company_id=company_id, actor_type="user"))


async def as_service(session: AsyncSession) -> None:
  """The `service_role` caller: the server path without a signed-in user."""
  await set_session_context(session, DBContext())


async def scalar(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).scalar_one_or_none()


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]


async def insert_cash_account(
  session: AsyncSession,
  company_id: UUID | str,
  ledger_account: str,
  *,
  currency: str = "SEK",
  iban: str | None = None,
  external_uid: str | None = None,
  is_primary: bool = False,
  enabled: bool = True,
  source: str = "manual",
  bank_connection_id: UUID | str | None = None,
) -> str:
  """Accounted's insertCashAccount fixture, every option of it."""
  cash_account_id = str(uuid4())
  await session.execute(
    text("""INSERT INTO cash_accounts (id, company_id, ledger_account, currency, iban, external_uid, is_primary, enabled, source, bank_connection_id)
            VALUES (:id, :c, :l, :cur, :iban, :uid, :p, :e, :s, :b)"""),
    {
      "id": cash_account_id,
      "c": company_id,
      "l": ledger_account,
      "cur": currency,
      "iban": iban,
      "uid": external_uid,
      "p": is_primary,
      "e": enabled,
      "s": source,
      "b": bank_connection_id,
    },
  )
  return cash_account_id


async def insert_transaction(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  *,
  currency: str = "SEK",
  amount: int | str = -100,
  transaction_date: date = date(2026, 6, 1),
  description: str = "Test tx",
  external_id: str | None = None,
  journal_entry_id: UUID | str | None = None,
  cash_account_id: UUID | str | None = None,
  is_ignored: bool = False,
) -> str:
  """Accounted's insertTransaction fixture with its options (the shared fixtures.pg one has no currency or
  external_id)."""
  transaction_id = str(uuid4())
  await session.execute(
    text("""INSERT INTO transactions (id, company_id, user_id, currency, amount, date, description, external_id, journal_entry_id,
                                      cash_account_id, is_ignored, category)
            VALUES (:id, :c, :u, :cur, :amount, :date, :description, :ext, :je, :cash, :ignored, 'uncategorized')"""),
    {
      "id": transaction_id,
      "c": company_id,
      "u": user_id,
      "cur": currency,
      "amount": amount,
      "date": transaction_date,
      "description": description,
      "ext": external_id,
      "je": journal_entry_id,
      "cash": cash_account_id,
      "ignored": is_ignored,
    },
  )
  return transaction_id


async def bank_configuration_token(session: AsyncSession, company_id: UUID | str) -> str:
  from api.cash_accounts.configuration import bank_configuration_token as token

  return await token(session, company_id)


# ── Races ─────────────────────────────────────────────────────────────────────────────────────────────────────


@asynccontextmanager
async def scratch_engine_for(url: str, name: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=url, application_name=name, pool_size=5, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


async def backend_pid(session: AsyncSession) -> int:
  return int((await session.execute(text("SELECT pg_backend_pid()"))).scalar_one())


async def wait_blocked(engine: AsyncEngine, pid: int, attempts: int = 300) -> None:
  """Observe a real lock wait before releasing the writer, never assume a sleep won the race."""
  async with AsyncSession(engine) as probe:
    for _ in range(attempts):
      blocked = (await probe.execute(text("SELECT cardinality(pg_blocking_pids(:p)) > 0"), {"p": pid})).scalar_one()
      await probe.rollback()
      if blocked:
        return
      await asyncio.sleep(0.02)
  raise AssertionError("Expected the competing operation to wait on a database lock")


async def statement_timeout(session: AsyncSession, value: str) -> None:
  await session.execute(text("SELECT set_config('statement_timeout', :v, true)"), {"v": value})
