"""Port of src/lib/questions/rows.ts: a company_questions row as the doors hand it out, the stored lists read defensively."""

from collections.abc import Mapping
from typing import Any, Final, get_args

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.questions.types import CompanyQuestion, EvidenceKind, EvidenceRef, QuestionOption, QuestionStatus
from api.common.db_error import db_error
from api.common.invariants.uuid import is_uuid
from api.common.refusal import coded_refusal
from api.common.switches.company_questions_switch import is_company_questions_enabled
from api.common.zod import js_trim
from api.events.types import QuestionCloseReason
from api.reconciliation import db

_QUESTION_STATUSES: Final = get_args(QuestionStatus.__value__)
_QUESTION_CLOSE_REASONS: Final = get_args(QuestionCloseReason.__value__)
_EVIDENCE_KINDS: Final = get_args(EvidenceKind.__value__)

QUESTION_COLUMNS: Final = (
  "id, status, close_reason, close_note, close_evidence, question, why, options, evidence, actor_label, client, "
  + "answer_option, answer_text, answered_at, answered_via, fact_id, created_at"
)


def _options_of(value: Any) -> list[QuestionOption]:
  if not isinstance(value, list):
    return []
  return [
    {"id": entry["id"], "label": entry["label"]}
    for entry in value
    if isinstance(entry, dict) and isinstance(entry.get("id"), str) and isinstance(entry.get("label"), str)
  ]


def _evidence_of(value: Any) -> list[EvidenceRef]:
  if not isinstance(value, list):
    return []
  return [
    {"kind": entry["kind"], "id": entry["id"]}
    for entry in value
    if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry.get("kind") in _EVIDENCE_KINDS
  ]


def to_question(row: Mapping[str, Any]) -> CompanyQuestion:
  close_note = row.get("close_note")
  return {
    "question_id": row["id"],
    "status": row["status"] if row["status"] in _QUESTION_STATUSES else "open",
    "close_reason": row["close_reason"] if row["close_reason"] in _QUESTION_CLOSE_REASONS else None,
    "close_note": (js_trim(close_note) if isinstance(close_note, str) else "") or None,
    "close_evidence": _evidence_of(row.get("close_evidence")),
    "question": row["question"],
    "why": row["why"],
    "options": _options_of(row["options"]),
    "evidence": _evidence_of(row["evidence"]),
    "asked_by": row["actor_label"],
    "client": row["client"],
    "answer_option": row["answer_option"],
    "answer_text": row["answer_text"],
    "answered_at": row["answered_at"],
    "answered_via": row["answered_via"],
    "fact_id": row["fact_id"],
    "created_at": row["created_at"],
  }


def assert_company_questions_on(company_id: str) -> None:
  """Refuses with COMPANY_QUESTIONS_OFF unless the list is switched on for the company."""
  if not is_company_questions_enabled(company_id):
    raise coded_refusal("COMPANY_QUESTIONS_OFF", "The question list is not switched on for this company.")


def question_not_found(question_id: str) -> Exception:
  """No question with that id in the company: a missing one and another company's read the same."""
  return coded_refusal("COMPANY_QUESTION_NOT_FOUND", f"No question {question_id} in this company.")


async def read_question_row(session: AsyncSession, company_id: str, question_id: str) -> dict[str, Any]:
  """The question's row as it stands in the company, whatever its status. Refuses a missing one; raises when the read
  fails."""
  if not is_uuid(question_id):
    raise question_not_found(question_id)
  try:
    async with session.begin_nested():
      found = (
        await session.execute(
          text(f"SELECT {QUESTION_COLUMNS} FROM company_questions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:company_id AS uuid)"),
          {"id": str(question_id), "company_id": str(company_id)},
        )
      ).first()
  except SQLAlchemyError as error:
    raise db_error(error) from error
  if found is None:
    raise question_not_found(question_id)
  return db.plain_row(found._mapping)


async def read_question(session: AsyncSession, company_id: str, question_id: str) -> CompanyQuestion:
  """toQuestion(await readQuestionRow(...)): the question as it stands in the company, whatever its status."""
  return to_question(await read_question_row(session, company_id, question_id))
