"""Peppol daily report: one morning e-mail to the operators with the last 24 hours of Peppol traffic (port of
src/lib/invoices/peppol-daily-report.ts; peppol.api.02's cron sends it).

Qvalia's production host has no delivery status yet (neither `/invoices/outgoing/status` nor webhooks), so an accepted
invoice never learns whether it reached the buyer. Until it does, a person checks every send in Qvalia's dashboard, and
this report is the list to check against: each send of the day with its Qvalia integration id, anything that failed, each
company's sends this month against its monthly cap, the companies the plan rule switched on or paused
(peppol_plan_rule), and new requests still waiting, with whether the company pays.

It goes out every day, an empty day included, so a missing report is itself a signal. Recipients come from
FORTKNOX_PEPPOL_DAILY_REPORT_RECIPIENTS (comma separated); without it, or without an e-mail service, the report is
skipped.
"""

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.format import _SV_SHORT_MONTHS, format_currency
from api.common.js_error import js_slice
from api.common.zod import js_trim
from api.companies import service as companies_service
from api.invoices.peppol_access import peppol_send_period_start
from api.invoices.peppol_plan_rule import PEPPOL_PLAN_RULE_ACTOR, peppol_paid_company_ids
from api.mailer import service as mailer_service
from api.mailer.service import SendEmailOptions
from api.mailer.user_text import escape_html
from api.settings import settings

QVALIA_DASHBOARD_URL = "https://app.qvalia.com/#/login"

_FAILED_STATUSES = ["failed", "no_route", "retryable_failure", "business_rejected"]
_STOCKHOLM = ZoneInfo("Europe/Stockholm")


@dataclass(frozen=True, slots=True)
class ReportDelivery:
  id: str
  company_id: str
  status: str
  status_at: datetime
  status_detail: str | None
  submitted_at: datetime | None
  provider_submission_id: str | None
  recipient_scheme: str
  recipient_identifier: str
  invoice_number: str | None
  invoice_total: Any
  invoice_currency: str | None
  customer_name: str | None


@dataclass(frozen=True, slots=True)
class MonthSends:
  company_id: str
  sent: int
  max: int | None


@dataclass(frozen=True, slots=True)
class NewRequest:
  company_id: str
  requested_at: datetime
  paying: bool


@dataclass(frozen=True, slots=True)
class PeppolDailyReport:
  since: datetime
  until: datetime
  sends: list[ReportDelivery] = field(default_factory=list)
  failures: list[ReportDelivery] = field(default_factory=list)
  month: list[MonthSends] = field(default_factory=list)
  # Switched on by the plan rule in the last 24 hours.
  switched_on: list[str] = field(default_factory=list)
  # Paused in the last 24 hours: the plan ended.
  paused: list[str] = field(default_factory=list)
  new_requests: list[NewRequest] = field(default_factory=list)
  open_requests: int = 0
  inbound: int = 0
  names: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PeppolDailyReportSent:
  sends: int
  failures: int
  recipients: int
  sent: Literal[True] = True


@dataclass(frozen=True, slots=True)
class PeppolDailyReportNotSent:
  reason: Literal["no_recipients", "email_not_configured", "send_failed"]
  detail: str | None = None
  sent: Literal[False] = False


type PeppolDailyReportResult = PeppolDailyReportSent | PeppolDailyReportNotSent


def get_peppol_daily_report_recipients() -> list[str]:
  return [address for address in (js_trim(part) for part in settings.PEPPOL_DAILY_REPORT_RECIPIENTS.split(",")) if "@" in address]


