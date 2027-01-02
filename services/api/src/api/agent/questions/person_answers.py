"""The question list as a person's own doors (port of src/lib/questions/app-answer.ts): the open questions with the records they rest on, an
answer the person gives themselves, and its undo. The doors are the app and the WhatsApp chat; the one an answer or a close came through is
recorded on the question.

The app's page also lists the questions that were answered, each with the answer as the person gave it, and those that were closed as settled,
each with the note and the records its close named; both with the staged operations linked to them (list_question_page).

A person's answer is a saved fact, as it is from every other door: the question and the answer in one sentence ("<question> Svar: <answer>"),
saved to agent_memory as the person's own (source user_taught), and the question marked answered with it. "Vet inte" and "Fråga inte om sådant
här" close the question and save nothing.

Undo (reopen_question) puts back what the app's own answer or close did: the question is open again and the fact that answer saved is retired.
Only the person who answered, only for ten minutes, and only an answer given in the app: a fact saved through another door is never retired from
here. A note and records its close carried are taken off the question with it.

A door without a session (the chat) checks the person's membership itself.
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, NotRequired, TypedDict, get_args
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.questions.answer_fact import AnswerLocale, answer_as_given, answer_fact_content
from api.agent.questions.answers import already_ended, answer_question, close_question, given
from api.agent.questions.events import emit_question_event
from api.agent.questions.evidence_lines import EvidenceLine, evidence_lines
from api.agent.questions.lists import list_questions, list_settled_questions
from api.agent.questions.operations import QuestionOperation, question_operations
from api.agent.questions.rows import QUESTION_COLUMNS, assert_company_questions_on, question_not_found, read_question, to_question
from api.agent.questions.types import MAX_OPEN, CompanyQuestion, QuestionOption
from api.common.invariants.uuid import is_uuid
from api.common.logger import create_logger
from api.common.refusal import bad_argument, coded_refusal
from api.common.switches.company_questions_switch import is_company_questions_enabled
from api.common.zod import js_length
from api.events.types import CompanyQuestionReopened
from api.reconciliation import db

_log: Final = create_logger("questions")

type PersonDoor = Literal["app", "whatsapp"]
type AppCloseReason = Literal["dont_know", "not_relevant"]

# The door names the app's and the WhatsApp chat's answers and closes are recorded with.
APP_DOOR: Final = "app"
WHATSAPP_DOOR: Final = "whatsapp"
# How long the person who answered may undo it.
UNDO_WINDOW: Final = timedelta(minutes=10)
# An answer in the person's own words: short enough that the question and the answer fit one fact.
APP_ANSWER_MAX: Final = 1000
# The ways a person closes a question without an answer.
APP_CLOSE_REASONS: Final[tuple[AppCloseReason, ...]] = get_args(AppCloseReason.__value__)
# Ended questions the app's page lists at most, of each kind.
SETTLED_SHOWN_MAX: Final = 20
ANSWERED_SHOWN_MAX: Final = 20


class AppSettled(TypedDict):
  """How a question closed as settled ended: where the answer is, when the close said, and the records it named."""

  close_note: str | None
  close_evidence: list[EvidenceLine]
  closed_at: str | None


class AppAnswered(TypedDict):
  """How an answered question ended: the label of the option the person chose, or the text they wrote; None when the question was answered by a
  saved fact alone."""

  answer: str | None
  answered_at: str | None


class AppQuestion(TypedDict):
  """A question as the app lists it: an open one, an answered one, or one closed as settled. `operations` is set on an ended question of the
  page: the staged operations linked to it, in the order they were linked."""

  question_id: str
  question: str
  why: str | None
  options: list[QuestionOption]
  evidence: list[EvidenceLine]
  asked_at: str
  answered: NotRequired[AppAnswered]
  settled: NotRequired[AppSettled]
  operations: NotRequired[list[QuestionOperation]]


def question_fact_ref(question_id: str) -> str:
  """The source_ref of the fact a person's answer saves."""
  return f"question:{question_id}"


def _app_question(question: CompanyQuestion, evidence: list[EvidenceLine]) -> AppQuestion:
  return {
    "question_id": question["question_id"],
    "question": question["question"],
    "why": question["why"],
    "options": question["options"],
    "evidence": evidence,
    "asked_at": question["created_at"],
  }


async def list_app_questions(session: AsyncSession, company_id: UUID | str) -> list[AppQuestion]:
  """The company's open questions with their evidence lines, the oldest first."""
  open_ = await list_questions(session, company_id, status="open", limit=MAX_OPEN)
  lines = await evidence_lines(session, company_id, [question["evidence"] for question in open_])
  return [_app_question(question, evidence) for question, evidence in zip(open_, lines, strict=True)]


