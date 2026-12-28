"""src/lib/invoices/peppol-health.ts: make a Peppol problem reach a person.

Every Peppol failure mode used to be silent. This check runs at the end of the outbound status cron (after the poll has
recorded what the access point said) and looks for four problems:

  delivery_failed       the access point refused the invoice for good (status 'failed', terminal within 7 days)
  delivery_stuck        handed over, then nothing: 'submitting' or 'submission_accepted' with a provider submission id
                        for over an hour, submitted within 45 days (the poll's own horizon). Also what a poll that keeps
                        failing on a response shape, or a provider outage, looks like from here.
  delivery_retry_stuck  a retryable failure nobody retried for an hour, on an invoice that was issued anyway (sent or
                        overdue), created within 45 days
  inbound_unrouted      a received document left 'unrouted' or 'failed' for over 30 minutes, created within 30 days; or
                        one not filed for over 3 hours, created within 7 days: held back from the inbox ('routed': no
                        member to own it, or its XML has not come) or never routed ('received': archived by a run that
                        ended before routing it), unless terminal (the inbound cron pages those itself). And a document
                        the read re-listing found from before its delivery window, archived and held for a person to
                        decide on (PEPPOL_INBOUND_HELD_RECOVERED_PREFIX).

Each problem is claimed in peppol_alerts with INSERT ... ON CONFLICT (kind, ref_id) DO NOTHING RETURNING; only what this
run claimed is reported, so a problem is reported once however many runs see it, and two overlapping runs never both
report it. The team gets one digest per run listing every new problem, sent to FORTKNOX_PEPPOL_ALERT_RECIPIENTS when
set, else to the support address; the sender of a failed invoice gets a mail of their own. The digest goes first: if it
fails, every claim of the run is released and no sender is mailed, so the next run retries the lot without mailing a
customer twice. A sender mail that fails releases its own claim. Without an e-mail service nothing is claimed, so the
backlog is reported once one is configured.

Every run has a fixed budget, because inbound documents are supplied from outside and a flood must not turn into an
unbounded scan or mail: each rule reads at most SCAN_LIMIT_PER_KIND rows (newest first), problems an earlier run claimed
are skipped before claiming, and at most MAX_NEW_PER_RUN new problems (oldest first) are claimed and mailed per run. The
rest wait for the next run, 15 minutes later, and are counted as deferred.

Accounted read every company with the service role; the statements here are `text()` SQL, which the company scope does
not rewrite. A release runs in a savepoint, since a refused delete is logged and the run goes on.
"""

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.bookkeeping.rows import pg_error_message, pg_row
from api.common.logger import Logger, create_logger
from api.common.port_stub import PortStub
from api.common.support import get_support_recipient_email
from api.common.zod import js_trim
from api.companies import service as companies_service
from api.invoices.peppol_inbound import PEPPOL_INBOUND_HELD_RECOVERED_PREFIX, PEPPOL_INBOUND_TERMINAL_PREFIX
from api.mailer import brand_sender
from api.mailer import service as mailer_service
from api.mailer.service import EmailService, SendEmailOptions
from api.mailer.user_text import escape_html, sanitize_subject_line
from api.notifications import service as notifications
from api.settings import settings

type PeppolAlertKind = Literal["delivery_failed", "delivery_stuck", "delivery_retry_stuck", "inbound_unrouted"]
PEPPOL_ALERT_KINDS: tuple[PeppolAlertKind, ...] = ("delivery_failed", "delivery_stuck", "delivery_retry_stuck", "inbound_unrouted")

_MINUTE_MS = 60 * 1000
_HOUR_MS = 60 * _MINUTE_MS
_DAY_MS = 24 * _HOUR_MS

FAILED_LOOKBACK_MS = 7 * _DAY_MS
STUCK_AFTER_MS = _HOUR_MS
DELIVERY_LOOKBACK_MS = 45 * _DAY_MS
INBOUND_STUCK_AFTER_MS = 30 * _MINUTE_MS
# A hold is a state at first (the XML is fetched again every half hour and goes terminal, and is paged, after three empty
# answers), and a 'received' row is routed by the next reprocessing pass; past this it is a document nobody will see
# without a person stepping in.
INBOUND_HELD_AFTER_MS = 3 * _HOUR_MS
# How far back the held rule looks: a week, not the 30 days of the rule for unrouted documents, so the first runs after
# the rule went live do not mail a month of old holds.
INBOUND_HELD_LOOKBACK_MS = 7 * _DAY_MS
INBOUND_LOOKBACK_MS = 30 * _DAY_MS

