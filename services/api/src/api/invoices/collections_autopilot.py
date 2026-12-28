"""Port of src/lib/collections/autopilot.ts, the daily collections batch: once a day, per company with an active connection and the
ladder set to 'staged', gather the overdue invoices that could be handed over, the delivered invoices whose reminders could start,
and the cases waiting for approval of their next step, into ONE staged pending operation for an administrator to review in Att
göra.

This module only reads and stages. It never calls the provider's case operations: the items are sent by the commit, after a
person approved them in the web UI, and every item is checked again there. There is no fully automatic mode and every collection
notice needs its approval.

Selection, per item kind:
  open          an owed invoice due on or before today minus the ladder's days, eligible, delivered (imports are never batched),
                no customer answer to our reminders, the customer not marked "Skicka aldrig till inkasso", and a bank check that
                passed.
  start         the same rules for an invoice the provider only delivered (a watching case in stage invoice_sent).
  approve_step  an open case waiting for approval of a reminder or a collection notice, still owed per the books, no payment the
                provider has not heard of, and a bank check that passed.
Everything else past the ladder's days is listed as excluded, with one reason, so the person sees why it is not there.
"""

import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import daily_batch_staging
from api.agent import service as agent_service
from api.bookkeeping.rows import pg_error_code
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.db import DBContext, set_session_context
from api.common.js_json import to_js_value
from api.common.observability.redact import iso_string
from api.common.observability.trace_column import trace_id_column
from api.common.observability.trace_context import get_trace_id
from api.invoices.collections_availability import load_collections_gate_facts
from api.invoices.collections_bank_check import run_bank_check
from api.invoices.collections_batch import COLLECTIONS_BATCH_TYPE, BatchExcluded, BatchExcludedReason, BatchItem, BatchItemKind
from api.invoices.collections_candidates import scan_collection_candidates
from api.invoices.collections_case_actions import escalation_refusal, load_escalation_check
from api.invoices.collections_catalogue import get_collections_provider
from api.invoices.collections_flags import CollectionsEnv, CollectionsGateFacts, collections_gate, read_collections_env
from api.invoices.collections_readiness import HandoverNotFoundError
from api.invoices.collections_rows import Row, failure_text, insert_row, read_rows
from api.invoices.collections_start_step import resolve_start_step, start_steps_for
from api.logging import Logger
from api.models.agent import PendingOperation
from api.money import round_ore
from api.worker import AsyncSessionMaker

_log: Logger = structlog.get_logger("collections/autopilot")

_DECISION_KINDS = ["approve_reminder", "approve_collection_notice"]
_DEFAULT_START_STEPS = ["reminder", "collection"]


class GatheredBatch(TypedDict):
  batchDate: str
  # Invoices due on or before this date are considered.
  dueOnOrBefore: str
  items: list[BatchItem]
  excluded: list[BatchExcluded]


def ladder_due_cutoff(today: str, days_after_due: int) -> str:
  """The latest due date the ladder considers today: today minus the days after due."""
  return add_days_iso(today, -days_after_due)


def scan_decision(*, eligibility: Mapping[str, Any], open_case: Mapping[str, Any] | None, imported: bool, customer_excluded: bool) -> dict[str, Any]:
  """What the batch does with one scanned invoice before its bank check: {kind: 'check_bank', itemKind}, {kind: 'excluded',
  itemKind, reason, block}, or {kind: 'ignore'} for a case already at the provider past delivery."""
  watching = open_case is not None and open_case["stage"] == "invoice_sent" and open_case["submission_status"] == "registered"
  if open_case is not None and not watching:
    return {"kind": "ignore"}
  item_kind: BatchItemKind = "start" if watching else "open"

  def excluded(reason: BatchExcludedReason, block: str | None = None) -> dict[str, Any]:
    return {"kind": "excluded", "itemKind": item_kind, "reason": reason, "block": block}

  if imported or eligibility["deliveryAttestation"] == "imported":
    return excluded("imported")
  if customer_excluded:
    return excluded("customer_excluded")
  blocks = [b["code"] for b in eligibility["blocks"] if not (watching and b["code"] == "elig_open_case")]
  if "elig_below_minimum" in blocks:
    return excluded("below_minimum")
  if blocks:
    return excluded("ineligible", blocks[0])
  if eligibility["deliveryAttestation"] == "not_delivered":
    return excluded("not_delivered")
  if eligibility["responseAttestation"] is not None:
    return excluded("response")
  return {"kind": "check_bank", "itemKind": item_kind}


