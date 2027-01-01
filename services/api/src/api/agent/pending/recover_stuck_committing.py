"""The sweep of operations stuck in 'committing' (#843; port of src/lib/pending-operations/recover-stuck-committing.ts).

An approval claims its operation (pending to committing), writes, and then writes 'committed'. A process that dies in between leaves the row
'committing' for good: the expiry only sweeps 'pending'. This drives such a row to a terminal status:

- 'committed' with result_data.recovered when what the operation would have written is observably there (find_posted_evidence).
- 'unknown' otherwise. NEVER back to 'pending': running it again could repeat an effect that left no trace (a sent mail, a verifikat the params
  do not name). A person checks the entities before staging anew.

The claim is an UPDATE, which update_updated_at_column() stamps, so updated_at is when the row was claimed. Every write is conditional on
'committing', so a concurrent finalize, or a second sweep, is never overwritten.

Each row logs one 'pending_op_recovery' line with its `outcome`: 'committed' needs no action (a warning); 'unknown' needs a person (an error,
once: the row is terminal). Two crons call it: supplier_invoices.attest_mail every five minutes, and operations.expire_pending nightly. A row
whose probe or write keeps failing is retried by every run: the first logs it as a warning, the nightly one as an error.
"""

import json
import math
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.observability.redact import iso_string

# Past any request's or actor's time limit, so the sweep never races an executor still running.
STUCK_COMMITTING_THRESHOLD_MINUTES = 15

# What was observed, kept in result_data.recovery.evidence as the basis of a recovered 'committed'.
type PostedEvidence = Literal["transaction_booked", "transaction_linked_to_target_entry", "invoice_payment_recorded"]


class RecoverySummary(TypedDict):
  scanned: int
  committed: int
  unknown: int
  skipped: int
  """Failed probes and writes, and rows another writer resolved first."""


async def _holds(session: AsyncSession, sql: str, **params: Any) -> bool:
  return (await session.execute(text(sql), params)).scalar() is True


async def find_posted_evidence(session: AsyncSession, row: Mapping[str, Any]) -> PostedEvidence | None:
  """What shows that the operation's effects posted; None when nothing does. Raises when a probe fails: the caller then leaves the row for the
  next run.

  Only types whose params name the target and whose posted state is unambiguous have a probe. A create_* does not know the id of the row it
  would have made, and a flag (a period lock, an invoice's status) may have been set by hand while the row sat stuck."""
  params = row["params"] or {}
  transaction_id = params.get("transaction_id")
  match row["operation_type"]:
    case "categorize_transaction":
      if not isinstance(transaction_id, str) or not transaction_id:
        return None
      # Staged to post on a row that was booked already, where booked proves nothing.
      if params.get("allow_duplicate") is True:
        return None
      booked = await _holds(session, "SELECT public.is_transaction_booked(CAST(CAST(:t AS text) AS uuid))", t=transaction_id)
      return "transaction_booked" if booked else None
    case "link_transaction_journal_entry":
      entry_id = params.get("journal_entry_id")
      if not isinstance(transaction_id, str) or not isinstance(entry_id, str):
        return None
      linked = await _holds(
        session,
        """
        WITH pair AS (SELECT CAST(CAST(:t AS text) AS uuid) AS tx, CAST(CAST(:e AS text) AS uuid) AS entry)
        SELECT EXISTS (SELECT 1 FROM transactions t, pair WHERE t.id = pair.tx AND t.company_id = :c AND t.journal_entry_id = pair.entry)
            OR EXISTS (SELECT 1 FROM transaction_voucher_links l, pair
                        WHERE l.company_id = :c AND l.transaction_id = pair.tx AND l.journal_entry_id = pair.entry)
        """,
        t=transaction_id,
        e=entry_id,
        c=row["company_id"],
      )
      return "transaction_linked_to_target_entry" if linked else None
    case "match_transaction_invoice":
      invoice_id = params.get("invoice_id")
      if not isinstance(transaction_id, str) or not isinstance(invoice_id, str):
        return None
      paid = await _holds(
        session,
        """
        SELECT EXISTS (SELECT 1 FROM invoice_payments WHERE company_id = :c AND transaction_id = CAST(CAST(:t AS text) AS uuid)
                          AND invoice_id = CAST(CAST(:i AS text) AS uuid))
        """,
        t=transaction_id,
        i=invoice_id,
        c=row["company_id"],
      )
      return "invoice_payment_recorded" if paid else None
  return None