# Rows each rule reads per run, newest first.
SCAN_LIMIT_PER_KIND = 500
# New problems claimed and mailed per run; the rest wait for the next run.
MAX_NEW_PER_RUN = 50

# Max ids per id-list filter (the TS's PostgREST .in() chunk).
IN_CLAUSE_CHUNK = 150
# Provider texts can run long; the mails carry the start of one.
DETAIL_MAX = 300


@dataclass(frozen=True, slots=True)
class PeppolProblem:
  kind: PeppolAlertKind
  ref_id: str
  company_id: str | None
  # When the problem state began: the age the digest shows.
  since: str
  detail: str | None
  # The delivery as the delivery rules select it, with its invoice embed ({invoice_number, status, customer: {name}}).
  delivery: dict[str, Any] | None = None
  inbound: dict[str, Any] | None = None


def _per_kind() -> dict[PeppolAlertKind, int]:
  return dict.fromkeys(PEPPOL_ALERT_KINDS, 0)


@dataclass(slots=True)
class PeppolHealthSummary:
  # Set when the check did nothing this run.
  skipped: Literal["email_not_configured"] | None = None
  # Problems the rules see, reported before or not.
  found: dict[PeppolAlertKind, int] = field(default_factory=_per_kind)
  # Problems claimed (reported for the first time) this run.
  claimed: dict[PeppolAlertKind, int] = field(default_factory=_per_kind)
  digest: Literal["sent", "failed", "none"] = "none"
  sender_mails: dict[str, int] = field(default_factory=lambda: {"sent": 0, "failed": 0, "noRecipient": 0})
  # Claims deleted after a failed mail; the next run reports them again.
  released: int = 0
  # New problems over this run's budget, left for the next run.
  deferred: int = 0


def _problem_key(kind: str, ref_id: str) -> str:
  return f"{kind}:{ref_id}"


def _error_text(err: BaseException) -> str:
  message = getattr(err, "message", None)
  return message if isinstance(message, str) else str(err)


def _clip(value: str | None) -> str | None:
  trimmed = js_trim(value) if value is not None else None
  if not trimmed:
    return None
  return f"{trimmed[:DETAIL_MAX]}..." if len(trimmed) > DETAIL_MAX else trimmed


# ── Rules ─────────────────────────────────────────────────────────────────────────────────────────────────────────

_DELIVERY_SELECT = """
  SELECT d.id, d.company_id, d.invoice_id, d.user_id, d.status, d.status_at, d.status_detail, d.terminal_at, d.created_at,
         i.invoice_number AS invoice_number, i.status AS invoice_status, c.id AS customer_id, c.name AS customer_name
  FROM peppol_deliveries d
  JOIN invoices i ON i.id = d.invoice_id
  LEFT JOIN customers c ON c.id = i.customer_id
"""


_INBOUND_SELECT = """
  SELECT id, company_id, provider_document_id, document_type, status, recipient_scheme, recipient_identifier, sender_name,
         last_error, created_at
  FROM peppol_inbound_documents
"""


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any], what: str) -> list[dict[str, Any]]:
  """One bounded read; a failed read raises, like the rest of the rules."""
  try:
    result = await session.execute(text(sql), params)
  except DBAPIError as e:
    raise RuntimeError(f"Failed to read {what}: {pg_error_message(e)}") from e
  return [pg_row(row) for row in result.mappings().all()]


def _as_delivery(row: dict[str, Any]) -> dict[str, Any]:
  """The delivery as the TS's embed read it: `invoice: {invoice_number, status, customer: {name} | null}`."""
  customer = {"name": row["customer_name"]} if row["customer_id"] is not None else None
  delivery = {k: v for k, v in row.items() if k not in ("invoice_number", "invoice_status", "customer_id", "customer_name")}
  delivery["invoice"] = {"invoice_number": row["invoice_number"], "status": row["invoice_status"], "customer": customer}
  return delivery


