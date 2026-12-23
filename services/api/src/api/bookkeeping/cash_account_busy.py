"""CASH_ACCOUNT_OPERATION_BUSY and its retry (port of lib/bookkeeping/cash-account-busy.ts).

The bank-anchor guards (guard_cash_transaction_binding, lock_cash_history_for_journal_line,
assert_bank_anchor_journal) observe the company and its cash accounts with FOR SHARE NOWAIT, while a commit holds the
company row FOR NO KEY UPDATE until it commits. So a write that links a bank row, or adds verifikat lines, is refused
at once whenever another booking of the same company is being numbered. The holder is a single short transaction, so
the refusal is transient: the same write a moment later goes through.

In Accounted each attempt was its own request and held no lock while it waited. Here the attempts share the caller's
transaction: the refused statement must have been rolled back to a savepoint (the engine does that for each of its
writes), and the guards never wait on a lock (NOWAIT), so a retry cannot deadlock on them.
"""

import asyncio
import random
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

CODE = "CASH_ACCOUNT_OPERATION_BUSY"


@dataclass(slots=True)
class CashAccountBusyRetry:
  """The waits between attempts, in milliseconds (a little jitter is added so parallel requests do not retry in
  lockstep): four retries, under two seconds in all. Mutable only so tests can run without real waits."""

  delays_ms: Sequence[int]


CASH_ACCOUNT_BUSY_RETRY = CashAccountBusyRetry(delays_ms=(100, 250, 500, 1000))


def is_cash_account_busy(err: Any) -> bool:
  """True for the database's CASH_ACCOUNT_OPERATION_BUSY refusal in any wrapping (a DBAPIError, a
  BookkeepingDatabaseError, an error mapping)."""
  if isinstance(err, dict):
    message = err.get("message")
    return err.get("code") == CODE or (isinstance(message, str) and CODE in message)
  return isinstance(err, Exception) and (getattr(err, "code", None) == CODE or CODE in str(err))


async def wait_before_busy_retry(delay_ms: int) -> None:
  if delay_ms <= 0:
    return
  await asyncio.sleep((delay_ms + int(random.random() * (delay_ms / 2))) / 1000)


async def retry_while_cash_account_busy[T](attempt: Callable[[], Awaitable[T]], is_busy: Callable[[T], bool]) -> T:
  """Run `attempt` and run it again, after each configured wait, for as long as `is_busy` says its outcome was the
  transient refusal. Answers the first outcome that is not, or the last one when the waits run out. Only for an
  attempt that changes nothing when refused (one statement the database rolled back)."""
  outcome = await attempt()
  for delay_ms in CASH_ACCOUNT_BUSY_RETRY.delays_ms:
    if not is_busy(outcome):
      return outcome
    await wait_before_busy_retry(delay_ms)
    outcome = await attempt()
  return outcome