def bank_exclusion(outcome: str) -> BatchExcludedReason | None:
  """The excluded reason for a bank check that did not pass; None when it passed."""
  if outcome == "pass":
    return None
  return "candidates" if outcome == "candidates" else "bank_stale"


def decision_exclusion(
  *, ledger_remaining: Decimal, provider_outstanding: Decimal | None, bank_check: Mapping[str, Any]
) -> tuple[BatchExcludedReason, str | None] | None:
  """The excluded reason (and block) for an approve_step escalation the books or the bank refuse; None when it may go ahead."""
  refused = escalation_refusal(
    ledger_remaining=ledger_remaining, provider_outstanding=provider_outstanding, bank_check=bank_check, bank_attested=False, channel="agent"
  )
  if refused is None:
    return None
  match refused["code"]:
    case "COLLECTION_BANK_CANDIDATES":
      return "candidates", None
    case "COLLECTION_BANK_STALE" | "COLLECTION_ATTESTATION_REQUIRED":
      return "bank_stale", None
    case "COLLECTION_PAYMENT_NOT_REPORTED":
      return "ineligible", "payment_not_reported"
    case _:
      return "ineligible", "elig_paid"


async def _load_decision_cases(session: AsyncSession, company_id: Any) -> list[tuple[Row, Row]]:
  """Every open case waiting for approval of a reminder or a collection notice, with {invoice_number, due_date, customer_name,
  collections_excluded} of its invoice."""
  cases = await read_rows(
    session,
    """SELECT * FROM collection_cases WHERE company_id = CAST(:c AS uuid) AND is_open AND stage = 'awaiting_decision'
         AND submission_status = 'registered' AND decision_kind = ANY(CAST(:kinds AS text[])) ORDER BY created_at, id""",
    c=str(company_id),
    kinds=_DECISION_KINDS,
  )
  invoices = await read_rows(
    session,
    """SELECT i.id, i.invoice_number, i.due_date, cu.name AS customer_name, cu.collections_excluded
       FROM invoices i LEFT JOIN customers cu ON cu.id = i.customer_id AND cu.company_id = i.company_id
       WHERE i.company_id = CAST(:c AS uuid) AND i.id = ANY(CAST(:ids AS uuid[]))""",
    c=str(company_id),
    ids=[c["invoice_id"] for c in cases],
  )
  by_id = {i["id"]: i for i in invoices}
  missing: Row = {"invoice_number": None, "due_date": None, "customer_name": None, "collections_excluded": None}
  return [(case, by_id.get(case["invoice_id"], missing)) for case in cases]


