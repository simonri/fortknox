"""Invoice numbering (invoicing.api.01): the `peek_next_invoice_number` and `generate_invoice_number` RPCs
(db_objects: invoicing, python_service), ported statement by statement from their plpgsql bodies, and
src/lib/invoices/ensure-invoice-number.ts (ported early). invoicing.api.02 adds `generate_quote_number`.

The RPCs' fail-closed gate trusted a caller without auth.uid() (service role or a direct connection) and otherwise
required a company_members row (42501). Here the caller is the session's acting user (api.common.db context); a
session without one is the trusted service path, as in the other ported numbering RPCs (generate_article_number).
Each RPC runs in a savepoint, as it ran as one statement: a RAISE becomes RpcError (message and SQLSTATE).
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.db import current_db_context
from api.common.port_stub import PortStub
from api.parties.rpc import RpcError


async def _guard_member(session: AsyncSession, company_id: UUID | str) -> None:
  ctx = current_db_context(session)
  if ctx is None or ctx.user_id is None:
    return
  member = (
    await session.execute(text("SELECT 1 FROM company_members WHERE user_id = :u AND company_id = CAST(:c AS uuid)"), {"u": ctx.user_id, "c": str(company_id)})
  ).scalar_one_or_none()
  if member is None:
    raise RpcError(f"unauthorized: caller is not a member of company {company_id}", "42501")


async def _guard_writer(session: AsyncSession, company_id: UUID | str) -> None:
  """generate_quote_number's gate (20260902222000): a member AND not a viewer, so a viewer cannot consume the series."""
  ctx = current_db_context(session)
  if ctx is None or ctx.user_id is None:
    return
  member = (
    await session.execute(
      text("SELECT 1 FROM company_members WHERE user_id = :u AND company_id = CAST(:c AS uuid) AND role <> 'viewer'"),
      {"u": ctx.user_id, "c": str(company_id)},
    )
  ).scalar_one_or_none()
  if member is None:
    raise RpcError(f"unauthorized: caller may not allocate quote numbers for company {company_id}", "42501")


# The same gate guards the other numbering RPCs of the module (generate_sales_order_number).
guard_member = _guard_member


def _format(prefix: str | None, number: int, document_type: str) -> str:
  # CASE WHEN p_document_type = 'proforma' THEN 'PF-' ELSE COALESCE(v_prefix, '') END
  #   || LPAD(v_number::text, GREATEST(3, length(v_number::text)), '0')
  digits = str(number)
  head = "PF-" if document_type == "proforma" else (prefix or "")
  return head + digits.rjust(max(3, len(digits)), "0")


