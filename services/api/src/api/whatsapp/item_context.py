"""channel_context of the inbox items the chat created, and the processing_history trail of their questions (port of
src/extensions/general/whatsapp-inbox/lib/item-context.ts). Asked, answered and expired events, together with
representation.raw_answer, are the documentation Skatteverket asks for.

channel_context is separate from extracted_data on purpose: retry-extraction overwrites extracted_data wholesale, and verified human
answers must never share a container with untrusted OCR output."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.common.logger import create_logger
from api.common.shared_types import InboxChannelContext
from api.whatsapp import repository

log = create_logger("whatsapp-inbox/item-context")

type QuestionEvent = Literal["ChannelQuestionAsked", "ChannelQuestionAnswered", "ChannelQuestionExpired"]


async def load_item_context(session: AsyncSession, inbox_item_id: UUID) -> InboxChannelContext:
  context = await repository.read_item_context(session, inbox_item_id)
  return cast(InboxChannelContext, context) if context is not None else {"channel": "whatsapp"}


async def update_item_context(session: AsyncSession, inbox_item_id: UUID, mutate: Callable[[InboxChannelContext], InboxChannelContext]) -> None:
  await repository.write_item_context(session, inbox_item_id, mutate(await load_item_context(session, inbox_item_id)))


async def append_question_history(
  session: AsyncSession, *, inbox_item_id: UUID, event_type: QuestionEvent, question_type: str, correlation_id: UUID | None = None
) -> None:
  """Best effort: a history outage must not undo the question."""
  try:
    item = await repository.read_item_trail(session, inbox_item_id)
    if item is None:
      return
    await append_processing_history_with_session(
      session,
      AppendEventInput(
        company_id=item["company_id"],
        correlation_id=correlation_id or item["correlation_id"] or inbox_item_id,
        aggregate_type="System",
        aggregate_id=inbox_item_id,
        event_type=event_type,
        payload={"channel": "whatsapp", "inbox_item_id": str(inbox_item_id), "question_type": question_type},
        actor={"type": "system", "id": "whatsapp-inbound"},
        occurred_at=datetime.now(UTC),
      ),
    )
  except Exception as error:
    log.error("question history append failed", error, {"inboxItemId": str(inbox_item_id)})  # noqa: TRY400