async def gather_daily_batch(
  session: AsyncSession, company_id: Any, *, connection: Mapping[str, Any], features: Mapping[str, Any] | None, now: datetime
) -> GatheredBatch:
  """Gather today's batch for one company: reads only (the books, the bank, the case rows). The bank check runs per invoice, as at
  a handover."""
  today = today_iso_stockholm(now)
  due_on_or_before = ladder_due_cutoff(today, connection["ladder_days_after_due"])
  items: list[BatchItem] = []
  not_scanned: list[BatchExcluded] = []
  not_checked: list[BatchExcluded] = []

  for row in await scan_collection_candidates(session, company_id, connection=connection, features=features, now=now, due_on_or_before=due_on_or_before):
    eligibility, open_case, candidate = row["eligibility"], row["openCase"], row["candidate"]
    decision = scan_decision(eligibility=eligibility, open_case=open_case, imported=row["imported"], customer_excluded=row["customerExcluded"])
    if decision["kind"] == "ignore":
      continue
    base: Any = {
      "kind": decision["itemKind"],
      "invoice_id": row["invoice"]["id"],
      "invoice_number": candidate["invoice_number"],
      "customer_name": candidate["customer_name"],
      "due_date": candidate["due_date"],
    }
    if decision["kind"] == "excluded":
      not_scanned.append({**base, "reason": decision["reason"], "block": decision["block"]})
      continue
    remaining, fee_agreed = eligibility["claim"]["remaining"], eligibility["reminderFeeAgreed"]
    checked = await run_bank_check(
      session,
      company_id,
      invoice=row["invoice"],
      customer_name=candidate["customer_name"],
      remaining=remaining,
      dismissed_transaction_ids=(),
      today=today,
      now=now,
    )
    if reason := bank_exclusion(checked["outcome"]):
      not_checked.append({**base, "reason": reason, "block": None})
      continue
    offered: Any = features["startSteps"] if features else _DEFAULT_START_STEPS
    items.append(
      {
        **base,
        "case_id": open_case["id"] if decision["itemKind"] == "start" and open_case else None,
        "remaining_amount": round_ore(remaining),
        "start_step": resolve_start_step(connection["default_start_step"], start_steps_for(offered, fee_agreed)) or connection["default_start_step"],
        "decision_kind": None,
        "reminder_fee_agreed": fee_agreed,
        "bank_check": "pass",
      }
    )

  excluded = [*not_scanned, *not_checked]
  for case, invoice in await _load_decision_cases(session, company_id):
    # The provider no longer offers the approval (it moved on): nothing to propose.
    if "approve_step" not in case["actions"]:
      continue
    base = {
      "kind": "approve_step",
      "invoice_id": case["invoice_id"],
      "invoice_number": invoice["invoice_number"],
      "customer_name": invoice["customer_name"],
      "due_date": invoice["due_date"],
    }
    if invoice["collections_excluded"] is True:
      excluded.append({**base, "reason": "customer_excluded", "block": None})
      continue
    try:
      check = await load_escalation_check(session, company_id, case, dismissed_transaction_ids=(), now=now)
    except HandoverNotFoundError:
      continue
    exclusion = decision_exclusion(ledger_remaining=check.ledger_remaining, provider_outstanding=check.provider_outstanding, bank_check=check.bank_check)
    if exclusion:
      excluded.append({**base, "reason": exclusion[0], "block": exclusion[1]})
      continue
    items.append(
      {
        **base,
        "case_id": case["id"],
        "remaining_amount": round_ore(check.ledger_remaining),
        "start_step": None,
        "decision_kind": case["decision_kind"],
        "reminder_fee_agreed": None,
        "bank_check": "pass",
      }
    )

  return {"batchDate": today, "dueOnOrBefore": due_on_or_before, "items": items, "excluded": excluded}


# ── Staging ──────────────────────────────────────────────────────────────────────────────────────────────────────


async def resolve_batch_owner(session: AsyncSession, company_id: Any, ladder_enabled_by: str | None) -> str | None:
  """Who the batch is staged under: the person who turned the ladder on while still a member, else the company's owner. Approval is
  a separate question (an administrator)."""
  return await daily_batch_staging.resolve_daily_batch_owner(session, company_id, ladder_enabled_by)


async def expire_stale_batches(session: AsyncSession, company_id: Any | None, now: datetime) -> int:
  """Reject a pending batch once it has waited 72 hours (less the run slack): the company's own, or every company's (None, the
  cron's sweep, which also reaches a company whose gates or connection no longer let the batch be approved)."""
  return await daily_batch_staging.expire_stale_daily_batches(session, COLLECTIONS_BATCH_TYPE, company_id, now)


def batch_title(batch_date: str, count: int) -> str:
  """Swedish, as every staged operation's title (the /pending list is in Swedish)."""
  return f"Inkassoomgång {batch_date}: {count} {'faktura' if count == 1 else 'fakturor'} att granska"


async def _recent_batches(session: AsyncSession, now: datetime, company_id: Any | None = None) -> list[Row]:
  return await read_rows(
    session,
    """SELECT company_id, status, params->'batch_date' AS batch_date FROM pending_operations
       WHERE operation_type = :t AND created_at >= :since AND (CAST(:c AS uuid) IS NULL OR company_id = CAST(:c AS uuid))""",
    t=COLLECTIONS_BATCH_TYPE,
    since=now - timedelta(days=2),
    c=str(company_id) if company_id else None,
  )


