"""Every report an agent files through gnubok_feedback becomes a support ticket (port of
src/lib/events/handlers/agent-feedback-relay-handler.ts), so it is read and answered instead of waiting for the weekly
event_log triage. The chat's thumbs-up/down (actor_type 'user') carries no text and stays telemetry, as does praise
without a suggestion.

Best effort: a failed relay raises to the event bus, which logs it as an error with the event type and this consumer's
name and keeps it from the feedback call (api.events.bus); the report is still in event_log, where the weekly loop reads
it.
"""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.companies.branding_config import get_branding
from api.events.consumers import ConsumerEvent, EventConsumer, EventConsumerContext, event_consumer
from api.events.types import AgentFeedback
from api.mailer.service import SendEmailOptions, get_email_service
from api.settings import settings

log = create_logger("agent-feedback-relay")

_STOCKHOLM = ZoneInfo("Europe/Stockholm")
_MONTHS_SV = ("januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti", "september", "oktober", "november", "december")


def agent_feedback_recipient() -> str | None:
  """Where agent feedback is relayed: the support address the in-app support form already writes to, where the desk
  turns each mail into a ticket. Off unless AGENT_FEEDBACK_RELAY=true AND SUPPORT_RECIPIENT_EMAIL is set: the branding
  default is the vendor's own address, so a self-hosted install that set only the flag would otherwise mail its
  customers' reports to the vendor."""
  if settings.AGENT_FEEDBACK_RELAY.strip().lower() != "true":
    return None
  return settings.SUPPORT_RECIPIENT_EMAIL.strip() or None


def is_relay_worthy(feedback: AgentFeedback) -> bool:
  """Worth a ticket: anything negative or neutral, and praise that carries a suggestion."""
  if feedback.actor_type == "user":
    return False
  return feedback.sentiment != "positive" or bool((feedback.suggestion or "").strip())


def _or_dash(value: str | None) -> str:
  return value if value is not None else "-"


def _escape_html(value: str) -> str:
  return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _swedish_day_month(now: datetime) -> str:
  """`toLocaleDateString('sv-SE', {timeZone: 'Europe/Stockholm', day: 'numeric', month: 'long'})`: "5 december"."""
  local = now.astimezone(_STOCKHOLM)
  return f"{local.day} {_MONTHS_SV[local.month - 1]}"


def compose_agent_feedback_mail(feedback: AgentFeedback, *, email: str, company_name: str | None, now: datetime | None = None) -> dict[str, str]:
  """The relay speaks the in-app support form's format (/support/contact): "Från:", "User ID:" and "Ämne:" lines that
  the desk reads as an app ticket, with the reply going to the person, plus "Källa: agent-feedback" so the desk labels it
  apart from what a person typed into the support dialog."""
  company = company_name if company_name is not None else feedback.company_id
  # The desk mails replies as "Re: <subject>", so this is what the customer reads: plain words, not a tool name.
  subject = f"Din AI-agents rapport till {get_branding().app_name} ({company})"[:180]
  facts = [
    f"Företag: {company} ({feedback.company_id})",
    f"Verktyg: {_or_dash(feedback.tool_name)} · Skill: {_or_dash(feedback.skill_slug)} · Sentiment: {feedback.sentiment}",
    f"Klient: {feedback.actor_label if feedback.actor_label is not None else '-'} ({feedback.actor_type})",
    *([f"Session: {feedback.session_id}"] if feedback.session_id else []),
  ]
  when = _swedish_day_month(now or datetime.now(UTC))
  label = feedback.actor_label if feedback.actor_label is not None else "okänd klient"
  body = "\n".join(
    [
      # The person did not write this, so a reply that just answers it reads as unprompted.
      f"Skickat {when} av kundens AI-agent ({label}) via feedbackverktyget, inte skrivet av personen själv. Börja svaret med att det gäller agentens rapport.",
      "",
      feedback.context.strip(),
      *(["", "Förslag:", feedback.suggestion.strip()] if feedback.suggestion else []),
      "",
      "---",
      *facts,
    ]
  )
  mail_text = f"Från: {email}\nUser ID: {feedback.user_id}\nÄmne: {subject}\nKälla: agent-feedback\n\n{body}"
  html = f'<pre style="white-space:pre-wrap;font-family:inherit">{_escape_html(mail_text)}</pre>'
  return {"subject": subject, "text": mail_text, "html": html}


async def relay_agent_feedback(feedback: AgentFeedback, session: AsyncSession | None) -> None:
  """The agent.feedback handler."""
  to = agent_feedback_recipient()
  if not to or not is_relay_worthy(feedback):
    return
  email = get_email_service()
  if not email.is_configured():
    return
  if session is None:
    from api.worker import AsyncSessionMaker

    async with AsyncSessionMaker() as own:
      await _relay(feedback, own, to)
    return
  await _relay(feedback, session, to)


async def _relay(feedback: AgentFeedback, session: AsyncSession, to: str) -> None:
  try:
    async with session.begin_nested():
      reporter = (await session.execute(text("SELECT email FROM users WHERE id::text = :id"), {"id": feedback.user_id})).first()
  except Exception as error:
    # A failed lookup is not "no email": the report would never reach the desk.
    raise RuntimeError(f"agent feedback relay: reporter lookup failed: {error}") from error
  try:
    async with session.begin_nested():
      company = (await session.execute(text("SELECT name FROM companies WHERE id::text = :id"), {"id": feedback.company_id})).first()
  except Exception:
    # The TS read only the data half of this lookup: a failed read names the company by its id.
    company = None
  sender = reporter.email if reporter is not None else None
  if not sender:
    log.warn("agent feedback not relayed: reporter has no email", {"company": feedback.company_id})
    return
  mail = compose_agent_feedback_mail(feedback, email=sender, company_name=company.name if company is not None else None)
  sent = await get_email_service().send_email(
    SendEmailOptions(
      to=to,
      subject=f"[{get_branding().app_name.lower()} support] {mail['subject']}",
      reply_to=sender,
      text=mail["text"],
      html=mail["html"],
    )
  )
  if not sent.success:
    raise RuntimeError(f"agent feedback relay: send failed: {sent.error or 'unknown'}")


async def _handle(event: ConsumerEvent, ctx: EventConsumerContext, session: AsyncSession | None) -> None:
  await relay_agent_feedback(event.payload, session)  # type: ignore[arg-type]


AGENT_FEEDBACK_RELAY_CONSUMER: EventConsumer = event_consumer(id="agent-feedback-relay", owner="agent", event_types=["agent.feedback"], handle=_handle)
"""An agent's gnubok_feedback report becomes a support ticket."""
