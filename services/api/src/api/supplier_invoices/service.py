"""Supplier invoice services other modules call."""

from collections.abc import Iterable
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.supplier_invoices.payment_batch_rpc import create_supplier_payment_batch as create_supplier_payment_batch
from api.supplier_invoices.rpc_common import RpcRaise, guard_jwt_member, session_user_id


async def get_next_arrival_number(session: AsyncSession, company_id: UUID) -> int:
  """The `get_next_arrival_number(p_company_id)` RPC (db_objects: purchasing, python_service; called by
  src/lib/supplier-invoices/create.ts and credit.ts): the next ankomstnummer for the company. A caller with a user in
  its context must be a member of the company (42501). Ported by purchasing.api.01: the floor is
  company_settings.next_arrival_number (1 when the row or the value is missing), above the company's highest number."""
  await guard_jwt_member(session, company_id)
  floor = (
    await session.execute(text("SELECT COALESCE(next_arrival_number, 1) FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
  ).scalar_one_or_none()
  next_number = (
    await session.execute(
      text(
        "SELECT GREATEST(COALESCE(MAX(arrival_number), 0) + 1, COALESCE(CAST(:floor AS integer), 1)) FROM supplier_invoices WHERE company_id = CAST(:c AS uuid)"
      ),
      {"c": str(company_id), "floor": floor},
    )
  ).scalar_one()
  return int(next_number)


async def backfill_supplier_payment_details(session: AsyncSession, company_id: UUID, supplier_id: str, details: dict[str, Any]) -> Any:
  """src/lib/supplier-invoices/payment-details-backfill.ts backfillSupplierPaymentDetails: give a supplier the
  bankgiro, plusgiro, IBAN or BIC a scan read when it lacks them; the columns written (api.supplier_invoices.
  payment_details_backfill, purchasing.api.06)."""
  from api.supplier_invoices.payment_details_backfill import backfill_supplier_payment_details as backfill

  return await backfill(session, company_id, supplier_id, details)


def is_valid_iban(raw: str | None) -> bool:
  """src/lib/payments/payment-details.ts isValidIban (api.transactions.payments.payment_details)."""
  from api.transactions.payments.payment_details import is_valid_iban as impl

  return impl(raw)


def is_valid_bic(raw: str | None) -> bool:
  """src/lib/payments/payment-details.ts isValidBic (api.transactions.payments.payment_details)."""
  from api.transactions.payments.payment_details import is_valid_bic as impl

  return impl(raw)


async def resolve_inbox_credit_target(session: AsyncSession, company_id: UUID, item: dict[str, Any], *, supplier_id: str | None = None) -> Any:
  """src/lib/supplier-invoices/credit-target.ts resolveInboxCreditTarget: the invoice an inbox credit note credits
  (api.supplier_invoices.credit_target, ported early by purchasing.api.02)."""
  from api.supplier_invoices.credit_target import resolve_inbox_credit_target as resolve

  return await resolve(session, company_id, item, supplier_id=supplier_id)


async def _is_owner_or_admin(session: AsyncSession, company_id: UUID) -> bool:
  user_id = session_user_id(session)
  return (
    user_id is not None
    and (
      await session.execute(
        text("SELECT 1 FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = :u AND role IN ('owner', 'admin')"),
        {"c": str(company_id), "u": user_id},
      )
    ).scalar_one_or_none()
    is not None
  )


async def rotate_company_inbox(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """The `rotate_company_inbox(p_company_id)` RPC (db_objects: purchasing, python_service): retire every address of the
  company that still receives (the active one and the previous ones a rename kept) and create a new active
  `company_inboxes` row, returned. Owner/admin only (sqlstate 42501 for anyone else, including a caller without a user); a
  signed-in caller that is not a member of the company is refused first with sqlstate 42501 'caller is not a member of
  company ...'. The three steps run in one savepoint, so a failure on any of them leaves the company's addresses in
  place."""
  await guard_jwt_member(session, company_id)
  if not await _is_owner_or_admin(session, company_id):
    raise RpcRaise("Not authorized to rotate inbox for this company", "42501")

  company_name = (await session.execute(text("SELECT name FROM companies WHERE id = CAST(:c AS uuid)"), {"c": str(company_id)})).scalar_one_or_none()
  if company_name is None:
    raise RpcRaise("Company not found", "P0002")

  async with session.begin_nested():
    await session.execute(
      text("UPDATE company_inboxes SET status = 'deprecated', deprecated_at = now() WHERE company_id = CAST(:c AS uuid) AND status IN ('active', 'previous')"),
      {"c": str(company_id)},
    )
    # generate_inbox_local_part stays SQL (the helper of the kept auto_provision_company_inbox trigger).
    row = (
      (
        await session.execute(
          text("""
            WITH part AS (SELECT public.generate_inbox_local_part(:name) AS local_part)
            INSERT INTO company_inboxes (company_id, local_part, slug_seed, status)
            SELECT CAST(:c AS uuid), local_part, regexp_replace(local_part, '-[^-]+$', ''), 'active' FROM part
            RETURNING *
          """),
          {"c": str(company_id), "name": company_name},
        )
      )
      .mappings()
      .one()
    )
  return dict(row)


async def rename_company_inbox(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """The `rename_company_inbox(p_company_id)` RPC (db_objects: purchasing, python_service; Accounted migration
  20261021001100): turn the company's active inbox address into 'previous' and create a new active one from the
  current company name, returned. Owner/admin only (42501, a non-member refused first by the tenant guard); 'Company
  not found' and 'No active inbox address to rename' are P0002; an address already carrying the name is PT409.
  The steps run in one savepoint, with the active row locked, so two clicks cannot both turn it into 'previous'."""
  await guard_jwt_member(session, company_id)
  if not await _is_owner_or_admin(session, company_id):
    raise RpcRaise("Not authorized to rename inbox for this company", "42501")

  company_name = (await session.execute(text("SELECT name FROM companies WHERE id = CAST(:c AS uuid)"), {"c": str(company_id)})).scalar_one_or_none()
  if company_name is None:
    raise RpcRaise("Company not found", "P0002")

  async with session.begin_nested():
    current = (
      await session.execute(
        text("SELECT id, slug_seed FROM company_inboxes WHERE company_id = CAST(:c AS uuid) AND status = 'active' FOR UPDATE"), {"c": str(company_id)}
      )
    ).one_or_none()
    if current is None:
      raise RpcRaise("No active inbox address to rename", "P0002")
    local_part, slug_seed = (
      await session.execute(
        text("SELECT part, regexp_replace(part, '-[^-]+$', '') FROM public.generate_inbox_local_part(CAST(:name AS text)) AS part"), {"name": company_name}
      )
    ).one()
    if slug_seed == current.slug_seed:
      raise RpcRaise("The inbox address already carries the company name", "PT409")
    await session.execute(text("UPDATE company_inboxes SET status = 'previous' WHERE id = :id"), {"id": current.id})
    row = (
      (
        await session.execute(
          text("INSERT INTO company_inboxes (company_id, local_part, slug_seed, status) VALUES (CAST(:c AS uuid), :l, :s, 'active') RETURNING *"),
          {"c": str(company_id), "l": local_part, "s": slug_seed},
        )
      )
      .mappings()
      .one()
    )
  return dict(row)


async def fetch_own_company_identity(session: AsyncSession, company_id: str) -> dict[str, Any]:
  """src/extensions/general/invoice-inbox/lib/extract-invoice-fields.ts fetchOwnCompanyIdentity: the company's name
  and org number for the extraction's own-company guard (`{orgNumber, name, companyId}`, nulls on any failure, never
  raising: a persistent lookup failure only disables the guard, and this warning reveals it). Ported early by
  purchasing.api.02."""
  from api.common.logger import create_logger
  from api.documents import repository

  fetched = await repository.fetch(session, "SELECT name, org_number FROM companies WHERE id = CAST(:c AS uuid)", {"c": str(company_id)})
  if fetched.error is not None:
    create_logger("invoice-inbox-extract").warn("own_company_identity_lookup_failed", {"company_id": company_id, "error": fetched.error.get("message")})
    return {"orgNumber": None, "name": None, "companyId": company_id}
  row = fetched.first or {}
  return {"orgNumber": row.get("org_number"), "name": row.get("name"), "companyId": company_id}


async def extract_invoice_fields(
  *, buffer: bytes, mime_type: str, file_name: str, own_company: dict[str, Any] | None = None, email_context: dict[str, Any] | None = None
) -> dict[str, Any]:
  """extractInvoiceFields: the invoice/receipt reading of one file (`{data, rawText, model, skipped}`, an empty
  result on failure rather than a raise), api.supplier_invoices.extract_invoice_fields (purchasing.api.03)."""
  from api.supplier_invoices.extract_invoice_fields import extract_invoice_fields as extract

  return await extract(buffer=buffer, mime_type=mime_type, file_name=file_name, own_company=own_company, email_context=email_context)


def is_supplier_invoice_rounding_item(item: Any, amount: Any, currency: str | None) -> bool:
  """src/lib/supplier-invoices/rounding-item.ts isSupplierInvoiceRoundingItem: the zero-VAT 3740 öresavrundning row
  the SEK editor creates (api.supplier_invoices.rounding_item, purchasing.api.06)."""
  from api.supplier_invoices.rounding_item import is_supplier_invoice_rounding_item as is_rounding_item

  return is_rounding_item(item, amount, currency)


def supplier_invoice_display_figures(invoice: Any) -> dict[str, Any]:
  """src/lib/supplier-invoices/display-figures.ts supplierInvoiceDisplayFigures: {exactTotal, rounding, toPay}
  (api.supplier_invoices.display_figures, purchasing.api.06)."""
  from api.supplier_invoices.display_figures import supplier_invoice_display_figures as figures

  return dict(figures(invoice))


async def link_supplier_invoice_to_voucher(
  session: AsyncSession,
  supplier_invoice_id: UUID | str,
  journal_entry_id: UUID | str,
  user_id: UUID | str | None,
  company_id: UUID | str,
  notes: str | None = None,
  amount: Decimal | float | None = None,
  event_ids: Iterable[UUID | str | None] | None = None,
  event_mode: str | None = None,
  link_basis: str | None = "user_confirmed",
) -> dict[str, Any]:
  """The `link_supplier_invoice_to_voucher(...)` RPC: settle the supplier invoice against a posted voucher's settlement side and write the
  supplier_invoice_payments row (api.supplier_invoices.voucher_settlement_rpc, purchasing.tests.01)."""
  from api.supplier_invoices.voucher_settlement_rpc import link_supplier_invoice_to_voucher as link

  return await link(session, supplier_invoice_id, journal_entry_id, user_id, company_id, notes, amount, event_ids, event_mode, link_basis)


async def supplier_invoice_settlement_side(session: AsyncSession, supplier_invoice_id: UUID | str, company_id: UUID | str) -> dict[str, str] | None:
  """The `supplier_invoice_settlement_side(p_supplier_invoice_id, p_company_id)` RPC: `{settlement_side,
  account_prefix, entry_side}`, None for an invoice the company does not have (purchasing.tests.01)."""
  from api.supplier_invoices.voucher_settlement_rpc import supplier_invoice_settlement_side as settlement_side

  return await settlement_side(session, supplier_invoice_id, company_id)


async def attach_supplier_invoice_settlement_voucher(
  session: AsyncSession,
  supplier_invoice_id: UUID | str,
  journal_entry_id: UUID | str,
  user_id: UUID | str | None,
  company_id: UUID | str,
  notes: str | None = None,
  dry_run: bool | None = False,
  link_basis: str | None = "user_confirmed",
) -> dict[str, Any]:
  """The `attach_supplier_invoice_settlement_voucher(...)` RPC: attach the verifikat that paid an already settled
  invoice as its missing supplier_invoice_payments row (purchasing.tests.01)."""
  from api.supplier_invoices.voucher_settlement_rpc import attach_supplier_invoice_settlement_voucher as attach

  return await attach(session, supplier_invoice_id, journal_entry_id, user_id, company_id, notes, dry_run, link_basis)


async def unlink_supplier_invoice_from_voucher(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str | None, supplier_invoice_id: UUID | str, payment_id: UUID | str
) -> dict[str, Any]:
  """The `unlink_supplier_invoice_from_voucher(...)` RPC: take back the payment row a link to an existing verifikat wrote.
  `{ok: True, payment_id, journal_entry_id, unlinked_amount, invoice_status, paid_amount, remaining_amount,
  cleared_transaction_tags, document_on_voucher}` or `{ok: False, code, details?}` (purchasing.tests.05)."""
  from api.supplier_invoices.voucher_settlement_rpc import unlink_supplier_invoice_from_voucher as unlink

  return await unlink(session, company_id, user_id, supplier_invoice_id, payment_id)


async def complete_bokio_supplier_invoice(
  session: AsyncSession,
  company_id: UUID | None,
  consent_id: UUID,
  invoice_id: UUID | None,
  run_id: UUID | None,
  source: Any,
  expected: dict[str, Any] | None,
  plan: dict[str, Any] | None,
  dry_run: bool | None = True,
) -> dict[str, Any]:
  """The `complete_bokio_supplier_invoice(...)` RPC (api.supplier_invoices.bokio_completion_rpc). Imported on call: the
  RPC module reaches the bookkeeping engine, which imports invoicing, which imports this module."""
  from api.supplier_invoices.bokio_completion_rpc import complete_bokio_supplier_invoice as complete

  return await complete(session, company_id, consent_id, invoice_id, run_id, source, expected, plan, dry_run)


async def repair_fortnox_supplier_invoice_numbers(
  session: AsyncSession,
  company_id: UUID | None,
  rows: Any,
  actor: dict[str, Any] | None,
  dry_run: bool = True,
  correlation_id: UUID | None = None,
) -> dict[str, Any]:
  """The `repair_fortnox_supplier_invoice_numbers(p_company_id, p_rows, p_actor, p_dry_run, p_correlation_id)` RPC
  (db_objects: purchasing, python_service): puts the supplier's own number on invoices the Fortnox import stored under
  their löpnummer, reporting {company_id, dry_run, correlation_id, counts, rows}. Refusals carry the RPC's `sqlstate`
  (api.supplier_invoices.fortnox_number_rpc)."""
  from api.supplier_invoices.fortnox_number_rpc import repair_fortnox_supplier_invoice_numbers as repair

  return await repair(session, company_id, rows, actor, dry_run, correlation_id)


async def revert_fortnox_supplier_invoice_numbers(
  session: AsyncSession, company_id: UUID | None, correlation_id: UUID | None, actor: dict[str, Any] | None, dry_run: bool = True
) -> dict[str, Any]:
  """The `revert_fortnox_supplier_invoice_numbers(p_company_id, p_correlation_id, p_actor, p_dry_run)` RPC (db_objects:
  purchasing, python_service): undoes one repair run in reverse write order, reporting {company_id, dry_run,
  reverted_correlation_id, correlation_id, counts, rows}. Refusals carry the RPC's `sqlstate`
  (api.supplier_invoices.fortnox_number_rpc)."""
  from api.supplier_invoices.fortnox_number_rpc import revert_fortnox_supplier_invoice_numbers as revert

  return await revert(session, company_id, correlation_id, actor, dry_run)


async def get_kpi_supplier_invoices(session: AsyncSession, company_id: UUID | str, from_date: str, to_date: str) -> list[dict[str, Any]]:
  """The `get_kpi_supplier_invoices(p_company_id, p_from, p_to)` RPC (api.supplier_invoices.kpi_reads), for
  reports' fetch_top_supplier_invoices."""
  from api.supplier_invoices.kpi_reads import get_kpi_supplier_invoices as read

  return await read(session, company_id, from_date, to_date)


async def load_attest_queues(session: AsyncSession, company_ids: list[str], today: str) -> dict[str, dict[str, Any]]:
  """src/lib/supplier-invoices/attest-queues.ts loadAttestQueues, for the byrå client list (api.supplier_invoices.
  attest_queues): each attesting company's queues {waiting, ready}; a company without an attest step is left out."""
  from api.supplier_invoices.attest_queues import load_attest_queues as impl

  return {company_id: {**queues} for company_id, queues in (await impl(session, company_ids, today)).items()}