async def stage_daily_batch(
  session: AsyncSession, company_id: Any, *, connection: Mapping[str, Any], features: Mapping[str, Any] | None, now: datetime
) -> dict[str, Any]:
  """Stage today's batch for one company, unless one is pending or today's was already staged (the unique indexes on
  pending_operations hold the same rule against two racing runs). An empty batch stages nothing. Answers {status: 'staged' |
  'empty' | 'pending_exists' | 'already_staged' | 'no_owner', expired, operationId?, items?, excluded?}."""
  expired = await expire_stale_batches(session, company_id, now)
  batch_date = today_iso_stockholm(now)

  waiting = await read_rows(
    session,
    """SELECT id FROM pending_operations WHERE company_id = CAST(:c AS uuid) AND operation_type = :t AND status IN ('pending', 'committing') LIMIT 1""",
    c=str(company_id),
    t=COLLECTIONS_BATCH_TYPE,
  )
  if waiting:
    return {"status": "pending_exists", "operationId": waiting[0]["id"], "expired": expired}
  # Today's batch, whatever became of it (approved, rejected, failed): one per day.
  if any(r["batch_date"] == batch_date for r in await _recent_batches(session, now, company_id)):
    return {"status": "already_staged", "expired": expired}

  gathered = await gather_daily_batch(session, company_id, connection=connection, features=features, now=now)
  items, excluded = gathered["items"], gathered["excluded"]
  if not items:
    return {"status": "empty", "excluded": len(excluded), "expired": expired}
  owner = await resolve_batch_owner(session, company_id, connection["ladder_enabled_by"])
  if not owner:
    return {"status": "no_owner", "expired": expired}

  counts = {"open": 0, "start": 0, "approve_step": 0}
  for item in items:
    counts[item["kind"]] += 1
  operation = {
    "company_id": str(company_id),
    "user_id": owner,
    "operation_type": COLLECTIONS_BATCH_TYPE,
    "status": "pending",
    "title": batch_title(gathered["batchDate"], len(items)),
    "params": to_js_value({"batch_date": gathered["batchDate"], "connection_id": connection["id"], "items": items, "excluded": excluded}),
    "preview_data": to_js_value(
      {
        "batch_date": gathered["batchDate"],
        "due_on_or_before": gathered["dueOnOrBefore"],
        "item_count": len(items),
        "excluded_count": len(excluded),
        "counts": counts,
        "remaining_total": round_ore(sum((item["remaining_amount"] for item in items), Decimal(0))),
        "provider": connection["display_name"],
      }
    ),
    "actor_type": "cron",
    "actor_label": "Daglig inkassoomgång",
    "risk_level": agent_service.get_risk_level(COLLECTIONS_BATCH_TYPE),
    "agent_metadata": {"source": "collections_ladder"},
    **trace_id_column(get_trace_id()),
    "created_at": iso_string(now),
  }
  try:
    async with session.begin_nested():
      staged = await insert_row(session, PendingOperation, operation)
  except DBAPIError as error:
    # Another run staged it first (one pending batch per company, one per day).
    if pg_error_code(error) == "23505":
      return {"status": "already_staged", "expired": expired}
    raise
  return {"status": "staged", "operationId": staged["id"], "items": len(items), "excluded": len(excluded), "expired": expired}


# ── The cron ─────────────────────────────────────────────────────────────────────────────────────────────────────

LADDER_RUN_BUDGET_MS = 240_000
"""No company is started later than this into the run, counted from its start (the job's limit is 300 s): a minute is left for the
company started last, whose gathering is one bank check per overdue invoice."""

_OUTCOME_KEYS: dict[str, Literal["staged", "empty", "pendingExists", "alreadyStaged", "noOwner"]] = {
  "staged": "staged",
  "empty": "empty",
  "pending_exists": "pendingExists",
  "already_staged": "alreadyStaged",
  "no_owner": "noOwner",
}


def _wall_clock_ms() -> float:
  return time.time() * 1000


