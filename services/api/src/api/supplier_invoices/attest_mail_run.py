"""The two jobs of the batched attest mail: port of src/lib/supplier-invoices/attest-mail-run.ts (ported early by
purchasing.api.07); the rules they apply are attest_mail_plan.py.

The request job (every 5 minutes): a registration queues its invoice. Once a company has registered nothing new for 15
minutes, each attester gets ONE mail listing every queued invoice waiting on them, with one link (attest_batches.py) to a
page where they approve them all or reject one. An invoice nobody can attest under the current rules is told to its
registrant instead. The same job first tries again what an earlier run did not get out.

The follow-up job (daily, in the morning): an invoice that was asked for and still waits is reminded 3 days before its
due date and the day before; when a due date passes after the ask without attest, or nobody can attest it any more, the
registrant is told once.

Never twice, and tried again only when it certainly did not go:
- Each step is claimed before anything is sent (asked_at, reminded_*_at, *_told_at, each set only where it is still null).
- An attester's mail is one link row, stored leased in one insert with the rest of its round before anything is sent, then
  sent one attester at a time so one failure never skips the others. Each row is marked sent right before its mail is
  handed to the provider, so a run that dies mid-send or a reply that is lost or late never leads to a second mail. Only
  a definite refusal clears the mark, and a later request run tries the same row again with a fresh token, at most 6
  times within a day. A run that dies before it took a row leaves a lease that lapses after 15 minutes.
- A registrant notice that was refused is released for the next daily run; one that may have gone out counts as told.
- A run stops taking new companies after ATTEST_RUN_CLAIM_BUDGET_MS and starts no send after ATTEST_RUN_SEND_BUDGET_MS.
Who is told on the registrant's side is decision_recipients, the rule of the attest answer mail.

Every claim, stored round and mark is committed before the run goes on: the TS's statements committed on their own, and
none of the above holds while they wait in an open transaction. The TS's answer for a database without the tables
(`skipped: 'schema_missing'`) is left out; `skipped` stays in the summaries, always None.
"""

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.auth.invoicer_role import is_attest_role
from api.bookkeeping.rows import pg_row
from api.common.dates import today_iso_stockholm
from api.logging import Logger
from api.mailer.attest_batch_templates import AttestBatchEmailData, AttestBatchEmailInvoice
from api.mailer.attest_notice_templates import AttestNoticeEmailData, AttestNoticeEmailInvoice
from api.mailer.brand_sender import get_base_url_for_company
from api.mailer.send_attest_batch import send_attest_batch_mail, send_attest_notice_mail
from api.supplier_invoices.attest_audience import AttestAudience, contact_name, load_attest_audience
from api.supplier_invoices.attest_batches import (
  ATTEST_BATCH_MAX_INVOICES,
  ATTEST_RESEND_WINDOW,
  ATTEST_SEND_MAX_ATTEMPTS,
  AttestBatchIntent,
  AttestBatchKind,
  AttestBatchStoreError,
  StoredAttestBatch,
  attest_batch_url,
  give_back_attest_batch,
  lease_attest_batch_retry,
  retire_held_attest_batch,
  retire_unsent_attest_batch,
  store_attest_batches,
  take_attest_batch_send,
)
from api.supplier_invoices.attest_decision_notify import decision_recipients
from api.supplier_invoices.attest_mail_plan import (
  AttestFollowUpRow,
  AttestMailCompany,
  attest_mail_standing,
  attest_round_ready,
  plan_attest_follow_ups,
  plan_attest_requests,
)
from api.supplier_invoices.attest_policy import attests_at_any_step
from api.supplier_invoices.attest_policy_read import (
  invoice_facts,
  load_accounting_method,
  load_attest_limits,
  load_attest_policy,
  load_attest_trails,
  load_invoice_projects,
  read_rows,
  with_projects,
)

_log: Logger = structlog.get_logger("supplier-invoices/attest-mail")

ATTEST_RUN_CLAIM_BUDGET_MS = 200_000
"""After this long into a run, no new company (or retry) is taken."""
ATTEST_RUN_SEND_BUDGET_MS = 260_000
"""After this long into a run, no send starts; the rest is given back for the next run."""

