"""The daily reminder batch (src/lib/reminders/gather.ts, accounted#104): once a day, per company that turned reminders on, the
reminders the policy says are due today go into ONE staged pending operation for an owner or administrator to review in Att
göra. This module only reads and stages; the commit (reminders_batch_commit) sends, through reminders_dispatch, after a person
approved.

Every overdue invoice is decided with the same facts and policy the send uses, then the bank is checked: a possible payment
keeps it out (listed, "match it first"); a bank not synced in 24 hours, or none connected, puts it in marked, so the approver
sends it knowingly. Invoices on the ladder that are stopped for a reason a person should see are listed as excluded; invoices
that never join the ladder by themselves (imported, issued before reminders were turned on) are not, so they are not read
either.
"""

import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast, get_args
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
from api.common.port_stub import PortStub
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.invoices import reminders_bank, reminders_dispatch
from api.invoices.collections_rows import Row, failure_text, insert_row, read_row, read_rows, update_rows
from api.invoices.reminders_batch import REMINDER_BATCH_ITEM_KIND, REMINDER_BATCH_TYPE, ReminderBatchExcludedReason, reminder_batch_title
from api.invoices.reminders_channel import ReminderChannel
from api.invoices.reminders_email_channel import create_email_reminder_channel
from api.invoices.reminders_enabled import reminders_sending_enabled
from api.invoices.reminders_facts import load_reminder_context
from api.invoices.reminders_policy import REMINDER_LEVELS, decide_reminder, reminder_schedule, sends_automatically
from api.logging import Logger
from api.mailer.service import get_email_service
from api.models.agent import PendingOperation
from api.money import round_ore
from api.worker import AsyncSessionMaker

_log: Logger = structlog.get_logger("reminders/gather")

RESERVATION_SWEEP_MINUTES = 15
"""A reservation this old belongs to a send that is no longer running (the process died mid-send, or the sent update failed): the
daily run marks it failed with an unknown outcome, so it stops reading as in flight and is listed for a person (send_failed)."""

# A failed send newer than this has not been in a batch yet: one day between two runs, with room for the cron's start to drift.
# On a day with nothing due it still stages a batch, once, so a person sees it.
_UNSEEN_FAILURE_HOURS = 26

_LISTED = frozenset(get_args(ReminderBatchExcludedReason.__value__))

_DAY_MS = 86_400_000


def _wall_clock_ms() -> float:
  return time.time() * 1000


@dataclass(slots=True)
class GatheredReminderBatch:
  batch_date: str
  # ReminderBatchItemSchema and ReminderBatchExcludedSchema rows, as they are staged.
  items: list[dict[str, Any]] = field(default_factory=list)
  excluded: list[dict[str, Any]] = field(default_factory=list)
  # The items automatic sending may send: issued and delivered from Fortknox (sends_automatically).
  automatic_invoice_ids: list[str] = field(default_factory=list)


async def _candidate_invoice_ids(session: AsyncSession, company_id: UUID, due_on_or_before: str, enabled_on: str | None) -> list[str]:
  """list_reminder_candidate_invoices: owed invoices past the first level's days, dated on or after the turn-on day or already
  holding a reminder row. Any other one the policy neither reminds by itself nor lists, so its facts are not read."""
  rows = await read_rows(
    session,
    """SELECT i.id FROM invoices i
       WHERE i.company_id = :c AND i.status IN ('sent', 'overdue', 'partially_paid') AND i.due_date <= CAST(CAST(:due AS text) AS date)
         AND (i.invoice_date >= CAST(CAST(:enabled_on AS text) AS date)
              OR EXISTS (SELECT 1 FROM invoice_reminders r WHERE r.invoice_id = i.id))
       ORDER BY i.due_date, i.id""",
    c=company_id,
    due=due_on_or_before,
    enabled_on=enabled_on,
  )
  return [row["id"] for row in rows]


