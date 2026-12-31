"""The company question (M6): asked when a multi-company sender has no live pin and no default, answered with a reply button, a list row
or a typed digit. The answer pins the conversation's company for 8 sliding hours. Port of
src/extensions/general/whatsapp-inbox/lib/company-question.ts.

While the question is open the receipt rows are parked as whatsapp_messages with processing_status 'skipped' and error_message
'staged_awaiting_company'; nothing is uploaded, because a document cannot enter the company-scoped WORM archive before a company
exists. The rows are the staged refs: media stays downloadable for as long as Meta serves the id, which can only be asked.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import error_message
from api.common.logger import create_logger
from api.parties.collation import sv_key
from api.transactions.payments.order_release import keep_written
from api.whatsapp import graph_api, repository
from api.whatsapp.conversation import (
  COMPANY_CHOICE_EXPIRED,
  COMPANY_PIN_TTL,
  NO_COMPANY_OPTIONS,
  STAGED_AWAITING_COMPANY,
  STAGED_MEDIA_MAX_AGE,
  ConversationPatch,
  update_conversation,
)
from api.whatsapp.graph_api import MAX_LIST_ROWS, MAX_REPLY_BUTTONS, ChoiceOption, MediaFound, ReplyBase
from api.whatsapp.messages import Template, bot_copy
from api.whatsapp.rows import Conversation, ConversationContext, PhoneLink, iso_ms

log = create_logger("whatsapp-inbox/company-question")

# Defensive ceiling on the numbered text list (more than 10 companies).
_MAX_NUMBERED_OPTIONS: Final = 30
# M19 (no company to file into) goes out at most once per this window per conversation: every parked row of a burst walks through the
# no-options branch, and five photos must not earn five identical replies.
_NO_OPTIONS_NOTICE_WINDOW: Final = timedelta(minutes=10)
# Parked rows probed per drain: a ceiling on the Graph round trips one drain can spend, not a working limit. What it leaves parked the
# next drain or the sweep's orphan pass picks up, oldest first.
_MAX_PROBED_ROWS: Final = 10

type CompanyChoiceVia = Literal["button", "list", "numbered"]


@dataclass(frozen=True, slots=True)
class CompanyOption:
  id: str
  name: str


async def load_company_options(session: AsyncSession, user_id: UUID) -> list[CompanyOption] | None:
  """The live companies the linked user may send receipts to, alphabetical (stable digits). None when the query failed: a transient
  error must read as "unknown", never as "no memberships", or the caller parks receipts behind a question that can never be asked."""
  companies = await repository.read_receipt_companies(session, user_id)
  if companies.error:
    log.warn("company options query failed", {"error": companies.error["message"]})
    return None
  options = [CompanyOption(id=str(row["id"]), name=row["name"] if row["name"] is not None else "Företag") for row in companies.rows]
  key = await sv_key((option.name for option in options), session)
  return sorted(options, key=lambda option: key(option.name))[:_MAX_NUMBERED_OPTIONS]


type AskCompanyQuestionOutcome = Literal["asked", "not_asked", "no_options", "transient_error"]
"""How an ask attempt ended.

- asked: this caller sent the question; the rows stay staged for the answer.
- not_asked: lost the guarded transition or the send failed; the episode is owned elsewhere, or the next receipt asks again. The rows
  stay staged.
- no_options: fewer than 2 companies exist, so no question can help; the staged rows are marked no_company_options and M19 told the
  sender to fix the linking in the app. Terminal by design.