CLOSED_UNKNOWN_NOTE = """\
Operation was interrupted and no trace of posted side effects was found. \
Closed without re-execution; verify the target entities manually before re-staging."""


def build_recovery_update(row: Mapping[str, Any], evidence: PostedEvidence | None, swept_at: datetime) -> dict[str, Any]:
  recovery: dict[str, Any] = {
    "reason": "stuck_committing",
    "evidence": evidence,
    "stuck_since": row["updated_at"].astimezone(UTC).isoformat(),
    "swept_at": iso_string(swept_at),
  }
  if evidence:
    return {"status": "committed", "resolved_at": swept_at, "result_data": {"recovered": True, "recovery": recovery}}
  recovery["note"] = CLOSED_UNKNOWN_NOTE
  return {"status": "unknown", "resolved_at": swept_at, "result_data": {"outcome_unknown": True, "reason": "stuck_committing", "recovery": recovery}}


async def recover_stuck_committing_operations(
  session: AsyncSession, *, log: Any = None, now: datetime | None = None, failure_level: Literal["warn", "error"] = "error"
) -> RecoverySummary:
  """Drive every row stuck in 'committing' to a terminal status, across companies. One failing row never stops the others. `failure_level` is
  the level of a row skipped because its probe or write failed."""
  log = log or structlog.get_logger("pending-operations/recover-stuck-committing")
  now = now or datetime.now(UTC)

  def skip_failed(error: Exception, context: dict[str, Any]) -> None:
    if failure_level == "warn":
      log.warning("pending_op_recovery", **context, error=str(error))
    else:
      log.error("pending_op_recovery", **context, error=str(error), exc_info=error)

  async with session.begin_nested():
    found = await session.execute(
      text("""
        SELECT id, company_id, operation_type, params, updated_at FROM pending_operations
         WHERE status = 'committing' AND updated_at < :cutoff ORDER BY id
      """),
      {"cutoff": now - timedelta(minutes=STUCK_COMMITTING_THRESHOLD_MINUTES)},
    )
    stuck = [dict(row) for row in found.mappings()]

  summary: RecoverySummary = {"scanned": len(stuck), "committed": 0, "unknown": 0, "skipped": 0}
  for row in stuck:
    context = {
      "pendingOperationId": str(row["id"]),
      "companyId": str(row["company_id"]),
      "operationType": row["operation_type"],
      "stuckSince": row["updated_at"].isoformat(),
      "ageMinutes": math.floor((now - row["updated_at"]).total_seconds() / 60 + 0.5),
    }
    try:
      async with session.begin_nested():
        evidence = await find_posted_evidence(session, row)
    except DBAPIError as error:
      summary["skipped"] += 1
      skip_failed(error, {**context, "outcome": "skipped_probe_error"})
      continue

    update = build_recovery_update(row, evidence, datetime.now(UTC))
    try:
      async with session.begin_nested():
        written = await _resolve(session, row["id"], update)
    except DBAPIError as error:
      summary["skipped"] += 1
      skip_failed(error, {**context, "outcome": "skipped_write_error"})
      continue
    if not written:
      summary["skipped"] += 1
      log.warning("pending_op_recovery", **context, outcome="lost_cas")
      continue

    if update["status"] == "committed":
      summary["committed"] += 1
      log.warning("pending_op_recovery", **context, outcome="committed", evidence=evidence)
    else:
      summary["unknown"] += 1
      log.error("pending_op_recovery", **context, outcome="unknown", evidence=evidence)
  return summary


async def _resolve(session: AsyncSession, operation_id: Any, update: dict[str, Any]) -> bool:
  """Write the terminal status of a row still 'committing'; False when another writer resolved it first."""
  resolved = await session.execute(
    text("""
      UPDATE pending_operations SET status = :status, resolved_at = :resolved_at, result_data = CAST(:result_data AS jsonb)
       WHERE id = :id AND status = 'committing' RETURNING id
    """),
    {**update, "result_data": json.dumps(update["result_data"]), "id": operation_id},
  )
  return resolved.first() is not None