async def gather_reminder_batch(session: AsyncSession, company_id: UUID, now: datetime) -> GatheredReminderBatch:
  """Today's reminders for one company: due items, and the stopped invoices a person should see."""
  today = today_iso_stockholm(now)
  settings = await read_row(
    session,
    """SELECT reminder_days_level_1, reminder_days_level_2, reminder_days_level_3, reminders_enabled_at
       FROM company_settings WHERE company_id = :c""",
    c=company_id,
  )
  # No level is due before the first level's days after the due date.
  due_on_or_before = add_days_iso(today, -reminder_schedule(settings or {})[0])
  # The turn-on day in Europe/Stockholm, as the policy compares.
  enabled_at = settings["reminders_enabled_at"] if settings else None
  enabled_on = today_iso_stockholm(datetime.fromisoformat(enabled_at)) if enabled_at else None

  batch = GatheredReminderBatch(batch_date=today)
  for invoice_id in await _candidate_invoice_ids(session, company_id, due_on_or_before, enabled_on):
    ctx = await load_reminder_context(session, company_id, invoice_id)
    if ctx.company_inactive:
      continue
    decision = decide_reminder(
      today=today, schedule=reminder_schedule(ctx.company), enabled_at=ctx.company["reminders_enabled_at"], invoice=ctx.facts, history=ctx.history
    )
    row = {
      "invoice_id": ctx.invoice["id"],
      "invoice_number": ctx.invoice["invoice_number"],
      "customer_name": ctx.customer["name"] if ctx.customer else None,
      "due_date": ctx.invoice["due_date"],
    }
    if decision["kind"] == "skip":
      if decision["reason"] in _LISTED:
        batch.excluded.append({**row, "reason": decision["reason"]})
      continue
    bank = (await reminders_bank.check_reminder_bank(session, ctx, company_id=company_id, today=today, now=now))["outcome"]
    if bank == "candidates":
      batch.excluded.append({**row, "reason": "possible_payment"})
      continue
    batch.items.append(
      {
        **row,
        "kind": REMINDER_BATCH_ITEM_KIND,
        "recipient": ctx.facts.recipient or "",
        "level": decision["level"],
        "remaining_amount": round_ore(ctx.facts.remaining),
        "currency": ctx.invoice["currency"],
        "bank": "fresh" if bank == "pass" else bank,
      }
    )
    if sends_automatically(ctx.facts):
      batch.automatic_invoice_ids.append(ctx.invoice["id"])
  return batch


# ── Staging ──────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class AutomaticSend:
  """Sends a company's reminders automatically: who turned it on, and the channel."""

  actor_user_id: str
  channel: ReminderChannel
  log: Logger
  # REMINDERS_SENDING_ENABLED, passed down so tests can pin it.
  sending_enabled: bool | None = None
  # The run's time budget (epoch ms): no reminder is started after it. A reminder not started is neither sent nor staged for a
  # person; it stays due, so the next run sends it. `on_deferred` is told how many were left.
  deadline_ms: float | None = None
  on_deferred: Callable[[int], None] | None = None
  clock: Callable[[], float] = _wall_clock_ms


