"""The WhatsApp channel's per-minute crash recovery (port of src/extensions/general/whatsapp-inbox/lib/sweep.ts).

The webhook answers fast and leaves the work to the worker, which can die. Every pass derives its work again from the rows, so a lost
run is latency, never a lost message:

 1. Messages stuck in 'received' or 'processing' are claimed again. After _MAX_ATTEMPTS they end in 'error', with one M18.
 2. Combined acks whose debounce run died are sent, also those that died between the claim and the send.
 3. Questions past the 48h TTL: the conversation goes back to idle and the item's question to the app. Nothing is sent, the 24h service
    window is long gone. A company question keeps its options and parked receipts, so a late answer still files them.
 4. Expired 8h company pins are cleared.
 5. Outbound sends that failed in the last 24h are counted: the sweep's log line is the only reader of delivery_status.
 6. Parked receipts whose company question is closed but whose drain never landed are re-opened and processed.
 7. An M18 Meta never accepted is sent again, at most _MAX_ERROR_NOTICE_SENDS times per message. One it accepted and later reported
    failed (131047, the 24h window closed) is not.
 8. List questions past the same TTL expire. Nothing is sent, and the question stays open on the list.

A run stops starting work at its deadline: what is left is counted, and the next run finds it in the same rows. A pass that cannot read
its work is named in the summary, because a failed scan must not look like "nothing stuck"."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.common.shared_types import InboxChannelContext
from api.documents.repository import Fetched
from api.transactions.payments.order_release import keep_written
from api.whatsapp import burst, process_inbound, repository
from api.whatsapp.company_question import drain_parked_rows
from api.whatsapp.conversation import (
  COMPANY_CHOICE_EXPIRED,
  QUESTION_TTL,
  STAGED_AWAITING_COMPANY,
  STAGED_MEDIA_MAX_AGE,
  ConversationPatch,
  link_recipient,
  parse_iso,
  resolve_recipient,
  update_conversation,
)
from api.whatsapp.graph_api import ReplyBase
from api.whatsapp.item_context import append_question_history, update_item_context
from api.whatsapp.list_question import expire_list_questions
from api.whatsapp.messages import Template
from api.whatsapp.rows import Conversation, ConversationContext, Message, iso_ms
from api.whatsapp.worker_steps import keep_or_drop, load_link, reply_to

log = create_logger("whatsapp-inbox/sweep")

_RECEIVED_STUCK: Final = timedelta(seconds=60)
# A 'processing' row is stuck only when no live worker can still be on it. One media row may take mark read 10 s, lookup 10 s, download
# 30 s and a reading of a minute or more, with no heartbeat, so a short cutoff put two workers on one message. A crashed row that waits
# five minutes is only late.
_PROCESSING_STUCK: Final = timedelta(minutes=5)
_ACK_STALE: Final = timedelta(seconds=60)
_UNACKED_REARM: Final = timedelta(seconds=120)
_MAX_ATTEMPTS: Final = 3
_BATCH: Final = 25
# A younger parked row may only be waiting for its question to be armed: not an orphan yet.
_ORPHAN_PARKED_MIN_AGE: Final = timedelta(minutes=2)
# M18 sends per message, the first one included.
_MAX_ERROR_NOTICE_SENDS: Final = 3
_ERROR_NOTICE_RESEND_DELAY: Final = timedelta(seconds=60)
# Well inside Meta's 24h service window.
_ERROR_NOTICE_RESEND_WINDOW: Final = timedelta(hours=1)


class SweepSummary(TypedDict):
  reclaimedReceived: int
  reclaimedProcessing: int
  erroredMaxAttempts: int
  finalizedAcks: int
  expiredQuestions: int
  clearedPins: int
  # Outbound rows with delivery_status='failed' created in the last 24h.
  outboundFailed24h: int
  # Parked rows with no open company question left to re-open them, re-opened and processed.
  reopenedOrphans: int
  # M18 notices resent after Meta refused the send.
  resentErrorNotices: int
  # Messages, acks and drains not started because the run's time was up: the next run finds them again.
  deferred: int
  # Passes that could not read their work or failed part-way: non-empty means the run did not do its job.
  failedPasses: list[str]


def _now_ms() -> float:
  return datetime.now(UTC).timestamp() * 1000


def _read(what: str, found: Fetched) -> list[dict[str, Any]]:
  if found.error:
    raise RuntimeError(f"{what} could not be read: {found.error['message']}")
  return found.rows


async def run_sweep(session: AsyncSession, *, deadline_at: float | None = None) -> SweepSummary:
  """Run one sweep pass. Never raises: a pass that fails is logged and named in `failedPasses`, and the passes after it
  still run. `deadline_at` (epoch ms) is when the run stops starting work."""
  sweep = _Sweep(session, deadline_at)
  await sweep.run()
  return sweep.summary


class _Sweep:
  def __init__(self, session: AsyncSession, deadline_at: float | None) -> None:
    self.session = session
    self.deadline_at = deadline_at
    self.now = datetime.now(UTC)
    # Conversations whose burst gets its ack in this run, in the order found.
    self.unacked: dict[UUID, None] = {}
    self.summary = SweepSummary(
      reclaimedReceived=0,
      reclaimedProcessing=0,
      erroredMaxAttempts=0,
      finalizedAcks=0,
      expiredQuestions=0,
      clearedPins=0,
      outboundFailed24h=0,
      reopenedOrphans=0,
      resentErrorNotices=0,
      deferred=0,
      failedPasses=[],
    )

  async def run(self) -> None:
    await self._pass("received", "sweep: received re-claim failed", self._reclaim_received)
    await self._pass("processing", "sweep: processing re-claim failed", self._reclaim_processing)
    await self._pass("pending_ack", "sweep: stale pending_ack scan failed", self._find_stale_acks)
    await self._pass("unacked", "sweep: unacked re-arm failed", self._rearm_unacked)
    await self._finalize_acks()
    await self._pass("question_ttl", "sweep: question TTL pass failed", self._expire_questions)
    await self._pass("pin_expiry", "sweep: pin expiry pass failed", self._clear_pins)
    await self._pass("outbound_failures", "sweep: outbound failure count failed", self._count_failed_sends)
    await self._pass("orphaned_parked", "sweep: orphaned parked rows pass failed", self._reopen_orphans)
    await self._pass("error_notice_resend", "sweep: error notice resend pass failed", self._resend_error_notices)
    await self._pass("list_question_ttl", "sweep: list question TTL pass failed", self._expire_list_questions)

  async def _pass(self, name: str, failure: str, work: Callable[[], Awaitable[None]]) -> None:
    try:
      await work()
      await keep_written(self.session)
    except Exception as err:
      await keep_or_drop(self.session)
      log.error(failure, err)  # noqa: TRY400 (the TS log line)
      self.summary["failedPasses"].append(name)

  def _out_of_time(self, left: int) -> bool:
    """Whether the run's time is up. `left` is the work not started, which the next run finds again."""
    if self.deadline_at is None or _now_ms() < self.deadline_at:
      return False
    self.summary["deferred"] += left
    return True

  # ── 1. Stuck messages ──

  async def _reclaim_received(self) -> None:
    found = await repository.read_stuck_received(self.session, self.now - _RECEIVED_STUCK, _BATCH)
    self.summary["reclaimedReceived"] += await self._reclaim(_read("stuck received rows", found), "received")

  async def _reclaim_processing(self) -> None:
    found = await repository.read_stuck_processing(self.session, self.now - _PROCESSING_STUCK, _BATCH)
    self.summary["reclaimedProcessing"] += await self._reclaim(_read("stuck processing rows", found), "processing")

  async def _reclaim(self, rows: list[dict[str, Any]], status: Literal["received", "processing"]) -> int:
    reclaimed = 0
    for index, row in enumerate(rows):
      if self._out_of_time(len(rows) - index):
        break
      message = Message.of(row)
      if message.attempts >= _MAX_ATTEMPTS:
        await self._give_up(message, status)
        self.summary["erroredMaxAttempts"] += 1
        continue
      # Back to 'received' first, which is what process_inbound_message claims.
      if status == "processing" and (await repository.release_message(self.session, message.id)).first is None:
        continue
      outcome = await process_inbound.process_inbound_message(self.session, message.id)
      reclaimed += 1
      if outcome.kind == "media_processed" and outcome.conversation_id:
        self.unacked[outcome.conversation_id] = None
    return reclaimed

  async def _give_up(self, message: Message, status: str) -> None:
    """Park a row that ran out of attempts, and tell the sender once: the burst ack lists only filed receipts, so a file whose every
    attempt died with its worker would vanish from the conversation."""
    parked = await repository.fail_stuck_message(self.session, message.id, status=status, error="Max attempts exceeded")
    await keep_written(self.session)
    if not parked.error and not parked.rows:
      return
    # M18 is about files.
    if message.message_type == "text":
      return
    link = await load_link(self.session, message.phone_link_id) if message.phone_link_id else None
    if to := resolve_recipient(message.raw_payload, link):
      await process_inbound.send_error_notice_once(self.session, to=to, reply=reply_to(message))

  # ── 2. Acks ──

  async def _find_stale_acks(self) -> None:
    found = await repository.read_stale_acks(self.session, self.now - _ACK_STALE, _BATCH)
    self.unacked.update({row["id"]: None for row in _read("stale pending acks", found)})

  async def _rearm_unacked(self) -> None:
    cutoff = self.now - _UNACKED_REARM
    found = await repository.read_unacked_conversations(self.session, cutoff, _BATCH * 2)
    for conversation_id in dict.fromkeys(row["conversation_id"] for row in _read("unacked rows", found)):
      # A live claimant between its claim and the acked_at stamp leaves the same state, and the cutoff on the messages does not see it: the
      # conversation's own updated_at, which the claim moves, keeps the sweep from sending a second ack under a working one.
      await repository.rearm_ack(self.session, conversation_id, datetime.now(UTC), unchanged_since=cutoff)
      self.unacked[conversation_id] = None

  async def _finalize_acks(self) -> None:
    for index, conversation_id in enumerate(self.unacked):
      if self._out_of_time(len(self.unacked) - index):
        break
      await burst.finalize_burst(self.session, conversation_id)
      await keep_written(self.session)
      self.summary["finalizedAcks"] += 1

  # ── 3. Question TTL ──

  async def _expire_questions(self) -> None:
    found = await repository.read_asking_conversations(self.session, _BATCH * 2)
    for row in _read("open questions", found):
      conversation = Conversation.of(row)
      asked_at = (conversation.context.get("pending_question") or {}).get("asked_at")
      if asked_at is None or self.now - parse_iso(asked_at) > QUESTION_TTL:
        await self._expire_question(conversation)
        await keep_written(self.session)
        self.summary["expiredQuestions"] += 1

  async def _expire_question(self, conversation: Conversation) -> None:
    context = dict(conversation.context)
    pending = context.pop("pending_question", None) or {}
    item_id = pending.get("inbox_item_id")
    if item_id:
      await update_item_context(self.session, UUID(item_id), _moved_to_app)
      await append_question_history(self.session, inbox_item_id=UUID(item_id), event_type="ChannelQuestionExpired", question_type=pending["type"])

    if not (conversation.state == "awaiting_company" and await self._still_parked(conversation.id)):
      context.pop("company_options", None)

    for queued in context.pop("question_queue", None) or []:
      question = {"type": queued["type"], "asked_at": iso_ms(datetime.now(UTC)), "status": "moved_to_app"}
      await update_item_context(self.session, UUID(queued["inbox_item_id"]), _asked_in_app(question))

    context["recent_questions"] = [
      {**q, "status": "moved_to_app"} if q["status"] == "open" and item_id and q["inbox_item_id"] == item_id else q
      for q in context.get("recent_questions") or []
    ]
    await repository.close_question(self.session, conversation.id, conversation.state, context)

  async def _still_parked(self, conversation_id: UUID) -> bool:
    """Whether receipts still wait behind an expired company question. They stay parked with the question's options, so that a late answer
    files them. Only rows past the outer bound are stamped: whether Meta still serves a younger file is asked at the drain."""
    await repository.mark_parked_messages(
      self.session, conversation_id, parked=STAGED_AWAITING_COMPANY, marker=COMPANY_CHOICE_EXPIRED, before=self.now - STAGED_MEDIA_MAX_AGE
    )
    parked = await repository.count_parked_messages(self.session, conversation_id, parked=STAGED_AWAITING_COMPANY)
    if parked is None:
      # Unknown is not zero: dropping the options would strand the receipts. The question expires on a later run.
      raise RuntimeError("staged receipts of an expired company question could not be read")
    return parked > 0

  # ── 4. Company pins ──

  async def _clear_pins(self) -> None:
    found = await repository.read_pinned_conversations(self.session, _BATCH * 2)
    for row in _read("pinned conversations", found):
      conversation = Conversation.of(row)
      if _pin_expired(conversation.context, self.now) and await update_conversation(self.session, conversation, _without_expired_pin):
        self.summary["clearedPins"] += 1
      await keep_written(self.session)

  # ── 5. Failed sends ──

  async def _count_failed_sends(self) -> None:
    [counted] = _read("outbound failures", await repository.count_failed_sends(self.session, self.now - timedelta(days=1)))
    self.summary["outboundFailed24h"] = counted["n"]

  # ── 6. Orphaned parked receipts ──

  async def _reopen_orphans(self) -> None:
    """A row parked behind a company question that is no longer open has nobody left to re-open it. It goes through the drain of the answer
    path, and is then routed by the fresh pin, the default or the one live company, or asked about again."""
    found = await repository.read_parked_with_context(self.session, STAGED_AWAITING_COMPANY, self.now - _ORPHAN_PARKED_MIN_AGE, _BATCH * 4)
    orphaned = list(dict.fromkeys(row["conversation_id"] for row in _read("parked receipts", found) if not (row["context"] or {}).get("company_options")))
    for index, conversation_id in enumerate(orphaned):
      if self._out_of_time(len(orphaned) - index):
        break
      reopened = (await drain_parked_rows(self.session, conversation_id)).reopened_ids
      await keep_written(self.session)
      if not reopened:
        continue
      log.info("sweep: re-opened orphaned parked receipts", {"conversationId": str(conversation_id), "count": len(reopened)})
      for at, message_id in enumerate(reopened):
        # A re-opened row not reached is an ordinary 'received' row, which pass 1 takes on the next run.
        if self._out_of_time(len(reopened) - at):
          break
        await process_inbound.process_inbound_message(self.session, message_id)
        self.summary["reopenedOrphans"] += 1

  # ── 7. Error notices Meta never accepted ──

  async def _resend_error_notices(self) -> None:
    """A refused M18 is stored as failed without a wamid and its inbound row is terminal, so no other pass sends it again."""
    template = Template.M18_ERROR
    # Every row of the window, newest first: with a limit, finished messages would crowd an older notice out until its time was up.
    found = await repository.read_refused_notices(self.session, template, self.now - _ERROR_NOTICE_RESEND_WINDOW)
    by_message: dict[UUID, list[dict[str, Any]]] = {}
    for notice in _read("refused error notices", found):
      by_message.setdefault(notice["correlation_id"], []).append(notice)
    due = [
      sends[0] for sends in by_message.values() if len(sends) < _MAX_ERROR_NOTICE_SENDS and sends[0]["created_at"] <= self.now - _ERROR_NOTICE_RESEND_DELAY
    ]
    for index, notice in enumerate(due):
      if self._out_of_time(len(due) - index):
        break
      # The cap counts every M18 the message ever got: attempts that aged out of the window would allow three an hour without end.
      [sent] = _read("error notice attempts", await repository.count_notices(self.session, notice["correlation_id"], template))
      if sent["n"] >= _MAX_ERROR_NOTICE_SENDS:
        continue
      link = await load_link(self.session, notice["phone_link_id"])
      to = link_recipient(link) if link and not link.revoked_at else None
      if to is None:
        continue
      reply = ReplyBase(
        sender_phone_hash=notice["sender_phone_hash"],
        phone_link_id=notice["phone_link_id"],
        conversation_id=notice["conversation_id"],
        correlation_id=notice["correlation_id"],
      )
      if await process_inbound.send_error_notice_once(self.session, to=to, reply=reply):
        self.summary["resentErrorNotices"] += 1

  # ── 8. List questions ──

  async def _expire_list_questions(self) -> None:
    self.summary["expiredQuestions"] += await expire_list_questions(self.session, self.now)


def _moved_to_app(context: InboxChannelContext) -> InboxChannelContext:
  question = context.get("pending_question")
  return {**context, "pending_question": {**question, "status": "moved_to_app"}} if question and question["status"] == "open" else context


def _asked_in_app(question: dict[str, Any]) -> Callable[[InboxChannelContext], InboxChannelContext]:
  return lambda context: context if context.get("pending_question") else {**context, "pending_question": question}  # type: ignore[typeddict-item]


def _pin_expired(context: ConversationContext, now: datetime) -> bool:
  expires_at = context.get("pin_expires_at")
  return expires_at is None or parse_iso(expires_at) <= now


def _without_expired_pin(_current: Conversation, context: ConversationContext) -> ConversationPatch | None:
  """Checked again on the fresh row: a company chosen in the meantime must not be undone."""
  if not _pin_expired(context, datetime.now(UTC)):
    return None
  context.pop("pin_expires_at", None)
  context.pop("pin_source", None)
  return {"company_id": None, "context": context}
