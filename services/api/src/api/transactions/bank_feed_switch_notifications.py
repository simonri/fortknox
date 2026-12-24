"""The switch campaign's mail: who gets it, when, and the log that keeps any mail from going twice
(bank_switch_notifications; port of src/lib/bank-feed/switch-notifications.ts).

- The daily cron (run_bank_switch_reminder_cron) sends every pending company the announcement once, then one reminder per
  threshold (14, 7, 3 and 1 days before the deadline; a run that missed a day sends the reminder of the threshold it is now
  inside, never two in one day). A mail that went inside a threshold covers it: the announcement of a campaign that starts 5
  days out stands for the 7-day reminder. On the first run after the deadline day, the day the Enable Banking feed stops, one
  final mail, `sunset`: once per company, whatever reminders went before, and nothing after it.
- A company whose only Enable Banking rows are at banks the new provider does not reach (state 'uncovered') gets one mail
  before the deadline: its feed ends then and the bank statement is imported as a file. It is logged as `announcement`. A
  pending company that also banks there gets the same line in its switch mails.
- A byrå nudges one client (send_byra_nudge): the announcement to the client's own owners and admins, at most once per 7 days.
- Nothing is sent unless the campaign is on and OPENPAYMENTS_SWITCH_MAILS=true. The cron still answers the counts.

Recipients are the company's owners and admins who are still members, in the company's brand. Failures are logged and counted,
never raised past one company.
"""

import time
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message, pg_value
from api.common.pdf.number_text import js_date_parse_ms
from api.common.zod import js_trim
from api.mailer import brand_sender
from api.mailer import service as mailer
from api.mailer.bank_switch_templates import (
  BankSwitchEmailData,
  BankSwitchEmailKind,
  generate_bank_switch_email_html,
  generate_bank_switch_email_subject,
  generate_bank_switch_email_text,
)
from api.mailer.service import SendEmailOptions
from api.notifications import service as notifications
from api.transactions import bank_feed_switch_campaign as campaign_state
from api.transactions.bank_feed_cron import SessionFactory
from api.transactions.bank_feed_switch_campaign import SWITCH_REMINDER_DAYS, switch_campaign, switch_days_left, switch_mails_enabled
from api.transactions.bank_feed_switch_link import BANK_FILE_IMPORT_PATH, switch_link_for

type BankSwitchMailKind = Literal["announcement", "reminder_14", "reminder_7", "reminder_3", "reminder_1", "sunset", "byra_nudge"]

BYRA_NUDGE_COOLDOWN_DAYS = 7
"""A byrå may nudge the same client again after this many days."""
SWITCH_REMINDER_RUN_BUDGET_MS = 240_000
"""No company's mail is started later than this into the run (its limit is 300 s): a minute is left for the one started last,
its second ask included. A kill between writing the log row and handing the mail over would lose that mail without a trace."""

_SEND_ATTEMPTS = 2
"""Asks per mail: the second, on an unclear answer, carries the same idempotency key."""
_UNLOGGED_WHEN_UNCLEAR = frozenset({"reminder_1", "sunset", "byra_nudge"})
"""Mails whose log row comes off when the provider's answer stays unclear: nothing follows the last day's reminder or the
sunset mail, and a nudge kept logged would block the byrå for a week."""
_REMINDERS: dict[int, BankSwitchMailKind] = {14: "reminder_14", 7: "reminder_7", 3: "reminder_3", 1: "reminder_1"}

_log = structlog.get_logger("bank-feed/switch-notifications")


def reminder_kind_due(days_left: int, sent: Set[str], last_mail_days_left: int | None = None) -> BankSwitchMailKind | None:
  """reminderKindDue: which reminder a pending company is due, given the days left, the mails it already got and the days that
  were left when its latest announcement or reminder went: the smallest threshold the day is inside, unless its reminder went
  or a later mail already went inside that threshold."""
  due = [threshold for threshold in SWITCH_REMINDER_DAYS if days_left <= threshold]
  if not due:
    return None
  threshold = min(due)
  # The announcement of a short campaign (or a reminder a missed day caught up with) already went inside this threshold: it
  # said the same thing.
  if last_mail_days_left is not None and last_mail_days_left <= threshold:
    return None
  kind = _REMINDERS[threshold]
  return None if kind in sent else kind


def campaign_mail_due(days_left: int, sent: Set[str], last_mail_days_left: int | None = None) -> BankSwitchMailKind | None:
  """campaignMailDue: once the deadline day has gone by, the one final `sunset` mail and nothing else; until then, the
  announcement first, then the reminder of the threshold the day is inside, the deadline day included."""
  if days_left < 0:
    return None if "sunset" in sent else "sunset"
  return reminder_kind_due(days_left, sent, last_mail_days_left) if "announcement" in sent else "announcement"


