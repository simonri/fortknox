"""What Hem reads from the worklist, the notices and the open questions (agent.api.13/25). Stubs (PLAN 4.10) for
workspace.web.01/02 (api.workspace.hem), all but the notices and the worklist's counts and lists; the agent module replaces each with its port.

Every read answers the shape of the TS as plain JSON values (keys as in the TS, a numeric as Decimal). The TS started
them together and shared their promises; one session runs one statement at a time, so a caller passes the answers it
already has. Each list soft-fails to empty (or None) with a logged error, as in the TS.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.notices.aggregate import get_company_notices as get_company_notices
from api.agent.worklist.aggregate import get_worklist_counts as get_worklist_counts
from api.agent.worklist.due import list_attested_to_pay_due as list_attested_to_pay_due
from api.agent.worklist.due import list_bank_switch_due as list_bank_switch_due
from api.agent.worklist.due import list_documents_to_sign as list_documents_to_sign
from api.agent.worklist.due import list_expense_payouts_due as list_expense_payouts_due
from api.agent.worklist.due import list_payments_failed_due as list_payments_failed_due
from api.agent.worklist.due import list_payments_to_sign_due as list_payments_to_sign_due
from api.agent.worklist.due import list_payments_verification_due as list_payments_verification_due
from api.agent.worklist.due import list_supplier_invoice_attests_due as list_supplier_invoice_attests_due
from api.agent.worklist.due import list_supplier_payee_changes_due as list_supplier_payee_changes_due
from api.agent.worklist.suggested_matches import SUGGESTED_MATCH_SCAN_CAP as SUGGESTED_MATCH_SCAN_CAP
from api.agent.worklist.suggested_matches import list_suggested_matches as list_suggested_matches
from api.common.port_stub import PortStub

type Row = dict[str, Any]


async def list_missing_underlag_sample(session: AsyncSession, company_id: UUID | str) -> Row:
  """listMissingUnderlagSample: MissingUnderlagSample {total, sampled, top}."""
  raise PortStub("src/lib/worklist/missing-underlag.ts:listMissingUnderlagSample")


async def list_resume_items(session: AsyncSession, company_id: UUID | str, now: datetime) -> list[Row]:
  """listResumeItems: ResumeItem, the drafts of the Fortsätt pane."""
  raise PortStub("src/lib/worklist/resume.ts:listResumeItems")


async def count_open_questions(session: AsyncSession, company_id: UUID | str) -> int:
  """countOpenQuestions: 0 where the question list is not switched on, and on a failed read."""
  raise PortStub("src/lib/questions/app-answer.ts:countOpenQuestions")


async def list_app_questions(session: AsyncSession, company_id: UUID | str) -> list[Row]:
  """listAppQuestions: AppQuestion, the company's open questions with their evidence lines, the oldest first. Raises on a
  failed read."""
  raise PortStub("src/lib/questions/app-answer.ts:listAppQuestions")


async def has_answer_since(session: AsyncSession, company_id: UUID | str, since: datetime) -> bool:
  """hasAnswerSince: False where the question list is not switched on, and on a failed read."""
  raise PortStub("src/lib/questions/app-answer.ts:hasAnswerSince")