async def stage_reminder_batch(session: AsyncSession, company_id: UUID, now: datetime, automatic: AutomaticSend | None = None) -> dict[str, Any]:
  """Stage today's batch for one company, unless one is pending or today's was already staged (the unique indexes on
  pending_operations hold the same rule against two racing runs). A batch with nothing to send stages nothing, unless a reminder
  failed since the last run without anyone knowing whether it went out: then a batch that only lists is staged, so a person sees
  it. Such a batch does not hold the next day's reminders back: a batch with reminders replaces it while it waits.

  With automatic sending on, the reminders whose bank check passed, for invoices issued and delivered from Fortknox, go out now
  (mode automatic, through dispatch_reminder like every send, one row per invoice and level so a second run sends nothing). Every
  other one is staged for a person.

  Answers {status: 'staged', operationId, items, excluded, sent}, {status: 'empty', excluded, sent}, {status: 'pending_exists',
  operationId, sent} or {status: 'already_staged' | 'no_owner', sent}."""
  waiting, staged_today = await _existing_batches(session, company_id, now)
  blocking_id = waiting["id"] if waiting and not waiting["list_only"] else None

  def held(sent: int) -> dict[str, Any] | None:
    if blocking_id:
      return {"status": "pending_exists", "operationId": blocking_id, "sent": sent}
    return {"status": "already_staged", "sent": sent} if staged_today else None

  if automatic is None and (outcome := held(0)):
    return outcome

  gathered = await gather_reminder_batch(session, company_id, now)
  items, excluded = gathered.items, gathered.excluded
  sent = 0
  if automatic is not None:
    sure = [item for item in items if item["bank"] == "fresh" and item["invoice_id"] in gathered.automatic_invoice_ids]
    sent, handled = await _send_automatically(session, company_id, sure, now, automatic)
    items = [item for item in items if item["invoice_id"] not in handled]
    if outcome := held(sent):
      return outcome

  unseen_failures = 0
  if not items:
    if waiting:
      return {"status": "pending_exists", "operationId": waiting["id"], "sent": sent}
    unseen_failures = await _count_unseen_failures(session, company_id, excluded, now)
    if unseen_failures == 0:
      return {"status": "empty", "excluded": len(excluded), "sent": sent}
  elif waiting:
    # It only lists: today's batch lists the same invoices again.
    await _withdraw_list_only_batch(session, waiting["id"], now)

  owner = await daily_batch_staging.resolve_daily_batch_owner(session, company_id, automatic.actor_user_id if automatic else None)
  if not owner:
    return {"status": "no_owner", "sent": sent}

  operation = {
    "company_id": str(company_id),
    "user_id": owner,
    "operation_type": REMINDER_BATCH_TYPE,
    "status": "pending",
    "title": reminder_batch_title(gathered.batch_date, len(items), unseen_failures),
    "params": to_js_value({"batch_date": gathered.batch_date, "items": items, "excluded": excluded}),
    "preview_data": {
      "batch_date": gathered.batch_date,
      "item_count": len(items),
      "excluded_count": len(excluded),
      "levels": [sum(item["level"] == level for item in items) for level in REMINDER_LEVELS],
      "unchecked_bank_count": sum(item["bank"] != "fresh" for item in items),
      "sent_automatically": sent,
    },
    "actor_type": "cron",
    "actor_label": "Daglig påminnelseomgång",
    "risk_level": agent_service.get_risk_level(REMINDER_BATCH_TYPE),
    "agent_metadata": {"source": "reminder_batch"},
    **trace_id_column(get_trace_id()),
    "created_at": iso_string(now),
  }
  try:
    async with session.begin_nested():
      staged = await insert_row(session, PendingOperation, operation)
  except DBAPIError as error:
    # Another run staged it first (one pending batch per company, one per day).
    if pg_error_code(error) == "23505":
      return {"status": "already_staged", "sent": sent}
    raise
  return {"status": "staged", "operationId": staged["id"], "items": len(items), "excluded": len(excluded), "sent": sent}


async def _send_automatically(
  session: AsyncSession, company_id: UUID, items: Sequence[dict[str, Any]], now: datetime, automatic: AutomaticSend
) -> tuple[int, set[str]]:
  """The automatic sends of one company's day; a failure is recorded on its row (an unknown outcome stops that invoice's ladder).
  Answers how many went out and the invoices handled: every item but those dispatch left for a person (needs_person), which are
  staged.

  Past the run's deadline no further reminder is started. The ones left are counted as handled so they are not staged for
  approval either: nothing has been reserved for them, they are still due, and tomorrow's run sends them as it would have
  today."""
  sent = 0
  handled: set[str] = set()
  for index, item in enumerate(items):
    if automatic.deadline_ms is not None and automatic.clock() >= automatic.deadline_ms:
      left = items[index:]
      handled.update(later["invoice_id"] for later in left)
      if automatic.on_deferred:
        automatic.on_deferred(len(left))
      break
    invoice_id = item["invoice_id"]
    try:
      outcome = await reminders_dispatch.dispatch_reminder(
        session,
        company_id=company_id,
        invoice_id=invoice_id,
        level=item["level"],
        actor_user_id=automatic.actor_user_id,
        mode="automatic",
        channel=automatic.channel,
        now=lambda: now,
        log=automatic.log,
        sending_enabled=automatic.sending_enabled,
      )
    except PortStub:
      raise
    except Exception as error:
      handled.add(invoice_id)
      automatic.log.exception("automatic reminder failed", companyId=str(company_id), invoiceId=invoice_id, error=failure_text(error))
      continue
    if outcome["status"] == "sent":
      sent += 1
    if outcome["status"] != "skipped" or outcome["reason"] != "needs_person":
      handled.add(invoice_id)
  return sent, handled


