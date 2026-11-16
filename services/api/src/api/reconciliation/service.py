"""Reconciliation services. Stubs for the parts other modules need before reconciliation is ported (PLAN 4.10)."""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def get_account_gl_lines_for_matching(
  session: AsyncSession,
  company_id: UUID,
  account_number: str = "1930",
  date_from: date | None = None,
  date_to: date | None = None,
  *,
  include_matched: bool = False,
) -> list[dict[str, Any]]:
  """The `get_account_gl_lines_for_matching(...)` RPC (db_objects: reconciliation, python_service; SECURITY DEFINER
  with the 20260611120000 tenant guard): posted lines on the account for bank matching, each row with line_id,
  journal_entry_id, debit_amount, credit_amount, line_description, entry_date, voucher_number, voucher_series,
  entry_description, source_type and linked_transaction_count. A signed-in caller that is not a member of the company
  gets no rows; the trusted server path (no user) reads every company."""
  raise PortStub("function:get_account_gl_lines_for_matching")


async def insert_attachment_row(session: AsyncSession, company_id: UUID, attachment: dict[str, Any]) -> dict[str, Any]:
  """src/lib/reconciliation/attachments-store.ts insertAttachmentRow: insert an account_reconciliation_attachments row
  (account_key, through_date, file_name, mime_type, size_bytes, storage_bucket, storage_path, sha256, note,
  uploaded_by) and return it as an AttachmentRow; a failed insert raises `Kunde inte spara underlag: <message>`.

  Accounted ran it on the caller's RLS client, so the account_reconciliation_attachments_insert policy refused the
  insert unless uploaded_by is the caller (auth.uid(), here the session's app.user_id) and the caller is an owner,
  admin or member of the company: a viewer cannot attach, and nobody attaches in someone else's name. The port keeps
  that refusal (PLAN 4.2 permission checks)."""
  raise PortStub("src/lib/reconciliation/attachments-store.ts:insertAttachmentRow")
