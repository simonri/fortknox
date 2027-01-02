"""A company's question list (port of src/lib/questions/list.ts): the open questions first (the oldest first), then those answered or closed in
the last 90 days (the latest first). The questions closed as settled in those days, on their own. And the open questions of several companies as
one list, for a door that serves a person rather than one company."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.questions.rows import QUESTION_COLUMNS, assert_company_questions_on, to_question
from api.agent.questions.types import MAX_OPEN, RECENT_DAYS, CompanyQuestion, QuestionStatus
from api.common.logger import create_logger
from api.common.switches.company_questions_switch import is_company_questions_enabled
from api.reconciliation import db

_log: Final = create_logger("questions")

_DEFAULT_LIMIT: Final = 50
_MAX_LIMIT: Final = 200


def _limit_of(limit: int | None) -> int:
  return _DEFAULT_LIMIT if limit is None else min(_MAX_LIMIT, max(1, limit))


async def _read(session: AsyncSession, company_id: UUID | str, where: str, limit: int, **params: Any) -> list[CompanyQuestion]:
  sql = f"SELECT {QUESTION_COLUMNS} FROM company_questions WHERE company_id = CAST(:company_id AS uuid) AND {where} LIMIT :limit"
  return [to_question(row) for row in await db.rows(session, sql, {"company_id": str(company_id), "limit": limit, **params})]


async def _open_questions(session: AsyncSession, company_id: UUID | str, limit: int) -> list[CompanyQuestion]:
  return await _read(session, company_id, "status = 'open' ORDER BY created_at, id", limit)


async def _ended_questions(session: AsyncSession, company_id: UUID | str, statuses: Sequence[QuestionStatus], limit: int) -> list[CompanyQuestion]:
  where = "status = ANY(:statuses) AND answered_at >= now() - make_interval(days => :days) ORDER BY answered_at DESC, id"
  return await _read(session, company_id, where, limit, statuses=list(statuses), days=RECENT_DAYS)


async def list_questions(
  session: AsyncSession, company_id: UUID | str, *, status: QuestionStatus | None = None, limit: int | None = None
) -> list[CompanyQuestion]:
  """The company's questions, at most `limit` (default 50, at most 200) counted over the whole list. Refuses when the list is not switched on;
  raises when a read fails."""
  assert_company_questions_on(str(company_id))
  most = _limit_of(limit)
  if status == "open":
    return await _open_questions(session, company_id, most)
  if status is not None:
    return await _ended_questions(session, company_id, [status], most)
  unanswered = await _open_questions(session, company_id, most)
  if len(unanswered) >= most:
    return unanswered
  return [*unanswered, *await _ended_questions(session, company_id, ["answered", "closed"], most - len(unanswered))]


async def list_settled_questions(session: AsyncSession, company_id: UUID | str, limit: int) -> list[CompanyQuestion]:
  """The questions closed as settled in the last 90 days, the latest first. Refuses and raises as list_questions does."""
  assert_company_questions_on(str(company_id))
  where = "status = 'closed' AND close_reason = 'settled' AND answered_at >= now() - make_interval(days => :days) ORDER BY answered_at DESC, id"
  return await _read(session, company_id, where, _limit_of(limit), days=RECENT_DAYS)


async def list_open_questions_for_briefing(session: AsyncSession, company_id: UUID | str) -> list[CompanyQuestion]:
  """The open questions an agent is handed when it opens the company. Best-effort: none when the list is not switched on, and none (with a log
  line) when the read fails."""
  if not is_company_questions_enabled(str(company_id)):
    return []
  try:
    async with session.begin_nested():
      return await _open_questions(session, company_id, MAX_OPEN)
  except Exception as error:
    _log.warn("open questions could not be read", {"companyId": str(company_id), "error": str(error)})
    return []


@dataclass(frozen=True, slots=True)
class OpenQuestionOfCompany:
  """An open question with the company whose list it is on."""

  company_id: str
  question: CompanyQuestion


async def list_open_questions_across(session: AsyncSession, company_ids: Sequence[str]) -> list[OpenQuestionOfCompany]:
  """The open questions of several companies as one list, the oldest first. A company the list is not switched on for contributes none, and is
  not read. Raises when a read fails."""
  enabled = [company_id for company_id in dict.fromkeys(company_ids) if is_company_questions_enabled(company_id)]
  if not enabled:
    return []
  found = await db.rows(
    session,
    f"SELECT company_id, {QUESTION_COLUMNS} FROM company_questions WHERE company_id = ANY(CAST(:ids AS uuid[])) AND status = 'open'"
    + " ORDER BY created_at, id LIMIT :limit",
    {"ids": enabled, "limit": len(enabled) * MAX_OPEN},
  )
  return [OpenQuestionOfCompany(row["company_id"], to_question(row)) for row in found]