async def _find_problems(session: AsyncSession, now: datetime) -> list[PeppolProblem]:
  def at(ms_ago: int) -> datetime:
    return now - timedelta(milliseconds=ms_ago)

  failed = await _rows(
    session,
    _DELIVERY_SELECT + "WHERE d.status = 'failed' AND d.terminal_at >= :since ORDER BY d.terminal_at DESC LIMIT :limit",
    {"since": at(FAILED_LOOKBACK_MS), "limit": SCAN_LIMIT_PER_KIND},
    "failed deliveries",
  )
  stuck = await _rows(
    session,
    _DELIVERY_SELECT
    + """WHERE d.status IN ('submitting', 'submission_accepted') AND d.provider_submission_id IS NOT NULL
           AND d.status_at < :before AND d.submitted_at >= :since
         ORDER BY d.status_at DESC LIMIT :limit""",
    {"before": at(STUCK_AFTER_MS), "since": at(DELIVERY_LOOKBACK_MS), "limit": SCAN_LIMIT_PER_KIND},
    "stuck deliveries",
  )
  retry_stuck = await _rows(
    session,
    _DELIVERY_SELECT
    + """WHERE d.status = 'retryable_failure' AND d.status_at < :before AND d.created_at >= :since
           AND i.status IN ('sent', 'overdue')
         ORDER BY d.status_at DESC LIMIT :limit""",
    {"before": at(STUCK_AFTER_MS), "since": at(DELIVERY_LOOKBACK_MS), "limit": SCAN_LIMIT_PER_KIND},
    "retryable deliveries",
  )
  inbound = await _rows(
    session,
    _INBOUND_SELECT + "WHERE status IN ('unrouted', 'failed') AND created_at < :before AND created_at >= :since ORDER BY created_at DESC LIMIT :limit",
    {"before": at(INBOUND_STUCK_AFTER_MS), "since": at(INBOUND_LOOKBACK_MS), "limit": SCAN_LIMIT_PER_KIND},
    "inbound documents",
  )
  # Reported under the same kind: the claim table's CHECK names the kinds, and "an inbound document is stuck" is what the
  # reader needs either way (the digest line carries the status and the hold reason). Terminal rows are left out: the
  # inbound cron pages each one when it goes terminal, and 'xml unavailable' keeps a held row's status.
  held = await _rows(
    session,
    _INBOUND_SELECT
    + """WHERE status IN ('received', 'routed') AND created_at < :before AND created_at >= :since
           AND (last_error IS NULL OR last_error NOT LIKE :terminal)
         ORDER BY created_at DESC LIMIT :limit""",
    {
      "before": at(INBOUND_HELD_AFTER_MS),
      "since": at(INBOUND_HELD_LOOKBACK_MS),
      "terminal": f"{PEPPOL_INBOUND_TERMINAL_PREFIX}%",
      "limit": SCAN_LIMIT_PER_KIND,
    },
    "held inbound documents",
  )
  # Found again by the read re-listing but received before its delivery window: archived and held, not delivered. Whether
  # it goes to the customer's Inkorg now is a person's call, so it is listed.
  held_recovered = await _rows(
    session,
    _INBOUND_SELECT + "WHERE last_error LIKE :prefix AND created_at >= :since ORDER BY created_at DESC LIMIT :limit",
    {"prefix": f"{PEPPOL_INBOUND_HELD_RECOVERED_PREFIX}%", "since": at(INBOUND_LOOKBACK_MS), "limit": SCAN_LIMIT_PER_KIND},
    "held recovered inbound documents",
  )

  def from_delivery(kind: PeppolAlertKind, row: dict[str, Any], since: str) -> PeppolProblem:
    delivery = _as_delivery(row)
    return PeppolProblem(kind, delivery["id"], delivery["company_id"], since, _clip(delivery["status_detail"]), delivery=delivery)

  return [
    *(from_delivery("delivery_failed", row, row["terminal_at"] or row["status_at"]) for row in failed),
    *(from_delivery("delivery_stuck", row, row["status_at"]) for row in stuck),
    *(from_delivery("delivery_retry_stuck", row, row["status_at"]) for row in retry_stuck),
    *(
      PeppolProblem("inbound_unrouted", row["id"], row["company_id"], row["created_at"], _clip(row["last_error"]), inbound=row)
      for row in (*inbound, *held, *held_recovered)
    ),
  ]


# ── Claims ────────────────────────────────────────────────────────────────────────────────────────────────────────