def uncovered_mail_due(days_left: int, sent: Set[str]) -> BankSwitchMailKind | None:
  """uncoveredMailDue: which mail a company whose banks the new provider does not reach is due: the one announcement, until
  the deadline day. After the deadline the Kopplingar row and the notice line say it."""
  return "announcement" if days_left >= 0 and "announcement" not in sent else None


async def is_byra_managed(session: AsyncSession, company_id: str) -> bool:
  """isByraManaged: whether the company belongs to a byrå team: the mail then says the client's own BankID signs the switch."""
  try:
    async with session.begin_nested():
      kind = await session.execute(
        text("SELECT t.kind FROM companies c JOIN teams t ON t.id = c.team_id WHERE c.id = CAST(:c AS uuid)"), {"c": str(company_id)}
      )
      return kind.scalar_one_or_none() == "byra"
  except DBAPIError:
    return False


async def _company_name(session: AsyncSession, company_id: str) -> str:
  try:
    async with session.begin_nested():
      name = await session.execute(text("SELECT company_name FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
      return js_trim(name.scalar_one_or_none() or "")
  except DBAPIError:
    return ""


async def _settle(session: AsyncSession) -> None:
  """The log row is committed on its own, as Accounted's statement was: a run killed after the send must find it. Inside a
  caller's savepoint it stays with the caller's transaction."""
  if not session.in_nested_transaction():
    await session.commit()


def _email_kind(kind: BankSwitchMailKind, uncovered_only: bool) -> BankSwitchEmailKind:
  if uncovered_only:
    return "uncovered"
  if kind == "sunset":
    return "sunset"
  return "announcement" if kind in ("announcement", "byra_nudge") else "reminder"


async def _compose(session: AsyncSession, company_id: str, kind: BankSwitchMailKind, state: Mapping[str, Any], recipients: list[str]) -> SendEmailOptions:
  sender = await brand_sender.get_sender_for_company(company_id)
  # A company with nothing to switch is told about the banks the new provider does not reach, and led to the file import.
  uncovered_only = not state["pending"]
  base = brand_sender.get_base_url_for_brand(sender.brand)
  uncovered_banks = [u["bank_name"] for u in state["uncovered"] if u["bank_name"]]
  data = BankSwitchEmailData(
    kind=_email_kind(kind, uncovered_only),
    bank_names=uncovered_banks if uncovered_only else [p["bank_name"] for p in state["pending"] if p["bank_name"]],
    uncovered_bank_names=[] if uncovered_only else uncovered_banks,
    deadline=state["deadline"],
    days_left=state["days_left"],
    switch_url=f"{base}{BANK_FILE_IMPORT_PATH}" if uncovered_only else switch_link_for(state, base),
    company_name=await _company_name(session, company_id),
    byra_managed=await is_byra_managed(session, company_id),
  )
  return SendEmailOptions(
    to=recipients,
    subject=generate_bank_switch_email_subject(data),
    html=generate_bank_switch_email_html(data),
    text=generate_bank_switch_email_text(data),
    from_name=sender.from_name or None,
    from_address=sender.from_address or None,
    reply_to=sender.reply_to or None,
    idempotency_key=f"bank-switch:{company_id}:{kind}:{state['days_left']}",
  )


async def _send_once(service: mailer.EmailService, mail: SendEmailOptions) -> tuple[Literal["sent", "refused", "unclear"], str | None]:
  """One ask of the provider, read as sent, refused (nothing went out) or unclear (it may have), with the reason."""
  try:
    result = await service.send_email(mail)
  except Exception as error:
    # Raised while the request was out: the provider may have taken it.
    return "unclear", str(error)
  if result.success:
    return "sent", None
  return ("refused" if result.outcome_unknown is False else "unclear"), result.error


async def _unlog(session: AsyncSession, log_id: Any, company_id: str, kind: BankSwitchMailKind, log: Any) -> None:
  try:
    async with session.begin_nested():
      await session.execute(text("DELETE FROM bank_switch_notifications WHERE id = :id"), {"id": log_id})
  except DBAPIError as error:
    log.error(  # noqa: TRY400 - logged as the TS log.error did
      "bank switch mail not sent but stays logged as sent; it will not be tried again", companyId=company_id, kind=kind, message=pg_error_message(error)
    )
    return
  await _settle(session)


async def send_bank_switch_mail(
  session: AsyncSession, *, company_id: str, kind: BankSwitchMailKind, state: Mapping[str, Any], log: Any = _log
) -> dict[str, Any]:
  """sendBankSwitchMail: send one campaign mail to a company's owners and admins and log it: {outcome ('sent' | 'no_recipient' |
  'not_configured' | 'failed'), recipients, reason?}. The caller has already decided that the mail is due; this never checks the
  flags.

  The log row is what the next run reads to know the mail went, so it is written and committed first. After the send:

  - sent: the row stays;
  - refused (outcome_unknown False: nothing went out): the row comes off and the next run tries again;
  - no clear answer, or an exception while the request was out: asked once more at once with the same idempotency key, which
    the provider answers with the first request's result. Still unclear, the mail may or may not have gone. The announcement
    and the reminders at 14, 7 and 3 days keep the row (never twice; a later mail of the campaign follows). The reminder of
    the last day and the sunset mail lose it and go again on the next run: nothing follows them, and a mail twice costs less
    than a company never told its bank feed stops. A byrå's nudge loses it too, or the byrå could not ask again for a week.

  Two runs at the very same moment both read the log before either writes it; the idempotency key covers that case at the
  provider: the same company, kind and day is one mail there."""
  try:
    service = mailer.get_email_service()
    if not service.is_configured():
      return {"outcome": "not_configured", "recipients": 0}
    recipients = await notifications.resolve_company_admin_emails(session, company_id)
    if not recipients:
      return {"outcome": "no_recipient", "recipients": 0}
    mail = await _compose(session, company_id, kind, state, recipients)
    try:
      async with session.begin_nested():
        inserted = await session.execute(
          text("INSERT INTO bank_switch_notifications (company_id, kind, recipient_count) VALUES (CAST(:c AS uuid), :k, :n) RETURNING id"),
          {"c": str(company_id), "k": kind, "n": len(recipients)},
        )
        log_id = inserted.scalar_one()
    except DBAPIError as error:
      # Without the row nothing would stop the next run from sending again.
      reason = pg_error_message(error)
      log.error("bank switch mail not sent: its log row could not be written", companyId=company_id, kind=kind, message=reason)  # noqa: TRY400
      return {"outcome": "failed", "recipients": len(recipients), "reason": reason}
    await _settle(session)

    for _attempt in range(_SEND_ATTEMPTS):
      answer, reason = await _send_once(service, mail)
      if answer != "unclear":
        break
    if answer == "sent":
      return {"outcome": "sent", "recipients": len(recipients)}

    # The one mail to a company with nothing to switch has nothing after it either.
    unlogged_when_unclear = kind in _UNLOGGED_WHEN_UNCLEAR or not state["pending"]
    if answer == "refused" or unlogged_when_unclear:
      await _unlog(session, log_id, company_id, kind, log)
    if answer == "refused":
      log.warning("bank switch mail not sent", companyId=company_id, kind=kind, reason=reason)
    elif unlogged_when_unclear:
      log.error(
        "bank switch mail got no clear answer twice; the next run sends it again, so it may arrive twice", companyId=company_id, kind=kind, reason=reason
      )
    else:
      log.error(
        "bank switch mail got no clear answer twice; it stays logged as sent so it never goes twice, and a later mail of the campaign follows",
        companyId=company_id,
        kind=kind,
        reason=reason,
      )
    return {"outcome": "failed", "recipients": len(recipients), "reason": reason}
  except Exception as error:
    log.error("bank switch mail failed", companyId=company_id, kind=kind, message=str(error))  # noqa: TRY400 - logged as the TS log.error did
    return {"outcome": "failed", "recipients": 0, "reason": str(error)}


async def last_byra_nudge_at(session: AsyncSession, company_id: str) -> str | None:
  """lastByraNudgeAt: when the byrå last nudged this client, or None."""
  sent_at = await session.execute(
    text("SELECT max(sent_at) FROM bank_switch_notifications WHERE company_id = CAST(:c AS uuid) AND kind = 'byra_nudge'"), {"c": str(company_id)}
  )
  return pg_value(sent_at.scalar_one())


def byra_nudge_allowed(last_sent_at: str | None, now: datetime | None = None) -> bool:
  """byraNudgeAllowed: whether a byrå may nudge the client now: not within BYRA_NUDGE_COOLDOWN_DAYS of the last nudge."""
  last = js_date_parse_ms(last_sent_at) if last_sent_at else None
  if last is None:
    return True
  return (now or datetime.now(UTC)).timestamp() * 1000 - last >= BYRA_NUDGE_COOLDOWN_DAYS * 86_400_000


async def send_byra_nudge(
  session: AsyncSession, *, company_id: str, state: Mapping[str, Any] | None, now: datetime | None = None, log: Any = _log
) -> dict[str, Any]:
  """sendByraNudge: a byrå's "Be kunden koppla" for one client: the announcement to the client's owners and admins, logged as
  byra_nudge, refused inside the cooldown: send_bank_switch_mail's answer, or outcome 'recently_sent' or 'not_pending', with
  last_sent_at. The caller has checked the byrå's right to act on the client and that the mails are switched on."""
  if not state or state["state"] != "pending":
    return {"outcome": "not_pending", "recipients": 0, "last_sent_at": None}
  last_sent_at = await last_byra_nudge_at(session, company_id)
  if not byra_nudge_allowed(last_sent_at, now):
    return {"outcome": "recently_sent", "recipients": 0, "last_sent_at": last_sent_at}
  result = await send_bank_switch_mail(session, company_id=company_id, kind="byra_nudge", state=state, log=log)
  return {**result, "last_sent_at": last_sent_at}


@dataclass(slots=True)
class _SentMails:
  kinds: set[str]
  last_days_left: int | None = None
  """Days left to the deadline when the latest announcement or reminder went; None when none did."""


async def _sent_mails_by_company(session: AsyncSession, company_ids: Sequence[str], deadline: str) -> dict[str, _SentMails]:
  rows = await session.execute(
    text("SELECT company_id::text AS company_id, kind, sent_at FROM bank_switch_notifications WHERE company_id = ANY(CAST(:ids AS uuid[]))"),
    {"ids": list(company_ids)},
  )
  result: dict[str, _SentMails] = {}
  for row in rows:
    entry = result.setdefault(row.company_id, _SentMails(set()))
    entry.kinds.add(row.kind)
    if row.kind == "announcement" or row.kind.startswith("reminder_"):
      days_left = switch_days_left(deadline, row.sent_at)
      entry.last_days_left = days_left if entry.last_days_left is None else min(entry.last_days_left, days_left)
  return result


def _count(result: dict[str, Any], state: Mapping[str, Any], kind: BankSwitchMailKind, outcome: str) -> None:
  if outcome == "sent":
    result["sent"]["uncovered" if state["state"] == "uncovered" else kind if kind in ("announcement", "sunset") else "reminder"] += 1
  elif outcome in ("no_recipient", "not_configured"):
    result["skipped"][outcome] += 1
  else:
    result["failed"] += 1


async def run_bank_switch_reminder_cron(sessions: SessionFactory, log: Any, *, started_at: float | None = None, now: datetime | None = None) -> dict[str, Any]:
  """runBankSwitchReminderCron: where every admitted company stands, then the announcement or the due reminder for each
  pending one, when the mails are switched on; the summary an operator can read. `started_at` (epoch milliseconds) is where
  its time budget counts from. `skipped.already` counts the companies nothing is due for, `not_reached` the ones the time
  budget did not reach (tomorrow's run sends what is then due), `totals` the operators' counter, when it answered."""
  deadline_ms = (time.time() * 1000 if started_at is None else started_at) + SWITCH_REMINDER_RUN_BUDGET_MS
  campaign = switch_campaign()
  result: dict[str, Any] = {
    "campaign": campaign["on"],
    "mails": campaign["on"] and switch_mails_enabled(),
    "deadline": campaign["deadline"],
    "days_left": None,
    "companies": {"pending": 0, "uncovered": 0, "done": 0},
    "sent": {"announcement": 0, "reminder": 0, "sunset": 0, "uncovered": 0},
    "skipped": {"no_recipient": 0, "not_configured": 0, "already": 0},
    "failed": 0,
    "not_reached": 0,
    "totals": None,
  }
  if not campaign["on"]:
    return result

  async with sessions() as session:
    states = await campaign_state.switch_states_for_companies(session, None, now=now)
    for state in states.values():
      result["companies"][state["state"]] += 1
      if state["state"] == "pending":
        result["days_left"] = state["days_left"]
    try:
      async with session.begin_nested():
        result["totals"] = await campaign_state.bank_switch_progress_totals(session)
    except Exception as error:
      log.warning("bank switch progress totals unavailable", message=str(error))
    # The pending companies first, then the ones whose banks the new provider does not reach: a run short of time reaches the
    # switch mails first.
    to_mail = [(company_id, state) for wanted in ("pending", "uncovered") for company_id, state in states.items() if state["state"] == wanted]
    if not result["mails"] or not to_mail:
      return result
    sent_by_company = await _sent_mails_by_company(session, [company_id for company_id, _ in to_mail], campaign["deadline"])

  for index, (company_id, state) in enumerate(to_mail):
    if time.time() * 1000 >= deadline_ms:
      result["not_reached"] = len(to_mail) - index
      # Their mail waits a day: tomorrow's run sends what is due then.
      log.error("bank switch reminders ran out of time before every company was reached", notReached=result["not_reached"], reached=index)
      break
    sent = sent_by_company.get(company_id) or _SentMails(set())
    kind = (
      uncovered_mail_due(state["days_left"], sent.kinds)
      if state["state"] == "uncovered"
      else campaign_mail_due(state["days_left"], sent.kinds, sent.last_days_left)
    )
    if kind is None:
      result["skipped"]["already"] += 1
      continue
    async with sessions() as session:
      outcome = await send_bank_switch_mail(session, company_id=company_id, kind=kind, state=state, log=log)
      await session.commit()
    _count(result, state, kind, outcome["outcome"])
  return result