async def list_app_settled_questions(session: AsyncSession, company_id: UUID | str) -> list[AppQuestion]:
  """The questions closed as settled in the last 90 days, the latest first, each with the note of its close and the records the close named."""
  settled = await list_settled_questions(session, company_id, SETTLED_SHOWN_MAX)
  # One read per kind for the questions' own records and the records of their closes together.
  lines = await evidence_lines(session, company_id, [refs for question in settled for refs in (question["evidence"], question["close_evidence"])])
  return [
    {
      **_app_question(question, lines[2 * index]),
      "settled": {"close_note": question["close_note"], "close_evidence": lines[2 * index + 1], "closed_at": question["answered_at"]},
    }
    for index, question in enumerate(settled)
  ]


async def list_app_answered_questions(session: AsyncSession, company_id: UUID | str) -> list[AppQuestion]:
  """The questions answered in the last 90 days, the latest first, each with the answer as the person gave it and when."""
  answered = await list_questions(session, company_id, status="answered", limit=ANSWERED_SHOWN_MAX)
  lines = await evidence_lines(session, company_id, [question["evidence"] for question in answered])
  return [
    {
      **_app_question(question, evidence),
      "answered": {
        "answer": answer_as_given(answer_option=question["answer_option"], answer_text=question["answer_text"], options=question["options"]),
        "answered_at": question["answered_at"],
      },
    }
    for question, evidence in zip(answered, lines, strict=True)
  ]


async def _linked_operations(session: AsyncSession, company_id: UUID | str, questions: Sequence[AppQuestion]) -> dict[str, list[QuestionOperation]]:
  """Best-effort: none, with a log line, when the read fails."""
  try:
    async with session.begin_nested():
      return await question_operations(session, company_id, [question["question_id"] for question in questions])
  except Exception as error:
    _log.warn("the operations linked to questions could not be read", {"companyId": str(company_id), "error": str(error)})
    return {}


async def list_question_page(session: AsyncSession, company_id: UUID | str) -> list[AppQuestion]:
  """What the app's question page lists: the open questions, the oldest first, then the answered questions, the latest first, then the questions
  closed as settled, the latest first."""
  open_ = await list_app_questions(session, company_id)
  answered = await list_app_answered_questions(session, company_id)
  settled = await list_app_settled_questions(session, company_id)
  ended = [*answered, *settled]
  operations = await _linked_operations(session, company_id, ended)
  for question in ended:
    question["operations"] = operations.get(question["question_id"], [])
  return [*open_, *ended]


async def _count(session: AsyncSession, company_id: UUID | str, where: str, failed: str, **params: Any) -> int:
  """Best-effort: none when the list is not switched on, and none (with a log line) when the read fails."""
  if not is_company_questions_enabled(str(company_id)):
    return 0
  try:
    async with session.begin_nested():
      row = await db.one(
        session,
        f"SELECT count(*) AS count FROM company_questions WHERE company_id = CAST(:company_id AS uuid) AND {where}",
        {"company_id": str(company_id), **params},
      )
  except Exception as error:
    _log.warn(failed, {"companyId": str(company_id), "error": str(error)})
    return 0
  return row["count"] if row else 0


async def has_answer_since(session: AsyncSession, company_id: UUID | str, since: datetime) -> bool:
  """Whether a question was answered at `since` or later. False when the list is not switched on or the read fails."""
  return await _count(session, company_id, "status = 'answered' AND answered_at >= :since", "recent answers could not be read", since=since) > 0


async def count_open_questions(session: AsyncSession, company_id: UUID | str) -> int:
  """How many questions are open, for Hem's row. None when the list is not switched on or the read fails."""
  return min(await _count(session, company_id, "status = 'open'", "open questions could not be counted"), MAX_OPEN)


class PersonAnswer(TypedDict):
  question: CompanyQuestion
  fact_id: str
  # The sentence that was saved.
  fact: str


async def _save_fact(session: AsyncSession, company_id: str, question_id: str, fact: str, user_id: UUID | str) -> str:
  saved = await db.one(
    session,
    """
      INSERT INTO agent_memory (company_id, kind, content, source, source_ref, relevance_score, is_active, created_by_user_id)
      VALUES (CAST(:company_id AS uuid), 'fact', :content, 'user_taught', :source_ref, 1, true, CAST(:user_id AS uuid)) RETURNING id
    """,
    {"company_id": company_id, "content": fact, "source_ref": question_fact_ref(question_id), "user_id": str(user_id)},
  )
  assert saved is not None
  return saved["id"]


