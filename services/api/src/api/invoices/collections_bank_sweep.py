"""Port of src/lib/collections/bank-sweep.ts: the payment-candidate sweep (never let the provider escalate an invoice that may
already be paid).

On every bank ingest and nightly, inbound bank rows the books have not explained are checked against every invoice the provider
is pursuing, with the same rules as the handover's bank check. A row that may pay a case invoice:

- is recorded once per case (collection_sweep_hits), so a person who says it pays something else is never asked again;
- pauses the case at the provider (an obligation path: it runs whatever the start gates say), with the case id and the bank row
  as the idempotency key, unless the case is already paused or the provider offers no pause in the current step;
- writes a possible_payment row on the case's trail and an Att göra row.

Booking the bank row or saying it pays something else answers it. The case stays paused until a person resumes it or the provider
closes it as paid. A pause call that fails is tried again on every sync run.

Everything a case records is committed before the next case's provider call, on the caller's session: the session is the sweep's own.
"""

import time
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.js_error import js_slice
from api.common.observability.redact import iso_string
from api.invoices.collections_bank_check import CANDIDATE_COLUMNS, classify_bank_candidates, load_allocated_transaction_ids, load_unexplained_inbound_rows
from api.invoices.collections_case import NewCaseEvent, append_case_events, apply_case_snapshot, load_case_by_id
from api.invoices.collections_case_actions import load_ledger_remaining
from api.invoices.collections_errors import COLLECTIONS_CONNECTION_NOT_FOUND, CollectionsError
from api.invoices.collections_readiness import HandoverNotFoundError
from api.invoices.collections_rows import Row, failure_text, insert_once, read_rows, table_of, update_rows
from api.invoices.collections_service_deps import AdapterFor, adapter_for_connection, call_context, land, load_connection_by_id
from api.logging import Logger
from api.models.platform import CollectionCase, CollectionSweepHit
from api.money import round_ore

_default_log = structlog.get_logger("collections/bank-sweep")

SWEEP_PAUSE_MAX_ATTEMPTS = 8
SWEEP_PAUSE_RETRY_AFTER_MS = 2 * 60_000
"""A pause still pending this long after its last write is retried (the first attempt is made at once)."""
# Open hits answered per sync run.
_RESOLVE_BATCH = 500

_HITS = table_of(CollectionSweepHit)
_HIT_COLUMNS = (
  "company_id, id, case_id, transaction_id, amount, transaction_date, reason, status, pause_state, pause_attempts, pause_error, created_at, updated_at"
)


def _wall_clock_ms() -> float:
  return time.time() * 1000


@dataclass(frozen=True, slots=True)
class SweepDeps:
  session: AsyncSession
  now: Callable[[], datetime] | None = None
  adapter_for: AdapterFor | None = None
  log: Logger | None = None
  # Wall-clock milliseconds for the budget.
  clock: Callable[[], float] = _wall_clock_ms
  # Stop starting new cases after this long (default: no budget).
  budget_ms: float | None = None

  def current(self) -> datetime:
    return self.now() if self.now else datetime.now(UTC)

  def logger(self) -> Logger:
    return self.log or _default_log


@dataclass(slots=True)
class _SweepSummary:
  cases: int = 0
  hits: int = 0
  paused: int = 0
  # The case was already paused, or the provider offers no pause in its current step.
  notPaused: int = 0
  failed: int = 0


# ── Pausing a case without a person (the sweep and the reconcile) ────────────────────────────────────────────────

type AutomaticPauseReason = Literal["possible_payment", "outstanding_mismatch"]
type AutomaticPauseOutcome = Literal["paused", "already_paused", "unavailable", "failed"]


@dataclass(frozen=True, slots=True)
class AutomaticPauseResult:
  outcome: AutomaticPauseOutcome
  row: Mapping[str, Any]
  error: str | None = None