async def _existing_batches(session: AsyncSession, company_id: UUID, now: datetime) -> tuple[Row | None, bool]:
  """The company's batch still waiting for a decision (pending, or being sent) as {id, list_only}, list_only when nothing in it is
  staged to send; and whether today's was already staged, whatever became of it: one batch per day."""
  undecided = await read_row(
    session,
    """SELECT id, status, preview_data->'item_count' AS item_count FROM pending_operations
       WHERE company_id = :c AND operation_type = :type AND status IN ('pending', 'committing') LIMIT 1""",
    c=company_id,
    type=REMINDER_BATCH_TYPE,
  )
  recent = await read_rows(
    session,
    """SELECT params->'batch_date' AS batch_date FROM pending_operations
       WHERE company_id = :c AND operation_type = :type AND created_at >= :since""",
    c=company_id,
    type=REMINDER_BATCH_TYPE,
    since=now - timedelta(days=2),
  )
  batch_date = today_iso_stockholm(now)
  waiting = {"id": undecided["id"], "list_only": undecided["status"] == "pending" and undecided["item_count"] == 0} if undecided else None
  return waiting, any(row["batch_date"] == batch_date for row in recent)


async def _count_unseen_failures(session: AsyncSession, company_id: UUID, excluded: Sequence[dict[str, Any]], now: datetime) -> int:
  """How many of the invoices listed as send_failed failed since the last run, so no batch has shown them yet."""
  row = await read_row(
    session,
    """SELECT count(DISTINCT invoice_id) AS unseen FROM invoice_reminders
       WHERE company_id = :c AND status = 'failed' AND failed_at >= :since AND invoice_id = ANY(CAST(:ids AS uuid[]))""",
    c=company_id,
    since=now - timedelta(hours=_UNSEEN_FAILURE_HOURS),
    ids=[row["invoice_id"] for row in excluded if row["reason"] == "send_failed"],
  )
  return cast(Row, row)["unseen"]


def _withdrawn(now: datetime, reason: str) -> dict[str, Any]:
  return {
    "status": "rejected",
    "resolved_at": now,
    "rejection_category": "superseded",
    "result_data": {"auto_rejected": True, "reason": reason},
  }


async def _withdraw_list_only_batch(session: AsyncSession, operation_id: str, now: datetime) -> None:
  """A waiting batch that only lists goes when a batch with reminders is staged: nobody judged it."""
  await update_rows(session, PendingOperation, _withdrawn(now, "superseded"), PendingOperation.id == UUID(operation_id), PendingOperation.status == "pending")


# ── The cron ─────────────────────────────────────────────────────────────────────────────────────────────────────

_OUTCOME_KEYS = {
  "staged": "staged",
  "empty": "empty",
  "pending_exists": "pendingExists",
  "already_staged": "alreadyStaged",
  "no_owner": "noOwner",
}


def reminder_batch_start_index(company_count: int, now: datetime) -> int:
  """Where today's run starts in the company list. The list comes in company_id order; a run cut short at its time budget would
  cut the same companies off every day if it always began at the top. The start moves by the golden ratio of the list each day
  (the offsets of consecutive days are spread as evenly as a fixed step can spread them), so a company that fell in the cut tail
  one day is near the front on the days after. No state to keep: the day decides, and a second run on the same day walks the same
  order, past the companies already done."""
  if company_count <= 1:
    return 0
  day = int(now.timestamp() * 1000) // _DAY_MS
  turn = (day * 0.6180339887498949) % 1
  return math.floor(turn * company_count) % company_count


