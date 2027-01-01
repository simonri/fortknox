"""Port of src/lib/questions/fact-questions.ts: the question behind a saved fact. An answered question keeps the id of the
fact that answered it (company_questions.fact_id); this reads, for facts of one company, the question each one answered
and the answer as the person gave it."""

from collections.abc import Iterable
from typing import Final, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.questions.answer_fact import answer_as_given
from api.agent.questions.rows import to_question
from api.common.switches.company_questions_switch import is_company_questions_enabled
from api.reconciliation import db

log = structlog.get_logger("questions")

# Fact ids per read.
_FACT_ID_CHUNK: Final = 100


class AnsweredQuestionOfFact(TypedDict):
  """The question a fact answered, with the answer as the person gave it: the chosen option's label, or their own text."""

  question: str
  answer: str


_ANSWERED = text("""
  SELECT id, status, close_reason, question, why, options, evidence, actor_label, client, answer_option, answer_text,
         answered_at, answered_via, fact_id, created_at
    FROM company_questions
   WHERE company_id = CAST(:company_id AS uuid) AND status = 'answered' AND fact_id = ANY(CAST(:fact_ids AS uuid[]))
   ORDER BY answered_at
""")


async def answered_questions_of_facts(session: AsyncSession, company_id: str, fact_ids: Iterable[str | None]) -> dict[str, AnsweredQuestionOfFact]:
  """The answered question behind each fact, by fact id. A fact has one when a question of the same company names it and
  was answered with an option or a written answer; the earliest answered when several name it. A question answered by a
  saved fact alone adds nothing: it carries no answer of the person's own.

  Best-effort: none when the question list is not switched on for the company, and none for the facts of a read that
  fails (with a log line)."""
  found: dict[str, AnsweredQuestionOfFact] = {}
  if not is_company_questions_enabled(str(company_id)):
    return found
  ids = list(dict.fromkeys(fact_id for fact_id in fact_ids if fact_id))
  for at in range(0, len(ids), _FACT_ID_CHUNK):
    try:
      async with session.begin_nested():
        rows = (await session.execute(_ANSWERED, {"company_id": str(company_id), "fact_ids": ids[at : at + _FACT_ID_CHUNK]})).all()
    except SQLAlchemyError as error:
      log.warning("the questions behind saved facts could not be read", companyId=str(company_id), error=str(error))
      continue
    for row in rows:
      question = to_question(db.plain_row(row._mapping))
      fact_id = question["fact_id"]
      if fact_id is None or fact_id in found:
        continue
      answer = answer_as_given(answer_option=question["answer_option"], answer_text=question["answer_text"], options=question["options"])
      if answer:
        found[fact_id] = {"question": question["question"], "answer": answer}
  return found