async def pause_case_automatically(deps: SweepDeps, row: Mapping[str, Any], *, idempotency_key: str, reason: AutomaticPauseReason) -> AutomaticPauseResult:
  """Pause an open case at the provider because the ledger found a reason to stop the next step, and mark it as paused by the
  ledger (paused_by_sweep, pause_reason). A case already paused, or in a step the provider offers no pause for, is left as it
  is. Commits what the caller recorded before the call and the pause after it: no row lock is held while the provider answers, and a
  pause it made is never lost to a failure later."""
  if not row["is_open"] or row["submission_status"] != "registered" or not row["provider_case_ref"]:
    return AutomaticPauseResult("unavailable", row)
  if row["stage"] == "paused":
    return AutomaticPauseResult("already_paused", row)
  if "pause" not in row["actions"]:
    return AutomaticPauseResult("unavailable", row)
  session = deps.session
  await land(session)
  try:
    connection = await load_connection_by_id(session, row["company_id"], row["connection_id"])
    if connection is None:
      return AutomaticPauseResult("failed", row, COLLECTIONS_CONNECTION_NOT_FOUND)
    snapshot = await adapter_for_connection(deps.adapter_for, connection).case_action(
      call_context(row["company_id"], connection),
      {"idempotencyKey": idempotency_key, "caseRef": row["provider_case_ref"], "action": "pause", "step": None, "message": None, "until": None},
    )
    applied = await apply_case_snapshot(session, row, snapshot, now=deps.current())
    if not applied.row["is_open"]:
      await land(session)
      return AutomaticPauseResult("unavailable", applied.row)
    marks = {"paused_by_sweep": True, "pause_reason": reason}
    await update_rows(session, CollectionCase, marks, table_of(CollectionCase).c.id == row["id"])
    await land(session)
    return AutomaticPauseResult("paused", {**applied.row, **marks})
  except Exception as error:
    await session.rollback()
    code = error.code if isinstance(error, CollectionsError) else js_slice(failure_text(error), 200)
    deps.logger().warning("collection case not paused automatically", caseId=row["id"], reason=reason, code=code)
    return AutomaticPauseResult("failed", row, code)


# ── The sweep ────────────────────────────────────────────────────────────────────────────────────────────────────


async def _load_sweep_cases(session: AsyncSession, company_id: Any | None) -> list[Row]:
  """Open cases the provider holds: the only ones the sweep can pause."""
  return await read_rows(
    session,
    """SELECT * FROM collection_cases
       WHERE is_open AND submission_status = 'registered' AND (CAST(:c AS uuid) IS NULL OR company_id = CAST(:c AS uuid)) ORDER BY id""",
    c=str(company_id) if company_id else None,
  )


async def _load_given_inbound_rows(session: AsyncSession, company_id: Any, transaction_ids: Sequence[str]) -> list[Row]:
  """The given bank rows that are inbound and still unexplained by the books."""
  rows = await read_rows(
    session,
    f"""SELECT {CANDIDATE_COLUMNS} FROM open_bank_rows
        WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND amount > 0 AND invoice_id IS NULL AND supplier_invoice_id IS NULL""",
    c=str(company_id),
    ids=list(transaction_ids),
  )
  allocated = await load_allocated_transaction_ids(session, company_id, [r["id"] for r in rows])
  return [r for r in rows if r["id"] not in allocated]


async def sweep_collection_payments(deps: SweepDeps, *, company_id: Any | None = None, transaction_ids: Sequence[str] | None = None) -> dict[str, int]:
  """Check inbound bank rows against the invoices under collection: the given rows of one company (an ingest), or every
  unexplained row since each invoice's date of every open case (the nightly run). A failing case never stops the rest. Answers
  {cases, hits, paused, notPaused, failed}."""
  summary = _SweepSummary()
  if transaction_ids is not None and not company_id:
    raise ValueError("A sweep of given bank rows names their company")
  if transaction_ids is not None and not transaction_ids:
    return asdict(summary)

  cases = await _load_sweep_cases(deps.session, company_id)
  if not cases:
    return asdict(summary)
  given = await _load_given_inbound_rows(deps.session, company_id, transaction_ids) if transaction_ids is not None else None
  if given is not None and not given:
    return asdict(summary)

  started = deps.clock()
  for row in cases:
    if deps.budget_ms is not None and deps.clock() - started > deps.budget_ms:
      break
    summary.cases += 1
    try:
      await _sweep_case(deps, row, given, summary)
      await land(deps.session)
    except Exception as error:
      await deps.session.rollback()
      summary.failed += 1
      deps.logger().warning("collection case sweep failed", caseId=row["id"], error=failure_text(error))
  return asdict(summary)


