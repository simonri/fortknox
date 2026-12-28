"""src/lib/invoices/peppol-delivery-sync.ts: outbound delivery status by polling.

Qvalia's webhook API is not available on its production host yet (2026-08-21: `/webhook/configure` answers 404 there
while the sandbox answers 204), and webhooks can be missed even when they exist, so the open deliveries are asked about
on a schedule. Every event still goes through the same append-only, deduplicated lifecycle RPC as a webhook would.

Each write runs in a savepoint: Accounted's writes were separate PostgREST requests, so one refused write never undid
or blocked the next.
"""

import dataclasses
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message, pg_row
from api.common.logger import Logger
from api.common.port_stub import PortStub
from api.invoices.peppol_delivery import describe_error, persist_peppol_evidence, persist_verified_peppol_event
from api.invoices.peppol_transport import PeppolTransport, PeppolTransportError, PeppolVerifiedEvent, is_peppol_transport_error

# Deliveries the provider may still say something new about. A delivered invoice (transport_succeeded) is final for
# our purposes: Qvalia's status carries no business responses, so asking again only spends the shared Peppol budget.
OPEN_STATUSES = ("submitting", "submission_accepted")

# Transport codes that say the Peppol budget is spent: the connector service's own limit, or a bare 429 the connector
# transport codes from the status. Every further ask in the same pass would be refused too.
BUDGET_SPENT_CODES = frozenset({"CONNECTOR_RATE_LIMITED", "HTTP_429"})


def _is_budget_spent(err: BaseException) -> bool:
  return is_peppol_transport_error(err) and isinstance(err, PeppolTransportError) and err.code is not None and err.code in BUDGET_SPENT_CODES


EVIDENCE_STATUSES = frozenset({"transport_succeeded", "recipient_acknowledged", "business_accepted", "business_rejected", "failed"})


@dataclass(slots=True)
class PeppolDeliveryPollResult:
  polled: int = 0
  advanced: int = 0
  unchanged: int = 0
  failed: int = 0
  # Open deliveries left for the next run because the Peppol budget or the run's time ran out.
  deferred: int = 0
  errors: list[dict[str, str]] = field(default_factory=list)


async def list_open_peppol_deliveries(
  session: AsyncSession,
  provider: str,
  *,
  limit: int | None = None,
  horizon_days: int | None = None,
  pivot: str | None = None,
  now: datetime | None = None,
) -> list[dict[str, Any]]:
  """Open deliveries for a provider, at most `limit`, in id order starting after `pivot` and wrapping round to the
  start; default horizon 45 days. Keys: id, company_id, idempotency_key, provider_submission_id, status, status_at,
  submitted_at, evidence_retrieved_at.

  The start rotates because the pass is bounded (the limit, the Peppol budget, the deadline). The order was oldest
  status first, and status_at does not move while the access point has nothing new to say, so the same oldest `limit`
  deliveries were asked about on every run and one sent after them was never asked about at all. Ids are random (uuid
  v4), so from a random pivot every open delivery has the same chance in every run and none is always last, with nothing
  stored between runs: peppol_deliveries changes only through its event RPC, which a last-polled stamp would have to
  join."""
  since = (now or datetime.now(UTC)) - timedelta(days=45 if horizon_days is None else horizon_days)
  bound = 200 if limit is None else limit
  start = str(uuid4()) if pivot is None else pivot

  async def read(side: Literal[">", "<="], count: int) -> list[dict[str, Any]]:
    try:
      rows = await session.execute(
        text(f"""
          SELECT id, company_id, idempotency_key, provider_submission_id, status, status_at, submitted_at, evidence_retrieved_at
          FROM peppol_deliveries
          WHERE provider = :provider AND status = ANY(CAST(:statuses AS text[])) AND terminal_at IS NULL
            AND provider_submission_id IS NOT NULL AND submitted_at >= :since AND id {side} CAST(:pivot AS uuid)
          ORDER BY id ASC
          LIMIT :limit
        """),
        {"provider": provider, "statuses": list(OPEN_STATUSES), "since": since, "pivot": start, "limit": count},
      )
    except DBAPIError as e:
      raise RuntimeError(f"Failed to list open Peppol deliveries: {pg_error_message(e)}") from e
    return [pg_row(row) for row in rows.mappings().all()]

  after = await read(">", bound)
  if len(after) >= bound:
    return after
  return [*after, *(await read("<=", bound - len(after)))]


async def poll_open_peppol_deliveries(
  session: AsyncSession,
  transport: PeppolTransport,
  log: Logger,
  *,
  limit: int | None = None,
  deadline: float | None = None,
  pivot: str | None = None,
) -> PeppolDeliveryPollResult:
  """One polling pass over the open deliveries. A delivery whose status the provider moved forward gets the event
  recorded (and evidence fetched on the states worth keeping); one the provider has nothing new about is left alone.
  The pass stops at the first ask refused for budget, and at `deadline` (epoch seconds, time.time(), checked before
  every delivery): that delivery and the rest are counted as deferred, and the next run starts somewhere else in the list
  (list_open_peppol_deliveries), so no delivery is deferred every time. `pivot` is where in id order the pass starts; a
  random point by default, given by tests."""
  result = PeppolDeliveryPollResult()
  poll_delivery_status = getattr(transport, "poll_delivery_status", None)
  if poll_delivery_status is None:
    return result

  def fail(delivery: dict[str, Any], err: BaseException) -> None:
    result.failed += 1
    result.errors.append({"providerSubmissionId": delivery["provider_submission_id"], "reason": describe_error(err)})
    log.error("peppol status poll failed", err, {"providerSubmissionId": delivery["provider_submission_id"]})

  open_deliveries = await list_open_peppol_deliveries(session, transport.provider, limit=limit, pivot=pivot)
  for index, delivery in enumerate(open_deliveries):
    if deadline is not None and time.time() >= deadline:
      result.deferred = len(open_deliveries) - index
      log.info("peppol status poll stopped at its deadline, the rest waits for the next run", {"deferred": result.deferred})
      break
    try:
      events: list[PeppolVerifiedEvent] = await poll_delivery_status(delivery["provider_submission_id"])
    except Exception as err:
      if _is_budget_spent(err):
        result.deferred = len(open_deliveries) - index
        log.warn(
          "peppol status poll stopped: the Peppol budget is spent, the rest waits for the next run",
          {"providerSubmissionId": delivery["provider_submission_id"], "code": getattr(err, "code", None), "deferred": result.deferred},
        )
        break
      fail(delivery, err)
      continue
    try:
      advanced = False
      for event in events:
        async with session.begin_nested():
          recorded = await persist_verified_peppol_event(
            session, delivery["company_id"], dataclasses.replace(event, idempotency_key=delivery["idempotency_key"])
          )
        if recorded.get("status") != delivery["status"] or recorded.get("status_at") != delivery["status_at"]:
          advanced = True

        if event.normalized_status in EVIDENCE_STATUSES and not delivery["evidence_retrieved_at"]:
          try:
            evidence = await transport.retrieve_evidence(delivery["provider_submission_id"])
            for item in evidence:
              async with session.begin_nested():
                await persist_peppol_evidence(session, delivery["company_id"], delivery["idempotency_key"], item)
          except PortStub:
            raise
          except Exception as err:
            log.warn(
              "peppol evidence retrieval failed during status poll",
              {"providerSubmissionId": delivery["provider_submission_id"], "reason": describe_error(err)},
            )
      if advanced:
        result.advanced += 1
      else:
        result.unchanged += 1
    except PortStub:
      raise
    except Exception as err:
      fail(delivery, err)
  result.polled = result.advanced + result.unchanged + result.failed
  return result