type MailInvoice = dict[str, Any]
"""The invoice facts the rules read, with what a mail line shows: number, arrival number, due date and supplier_name."""
type StateColumn = Literal["asked_at", "reminded_early_at", "reminded_last_at", "overdue_told_at", "blocked_told_at"]


@dataclass(frozen=True, slots=True)
class _Run:
  """The run's logical now (what the rows record), its wall clock (for the budgets) and its log."""

  now: datetime
  started: float
  clock: Callable[[], float]
  log: Logger

  def elapsed(self) -> float:
    return self.clock() - self.started

  def past(self, budget_ms: float) -> bool:
    return self.elapsed() >= budget_ms


def _wall_ms() -> float:
  return time.monotonic() * 1000


def _start(now: datetime | None, clock: Callable[[], float] | None, log: Logger | None) -> _Run:
  clock = clock or _wall_ms
  return _Run(now=now or datetime.now(UTC), started=clock(), clock=clock, log=log or _log)


async def _claim(session: AsyncSession, company_id: str, invoice_ids: Sequence[str], column: StateColumn, at: datetime) -> list[str]:
  """Mark `column` on the rows not marked yet and answer the ones this call marked: the run sends only what it claimed."""
  if not invoice_ids:
    return []
  result = await attempt(
    session,
    f"""UPDATE supplier_invoice_attest_mail_state SET {column} = :at
         WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = ANY(CAST(:ids AS uuid[])) AND {column} IS NULL RETURNING supplier_invoice_id""",
    {"at": at, "c": company_id, "ids": list(invoice_ids)},
  )
  if result.error is not None:
    raise result.error
  await session.commit()
  claimed = {str(row["supplier_invoice_id"]) for row in result.rows}
  return [i for i in invoice_ids if i in claimed]


async def _release(session: AsyncSession, run: _Run, company_id: str, invoice_ids: Sequence[str], column: StateColumn) -> None:
  """Give back a claim this run took (`column` = its now) but could not act on; only logs when even that fails."""
  if not invoice_ids:
    return
  result = await attempt(
    session,
    f"""UPDATE supplier_invoice_attest_mail_state SET {column} = NULL
         WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = ANY(CAST(:ids AS uuid[])) AND {column} = :at""",
    {"at": run.now, "c": company_id, "ids": list(invoice_ids)},
  )
  if result.error is not None:
    run.log.warning("attest mail claim not released", companyId=company_id, column=column, message=str(result.error))
  await session.commit()


async def _load_mail_company(session: AsyncSession, company_id: str, invoice_ids: Sequence[str]) -> tuple[AttestMailCompany, list[MailInvoice]]:
  """What the rules read about one company and its invoices."""
  policy = await load_attest_policy(session, company_id)
  # The förattest routes by the invoices' projects when the policy names project attesters.
  projects = await load_invoice_projects(session, company_id, policy, invoice_ids)
  limits = await load_attest_limits(session, company_id)
  accounting_method = await load_accounting_method(session, company_id)
  members = await read_rows(session, "SELECT user_id, role FROM company_members WHERE company_id = CAST(:c AS uuid)", {"c": company_id})
  attestations = await load_attest_trails(session, company_id, invoice_ids)
  rows = await read_rows(
    session,
    """SELECT si.id, si.user_id, si.status, si.approved_at, si.is_credit_note, si.currency, si.total, si.total_sek, si.exchange_rate,
              si.supplier_invoice_number, si.arrival_number, si.due_date, s.name AS supplier_name
         FROM supplier_invoices si LEFT JOIN suppliers s ON s.id = si.supplier_id
        WHERE si.company_id = CAST(:c AS uuid) AND si.id = ANY(CAST(:ids AS uuid[]))""",
    {"c": company_id, "ids": list(invoice_ids)},
  )
  attesters = {str(row["user_id"]) for row in members if is_attest_role(row["role"])}
  # Everyone a mail can ask: the attesters, the förattestants and the substitutes standing in today.
  askable = [i for i in attesters if attests_at_any_step(policy, i)] if policy["enabled"] else []
  prefs = await read_rows(
    session,
    "SELECT user_id FROM notification_settings WHERE user_id = ANY(CAST(:ids AS uuid[])) AND attest_request_email_enabled IS FALSE",
    {"ids": askable},
  )
  company = AttestMailCompany(
    policy=policy,
    accounting_method=accounting_method,
    attesters=attesters,
    limits=limits,
    attestations=attestations,
    opted_out=frozenset(str(row["user_id"]) for row in prefs),
  )
  return company, [dict(with_projects(invoice_facts(row), projects)) for row in rows]