async def peek_next_invoice_number(session: AsyncSession, company_id: UUID | str, document_type: str = "invoice") -> str | None:
  """Previews the next invoice number without consuming it ('F001' for a fresh company with prefix F); None when the
  company has no settings row. A caller with a user in its context must be a member of the company (42501)."""
  try:
    async with session.begin_nested():
      await _guard_member(session, company_id)
      row = (
        await session.execute(
          text("SELECT invoice_prefix, next_invoice_number FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)}
        )
      ).first()
      if row is None or row.next_invoice_number is None:
        return None
      return _format(row.invoice_prefix, row.next_invoice_number, document_type)
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


async def generate_invoice_number(session: AsyncSession, company_id: UUID | str, invoice_id: UUID | str, document_type: str = "invoice") -> str:
  """Allocates and persists the next invoice number for the invoice. Idempotent: a numbered invoice keeps its number
  without consuming one; the invoice row is locked FOR UPDATE, so two callers racing on the same draft get the same
  number and the counter advances by exactly one."""
  try:
    async with session.begin_nested():
      await _guard_member(session, company_id)
      found = (
        await session.execute(
          text("SELECT invoice_number FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE"),
          {"i": str(invoice_id), "c": str(company_id)},
        )
      ).first()
      if found is None:
        raise RpcError(f"Invoice {invoice_id} not found in company {company_id}")
      if found.invoice_number is not None:
        return found.invoice_number

      allocated = (
        await session.execute(
          text("""
            UPDATE company_settings SET next_invoice_number = next_invoice_number + 1, updated_at = now()
            WHERE company_id = CAST(:c AS uuid) RETURNING invoice_prefix, next_invoice_number - 1 AS number
          """),
          {"c": str(company_id)},
        )
      ).first()
      if allocated is None or allocated.number is None:
        raise RpcError(f"Company settings not found for company {company_id}")

      final = _format(allocated.invoice_prefix, allocated.number, document_type)
      await session.execute(
        text("UPDATE invoices SET invoice_number = :n WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)"),
        {"n": final, "i": str(invoice_id), "c": str(company_id)},
      )
      return final
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


async def generate_delivery_note_number(session: AsyncSession, company_id: UUID | str) -> str:
  """The `generate_delivery_note_number(p_company_id)` RPC: allocates the next delivery-note number,
  `FS-<year>NNN` (the year of CURRENT_DATE; LPAD to 3, which truncates a longer number as the SQL did)."""
  try:
    async with session.begin_nested():
      await _guard_member(session, company_id)
      row = (
        await session.execute(
          text("""
            UPDATE company_settings SET next_delivery_note_number = next_delivery_note_number + 1, updated_at = now()
            WHERE company_id = CAST(:c AS uuid)
            RETURNING next_delivery_note_number - 1 AS number,
                      'FS-' || EXTRACT(YEAR FROM CURRENT_DATE)::text || LPAD((next_delivery_note_number - 1)::text, 3, '0') AS formatted
          """),
          {"c": str(company_id)},
        )
      ).first()
      if row is None or row.number is None:
        raise RpcError(f"Company settings not found for company {company_id}")
      return row.formatted
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


async def ensure_invoice_number(session: AsyncSession, company_id: UUID | str, invoice: dict[str, Any]) -> str:
  """Assign an invoice number to a draft invoice (ensure-invoice-number.ts). Idempotent: if the row already has a
  number, returns it unchanged without consuming a sequence number. Proforma document_type produces a 'PF-' prefix;
  everything else uses the company's configured invoice_prefix. Sets `invoice["invoice_number"]` as the TS mutated
  its argument."""
  if invoice.get("invoice_number"):
    return invoice["invoice_number"]

  # Self-billing invoices we received carry the COUNTERPARTY's number; we must never consume our own löpnummerserie
  # for them (BFL 5 kap 6§).
  if invoice.get("is_self_billed"):
    if not invoice.get("external_invoice_number"):
      raise RuntimeError("Self-billed invoice is missing external_invoice_number")
    return invoice["external_invoice_number"]

  try:
    assigned = await generate_invoice_number(session, company_id, invoice["id"], invoice.get("document_type") or "invoice")
  except RpcError as e:
    raise RuntimeError(f"Failed to assign invoice number: {e.message}") from e
  if not assigned:
    raise RuntimeError("Failed to assign invoice number: no value returned")

  invoice["invoice_number"] = assigned
  return assigned


async def generate_quote_number(session: AsyncSession, company_id: UUID | str) -> str:
  """The `generate_quote_number(p_company_id)` RPC: allocates the next offert number, `OF-nnn` (LPAD to at least 3,
  never truncated), from company_settings.next_quote_number."""
  try:
    async with session.begin_nested():
      await _guard_writer(session, company_id)
      number = (
        await session.execute(
          text("""
            UPDATE company_settings SET next_quote_number = next_quote_number + 1, updated_at = now()
            WHERE company_id = CAST(:c AS uuid) RETURNING next_quote_number - 1
          """),
          {"c": str(company_id)},
        )
      ).scalar_one_or_none()
      if number is None:
        raise RpcError(f"Company settings not found for company {company_id}")
      digits = str(number)
      return "OF-" + digits.rjust(max(3, len(digits)), "0")
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


async def invoice_number_series_status(
  session: AsyncSession, company_id: UUID | str, document_type: str = "invoice", prefix: str | None = None, next_number: int | None = None
) -> dict[str, Any] | None:
  """The `invoice_number_series_status` RPC (db_objects: invoicing, python_service): where the company's invoice
  series stands, or how a proposed prefix and next number would stand ({prefix, next_invoice_number, next_number,
  highest_number, behind, first_allowed}); None without a settings row."""
  raise PortStub("function:invoice_number_series_status")
