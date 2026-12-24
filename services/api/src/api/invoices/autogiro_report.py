"""src/lib/invoices/autogiro/import-report.ts: reading a report from Bankgirot, and settling debits without one.

Stub (PLAN 4.10), needed by invoicing.api.15's report and settle routes; invoicing.api.21 ports it (with reports.ts and
codes.ts), carrying the autogiro tables' write policies as autogiro_service.py does.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def import_autogiro_report(
  session: AsyncSession,
  *,
  company_id: UUID,
  user_id: UUID,
  content: str,
  filename: str | None,
  apply: bool,
  today: str,
  decisions: Mapping[str, str] | None = None,
) -> dict[str, Any]:
  """importAutogiroReport: {ok: True, kind, applied, repeat, sealed, issues, debits, mandates, settlement (the deposits to
  attach), answer_file ({filename, content} or None), file_id} or {ok: False, code, details?}. `decisions` approve or reject
  the internet-bank mandates per payer number; absent payers are left pending."""
  raise PortStub("src/lib/invoices/autogiro/import-report.ts:importAutogiroReport")


async def deposits_from_own_debits(session: AsyncSession, company_id: UUID, today: str) -> dict[str, Any]:
  """depositsFromOwnDebits: the debits whose payment day has come as one deposit per day, {deposits, debit_ids} (parallel
  lists), or {ok: False, code}."""
  raise PortStub("src/lib/invoices/autogiro/import-report.ts:depositsFromOwnDebits")


async def mark_debits_debited(session: AsyncSession, company_id: UUID, debit_ids: Sequence[str], date: str) -> None:
  raise PortStub("src/lib/invoices/autogiro/import-report.ts:markDebitsDebited")