async def _rows(session: AsyncSession, label: str, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  try:
    return [dict(row) for row in (await session.execute(text(sql), dict(params))).mappings()]
  except DBAPIError as e:
    raise RuntimeError(f"peppol daily report: {label}: {pg_error_message(e)}") from e


async def _deliveries(session: AsyncSession, label: str, where: str, order: str, params: Mapping[str, Any]) -> list[ReportDelivery]:
  rows = await _rows(
    session,
    label,
    f"""
      SELECT d.id::text AS id, d.company_id::text AS company_id, d.status, d.status_at, d.status_detail, d.submitted_at,
             d.provider_submission_id, d.recipient_scheme, d.recipient_identifier, i.invoice_number,
             i.total AS invoice_total, i.currency AS invoice_currency, c.name AS customer_name
        FROM peppol_deliveries d
        LEFT JOIN invoices i ON i.id = d.invoice_id
        LEFT JOIN customers c ON c.id = i.customer_id
       WHERE {where} ORDER BY {order}, d.id
    """,
    params,
  )
  return [ReportDelivery(**row) for row in rows]


async def build_peppol_daily_report(session: AsyncSession, now: datetime | None = None) -> PeppolDailyReport:
  """Over every company, as the service role read it: only the operators' report may call it."""
  until = now or datetime.now(UTC)
  since = until - timedelta(days=1)

  sends = await _deliveries(session, "sends", "d.provider_submission_id IS NOT NULL AND d.submitted_at >= :since", "d.submitted_at", {"since": since})
  failures = await _deliveries(
    session, "failures", "d.status = ANY(CAST(:statuses AS text[])) AND d.status_at >= :since", "d.status_at", {"statuses": _FAILED_STATUSES, "since": since}
  )
  # The same two halves count_peppol_sends counts: stamped this month, or never stamped and created this month.
  month_sends = await _rows(
    session,
    "month sends",
    """
      SELECT company_id::text AS company_id, count(*) AS sent FROM peppol_deliveries
       WHERE provider_submission_id IS NOT NULL AND coalesce(submitted_at, created_at) >= :month_start
       GROUP BY company_id
    """,
    {"month_start": peppol_send_period_start(until)},
  )
  access = await _rows(
    session,
    "access",
    """
      SELECT company_id::text AS company_id, status, max_sends, requested_at, enabled_at, enabled_by, disabled_at
        FROM peppol_access WHERE status IN ('enabled', 'requested') ORDER BY peppol_access.company_id
    """,
    {},
  )
  inbound = await _rows(session, "inbound", "SELECT count(*) AS n FROM peppol_inbound_documents WHERE created_at >= :since", {"since": since})

  sent_this_month = Counter({row["company_id"]: row["sent"] for row in month_sends})
  enabled = [row for row in access if row["status"] == "enabled"]
  month = sorted(
    (MonthSends(row["company_id"], sent_this_month[row["company_id"]], row["max_sends"]) for row in enabled if sent_this_month[row["company_id"]] > 0),
    key=lambda row: -row.sent,
  )
  switched_on = [
    row["company_id"] for row in enabled if row["enabled_by"] == PEPPOL_PLAN_RULE_ACTOR and row["enabled_at"] is not None and row["enabled_at"] >= since
  ]
  requested = [row for row in access if row["status"] == "requested"]
  # A paused row is `requested` again with the pause stamped in disabled_at.
  paused = [row["company_id"] for row in requested if row["disabled_at"] is not None and row["disabled_at"] >= since]

  fresh = [row for row in requested if row["requested_at"] is not None and row["requested_at"] >= since]
  paying: set[str] = set()
  if fresh:
    try:
      paying = await peppol_paid_company_ids(session, [row["company_id"] for row in fresh])
    except Exception as e:
      raise RuntimeError(f"peppol daily report: paid plans: {pg_error_message(e) if isinstance(e, DBAPIError) else e}") from e
  new_requests = [NewRequest(row["company_id"], row["requested_at"], row["company_id"] in paying) for row in fresh]

  company_ids = list(
    dict.fromkeys(
      [
        *(row.company_id for row in sends),
        *(row.company_id for row in failures),
        *(row.company_id for row in month),
        *switched_on,
        *paused,
        *(row.company_id for row in new_requests),
      ]
    )
  )
  names: dict[str, str] = {}
  if company_ids:
    company_settings = await _rows(
      session,
      "company names",
      "SELECT company_id::text AS company_id, company_name FROM company_settings WHERE company_id = ANY(CAST(:ids AS uuid[]))",
      {"ids": company_ids},
    )
    names = {row["company_id"]: row["company_name"] for row in company_settings if row["company_name"]}

  return PeppolDailyReport(
    since=since,
    until=until,
    sends=sends,
    failures=failures,
    month=month,
    switched_on=switched_on,
    paused=paused,
    new_requests=new_requests,
    open_requests=len(requested),
    inbound=inbound[0]["n"],
    names=names,
  )


def _day(at: datetime) -> str:
  local = at.astimezone(_STOCKHOLM)
  return f"{local.day} {_SV_SHORT_MONTHS[local.month - 1]}"


def _time(at: datetime) -> str:
  return at.astimezone(_STOCKHOLM).strftime("%H:%M")


def _delivery_line(row: ReportDelivery, names: Mapping[str, str], at: datetime | None) -> str:
  buyer = row.customer_name if row.customer_name is not None else "okänd köpare"
  number = row.invoice_number if row.invoice_number is not None else "?"
  return ", ".join(
    [
      f"{_time(at) if at else '--:--'} {names.get(row.company_id, row.company_id)}",
      f"faktura {number} till {buyer} ({row.recipient_scheme}:{row.recipient_identifier})",
      format_currency(row.invoice_total, row.invoice_currency) if row.invoice_total is not None else "belopp saknas",
      f"Qvalia-id {row.provider_submission_id if row.provider_submission_id is not None else 'saknas'}",
    ]
  )


def _failure_line(row: ReportDelivery, names: Mapping[str, str]) -> str:
  detail = f": {js_slice(row.status_detail, 200)}" if row.status_detail else ""
  return f"{_delivery_line(row, names, row.status_at)}, status {row.status}{detail}"


def _month_line(row: MonthSends, names: Mapping[str, str]) -> str:
  cap = "obegränsat" if row.max is None else str(row.max)
  reached = " (gränsen nådd)" if row.max is not None and row.sent >= row.max else ""
  return f"{names.get(row.company_id, row.company_id)}: {row.sent} av {cap}{reached}"


def _request_line(row: NewRequest, names: Mapping[str, str]) -> str:
  plan = "betalar, slås på inom tio minuter" if row.paying else "betalar inte, väntar på ett betalt abonnemang"
  return f"{names.get(row.company_id, row.company_id)}: {plan} ({row.company_id})"


def render_peppol_daily_report(report: PeppolDailyReport) -> tuple[str, str, str]:
  """The mail: (subject, text, html)."""
  names = report.names

  def companies(company_ids: Sequence[str]) -> list[str]:
    return [f"{names.get(company_id, company_id)} ({company_id})" for company_id in company_ids]

  subject = (
    f"[{companies_service.get_branding().app_name.lower()} peppol] Dagsrapport {_day(report.until)}: {len(report.sends)} skickade, {len(report.failures)} fel"
  )

  # (heading, lines, what an empty section says)
  sections: list[tuple[str, list[str], str]] = [
    (
      f"Skickade senaste dygnet ({len(report.sends)})",
      [_delivery_line(row, names, row.submitted_at) for row in report.sends],
      "Inga Peppol-fakturor skickades.",
    ),
    (f"Fel senaste dygnet ({len(report.failures)})", [_failure_line(row, names) for row in report.failures], "Inga fel."),
    ("Skickade denna månad per bolag", [_month_line(row, names) for row in report.month], "Inga sändningar denna månad."),
    (f"Påslagna automatiskt senaste dygnet ({len(report.switched_on)})", companies(report.switched_on), "Inga."),
    (f"Pausade senaste dygnet, abonnemanget slutade ({len(report.paused)})", companies(report.paused), "Inga."),
    (
      f"Nya förfrågningar som väntar ({len(report.new_requests)}, totalt {report.open_requests} öppna)",
      [_request_line(row, names) for row in report.new_requests],
      "Inga nya förfrågningar som väntar.",
    ),
  ]

  period = f"{_day(report.since)} {_time(report.since)} till {_day(report.until)} {_time(report.until)}"
  intro = f"Peppol senaste dygnet, {period}. Mottagna dokument: {report.inbound}."
  reminder = (
    "Qvalia rapporterar ännu inte leveransstatus till oss. Logga in på Qvalias dashboard och kontrollera att varje faktura ovan "
    + f"står som levererad: {QVALIA_DASHBOARD_URL}"
  )

  body_text = "\n".join(
    [
      intro,
      "",
      *(line for heading, lines, empty in sections for line in [heading, *([f"- {item}" for item in lines] or [empty]), ""]),
      reminder,
    ]
  )
  footer = (
    "<p><strong>Qvalia rapporterar ännu inte leveransstatus till oss.</strong> Logga in på "
    + f'<a href="{QVALIA_DASHBOARD_URL}">Qvalias dashboard</a> och kontrollera att varje faktura ovan står som levererad.</p>'
  )
  html = "\n".join(
    [
      f"<p>{escape_html(intro)}</p>",
      *(
        part
        for heading, lines, empty in sections
        for part in (
          f"<h3>{escape_html(heading)}</h3>",
          f"<ul>{''.join(f'<li>{escape_html(line)}</li>' for line in lines)}</ul>" if lines else f"<p>{escape_html(empty)}</p>",
        )
      ),
      footer,
    ]
  )
  return subject, body_text, html


async def send_peppol_daily_report(session: AsyncSession, now: datetime | None = None) -> PeppolDailyReportResult:
  recipients = get_peppol_daily_report_recipients()
  if not recipients:
    return PeppolDailyReportNotSent("no_recipients")
  email = mailer_service.get_email_service()
  if not email.is_configured():
    return PeppolDailyReportNotSent("email_not_configured")

  report = await build_peppol_daily_report(session, now)
  subject, body_text, html = render_peppol_daily_report(report)
  result = await email.send_email(SendEmailOptions(to=recipients, subject=subject, text=body_text, html=html))
  if not result.success:
    return PeppolDailyReportNotSent("send_failed", result.error)
  return PeppolDailyReportSent(sends=len(report.sends), failures=len(report.failures), recipients=len(recipients))