async def _provider_features(connection: Mapping[str, Any]) -> Mapping[str, Any] | None:
  provider = await get_collections_provider(connection["route"])
  return provider["features"] if provider else None


async def _companies_done_today(session: AsyncSession, now: datetime, log: Logger) -> set[str]:
  """Companies that need nothing more from today's run: today's batch is staged (whatever became of it) or one is still waiting.
  Only used to order the run, so a failed read answers nobody and the run goes on in plain order."""
  batch_date = today_iso_stockholm(now)
  try:
    async with session.begin_nested():
      rows = await _recent_batches(session, now)
  except DBAPIError as error:
    log.warning("collections batch order lookup failed; companies run in plain order", error=failure_text(error))
    return set()
  return {r["company_id"] for r in rows if r["batch_date"] == batch_date or r["status"] in ("pending", "committing")}


async def run_ladder_cron(
  *,
  log: Logger = _log,
  deadline_ms: float | None = None,
  env: CollectionsEnv | None = None,
  now: Callable[[], datetime] | None = None,
  load_facts: Callable[[AsyncSession, Any], Awaitable[CollectionsGateFacts]] = load_collections_gate_facts,
  provider_features: Callable[[Mapping[str, Any]], Awaitable[Mapping[str, Any] | None]] = _provider_features,
  clock: Callable[[], float] = _wall_clock_ms,
) -> dict[str, Any]:
  """Stage the day's batch for every company whose connection is active with the ladder set to 'staged' and whose start gates say
  yes (kill switch, pilot list, COLLECTIONS_LADDER_ENABLED, the paid capability or a sandbox on the fake provider). Off entirely
  while COLLECTIONS_ENABLED or COLLECTIONS_LADDER_ENABLED is unset: no query runs. Opens its own sessions, one per company.

  The companies still without today's batch go first, in a fixed order, so a rerun the same day does not spend its time on the
  ones already staged; the run stops at the deadline (epoch ms) and says how many it did not reach. Answers {enabled, companies
  (the run got to), notReached, staged, empty, pendingExists, alreadyStaged, noOwner, expired, gated, failed}."""
  env = env if env is not None else read_collections_env()
  deadline_ms = deadline_ms if deadline_ms is not None else clock() + LADDER_RUN_BUDGET_MS
  current = now or (lambda: datetime.now(UTC))
  counts = dict.fromkeys(("companies", "notReached", "staged", "empty", "pendingExists", "alreadyStaged", "noOwner", "expired", "gated", "failed"), 0)
  if not (env["enabled"] and env["ladderEnabled"]):
    return {"enabled": False, **counts}

  async with AsyncSessionMaker() as session:
    # Every company's batch left waiting 72 hours, also where the gates, the connection or the ladder setting no longer let it be
    # approved.
    counts["expired"] += await expire_stale_batches(session, None, current())
    connections = await read_rows(session, "SELECT * FROM collection_connections WHERE state = 'active' AND ladder_mode = 'staged'")
    done = await _companies_done_today(session, current(), log)
  connections.sort(key=lambda c: (c["company_id"] in done, c["company_id"]))

  for index, connection in enumerate(connections):
    if clock() >= deadline_ms:
      counts["notReached"] = len(connections) - index
      # Their batch is not staged today unless the run is started again.
      log.error("collections ladder ran out of time before every company was reached", notReached=counts["notReached"], reached=index)
      break
    counts["companies"] += 1
    company_id = UUID(connection["company_id"])
    try:
      async with AsyncSessionMaker() as session:
        await set_session_context(session, DBContext(company_id=company_id, actor_type="cron"))
        if not collections_gate("daily_batch", await load_facts(session, company_id), env)["allowed"]:
          counts["gated"] += 1
          continue
        outcome = await stage_daily_batch(session, company_id, connection=connection, features=await provider_features(connection), now=current())
      counts["expired"] += outcome["expired"]
      counts[_OUTCOME_KEYS[outcome["status"]]] += 1
    except Exception as error:
      counts["failed"] += 1
      log.exception("collections batch failed for a company", companyId=connection["company_id"], error=failure_text(error))
  return {"enabled": True, **counts}