async def _batch_companies(session: AsyncSession) -> list[Row]:
  """list_reminder_batch_companies: the companies the daily run visits, with whether the person who turned automatic sending on is
  still an owner or administrator. Archived, reset and sandbox companies are not among them (company_inactive's rule)."""
  return await read_rows(
    session,
    """SELECT cs.company_id, cs.reminders_automatic_at, cs.reminders_automatic_by,
              EXISTS (SELECT 1 FROM company_members m
                      WHERE m.company_id = cs.company_id AND m.user_id = cs.reminders_automatic_by AND m.role IN ('owner', 'admin'))
                AS automatic_by_admin
       FROM company_settings cs JOIN companies c ON c.id = cs.company_id
       WHERE cs.send_invoice_reminders IS TRUE AND cs.reminders_enabled_at IS NOT NULL AND c.archived_at IS NULL AND cs.is_sandbox IS NOT TRUE
         AND NOT EXISTS (SELECT 1 FROM company_migration_resets r WHERE r.source_company_id = cs.company_id)
       ORDER BY cs.company_id""",
  )


async def run_reminder_batch_cron(
  *,
  log: Logger = _log,
  deadline_ms: float | None = None,
  now: Callable[[], datetime] | None = None,
  channel: ReminderChannel | None = None,
  sending_enabled: bool | None = None,
  clock: Callable[[], float] = _wall_clock_ms,
) -> dict[str, Any]:
  """Stage the day's batch for every company with reminders on, sending the sure ones at once for a company with automatic sending
  on. Companies are visited one at a time, each in a session of its own, from a start that moves every day
  (reminder_batch_start_index), and none is started after `deadline_ms` (epoch ms): a run cut short says how many were left
  (notReached, automaticDeferred, logged as an error). Off entirely while REMINDERS_SENDING_ENABLED is false: no query runs.
  Companies whose invoices a collections provider pursues are skipped per invoice by the same facts the send reads.

  First, reservations that outlived any send (RESERVATION_SWEEP_MINUTES) are marked failed with an unknown outcome, so today's
  batches list them. Automatic sending waits for approval, logged, when the person who turned it on is no longer an owner or
  administrator, or the company has lost email sending (the email_send capability approval is gated on too).

  Answers {enabled, companies, staged, empty, pendingExists, alreadyStaged, noOwner, withdrawn (past their three days, or of a
  company that turned reminders off), swept, sentAutomatically, automaticHeld, failed, notReached, automaticDeferred}."""
  sending = reminders_sending_enabled() if sending_enabled is None else sending_enabled
  summary: dict[str, Any] = {
    "enabled": sending,
    **dict.fromkeys(("companies", "staged", "empty", "pendingExists", "alreadyStaged", "noOwner", "withdrawn", "swept"), 0),
    **dict.fromkeys(("sentAutomatically", "automaticHeld", "failed", "notReached", "automaticDeferred"), 0),
  }
  if not sending:
    return summary
  at = now() if now else datetime.now(UTC)

  summary["swept"] = await _sweep_interrupted_reminders(at, log)
  async with AsyncSessionMaker() as session:
    summary["withdrawn"] += await daily_batch_staging.expire_stale_daily_batches(session, REMINDER_BATCH_TYPE, None, at)
  try:
    async with AsyncSessionMaker() as session:
      summary["withdrawn"] += await _withdraw_batches_of_companies_turned_off(session, at)
  except Exception as error:
    # Tomorrow's run tries again; today's batches go out regardless.
    log.exception("reminder batches of companies that turned reminders off not withdrawn", error=failure_text(error))

  async with AsyncSessionMaker() as session:
    companies = await _batch_companies(session)
  summary["companies"] = len(companies)
  # Today's order: the same companies, starting where today's turn falls.
  start = reminder_batch_start_index(len(companies), at)

  def deferred(count: int) -> None:
    summary["automaticDeferred"] += count

  for index, company in enumerate([*companies[start:], *companies[:start]]):
    # Nothing is staged or sent for a company not started: it is simply visited by the next run, which starts somewhere else.
    if deadline_ms is not None and clock() >= deadline_ms:
      summary["notReached"] = len(companies) - index
      break
    company_id = UUID(company["company_id"])
    try:
      async with AsyncSessionMaker() as session:
        await set_session_context(session, DBContext(company_id=company_id, actor_type="cron"))
        automatic: AutomaticSend | None = None
        if company["reminders_automatic_at"] and company["reminders_automatic_by"]:
          if await _may_send_automatically(session, company, log):
            channel = channel or create_email_reminder_channel(get_email_service())
            automatic = AutomaticSend(
              actor_user_id=company["reminders_automatic_by"],
              channel=channel,
              log=log,
              sending_enabled=sending,
              deadline_ms=deadline_ms,
              on_deferred=deferred,
              clock=clock,
            )
          else:
            summary["automaticHeld"] += 1
        outcome = await stage_reminder_batch(session, company_id, at, automatic)
      summary["sentAutomatically"] += outcome["sent"]
      summary[_OUTCOME_KEYS[outcome["status"]]] += 1
      if outcome["status"] == "no_owner":
        log.warning("reminder batch has no owner to stage under", companyId=company["company_id"])
    except Exception as error:
      summary["failed"] += 1
      log.exception("reminder batch failed for a company", companyId=company["company_id"], error=failure_text(error))

  if summary["notReached"] or summary["automaticDeferred"]:
    log.error(
      "reminder batch run stopped at its time budget; what is left waits for the next run",
      notReached=summary["notReached"],
      automaticDeferred=summary["automaticDeferred"],
      companies=summary["companies"],
    )
  return summary