def _mail_line(invoice: MailInvoice) -> dict[str, Any]:
  return {
    "supplier_name": (invoice["supplier_name"] or "").strip() or "Leverantören",
    "invoice_number": invoice["supplier_invoice_number"],
    "arrival_number": invoice["arrival_number"],
    "total": invoice["total"],
    "currency": invoice["currency"],
    "due_date": invoice["due_date"],
  }


def _email_of(audience: AttestAudience, user_id: str) -> str | None:
  person = audience.people.get(user_id)
  return person.email if person else None


def _attester_intents(asks: Mapping[str, Sequence[str]], kind: AttestBatchKind, audience: AttestAudience) -> list[AttestBatchIntent]:
  """One mail per attester with an address (several when the list is long), invoices soonest due first."""
  return [
    AttestBatchIntent(attester_user_id=attester, kind=kind, invoice_ids=tuple(ids[at : at + ATTEST_BATCH_MAX_INVOICES]))
    for attester, ids in asks.items()
    if _email_of(audience, attester)
    for at in range(0, len(ids), ATTEST_BATCH_MAX_INVOICES)
  ]


@dataclass(slots=True)
class _Delivery:
  """`sent`: sent, or may have been (counted as sent: never twice). `failed`: not handed to the provider this run
  (refused, out of time, a failure before the send), on record for a later try. `unconfirmed`: taken for sending, then
  the run failed around the send: kept as sent, never tried again."""

  sent: int = 0
  failed: int = 0
  unconfirmed: int = 0


@dataclass(frozen=True, slots=True)
class _Round:
  """One company's mails about to go: its invoices, the people behind them and where its links point."""

  company_id: str
  invoices: Mapping[str, MailInvoice]
  audience: AttestAudience
  base_url: str


async def _deliver_one(session: AsyncSession, run: _Run, round_: _Round, mail: StoredAttestBatch, delivery: _Delivery) -> None:
  if run.past(ATTEST_RUN_SEND_BUDGET_MS):
    await give_back_attest_batch(session, mail, None)
    delivery.failed += 1
    return
  email = _email_of(round_.audience, mail.attester_user_id)
  listed = [round_.invoices[i] for i in mail.invoice_ids if i in round_.invoices]
  if not email or not listed:
    await retire_held_attest_batch(session, mail, now=run.now)
    return
  mark = await take_attest_batch_send(session, mail, now=run.now)
  if mark is None:
    # The lease lapsed and another run has the row.
    delivery.failed += 1
    return
  try:
    await session.commit()
    # "Registered by" only when one person registered them all, and not when that is the attester.
    registrants = {invoice["user_id"] for invoice in listed}
    registrant = next(iter(registrants)) if len(registrants) == 1 else None
    registered_by = contact_name(round_.audience.people, registrant) if registrant is not None and registrant != mail.attester_user_id else None
    data = AttestBatchEmailData(
      kind=mail.kind,
      company_name=round_.audience.company_name,
      invoices=[AttestBatchEmailInvoice(**_mail_line(invoice)) for invoice in listed],
      registered_by=registered_by,
      url=attest_batch_url(round_.base_url, mail.token),
    )
    outcome = (await send_attest_batch_mail(company_id=round_.company_id, email=email, data=data, log=run.log)).outcome
    if outcome == "refused":
      await give_back_attest_batch(session, mail, mark, now=run.now)
    elif outcome == "unavailable":
      await retire_held_attest_batch(session, mail, now=run.now)
  except Exception as error:
    # It stays marked sent: never twice.
    delivery.unconfirmed += 1
    run.log.exception("attest batch mail not finished", error=str(error), companyId=round_.company_id, attestBatchId=mail.batch_id)
    return
  if outcome in ("sent", "unknown"):
    delivery.sent += 1
  elif outcome == "refused":
    delivery.failed += 1


