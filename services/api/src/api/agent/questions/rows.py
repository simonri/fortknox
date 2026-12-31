"""Port of src/lib/questions/rows.ts: one question of a company. A stub until agent.api.25."""

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.questions.types import CompanyQuestion
from api.common.port_stub import PortStub


async def read_question(session: AsyncSession, company_id: str, question_id: str) -> CompanyQuestion:
  """toQuestion(await readQuestionRow(...)): the question as it stands in the company, whatever its status. Refuses a missing one with
  COMPANY_QUESTION_NOT_FOUND; raises when the read fails."""
  raise PortStub("src/lib/questions/rows.ts:readQuestionRow")