async def _may_send_automatically(session: AsyncSession, company: Row, log: Logger) -> bool:
  company_id = company["company_id"]
  if not company["automatic_by_admin"]:
    log.warning(
      "automatic reminders wait for approval: whoever turned them on is no longer an owner or administrator",
      companyId=company_id,
      automaticBy=company["reminders_automatic_by"],
    )
    return False
  if not await capabilities.has_capability(session, company_id, CAPABILITY.email_send):
    log.warning("automatic reminders wait for approval: the company has no email_send capability", companyId=company_id)
    return False
  return True


async def _sweep_interrupted_reminders(now: datetime, log: Logger) -> int:
  """sweep_interrupted_invoice_reminders: reservations older than RESERVATION_SWEEP_MINUTES to failed with an unknown outcome,
  never those of a reset company's archived source. A failed sweep is logged and the run goes on: such a row keeps stopping its
  invoice's ladder (in_flight) until a later run sweeps it."""
  try:
    async with AsyncSessionMaker() as session:
      rows = await read_rows(
        session,
        """WITH swept AS (
             UPDATE invoice_reminders r SET status = 'failed', failed_at = now(), error_code = 'SEND_INTERRUPTED', outcome_unknown = true
             WHERE r.status = 'reserved' AND COALESCE(r.reserved_at, r.created_at) < :reserved_before
               AND NOT EXISTS (SELECT 1 FROM company_migration_resets m WHERE m.source_company_id = r.company_id)
             RETURNING r.company_id)
           SELECT company_id, count(*) AS swept FROM swept GROUP BY company_id""",
        reserved_before=now - timedelta(minutes=RESERVATION_SWEEP_MINUTES),
      )
  except Exception as error:
    log.exception("interrupted reminders not swept", error=failure_text(error))
    return 0
  for row in rows:
    log.warning("reminder sends that never finished marked failed, outcome unknown", companyId=row["company_id"], swept=row["swept"])
  return sum(row["swept"] for row in rows)


async def _withdraw_batches_of_companies_turned_off(session: AsyncSession, now: datetime) -> int:
  """A pending batch of a company that has turned reminders off goes: it can no longer be approved."""
  off = await read_rows(
    session,
    """SELECT id FROM pending_operations p WHERE operation_type = :type AND status = 'pending'
         AND NOT EXISTS (SELECT 1 FROM company_settings s WHERE s.company_id = p.company_id AND s.send_invoice_reminders)""",
    type=REMINDER_BATCH_TYPE,
  )
  if not off:
    return 0
  withdrawn = await update_rows(
    session,
    PendingOperation,
    _withdrawn(now, "reminders_off"),
    PendingOperation.id.in_([UUID(row["id"]) for row in off]),
    PendingOperation.status == "pending",
  )
  return len(withdrawn)