async def _deliver_attester_mails(session: AsyncSession, run: _Run, round_: _Round, stored: Sequence[StoredAttestBatch]) -> _Delivery:
  """Send the leased mails, one attester at a time. Each is marked sent right before it is handed to the provider: sent
  or maybe sent stays so, a definite refusal is given back for a later try, a mail that can never go is retired. One
  failure never skips the next attester. Past the send budget the rest is given back untried."""
  delivery = _Delivery()
  for mail in stored:
    try:
      await _deliver_one(session, run, round_, mail, delivery)
    except Exception as error:
      # Not taken: its lease lapses and a later run tries it.
      delivery.failed += 1
      run.log.exception("attest batch mail not finished", error=str(error), companyId=round_.company_id, attestBatchId=mail.batch_id)
    await session.commit()
  return delivery


async def _tell_registrants(run: _Run, round_: _Round, kind: Literal["overdue", "blocked"], invoice_ids: Sequence[str], told: set[str]) -> int:
  """Tell the registrants (or the owners and admins in their place): one mail per recipient. Answers how many were sent,
  and adds to `told` the invoices the step is done for (told, maybe told, or nobody to tell)."""
  audience = round_.audience
  invoices = [round_.invoices[i] for i in invoice_ids if i in round_.invoices]
  by_recipient: dict[str, tuple[Literal["registrant", "fallback"], list[MailInvoice]]] = {}
  for invoice in invoices:
    # Nobody attested anything here: no attester to leave out.
    ids, reason = decision_recipients(
      registrant_id=invoice["user_id"], attester_id="", writers=audience.writers, reachable=audience.reachable, byra_team=audience.byra_team
    )
    # Nobody to tell: the step is done, there is nothing to try again.
    if not ids:
      told.add(invoice["id"])
    for recipient in ids:
      before, theirs = by_recipient.get(recipient, (reason, []))
      by_recipient[recipient] = ("registrant" if reason == "registrant" else before, [*theirs, invoice])
  base = round_.base_url.rstrip("/")
  url = f"{base}/supplier-invoices?tab=registered" if kind == "overdue" else f"{base}/settings/attest"
  sent = 0
  for recipient, (reason, theirs) in by_recipient.items():
    # Out of time: what is not told yet goes back for the next run.
    if run.past(ATTEST_RUN_SEND_BUDGET_MS):
      break
    email = _email_of(audience, recipient)
    if not email:
      continue
    data = AttestNoticeEmailData(
      kind=kind, company_name=audience.company_name, invoices=[AttestNoticeEmailInvoice(**_mail_line(i)) for i in theirs], url=url, reason=reason
    )
    outcome = (await send_attest_notice_mail(company_id=round_.company_id, email=email, data=data, log=run.log)).outcome
    if outcome in ("sent", "unknown"):
      sent += 1
    # Only a refusal is worth another try: sent, maybe sent or impossible here are done.
    if outcome != "refused":
      told.update(invoice["id"] for invoice in theirs)
  return sent


async def _notice_step(session: AsyncSession, run: _Run, round_: _Round, kind: Literal["overdue", "blocked"], invoice_ids: Sequence[str]) -> int:
  """Claim a notice step, tell, and give back the invoices nobody was told about."""
  # Out of time: nothing is claimed, so the next run takes the step.
  if not invoice_ids or run.past(ATTEST_RUN_SEND_BUDGET_MS):
    return 0
  column: StateColumn = "overdue_told_at" if kind == "overdue" else "blocked_told_at"
  claimed = await _claim(session, round_.company_id, invoice_ids, column, run.now)
  told: set[str] = set()
  try:
    return await _tell_registrants(run, round_, kind, claimed, told)
  finally:
    await _release(session, run, round_.company_id, [i for i in claimed if i not in told], column)