async def _sweep_case(deps: SweepDeps, row: Row, given: list[Row] | None, summary: _SweepSummary) -> None:
  session = deps.session
  now = deps.current()
  try:
    ledger = await load_ledger_remaining(session, row["company_id"], row["invoice_id"])
  except HandoverNotFoundError:
    return
  invoice = ledger.invoice
  if given is not None:
    rows = [r for r in given if r["date"] >= invoice["invoice_date"]]
  else:
    rows = await load_unexplained_inbound_rows(session, row["company_id"], invoice_date=invoice["invoice_date"], today=today_iso_stockholm(now))
  if not rows:
    return

  known = await read_rows(session, "SELECT transaction_id FROM collection_sweep_hits WHERE case_id = CAST(:i AS uuid)", i=row["id"])
  # With what the person said at the handover: "this bank row is not a payment of the invoice".
  dismissed_at_handover = (row["bank_check"] or {}).get("dismissed") or []
  answered = {h["transaction_id"] for h in [*known, *dismissed_at_handover]}
  outstanding = row["outstanding_principal"] if row["outstanding_principal"] is not None else row["claim_amount"]
  matched = classify_bank_candidates(
    rows,
    invoice=invoice,
    customer_name=ledger.customer_row["name"] if ledger.customer_row else None,
    # A name match counts up to the larger of the two: what the customer may still pay either of us.
    remaining=round_ore(max(ledger.ledger_remaining, outstanding)),
    dismissed_transaction_ids=answered,
  )
  matched = [c for c in matched if not c["dismissed"]]
  allocated = await load_allocated_transaction_ids(session, row["company_id"], [c["transactionId"] for c in matched]) if given is None else frozenset[str]()
  fresh = [c for c in matched if c["transactionId"] not in allocated]
  # The conflict target drops a hit another sweep recorded first: act only on the ones this one recorded.
  recorded = [c["transactionId"] for c in fresh if await _record_hit(session, row, c)]
  if not recorded:
    return
  hits = await read_rows(
    session,
    f"""SELECT {_HIT_COLUMNS} FROM collection_sweep_hits
        WHERE case_id = CAST(:i AS uuid) AND status = 'open' AND pause_state = 'pending' AND pause_attempts = 0
          AND transaction_id = ANY(CAST(:ids AS uuid[]))""",
    i=row["id"],
    ids=recorded,
  )
  summary.hits += len(hits)
  deps.logger().info("possible payment of an invoice under collection", caseId=row["id"], hits=len(hits))
  outcome = await _pause_for_hits(deps, row, hits, now)
  if outcome == "paused":
    summary.paused += 1
  elif outcome == "failed":
    summary.failed += 1
  else:
    summary.notPaused += 1


async def _record_hit(session: AsyncSession, row: Row, candidate: Mapping[str, Any]) -> bool:
  return await insert_once(
    session,
    CollectionSweepHit,
    {
      "company_id": row["company_id"],
      "case_id": row["id"],
      "transaction_id": candidate["transactionId"],
      "reason": candidate["reason"],
      "amount": round_ore(candidate["amount"]),
      "transaction_date": candidate["date"],
      "status": "open",
      "pause_state": "pending",
      "pause_attempts": 0,
    },
    ["case_id", "transaction_id"],
  )


async def _pause_case_for(deps: SweepDeps, row: Row, hits: Sequence[Row]) -> AutomaticPauseResult:
  """One call for all of a case's hits."""
  first = min(h["transaction_id"] for h in hits)
  return await pause_case_automatically(deps, row, idempotency_key=f"{row['id']}:sweep:{first}", reason="possible_payment")


async def _record_pause(session: AsyncSession, hit: Row, result: AutomaticPauseResult, attempts: int, now: datetime) -> None:
  await update_rows(
    session,
    CollectionSweepHit,
    {
      "pause_state": result.outcome,
      "pause_attempts": attempts,
      "pause_error": js_slice(result.error or "unknown_error", 200) if result.outcome == "failed" else None,
      "paused_at": iso_string(now) if result.outcome == "paused" else None,
    },
    _HITS.c.id == hit["id"],
  )


