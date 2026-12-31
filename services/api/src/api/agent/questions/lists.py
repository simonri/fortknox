"""Port of src/lib/questions/list.ts: the question lists of companies. A stub until agent.api.25."""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.questions.types import CompanyQuestion
from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class OpenQuestionOfCompany:
  """An open question with the company whose list it is on."""

  company_id: str
  question: CompanyQuestion


async def list_open_questions_across(session: AsyncSession, company_ids: Sequence[str]) -> list[OpenQuestionOfCompany]:
  """The open questions of several companies as one list, the oldest first. A company the list is not switched on for contributes none.
  Raises when a read fails."""
  raise PortStub("src/lib/questions/list.ts:listOpenQuestionsAcross")
