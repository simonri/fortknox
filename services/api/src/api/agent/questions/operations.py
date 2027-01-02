"""The staged operations a question's answer led to (company_question_operations), read for a list of questions (port of the reads of
src/lib/questions/operations.ts). Linking one to its question and the follow-up of an answer come with agent.api.25: only an agent's door uses
them."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.pending.operation_number import operation_number_of
from api.agent.questions.evidence_lines import evidence_lines
from api.common.invariants.uuid import is_uuid
from api.common.zod import js_trim
from api.reconciliation import db


class QuestionOperationBankRow(TypedDict):
  """The bank row an operation acts on, as the row itself reads."""

  # The merchant, or the bank text.
  label: str | None
  # Signed as the bank states it.
  amount: Decimal | None
  currency: str | None


class QuestionOperation(TypedDict):
  """A staged operation as a question's list shows it."""

  operation_id: str
  # The operation's number in its company; None on one that has none.
  operation_number: int | None
  # What approving it does (pending_operations.operation_type).
  operation_type: str
  title: str
  status: str
  # On a committed operation: the verifikat it posted, when its result names one.
  journal_entry_id: str | None
  # The bank row it names, read from the row; None when it names none or the row is not the company's.
  bank_row: QuestionOperationBankRow | None
  # The file it attaches, by name, when its preview states one.
  document_name: str | None
  # The verifikat it links to, by the label its preview states, when it states one.
  voucher_label: str | None


def _stated(value: Any) -> str | None:
  return js_trim(value) or None if isinstance(value, str) else None


def _posted_entry_of(row: Mapping[str, Any]) -> str | None:
  result = row["result_data"]
  if row["status"] != "committed" or not isinstance(result, dict):
    return None
  entry_id = result.get("journal_entry_id")
  return entry_id if isinstance(entry_id, str) and is_uuid(entry_id) else None


async def operations_of_rows(session: AsyncSession, company_id: UUID | str, rows: Sequence[Mapping[str, Any]]) -> list[QuestionOperation]:
  """The pending_operations rows (with `transaction_id`, `document_name` and `voucher_label` read from their params and preview) as the
  operations a list shows, in the order given. The bank rows they name are read as a question's own records read one (evidence_lines)."""
  named = list(dict.fromkeys(row["transaction_id"] for row in rows if is_uuid(row["transaction_id"])))
  [lines] = await evidence_lines(session, company_id, [[{"kind": "transaction", "id": row_id} for row_id in named]])
  bank_rows: dict[str, QuestionOperationBankRow] = {
    line["id"]: {"label": line["label"], "amount": line["amount"], "currency": line["currency"]} for line in lines if line["found"]
  }
  return [
    {
      "operation_id": row["id"],
      "operation_number": operation_number_of(row),
      "operation_type": _stated(row["operation_type"]) or "",
      "title": row["title"] or "",
      "status": row["status"],
      "journal_entry_id": _posted_entry_of(row),
      "bank_row": bank_rows.get(row["transaction_id"]),
      "document_name": _stated(row["document_name"]),
      "voucher_label": _stated(row["voucher_label"]),
    }
    for row in rows
  ]


async def question_operations(session: AsyncSession, company_id: UUID | str, question_ids: Sequence[str]) -> dict[str, list[QuestionOperation]]:
  """The operations linked to each of the questions, in the order they were linked, by question id. A question without any has no entry.

  Of the staged input only the id of the bank row is read (params.transaction_id), and of the preview only the file and the verifikat label it
  names."""
  if not question_ids:
    return {}
  rows = await db.rows(
    session,
    """
      SELECT link.question_id, op.id, op.operation_number, op.operation_type, op.title, op.status, op.result_data,
             op.params->>'transaction_id' AS transaction_id, op.preview_data->>'document_file_name' AS document_name,
             op.preview_data->>'voucher_label' AS voucher_label
        FROM company_question_operations link
        JOIN pending_operations op ON op.id = link.operation_id AND op.company_id = link.company_id
       WHERE link.company_id = CAST(:company_id AS uuid) AND link.question_id = ANY(CAST(:ids AS uuid[]))
       ORDER BY link.created_at, link.operation_id
    """,
    {"company_id": str(company_id), "ids": list(question_ids)},
  )
  by_question: dict[str, list[QuestionOperation]] = {}
  for row, operation in zip(rows, await operations_of_rows(session, company_id, rows), strict=True):
    by_question.setdefault(row["question_id"], []).append(operation)
  return by_question