async def _pause_for_hits(deps: SweepDeps, row: Row, hits: Sequence[Row], now: datetime) -> AutomaticPauseOutcome:
  """Pause the case for its new hits and record what happened on each."""
  result = await _pause_case_for(deps, row, hits)
  for hit in hits:
    await _record_pause(deps.session, hit, result, 1, now)
  await _record_hit_events(
    deps,
    result.row,
    [
      {
        "kind": "possible_payment",
        "label": result.outcome,
        "occurredAt": iso_string(now),
        "direction": "internal",
        "amount": round_ore(hit["amount"]),
        "providerEventRef": f"sweep:{hit['id']}",
        "raw": {"transaction_id": hit["transaction_id"], "transaction_date": hit["transaction_date"], "reason": hit["reason"]},
      }
      for hit in hits
    ],
  )
  return result.outcome


async def _record_hit_events(deps: SweepDeps, row: Mapping[str, Any], events: Sequence[NewCaseEvent]) -> None:
  try:
    async with deps.session.begin_nested():
      await append_case_events(deps.session, row, events)
  except Exception as error:
    # The hit and the pause are recorded; the trail row is repeated by nothing, so log it.
    deps.logger().warning("collection sweep event not recorded", caseId=row["id"], error=failure_text(error))


# ── Every sync run: retry failed pauses, answer hits whose bank row was booked ───────────────────────────────────


async def sweep_upkeep(deps: SweepDeps, *, company_id: Any | None = None) -> dict[str, int]:
  """Upkeep of the open hits, every sync run: a pause that failed (or never finished) is tried again with the same key, and a hit
  whose bank row the books now explain, or whose case closed, is answered. Answers {retried, paused, resolved}."""
  summary = {"retried": 0, "paused": 0, "resolved": 0}
  session = deps.session
  now = deps.current()
  open_hits = await read_rows(
    session,
    f"""SELECT {_HIT_COLUMNS} FROM collection_sweep_hits
        WHERE status = 'open' AND (CAST(:c AS uuid) IS NULL OR company_id = CAST(:c AS uuid)) ORDER BY created_at LIMIT :n""",
    c=str(company_id) if company_id else None,
    n=_RESOLVE_BATCH,
  )
  if not open_hits:
    return summary

  # Hits whose bank row is booked, ignored, private or gone.
  by_company: defaultdict[str, list[str]] = defaultdict(list)
  for hit in open_hits:
    by_company[hit["company_id"]].append(hit["transaction_id"])
  still_open: set[str] = set()
  for company, ids in by_company.items():
    still_open.update(r["id"] for r in await _load_given_inbound_rows(session, company, ids))
  booked = [h["id"] for h in open_hits if h["transaction_id"] not in still_open]
  if booked:
    resolved = {"status": "booked", "resolved_at": iso_string(now)}
    await update_rows(session, CollectionSweepHit, resolved, _HITS.c.id.in_(booked), _HITS.c.status == "open")
    await land(session)
    summary["resolved"] += len(booked)

  # Pauses to try again, one call per case: a call that failed or never finished, and a case whose step offered no pause (it may
  # offer one now). A case that was already paused is the person's own pause: left alone.
  retry_before = now.timestamp() * 1000 - SWEEP_PAUSE_RETRY_AFTER_MS
  by_case: defaultdict[str, list[Row]] = defaultdict(list)
  for h in open_hits:
    retriable = (h["pause_state"] in ("failed", "pending") and h["pause_attempts"] < SWEEP_PAUSE_MAX_ATTEMPTS) or h["pause_state"] == "unavailable"
    if h["transaction_id"] in still_open and retriable and datetime.fromisoformat(h["updated_at"]).timestamp() * 1000 <= retry_before:
      by_case[h["case_id"]].append(h)
  for case_id, hits in by_case.items():
    row = await load_case_by_id(session, hits[0]["company_id"], case_id)
    if row is None or not row["is_open"]:
      continue
    result = await _pause_case_for(deps, row, hits)
    # Still no pause in this step: nothing was called, nothing changes.
    if result.outcome == "unavailable" and all(h["pause_state"] == "unavailable" for h in hits):
      continue
    summary["retried"] += 1
    called = result.outcome in ("paused", "failed")
    for hit in hits:
      await _record_pause(session, hit, result, hit["pause_attempts"] + called, now)
    if result.outcome == "paused":
      summary["paused"] += 1
      await _record_hit_events(
        deps,
        result.row,
        [
          {
            "kind": "possible_payment",
            "label": "paused",
            "occurredAt": iso_string(now),
            "direction": "internal",
            "amount": round_ore(hit["amount"]),
            "providerEventRef": f"sweep:{hit['id']}:paused",
          }
          for hit in hits
        ],
      )
    await land(session)

  # Hits on cases the provider closed meanwhile.
  case_ids = list({h["case_id"] for h in open_hits if h["transaction_id"] in still_open})
  closed = await read_rows(session, "SELECT id FROM collection_cases WHERE id = ANY(CAST(:ids AS uuid[])) AND NOT is_open", ids=case_ids)
  if closed:
    answered = await update_rows(
      session,
      CollectionSweepHit,
      {"status": "closed", "resolved_at": iso_string(now)},
      _HITS.c.case_id.in_([c["id"] for c in closed]),
      _HITS.c.status == "open",
    )
    summary["resolved"] += len(answered)
  return summary


