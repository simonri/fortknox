"""What the worker does around every step of a message: replies, claims and terminal statuses, each committed on its own as Accounted's
writes were. Other workers must see a claim at once, and no row lock is held while Meta or a model answers."""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.transactions.payments.order_release import keep_written
from api.whatsapp import graph_api, repository
from api.whatsapp.graph_api import ReplyBase, SendResult
from api.whatsapp.messages import Template
from api.whatsapp.rows import Message, PhoneLink


async def say(session: AsyncSession, to: str, body: str, template: Template, reply: ReplyBase) -> SendResult:
  await keep_written(session)
  sent = await graph_api.send_text(session, to=to, body=body, template=template, reply=reply)
  await keep_written(session)
  return sent


async def finish(
  session: AsyncSession, row: Message, status: Literal["skipped", "error", "done"], *, error: str | None = None, inbox_item_id: UUID | None = None
) -> None:
  await repository.finish_message(session, row.id, status=status, error=error, inbox_item_id=inbox_item_id)
  await keep_written(session)


async def keep_or_drop(session: AsyncSession) -> None:
  """After an exception: keep the steps already written, or drop the transaction when the failure broke it, so the outcome can be
  recorded."""
  try:
    await session.execute(text("SELECT 1"))
  except Exception:
    await session.rollback()
  else:
    await keep_written(session)


async def load_link(session: AsyncSession, link_id: UUID) -> PhoneLink | None:
  row: dict[str, Any] | None = (await repository.find_link(session, link_id)).first
  return PhoneLink.of(row) if row else None


def reply_to(row: Message) -> ReplyBase:
  return ReplyBase(
    sender_phone_hash=row.sender_phone_hash, phone_link_id=row.phone_link_id, conversation_id=row.conversation_id, correlation_id=row.correlation_id
  )