async def _unclaimed(session: AsyncSession, problems: list[PeppolProblem]) -> list[PeppolProblem]:
  """Drop problems an earlier run already claimed, so the run's budget goes to new ones."""
  seen: set[str] = set()
  for kind in PEPPOL_ALERT_KINDS:
    ref_ids = [problem.ref_id for problem in problems if problem.kind == kind]
    for i in range(0, len(ref_ids), IN_CLAUSE_CHUNK):
      chunk = ref_ids[i : i + IN_CLAUSE_CHUNK]
      try:
        rows = await session.execute(text("SELECT ref_id FROM peppol_alerts WHERE kind = :k AND ref_id = ANY(CAST(:ids AS uuid[]))"), {"k": kind, "ids": chunk})
      except DBAPIError as e:
        raise RuntimeError(f"Failed to read Peppol alert claims: {pg_error_message(e)}") from e
      for (ref_id,) in rows.all():
        seen.add(_problem_key(kind, str(ref_id)))
  return [problem for problem in problems if _problem_key(problem.kind, problem.ref_id) not in seen]


async def _claim(session: AsyncSession, problems: list[PeppolProblem]) -> list[PeppolProblem]:
  """One statement: either every new problem is claimed or none is."""
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text("""
          INSERT INTO peppol_alerts (kind, ref_id, company_id)
          SELECT * FROM unnest(CAST(:kinds AS text[]), CAST(:refs AS uuid[]), CAST(:companies AS uuid[]))
          ON CONFLICT (kind, ref_id) DO NOTHING
          RETURNING kind, ref_id
        """),
        {
          "kinds": [problem.kind for problem in problems],
          "refs": [problem.ref_id for problem in problems],
          "companies": [problem.company_id for problem in problems],
        },
      )
      claimed = {_problem_key(kind, str(ref_id)) for kind, ref_id in rows.all()}
  except DBAPIError as e:
    raise RuntimeError(f"Failed to claim Peppol alerts: {pg_error_message(e)}") from e
  return [problem for problem in problems if _problem_key(problem.kind, problem.ref_id) in claimed]


async def _release(session: AsyncSession, problems: list[PeppolProblem], log: Logger) -> int:
  """Delete claims whose mail never went out, so the next run reports them again."""
  released = 0
  for kind in PEPPOL_ALERT_KINDS:
    ref_ids = [problem.ref_id for problem in problems if problem.kind == kind]
    for i in range(0, len(ref_ids), IN_CLAUSE_CHUNK):
      chunk = ref_ids[i : i + IN_CLAUSE_CHUNK]
      try:
        async with session.begin_nested():
          await session.execute(text("DELETE FROM peppol_alerts WHERE kind = :k AND ref_id = ANY(CAST(:ids AS uuid[]))"), {"k": kind, "ids": chunk})
      except DBAPIError as e:
        # The problem stays claimed and is not reported again: say which.
        log.error(  # noqa: TRY400 (create_logger, not logging)
          "peppol health: could not release claims, these problems will not be reported again",
          {"alert": True, "kind": kind, "refIds": chunk, "reason": pg_error_message(e)},
        )
        continue
      released += len(chunk)
  return released


def get_peppol_alert_recipients() -> list[str]:
  """Who gets the team digest: FORTKNOX_PEPPOL_ALERT_RECIPIENTS (comma separated) when set, else the support address.
  Hosted support mail opens a desk ticket, and while the access point reports no delivery status every send ends up in
  the digest as stuck, so hosted sends the digest to named people instead."""
  configured = [address for address in (js_trim(part) for part in settings.PEPPOL_ALERT_RECIPIENTS.split(",")) if "@" in address]
  return configured or [get_support_recipient_email()]


# ── Mails ─────────────────────────────────────────────────────────────────────────────────────────────────────────

KIND_LABEL: dict[PeppolAlertKind, str] = {
  "delivery_failed": "Leverans misslyckades",
  "delivery_stuck": "Leverans utan svar från operatören",
  "delivery_retry_stuck": "Tillfälligt fel som ingen skickat om",
  "inbound_unrouted": "Inkommande dokument har fastnat",
}


def _format_age(since_iso: str, now: datetime) -> str:
  since = js_date_parse(since_iso)
  if since is None:
    return "okänd ålder"
  ms = max(0.0, now.timestamp() * 1000 - since)
  if ms < _HOUR_MS:
    return f"{math.floor(ms / _MINUTE_MS)} min"
  if ms < 2 * _DAY_MS:
    return f"{math.floor(ms / _HOUR_MS)} tim"
  return f"{math.floor(ms / _DAY_MS)} dagar"