def _group_by_company(rows: Sequence[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
  out: dict[str, list[dict[str, Any]]] = {}
  for row in rows:
    out.setdefault(str(row["company_id"]), []).append(row)
  return out


async def _load_round(session: AsyncSession, company_id: str, invoices: Sequence[MailInvoice], attesters: Sequence[str]) -> _Round:
  audience = await load_attest_audience(session, company_id, [*attesters, *(invoice["user_id"] for invoice in invoices)])
  # The brand is read on a session of its own: nothing here stays open meanwhile.
  await session.commit()
  return _Round(company_id, {invoice["id"]: invoice for invoice in invoices}, audience, await get_base_url_for_company(UUID(company_id)))


def _still_waiting(company: AttestMailCompany, invoices: Mapping[str, MailInvoice], row: Mapping[str, Any]) -> list[str]:
  """The invoices of an unsent mail that still wait on its attester."""
  attester = row["attester_user_id"]
  if attester in company.opted_out:
    return []
  return [i for i in row["invoice_ids"] if i in invoices and attester in attest_mail_standing(company, invoices[i]).attesters]


async def retry_unsent_attest_mails(
  session: AsyncSession, log: Logger | None = None, *, now: datetime | None = None, clock: Callable[[], float] | None = None
) -> dict[str, int]:
  """Try again what an earlier run stored but did not get out; see _retry_unsent."""
  return await _retry_unsent(session, _start(now, clock, log))


async def _retry_unsent(session: AsyncSession, run: _Run) -> dict[str, int]:
  """A free row (no live lease) under 6 tries and a day old gets a fresh token, the invoices still waiting and this
  run's lease in one conditional update, then is sent. A row nothing waits for any more is retired. Answers `unsent`
  (stored mails that had not gone out and were free to try), `resent` (sent or maybe sent), `retired` and `failed`
  (taken by another run, refused again, or not finished)."""
  result = {"unsent": 0, "resent": 0, "retired": 0, "failed": 0}
  rows = await read_rows(
    session,
    """SELECT id, company_id, attester_user_id, kind, invoice_ids, send_attempts FROM supplier_invoice_attest_batches
        WHERE mail_sent_at IS NULL AND consumed_at IS NULL AND created_at >= :since AND send_attempts < :max AND send_lease_until < :now
        ORDER BY created_at, id""",
    {"since": run.now - ATTEST_RESEND_WINDOW, "max": ATTEST_SEND_MAX_ATTEMPTS, "now": run.now},
  )
  result["unsent"] = len(rows)
  for company_id, company_rows in _group_by_company([pg_row(row) for row in rows]).items():
    if run.past(ATTEST_RUN_CLAIM_BUDGET_MS):
      break
    try:
      ids = list(dict.fromkeys(i for row in company_rows for i in row["invoice_ids"]))
      company, invoices = await _load_mail_company(session, company_id, ids)
      round_ = await _load_round(session, company_id, invoices, [row["attester_user_id"] for row in company_rows])
    except Exception as error:
      result["failed"] += len(company_rows)
      run.log.exception("attest mail retry failed for a company", error=str(error), companyId=company_id)
      continue
    for row in company_rows:
      # Out of time: the rest is left as it is, so no try is spent untried.
      if run.past(ATTEST_RUN_SEND_BUDGET_MS):
        break
      try:
        await _retry_one(session, run, company, round_, row, result)
      except Exception as error:
        result["failed"] += 1
        run.log.exception("attest mail retry failed", error=str(error), companyId=company_id, attestBatchId=row["id"])
  return result


async def _retry_one(session: AsyncSession, run: _Run, company: AttestMailCompany, round_: _Round, row: dict[str, Any], result: dict[str, int]) -> None:
  still = _still_waiting(company, round_.invoices, row)
  if not still or not _email_of(round_.audience, row["attester_user_id"]):
    if await retire_unsent_attest_batch(session, row, now=run.now):
      result["retired"] += 1
    await session.commit()
    return
  leased = await lease_attest_batch_retry(session, row, still, now=run.now)
  await session.commit()
  if leased is None:
    result["failed"] += 1
    return
  delivery = await _deliver_attester_mails(session, run, round_, [leased])
  result["resent"] += delivery.sent + delivery.unconfirmed
  result["failed"] += delivery.failed


async def run_attest_request_round(
  session: AsyncSession, log: Logger | None = None, *, now: datetime | None = None, clock: Callable[[], float] | None = None
) -> dict[str, Any]:
  """The request job: see the module docstring. The summary: `queued` invoices when the run started, `companies` whose
  round was complete and taken, `companies_deferred` left queued for the next run (out of time), `invoices_asked`,
  `request_mails_sent` / `_failed` / `_unconfirmed` (_Delivery), `blocked_notices_sent`, `failed_companies`, and `retry`,
  what an earlier run stored but did not get out, tried again first."""
  run = _start(now, clock, log)
  result: dict[str, Any] = {
    "skipped": None,
    "queued": 0,
    "companies": 0,
    "companies_deferred": 0,
    "invoices_asked": 0,
    "request_mails_sent": 0,
    "request_mails_failed": 0,
    "request_mails_unconfirmed": 0,
    "blocked_notices_sent": 0,
    "failed_companies": 0,
    "retry": {"unsent": 0, "resent": 0, "retired": 0, "failed": 0},
  }
  try:
    result["retry"] = await _retry_unsent(session, run)
  except Exception as error:
    run.log.exception("attest mail retry failed", error=str(error))

  queue = await read_rows(
    session,
    """SELECT supplier_invoice_id, company_id, queued_at FROM supplier_invoice_attest_mail_state
        WHERE asked_at IS NULL ORDER BY queued_at, supplier_invoice_id""",
    {},
  )
  result["queued"] = len(queue)
  for company_id, rows in _group_by_company(queue).items():
    if not attest_round_ready([row["queued_at"] for row in rows], run.now):
      continue
    # Out of time: the round stays queued, untouched, for the next run.
    if run.past(ATTEST_RUN_CLAIM_BUDGET_MS):
      result["companies_deferred"] += 1
      continue
    result["companies"] += 1
    try:
      await _request_company(session, run, company_id, [str(row["supplier_invoice_id"]) for row in rows], result)
    except Exception as error:
      result["failed_companies"] += 1
      run.log.exception("attest request round failed for a company", error=str(error), companyId=company_id)
  return result


async def _request_company(session: AsyncSession, run: _Run, company_id: str, queued: Sequence[str], result: dict[str, Any]) -> None:
  claimed = await _claim(session, company_id, queued, "asked_at", run.now)
  if not claimed:
    return
  # Up to the stored links nothing is sent: when it fails, the rows go back to the queue for the next run, unless links
  # the failed insert may have written could not be retired (then a re-claim could mail twice).
  try:
    company, invoices = await _load_mail_company(session, company_id, claimed)
    plan = plan_attest_requests(company, invoices)
    if not plan.asks and not plan.blocked:
      result["invoices_asked"] += len(claimed)
      return
    round_ = await _load_round(session, company_id, invoices, list(plan.asks))
    stored = await store_attest_batches(session, company_id, _attester_intents(plan.asks, "request", round_.audience), now=run.now)
    await session.commit()
  except Exception as error:
    if not isinstance(error, AttestBatchStoreError) or error.retired:
      await _release(session, run, company_id, claimed, "asked_at")
    raise
  result["invoices_asked"] += len(claimed)
  delivery = await _deliver_attester_mails(session, run, round_, stored)
  result["request_mails_sent"] += delivery.sent
  result["request_mails_failed"] += delivery.failed
  result["request_mails_unconfirmed"] += delivery.unconfirmed
  result["blocked_notices_sent"] += await _notice_step(session, run, round_, "blocked", plan.blocked)


async def run_attest_follow_ups(
  session: AsyncSession, log: Logger | None = None, *, now: datetime | None = None, clock: Callable[[], float] | None = None
) -> dict[str, Any]:
  """The follow-up job: see the module docstring. The summary: `waiting` invoices asked for and still waiting when the
  run started, `companies_deferred` left for the next day (out of time), `reminder_mails_sent` / `_failed` /
  `_unconfirmed` (_Delivery; a failed one is tried again by the request job), the notices sent and `failed_companies`."""
  run = _start(now, clock, log)
  result: dict[str, Any] = {
    "skipped": None,
    "waiting": 0,
    "companies_deferred": 0,
    "reminder_mails_sent": 0,
    "reminder_mails_failed": 0,
    "reminder_mails_unconfirmed": 0,
    "overdue_notices_sent": 0,
    "blocked_notices_sent": 0,
    "failed_companies": 0,
  }
  # Only invoices that were asked for and still wait for attest: the rest has nothing left to send.
  rows = await read_rows(
    session,
    """SELECT ms.supplier_invoice_id, ms.company_id, ms.asked_at, ms.reminded_early_at, ms.reminded_last_at, ms.overdue_told_at, ms.blocked_told_at
         FROM supplier_invoice_attest_mail_state ms JOIN supplier_invoices si ON si.id = ms.supplier_invoice_id
        WHERE ms.asked_at IS NOT NULL AND si.approved_at IS NULL AND si.status IN ('registered', 'overdue')
        ORDER BY ms.supplier_invoice_id""",
    {},
  )
  result["waiting"] = len(rows)
  for company_id, company_rows in _group_by_company(rows).items():
    if run.past(ATTEST_RUN_CLAIM_BUDGET_MS):
      result["companies_deferred"] += 1
      continue
    try:
      await _follow_up_company(session, run, company_id, company_rows, result)
    except Exception as error:
      result["failed_companies"] += 1
      run.log.exception("attest follow-up failed for a company", error=str(error), companyId=company_id)
  return result


async def _follow_up_company(session: AsyncSession, run: _Run, company_id: str, rows: Sequence[dict[str, Any]], result: dict[str, Any]) -> None:
  state = {str(row["supplier_invoice_id"]): row for row in rows}
  company, invoices = await _load_mail_company(session, company_id, list(state))
  follow_ups = [AttestFollowUpRow(invoice, state[invoice["id"]], today_iso_stockholm(state[invoice["id"]]["asked_at"])) for invoice in invoices]
  plan = plan_attest_follow_ups(company, follow_ups, today_iso_stockholm(run.now))
  if not (plan.early or plan.last or plan.overdue or plan.blocked):
    return
  round_ = await _load_round(session, company_id, invoices, list(plan.reminders))

  # Reminders: claim the slots and store every attester's mail in one go; when any of it fails, every slot taken goes back.
  early: list[str] = []
  last: list[str] = []
  try:
    early = await _claim(session, company_id, plan.early, "reminded_early_at", run.now)
    last = await _claim(session, company_id, plan.last, "reminded_last_at", run.now)
    reminded = {*early, *last}
    asks = {attester: mine for attester, ids in plan.reminders.items() if (mine := [i for i in ids if i in reminded])}
    stored = await store_attest_batches(session, company_id, _attester_intents(asks, "reminder", round_.audience), now=run.now)
    await session.commit()
  except Exception as error:
    if not isinstance(error, AttestBatchStoreError) or error.retired:
      await _release(session, run, company_id, early, "reminded_early_at")
      await _release(session, run, company_id, last, "reminded_last_at")
    raise
  delivery = await _deliver_attester_mails(session, run, round_, stored)
  result["reminder_mails_sent"] += delivery.sent
  result["reminder_mails_failed"] += delivery.failed
  result["reminder_mails_unconfirmed"] += delivery.unconfirmed
  result["overdue_notices_sent"] += await _notice_step(session, run, round_, "overdue", plan.overdue)
  result["blocked_notices_sent"] += await _notice_step(session, run, round_, "blocked", plan.blocked)
