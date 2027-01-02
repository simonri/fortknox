"""The question list's events (port of src/lib/questions/events.ts): one per write that files, answers, closes or reopens a question, or links
a staged operation to one (api.events.types, company_question.*). Each carries the company and the question by id and the question's state after
the write, never their text. They are public events: what a payload carries is what a webhook receiver and the event feed get, minus the user id.

The write has already happened when its event is emitted, so an emit that fails is logged and the write stands.
"""

from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.events.bus import event_bus
from api.events.types import EventPayload, event

_log: Final = create_logger("questions")


async def emit_question_event(session: AsyncSession, payload: EventPayload) -> None:
  """Emits the event and waits for its handlers. Never raises."""
  try:
    async with session.begin_nested():
      await event_bus.emit(event(payload), session=session)
  except Exception as error:
    subject = {"eventType": payload.event_type, "companyId": str(payload.company_id), "questionId": getattr(payload, "question_id", None)}
    _log.warn("a question event was not delivered", {**subject, "error": str(error)})