async def _load_company_names(session: AsyncSession, company_ids: list[str], log: Logger) -> dict[str, str]:
  names: dict[str, str] = {}
  for i in range(0, len(company_ids), IN_CLAUSE_CHUNK):
    try:
      async with session.begin_nested():
        rows = await session.execute(
          text("SELECT company_id, company_name FROM company_settings WHERE company_id = ANY(CAST(:ids AS uuid[]))"),
          {"ids": company_ids[i : i + IN_CLAUSE_CHUNK]},
        )
    except DBAPIError as e:
      # Names are a courtesy: the digest still carries the company ids.
      log.warn("peppol health: company names unavailable for the digest", {"reason": pg_error_message(e)})
      return names
    for company_id, company_name in rows.all():
      if company_name:
        names[str(company_id)] = company_name
  return names


def _digest_line(problem: PeppolProblem, names: dict[str, str], now: datetime) -> str:
  company = f"{names.get(problem.company_id, 'okänt bolag')} ({problem.company_id})" if problem.company_id else "inget bolag"
  parts = [KIND_LABEL[problem.kind], company]
  if problem.delivery is not None:
    invoice = problem.delivery.get("invoice") or {}
    number = invoice.get("invoice_number")
    parts.append(f"faktura {number if number is not None else 'utan nummer'} (leverans {problem.ref_id})")
  if problem.inbound is not None:
    inbound = problem.inbound
    recipient = (
      f"{inbound['recipient_scheme']}:{inbound['recipient_identifier']}" if inbound["recipient_scheme"] and inbound["recipient_identifier"] else "okänd"
    )
    sender = inbound["sender_name"] if inbound["sender_name"] is not None else "okänd"
    where = f"dokument {problem.ref_id}, {inbound['status']}, mottagare {recipient}, avsändare {sender}"
    parts.append(f"{inbound['document_type']} {inbound['provider_document_id']} ({where})")
  parts.extend([_format_age(problem.since, now), problem.detail if problem.detail is not None else "ingen orsak angiven"])
  return " | ".join(parts)


async def _send_digest(email: EmailService, problems: list[PeppolProblem], names: dict[str, str], now: datetime) -> tuple[bool, str | None]:
  lines = [_digest_line(problem, names, now) for problem in problems]
  count = len(problems)
  subject = f"[{companies_service.get_branding().app_name.lower()} peppol] {count} {'nytt Peppol-problem' if count == 1 else 'nya Peppol-problem'}"
  intro = " ".join(
    [
      f"Peppol-hälsokontrollen hittade {count} {'nytt problem' if count == 1 else 'nya problem'}.",
      *(["Avsändaren av en misslyckad faktura får ett eget mejl."] if any(problem.kind == "delivery_failed" for problem in problems) else []),
    ]
  )
  body_text = "\n".join([intro, "", *(f"- {line}" for line in lines)])
  html = "\n".join([f"<p>{escape_html(intro)}</p>", "<ul>", *(f"<li>{escape_html(line)}</li>" for line in lines), "</ul>"])
  try:
    result = await email.send_email(SendEmailOptions(to=get_peppol_alert_recipients(), subject=subject, text=body_text, html=html))
  except Exception as err:
    return False, _error_text(err)
  return (True, None) if result.success else (False, result.error or "send failed")


type SenderMailOutcome = Literal["sent", "no_recipient", "failed"]


