"""Port of src/lib/questions/app-answer.ts: the question list as a person's own doors. Stubs until agent.api.25."""

from typing import Final, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

_TS: Final = "src/lib/questions/app-answer.ts"

# The door name the WhatsApp chat's answers and closes are recorded with.
WHATSAPP_DOOR: Final = "whatsapp"
# An answer in the person's own words: short enough that the question and the answer fit one fact.
APP_ANSWER_MAX: Final = 1000

type PersonDoor = Literal["app", "whatsapp"]
type AnswerLocale = Literal["sv", "en"]
type AppCloseReason = Literal["dont_know", "not_relevant"]


async def answer_as_person(
  session: AsyncSession,
  *,
  company_id: str,
  question_id: str,
  option_id: str | None = None,
  text: str | None = None,
  user_id: UUID,
  locale: AnswerLocale,
  door: PersonDoor,
) -> None:
  """answerAsPerson: saves the answer (one of the options, or the person's own words) as a fact and marks the question answered with it.
  Refuses with a coded refusal: a question that has ended, is not there, or lacks the option."""
  raise PortStub(f"{_TS}:answerAsPerson")


async def close_as_person(session: AsyncSession, *, company_id: str, question_id: str, reason: AppCloseReason, user_id: UUID, door: PersonDoor) -> None:
  """closeAsPerson: closes an open question without an answer. Refuses as answer_as_person does."""
  raise PortStub(f"{_TS}:closeAsPerson")