- transient_error: the options could not be loaded; the caller must release its row back to 'received' so the sweep retries it."""


async def ask_company_question(
  session: AsyncSession, *, conversation: Conversation, link: PhoneLink, to: str, reply: ReplyBase, staged_count: int
) -> AskCompanyQuestionOutcome:
  """Ask the company question once per open episode; `staged_count` is how many receipts wait on the answer. The guarded transition makes
  concurrent workers of one burst produce exactly one M6: the losers stage silently.

  The state is committed before the send (a fast tap, handled on another connection, must find it) and rolled back when the send fails:
  sends never raise, so without the rollback the conversation would stay parked on a question the user never received, with the guard
  suppressing every later ask.

  Reply buttons (up to 3) or a list (up to 10), then the numbered text when Meta rejects the interactive payload, under the same
  template. A typed digit is accepted whenever the options are open, whichever way the question was asked."""
  where = {"conversationId": str(conversation.id)}
  options = await load_company_options(session, link.user_id)
  if options is None:
    return "transient_error"
  if len(options) < 2:
    log.warn("company question requested with fewer than 2 options", where)
    await repository.mark_parked_messages(session, conversation.id, parked=STAGED_AWAITING_COMPANY, marker=NO_COMPANY_OPTIONS)
    since = datetime.now(UTC) - _NO_OPTIONS_NOTICE_WINDOW
    if not await repository.template_sent_since(session, conversation.id, Template.M19_NO_COMPANY, since):
      await graph_api.send_text(session, to=to, body=bot_copy("sv").m19_no_company(), template=Template.M19_NO_COMPANY, reply=reply)
    return "no_options"

  asked_at = iso_ms(datetime.now(UTC))
  question: ConversationContext = {
    **conversation.context,
    "company_options": [{"id": option.id, "name": option.name} for option in options],
    "pending_question": {"type": "company", "inbox_item_id": None, "asked_at": asked_at},
  }
  won = await repository.open_company_question(session, conversation.id, question)
  if won.first is None:
    return "not_asked"
  await keep_written(session)

  copy, template = bot_copy("sv"), Template.M6_COMPANY_QUESTION
  body = copy.m6_company_question(count=staged_count)
  numbered = copy.m6_company_question_numbered(count=staged_count, options=[option.name for option in options])
  choices = [ChoiceOption(id=option.id, title=option.name) for option in options]
  if len(options) <= MAX_REPLY_BUTTONS:
    sent = await graph_api.send_reply_buttons(session, to=to, body=body, buttons=choices, template=template, reply=reply)
  elif len(options) <= MAX_LIST_ROWS:
    sent = await graph_api.send_list(session, to=to, body=body, button_label="Välj företag", rows=choices, template=template, reply=reply)
  else:
    sent = await graph_api.send_text(session, to=to, body=numbered, template=template, reply=reply)

  if sent.failure == "http_rejected" and len(options) <= MAX_LIST_ROWS:
    # Nothing reached the phone, so the same question goes out as plain text. Only on a rejection: after a transport error Meta may have
    # delivered the interactive message, and a resend would put a second question on the phone.
    log.warn("company question interactive send rejected; falling back to numbered text", {**where, "errorDetail": sent.error_detail})
    sent = await graph_api.send_text(session, to=to, body=numbered, template=template, reply=reply)
  if sent.ok:
    return "asked"

  def undone(current: Conversation, context: ConversationContext) -> ConversationPatch | None:
    # Only our own question is rolled back; a newer one is left alone.
    if current.state != "awaiting_company" or (context.get("pending_question") or {}).get("asked_at") != asked_at:
      return None
    context.pop("company_options", None)
    context.pop("pending_question", None)
    return {"state": "idle" if conversation.state == "awaiting_company" else conversation.state, "context": context}

  await update_conversation(session, Conversation.of(won.first), undone)
  log.warn("company question send failed; question rolled back", {**where, "failure": sent.failure})
  return "not_asked"


@dataclass(frozen=True, slots=True)
class DrainedParkedRows:
  # Parked rows re-opened for processing (run through the kick).
  reopened_ids: list[UUID]
  # Parked rows Meta no longer serves the media for, stamped expired instead of released.
  expired_count: int
  # One of the writes failed. Its rows are still parked; the sweep's orphan pass re-opens them once the company question is closed, so
  # callers log and carry on rather than undoing the answer that was already applied.
  failed: bool


async def _probe_staged_media(media_id: str, context: dict[str, Any]) -> Literal["live", "gone", "unknown"]:
  """What Meta says about one parked row's media right now. 'unknown' is the answer to every failure that is not about the file: the
  row keeps waiting rather than being destroyed by our own outage."""
  try:
    lookup = await graph_api.lookup_media(media_id)
  except Exception as err:
    log.warn("drain: media lookup errored; the row stays parked", {**context, "error": error_message(err)})
    return "unknown"
  if isinstance(lookup, MediaFound):
    return "live"
  if graph_api.is_media_gone(lookup.status):
    log.info("drain: Meta no longer serves this parked receipt", {**context, "status": lookup.status})
    return "gone"
  log.warn("drain: media lookup inconclusive; the row stays parked", {**context, "status": lookup.status})
  return "unknown"


async def drain_parked_rows(session: AsyncSession, conversation_id: UUID) -> DrainedParkedRows:
  """Re-open the receipts parked behind a company question, the one way every drain does (the answer, the single live company, the
  sweep's orphan pass). A row is released only when Meta says it still serves the file:

   - past STAGED_MEDIA_MAX_AGE: stamped expired without a round trip;
   - 400/404 on the probe: stamped expired and counted for the one notice the caller sends;
   - 2xx: released;
   - anything else: left parked for the next pass.

  Every write is guarded on the staged marker, so a second drain finds nothing new to expire and the notice goes out once."""
  where = {"conversationId": str(conversation_id)}
  cutoff = datetime.now(UTC) - STAGED_MEDIA_MAX_AGE
  parked = STAGED_AWAITING_COMPANY
  expired = await repository.mark_parked_messages(session, conversation_id, parked=parked, marker=COMPANY_CHOICE_EXPIRED, before=cutoff)
  if expired.error:
    log.error("drain: expiry stamp failed; stale rows stay parked for the next drain", expired.error, where)

  candidates = await repository.read_parked_messages(session, conversation_id, parked=parked, since=cutoff, limit=_MAX_PROBED_ROWS)
  if candidates.error:
    log.error("drain: parked row scan failed; the sweep orphan pass retries it", candidates.error, where)

  live: list[UUID] = []
  gone: list[UUID] = []
  for row in candidates.rows:
    # A parked row with no media id is nothing Meta can withhold (a caption row).
    verdict = await _probe_staged_media(row["media_id"], {**where, "messageId": str(row["id"])}) if row["media_id"] else "live"
    if verdict != "unknown":
      (live if verdict == "live" else gone).append(row["id"])

  failed = bool(expired.error or candidates.error)
  expired_count = len(expired.rows)
  if gone:
    stamped = await repository.update_parked_messages(session, gone, parked=parked, status="skipped", marker=COMPANY_CHOICE_EXPIRED)
    if stamped.error:
      failed = True
      log.error("drain: probe expiry stamp failed; rows stay parked for the next drain", stamped.error, where)
    expired_count += len(stamped.rows)

  # Independent of the stamps: a failed stamp must not also withhold the rows that are recoverable.
  reopened: list[UUID] = []
  if live:
    released = await repository.update_parked_messages(session, live, parked=parked, status="received", marker=None)
    if released.error:
      failed = True
      log.error("drain: re-open failed; the sweep orphan pass retries it", released.error, where)
    released_ids = {row["id"] for row in released.rows}
    reopened = [message_id for message_id in live if message_id in released_ids]

  return DrainedParkedRows(reopened_ids=reopened, expired_count=expired_count, failed=failed)


async def notify_expired_parked_rows(session: AsyncSession, *, to: str, reply: ReplyBase, expired_count: int) -> None:
  """Tell the sender which parked receipts could not be recovered. Sent at the drain, never from the sweep's own passes: the drain runs
  on an inbound message, so the 24h service window is open. Best effort: the rows it describes are already terminal."""
  if expired_count <= 0:
    return
  body = bot_copy("sv").m20_receipts_expired(count=expired_count)
  sent = await graph_api.send_text(session, to=to, body=body, template=Template.M20_RECEIPTS_EXPIRED, reply=reply)
  if not sent.ok:
    conversation_id = str(reply.conversation_id) if reply.conversation_id else None
    log.warn("expired-receipts notice not delivered", {"conversationId": conversation_id, "expiredCount": expired_count, "failure": sent.failure})


@dataclass(frozen=True, slots=True)
class AppliedCompanyChoice:
  company_id: UUID
  company_name: str
  # Parked message rows re-opened for processing (run through the kick).
  staged_message_ids: list[UUID]


type RejectedCompanyChoice = Literal["invalid_option", "not_member", "lookup_failed", "already_applied"]
"""invalid_option: a typed digit outside the numbered range, an ordinary typo the caller re-prompts for. The others are stale or forged
payloads and races: silence."""


async def apply_company_choice(
  session: AsyncSession, *, conversation: Conversation, link: PhoneLink, choice: str | int, via: CompanyChoiceVia, to: str, reply: ReplyBase
) -> AppliedCompanyChoice | RejectedCompanyChoice:
  """Apply a company answer: the button's or row's company id, or a typed digit. Validates membership, pins the company for 8h, confirms,
  re-opens the parked rows and arms the combined ack.

  The open question, not the conversation state, is what is claimed: company_options are deleted by the winning write, so a double tap
  delivered in parallel confirms exactly once, and a late answer (the 48h TTL reset the state but kept the options) still lands."""
  where = {"conversationId": str(conversation.id)}
  options: list[dict[str, str]] = conversation.context.get("company_options") or []
  if not options:
    return "already_applied"
  if isinstance(choice, int):
    if not 1 <= choice <= len(options):
      return "invalid_option"
    chosen = options[choice - 1]["id"]
  else:
    chosen = choice

  # Defense in depth: the company must be one the sender belongs to and still be live, whatever the payload claimed. A failed query is
  # not a missing membership: treating it as one silently drops the answer.
  membership = await repository.find_receipt_membership(session, link.user_id, chosen)
  if membership.error:
    log.error("company choice membership lookup failed", membership.error, where)
    return "lookup_failed"
  if membership.first is None:
    log.warn("company choice rejected: sender is not a member", where)
    return "not_member"
  company_id: UUID = membership.first["company_id"]

  known = next((option["name"] for option in options if option["id"] == chosen), None)
  company_name = known or await repository.read_company_name(session, company_id) or "Företag"

  now = datetime.now(UTC)

  def answered(_current: Conversation, context: ConversationContext) -> ConversationPatch | None:
    # Whoever deletes company_options first owns the answer.
    if not context.pop("company_options", None):
      return None
    context.pop("pending_question", None)
    context["pin_expires_at"] = iso_ms(now + COMPANY_PIN_TTL)
    context["pin_source"] = via
    # Pin and arm the combined ack: the staged receipts process right after, and the finalize step claims it.
    return {"state": "idle", "company_id": company_id, "context": context, "pending_ack": True, "debounce_until": now}

  if await update_conversation(session, conversation, answered) is None:
    return "already_applied"

  await repository.update_link(session, link.id, {"last_company_id": company_id})
  body = bot_copy("sv").m6_company_confirm(company_name=company_name)
  await graph_api.send_text(session, to=to, body=body, template=Template.M6_COMPANY_CONFIRM, reply=reply)

  drained = await drain_parked_rows(session, conversation.id)
  if drained.failed:
    # The answer stays applied: the rows still parked are now orphans, which the sweep re-opens and resolves against the fresh pin.
    log.error("company choice applied but the drain failed; sweep will retry", None, where)
  await notify_expired_parked_rows(session, to=to, reply=reply, expired_count=drained.expired_count)
  return AppliedCompanyChoice(company_id=company_id, company_name=company_name, staged_message_ids=drained.reopened_ids)