async def _mail_sender(email: EmailService, session: AsyncSession, problem: PeppolProblem) -> tuple[SenderMailOutcome, str | None]:
  delivery = problem.delivery
  if delivery is None:
    return "no_recipient", None
  recipient = await notifications.resolve_member_email(session, delivery["company_id"], delivery["user_id"])
  if not recipient:
    return "no_recipient", None

  # Brand mail (WL-13): the link and the sender follow the company's brand.
  sender = await brand_sender.get_sender_for_company(delivery["company_id"])
  link = f"{brand_sender.get_base_url_for_brand(sender.brand)}/invoices/{delivery['invoice_id']}"
  invoice = delivery.get("invoice") or {}
  number = invoice.get("invoice_number")
  customer_row = invoice.get("customer")
  customer_name = customer_row.get("name") if isinstance(customer_row, dict) else None
  customer = (js_trim(customer_name) if customer_name is not None else "") or None
  reason = problem.detail if problem.detail is not None else "Operatören angav ingen orsak."

  subject = sanitize_subject_line(f"Faktura {number} kunde inte levereras via Peppol" if number else "En faktura kunde inte levereras via Peppol")
  opening = f"Fakturan {number if number is not None else 'utan nummer'}{f' till {customer}' if customer else ''} kunde inte levereras via Peppol."
  action = 'Öppna fakturan och välj "Skicka via Peppol" igen när orsaken är åtgärdad, eller skicka PDF:en till kunden via e-post.'
  body_text = "\n".join([opening, "", f"Orsak: {reason}", "", action, "", link])
  html = "".join(
    [
      f"<p>{escape_html(opening)}</p>",
      f"<p>Orsak: {escape_html(reason)}</p>",
      f"<p>{escape_html(action)}</p>",
      f'<p><a href="{escape_html(link)}">Öppna fakturan</a></p>',
    ]
  )

  result = await email.send_email(
    SendEmailOptions(
      to=recipient,
      subject=subject,
      text=body_text,
      html=html,
      from_name=sender.from_name or None,
      from_address=sender.from_address or None,
      reply_to=sender.reply_to or None,
    )
  )
  return ("sent", None) if result.success else ("failed", result.error or "send failed")


# ── The check ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def run_peppol_health_check(session: AsyncSession, *, now: datetime | None = None, log: Logger | None = None) -> PeppolHealthSummary:
  """One pass over every company. Raises only when the rules or the claim cannot be read or written; mail failures are
  reported in the summary and logged with alert: True."""
  now = now or datetime.now(UTC)
  log = log or create_logger("peppol-health")
  summary = PeppolHealthSummary()

  email = mailer_service.get_email_service()
  if not email.is_configured():
    log.info("peppol health check skipped: no e-mail service configured, nothing claimed")
    summary.skipped = "email_not_configured"
    return summary

  problems = await _find_problems(session, now)
  for problem in problems:
    summary.found[problem.kind] += 1
  if not problems:
    return summary

  # The budget: the oldest new problems first, at most MAX_NEW_PER_RUN.
  fresh = sorted(await _unclaimed(session, problems), key=lambda problem: problem.since)
  batch = fresh[:MAX_NEW_PER_RUN]
  summary.deferred = len(fresh) - len(batch)
  if not batch:
    return summary

  claimed = await _claim(session, batch)
  for problem in claimed:
    summary.claimed[problem.kind] += 1
  if not claimed:
    return summary

  log.info(
    "peppol health: new problems claimed",
    {"problems": [{"kind": problem.kind, "refId": problem.ref_id, "companyId": problem.company_id} for problem in claimed]},
  )

  company_ids = list(dict.fromkeys(problem.company_id for problem in claimed if problem.company_id))
  names = await _load_company_names(session, company_ids, log)
  digest_ok, digest_reason = await _send_digest(email, claimed, names, now)
  if not digest_ok:
    summary.digest = "failed"
    summary.released += await _release(session, claimed, log)
    log.error(
      "peppol health: team digest failed, claims released for the next run",
      {"alert": True, "count": len(claimed), "reason": digest_reason},
    )
    return summary
  summary.digest = "sent"

  for problem in claimed:
    if problem.kind != "delivery_failed":
      continue
    try:
      outcome, reason = await _mail_sender(email, session, problem)
    except PortStub:
      raise
    except Exception as err:
      outcome, reason = "failed", _error_text(err)
    if outcome == "sent":
      summary.sender_mails["sent"] += 1
    elif outcome == "no_recipient":
      # Nobody to mail (the sender left the company or has no address); the team digest already lists the failure, so
      # the claim stays.
      summary.sender_mails["noRecipient"] += 1
      log.info("peppol health: no member address for the sender of a failed delivery", {"deliveryId": problem.ref_id, "companyId": problem.company_id})
    else:
      summary.sender_mails["failed"] += 1
      summary.released += await _release(session, [problem], log)
      log.error(
        "peppol health: sender mail failed, claim released for the next run",
        {"alert": True, "deliveryId": problem.ref_id, "companyId": problem.company_id, "reason": reason},
      )
  return summary