async def answer_as_person(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  question_id: str,
  option_id: str | None = None,
  text: str | None = None,
  user_id: UUID | str,
  locale: AnswerLocale,
  door: PersonDoor,
) -> PersonAnswer:
  """Answers an open question as the person, with one of its options or in their own words: saves the fact, then marks the question answered with
  it and the door. When the question turns out to have ended in between, the fact is taken back and the refusal raised."""
  company = str(company_id)
  assert_company_questions_on(company)
  option_id, text = given(option_id), given(text)
  if (option_id is None) == (text is None):
    raise bad_argument("answer", "give either option_id or text", "Ange antingen ett svarsalternativ eller ett eget svar.")
  if text and js_length(text) > APP_ANSWER_MAX:
    raise bad_argument("text", f"text is {js_length(text)} characters; at most {APP_ANSWER_MAX}", f"Högst {APP_ANSWER_MAX} tecken.")

  current = await read_question(session, company, question_id)
  if current["status"] != "open":
    raise already_ended(current["question_id"], current["status"])
  label = text or next((option["label"] for option in current["options"] if option["id"] == option_id), None)
  if label is None:
    raise bad_argument("option_id", f'option_id "{option_id}" is not an option of this question', "Svarsalternativet finns inte på frågan.")

  fact = answer_fact_content(current["question"], label, locale)
  async with session.begin_nested():
    fact_id = await _save_fact(session, company, current["question_id"], fact, user_id)
    question = await answer_question(
      session, company_id=company, question_id=current["question_id"], option=option_id, text=text, fact_id=fact_id, user_id=user_id, via=door
    )
  return {"question": question, "fact_id": fact_id, "fact": fact}


async def close_as_person(
  session: AsyncSession, *, company_id: UUID | str, question_id: str, reason: str, user_id: UUID | str, door: PersonDoor
) -> CompanyQuestion:
  """Closes an open question as the person, without an answer, through one of their doors."""
  if reason not in APP_CLOSE_REASONS:
    reasons = ", ".join(APP_CLOSE_REASONS)
    raise bad_argument("reason", f"reason must be one of {reasons}", f"Skälet måste vara ett av {reasons}.")
  return await close_question(session, company_id=company_id, question_id=question_id, reason=reason, user_id=user_id, via=door)


def _undo_refused(question_id: str, why: str) -> Exception:
  return coded_refusal("COMPANY_QUESTION_UNDO_REFUSED", f"Question {question_id} cannot be reopened: {why}.")


async def reopen_question(
  session: AsyncSession, *, company_id: UUID | str, question_id: str, user_id: UUID | str, now: datetime | None = None
) -> CompanyQuestion:
  """Undoes an answer or a close made in the app: the question is open again, the fact the answer saved is retired, and a note and records the
  close carried are cleared. Refuses a question that is still open, one somebody else ended, one ended through another door, and one ended more
  than ten minutes ago. A reopened question emits company_question.reopened."""
  company = str(company_id)
  assert_company_questions_on(company)
  if not is_uuid(question_id):
    raise question_not_found(question_id)
  where = {"id": question_id, "company_id": company}
  current = await db.one(
    session,
    """
      SELECT id, status, answered_by, answered_via, fact_id, answered_at IS NULL OR status = 'open' AS is_open,
             answered_at < CAST(:now AS timestamptz) - CAST(:undo_window AS interval) AS is_late
        FROM company_questions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:company_id AS uuid)
    """,
    {**where, "now": now or datetime.now(UTC), "undo_window": UNDO_WINDOW},
  )
  if current is None:
    raise question_not_found(question_id)
  if current["is_open"]:
    raise _undo_refused(current["id"], "it is open")
  if current["answered_by"] != str(user_id):
    raise _undo_refused(current["id"], "it was ended by someone else")
  if current["answered_via"] != APP_DOOR:
    raise _undo_refused(current["id"], "it was not ended in the app")
  if current["is_late"]:
    raise _undo_refused(current["id"], "it ended more than ten minutes ago")

  reopened = await db.one(
    session,
    f"""
      UPDATE company_questions SET status = 'open', close_reason = NULL, answer_option = NULL, answer_text = NULL, fact_id = NULL,
             answered_by = NULL, answered_at = NULL, answered_via = NULL, close_note = NULL, close_evidence = '[]'
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:company_id AS uuid) AND status = :status AND answered_by = CAST(:user_id AS uuid)
      RETURNING {QUESTION_COLUMNS}
    """,
    {**where, "status": current["status"], "user_id": str(user_id)},
  )
  if reopened is None:
    raise _undo_refused(current["id"], "it changed in between")
  question = to_question(reopened)
  await emit_question_event(
    session,
    CompanyQuestionReopened(question_id=current["id"], status="open", created_at=question["created_at"], user_id=str(user_id), company_id=company),
  )
  if current["fact_id"]:
    # Only the fact the answer saved: it carries the question's source_ref.
    await db.execute(
      session,
      """
        UPDATE agent_memory SET is_active = false, updated_at = now()
         WHERE id = CAST(:fact_id AS uuid) AND company_id = CAST(:company_id AS uuid) AND source_ref = :source_ref
      """,
      {"fact_id": current["fact_id"], "company_id": company, "source_ref": question_fact_ref(current["id"])},
    )
  return question