# ── What a person sees and does (the case card) ──────────────────────────────────────────────────────────────────


async def load_possible_payments(session: AsyncSession, company_id: Any, case_id: str) -> list[dict[str, Any]]:
  """The open hits of a case whose bank row is still unexplained, oldest first: [{id, transactionId, date, amount, reason,
  pauseState}]. A row booked since the last upkeep is answered already: not asked about."""
  hits = await read_rows(
    session,
    """SELECT id, transaction_id, amount, transaction_date, reason, pause_state FROM collection_sweep_hits
       WHERE company_id = CAST(:c AS uuid) AND case_id = CAST(:i AS uuid) AND status = 'open' ORDER BY transaction_date LIMIT 50""",
    c=str(company_id),
    i=case_id,
  )
  rows = await read_rows(
    session,
    """SELECT id FROM open_bank_rows
       WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND invoice_id IS NULL AND supplier_invoice_id IS NULL""",
    c=str(company_id),
    ids=[h["transaction_id"] for h in hits],
  )
  unexplained = {r["id"] for r in rows}
  return [
    {
      "id": h["id"],
      "transactionId": h["transaction_id"],
      "date": h["transaction_date"],
      "amount": round_ore(h["amount"]),
      "reason": h["reason"],
      "pauseState": h["pause_state"],
    }
    for h in hits
    if h["transaction_id"] in unexplained
  ]


async def dismiss_possible_payment(
  session: AsyncSession, *, company_id: Any, invoice_id: str, hit_id: str, user_id: Any, now: datetime | None = None
) -> dict[str, Any]:
  """A person's answer to a possible payment: the bank row pays something else. The hit leaves Att göra; the case stays paused
  until the person resumes it. Obligation work: it runs whatever the start gates say. `{ok: True}`, or `{ok: False, code}` with
  code COLLECTION_POSSIBLE_PAYMENT_NOT_FOUND or COLLECTION_POSSIBLE_PAYMENT_NOT_ACTIONABLE."""
  now = now or datetime.now(UTC)
  found = await read_rows(
    session,
    f"SELECT {_HIT_COLUMNS} FROM collection_sweep_hits WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)",
    c=str(company_id),
    i=hit_id,
  )
  row = await load_case_by_id(session, company_id, found[0]["case_id"]) if found else None
  if row is None or row["invoice_id"] != invoice_id:
    return {"ok": False, "code": "COLLECTION_POSSIBLE_PAYMENT_NOT_FOUND"}
  hit = found[0]
  updated = await update_rows(
    session,
    CollectionSweepHit,
    {"status": "dismissed", "resolved_at": iso_string(now), "resolved_by": str(user_id)},
    _HITS.c.id == hit["id"],
    _HITS.c.status == "open",
  )
  if len(updated) != 1:
    return {"ok": False, "code": "COLLECTION_POSSIBLE_PAYMENT_NOT_ACTIONABLE"}
  await _record_hit_events(
    SweepDeps(session),
    row,
    [
      {
        "kind": "possible_payment",
        "label": "dismissed",
        "occurredAt": iso_string(now),
        "direction": "internal",
        "amount": round_ore(hit["amount"]),
        "actorUserId": str(user_id),
        "providerEventRef": f"sweep:{hit['id']}:dismissed",
      }
    ],
  )
  return {"ok": True}
