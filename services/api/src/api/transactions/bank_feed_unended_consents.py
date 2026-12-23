"""The daily retry of consents nobody ended (port of src/lib/bank-feed/unended-consents.ts, #97).

When a connection is removed and the bank does not end its consent, the consent stays named on the removed row
(consent_attempt.unended_consent_id), and the company's next connect attempt ends it first. A company that never comes back
would keep it live until it expires, and Connect counts it as the company's one bank connection. Once a day this asks again
for every such row, through the same bank_feed_service.end_unended_consent the connect path uses:

- ended now, or already gone (ended earlier under the revocation claim, or over or unknown at the bank): the id is cleared
  from the row;
- refused or unanswered: the id stays and the refusal is on the revocation claim (bank_session_revocations, outcome 'failed');
  the next run asks again;
- busy (another call holds the claim, or a live row holds the consent): the id stays for the next run.

Unattended: the party is the one an unattended read sends. At most UNENDED_PER_RUN rows a run, UNENDED_CONCURRENCY at a time,
none started past UNENDED_TIME_BUDGET_MS. When more rows are held than one run takes, the run starts at a window that moves
every day, so rows the bank keeps refusing never starve the others. One row that throws is counted and logged, never the
run's failure.
"""

import math
import time
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text

from api.bookkeeping.rows import pg_row
from api.common.concurrency import map_with_concurrency
from api.transactions import bank_feed_connect, bank_feed_service
from api.transactions.bank_aggregator import OPEN_PAYMENTS_AGGREGATOR
from api.transactions.bank_feed_cron import SessionFactory
from api.transactions.operation_context import OperationContext

UNENDED_PER_RUN = 50
"""Rows asked in one run; the rest wait for a later day's window."""
UNENDED_CONCURRENCY = 4
UNENDED_TIME_BUDGET_MS = 230_000
"""No row is started past this; what is left is asked in a later run."""
UNENDED_MAX_READ = 5_000
"""The most held rows one run reads: far above any real backlog, a bound on a runaway one."""
_DAY_MS = 24 * 60 * 60 * 1000
_COUNTER = {"ended": "ended", "already_ended": "alreadyEnded", "busy": "busy", "failed": "kept"}


def unended_batch[T](held: Sequence[T], now: float, per_run: int = UNENDED_PER_RUN) -> list[T]:
  """unendedBatch: this run's rows, `per_run` of them, from a window that moves one batch a day."""
  if len(held) <= per_run:
    return list(held)
  start = (math.floor(now / _DAY_MS) * per_run) % len(held)
  return [*held[start:], *held[:start]][:per_run]


async def run_unended_consent_cron(sessions: SessionFactory, log: Any, *, now: float | None = None) -> dict[str, Any]:
  """runUnendedConsentCron: `{skipped: True, reason: 'no_connector'}` without a connector key, else `{skipped: False, held,
  attempted, ended, alreadyEnded, kept, busy, errored, deferred}`. Every row has a session of its own."""
  connect = bank_feed_connect.get_bank_feed_connect()
  if connect is None:
    return {"skipped": True, "reason": "no_connector"}

  async with sessions() as session:
    rows = await session.execute(
      text("""
        SELECT id, company_id, user_id, bic, affiliated_aspsp_id, psu_type, consent_attempt FROM bank_connections
        WHERE aggregator = :aggregator AND status = 'revoked' AND consent_attempt->>'unended_consent_id' IS NOT NULL
        ORDER BY id LIMIT :most
      """),
      {"aggregator": OPEN_PAYMENTS_AGGREGATOR, "most": UNENDED_MAX_READ},
    )
    held = [pg_row(row) for row in rows.mappings()]
  batch = unended_batch(held, time.time() * 1000 if now is None else now)
  result: dict[str, Any] = {
    "skipped": False,
    "held": len(held),
    "attempted": 0,
    "ended": 0,
    "alreadyEnded": 0,
    "kept": 0,
    "busy": 0,
    "errored": 0,
    "deferred": len(held) - len(batch),
  }
  started_run = time.time() * 1000

  async def end(row: dict[str, Any], _index: int) -> None:
    if time.time() * 1000 - started_run > UNENDED_TIME_BUDGET_MS:
      result["deferred"] += 1
      return
    result["attempted"] += 1
    try:
      async with sessions() as session:
        ctx = OperationContext(session=session, company_id=UUID(row["company_id"]), user_id=UUID(row["user_id"]), log=log)
        outcome = await bank_feed_service.end_unended_consent(ctx, connect, row)
        await session.commit()
    except Exception as error:
      result["errored"] += 1
      log.error("unended bank consent retry threw", connectionId=row["id"], message=str(error))  # noqa: TRY400 - as the TS log.error
      return
    if outcome is not None:
      result[_COUNTER[outcome]] += 1

  await map_with_concurrency(batch, UNENDED_CONCURRENCY, end)
  return result
