"""Ending a question (port of src/lib/questions/answer.ts): an answer (an option, a written answer or a saved fact), or a close with its reason.
A question ends once: a second answer or close is refused and writes nothing. An answer emits company_question.answered and a close
company_question.closed, whichever door it came through.

The note and the records a close as settled may carry, and what they are held to (evidence.ts), come with agent.api.25: only an agent's door
gives them.
"""

from typing import Any, Final, get_args
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.questions.events import emit_question_event
from api.agent.questions.rows import QUESTION_COLUMNS, assert_company_questions_on, read_question, to_question
from api.agent.questions.types import MAX_ANSWER_TEXT, CompanyQuestion
from api.common.js_error import js_slice
from api.common.refusal import bad_argument, coded_refusal
from api.common.zod import js_length, js_trim
from api.events.types import CompanyQuestionAnswered, CompanyQuestionClosed, QuestionCloseReason
from api.reconciliation import db

QUESTION_CLOSE_REASONS: Final[tuple[QuestionCloseReason, ...]] = get_args(QuestionCloseReason.__value__)


def given(value: str | None) -> str | None:
  """The text trimmed, None when there is none."""
  return js_trim(value) or None if isinstance(value, str) else None


def already_ended(question_id: str, status: str) -> Exception:
  return coded_refusal("COMPANY_QUESTION_ALREADY_ENDED", f"Question {question_id} is already {status}; a question ends once.")


async def _open_question(session: AsyncSession, company_id: str, question_id: str) -> CompanyQuestion:
  """The question as it stands, or a refusal when it is missing, in another company or already ended."""
  question = await read_question(session, company_id, question_id)
  if question["status"] != "open":
    raise already_ended(question["question_id"], question["status"])
  return question


async def _end(
  session: AsyncSession, company_id: str, question_id: str, changes: dict[str, Any], user_id: UUID | str | None, via: str | None
) -> CompanyQuestion:
  """Ends the open question. The status filter makes two answers at once write one."""
  door = given(via)
  ended = await db.one(
    session,
    f"UPDATE company_questions SET {', '.join(f'{column} = :{column}' for column in changes)}, answered_by = CAST(:user_id AS uuid),"
    + " answered_at = clock_timestamp(), answered_via = :via"
    + f" WHERE id = CAST(:id AS uuid) AND company_id = CAST(:company_id AS uuid) AND status = 'open' RETURNING {QUESTION_COLUMNS}",
    {
      **changes,
      "user_id": str(user_id) if user_id else None,
      "via": js_slice(door, 60) if door else None,
      "id": question_id,
      "company_id": company_id,
    },
  )
  if ended is None:
    raise already_ended(question_id, "answered or closed")
  return to_question(ended)


async def answer_question(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  question_id: str,
  option: str | None = None,
  text: str | None = None,
  fact_id: str | None = None,
  user_id: UUID | str | None,
  via: str | None = None,
) -> CompanyQuestion:
  """Marks an open question answered: by one of its options (the id), a written answer, or the saved fact (agent_memory) that holds it.
  `user_id` is the person who answered, or the person the credential acts for."""
  company = str(company_id)
  assert_company_questions_on(company)
  option, text, fact_id = given(option), given(text), given(fact_id)
  if not option and not text and not fact_id:
    raise bad_argument("answer", "an answer is required: an option, a written answer or a saved fact")
  if text and js_length(text) > MAX_ANSWER_TEXT:
    raise bad_argument("answer_text", f"answer_text is {js_length(text)} characters; at most {MAX_ANSWER_TEXT}", f"Högst {MAX_ANSWER_TEXT} tecken.")

  current = await _open_question(session, company, question_id)
  if option and not any(offered["id"] == option for offered in current["options"]):
    ids = ", ".join(offered["id"] for offered in current["options"]) or "none"
    raise bad_argument(
      "answer_option", f'answer_option "{option}" is not an option of this question (options: {ids})', "Svarsalternativet finns inte på frågan."
    )

  changes = {"status": "answered", "answer_option": option, "answer_text": text, "fact_id": UUID(fact_id) if fact_id else None}
  answered = await _end(session, company, current["question_id"], changes, user_id, via)
  await emit_question_event(
    session,
    CompanyQuestionAnswered(
      question_id=answered["question_id"],
      status="answered",
      answered_via=answered["answered_via"],
      answered_at=answered["answered_at"],
      user_id=str(user_id) if user_id else None,
      company_id=company,
    ),
  )
  return answered


async def close_question(
  session: AsyncSession, *, company_id: UUID | str, question_id: str, reason: str, user_id: UUID | str | None, via: str | None = None
) -> CompanyQuestion:
  """Closes an open question without an answer, with the reason."""
  company = str(company_id)
  assert_company_questions_on(company)
  if reason not in QUESTION_CLOSE_REASONS:
    reasons = ", ".join(QUESTION_CLOSE_REASONS)
    raise bad_argument("reason", f"reason must be one of {reasons}", f"Skälet måste vara ett av {reasons}.")
  current = await _open_question(session, company, question_id)
  closed = await _end(session, company, current["question_id"], {"status": "closed", "close_reason": reason}, user_id, via)
  await emit_question_event(
    session,
    CompanyQuestionClosed(
      question_id=closed["question_id"],
      status="closed",
      close_reason=reason,
      answered_via=closed["answered_via"],
      answered_at=closed["answered_at"],
      user_id=str(user_id) if user_id else None,
      company_id=company,
    ),
  )
  return closed
