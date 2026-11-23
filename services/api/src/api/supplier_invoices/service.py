"""Supplier invoice services. Stubs for the parts other modules need before purchasing is ported (PLAN 4.10)."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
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


async def resolve_inbox_credit_target(session: AsyncSession, company_id: UUID, item: dict[str, Any], *, supplier_id: str | None = None) -> Any:
  """src/lib/supplier-invoices/credit-target.ts resolveInboxCreditTarget: the invoice an inbox credit note credits
  (api.supplier_invoices.credit_target, ported early by purchasing.api.02)."""
  from api.supplier_invoices.credit_target import resolve_inbox_credit_target as resolve

  return await resolve(session, company_id, item, supplier_id=supplier_id)


async def rotate_company_inbox(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """The `rotate_company_inbox(p_company_id)` RPC (db_objects: purchasing, python_service): retire the company's
  active inbox address and create a new active `company_inboxes` row, returned. Owner/admin only (sqlstate 42501 for
  anyone else, including a caller without a user); a signed-in caller that is not a member of the company is refused
  first with sqlstate 42501 'caller is not a member of company ...'. Ported by purchasing.api.02: the three steps run
  in one savepoint, so a failure on any of them leaves the company's active inbox in place."""
  await guard_jwt_member(session, company_id)
  user_id = session_user_id(session)
  authorized = (
    user_id is not None
    and (
      await session.execute(
        text("SELECT 1 FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = :u AND role IN ('owner', 'admin')"),
        {"c": str(company_id), "u": user_id},
      )
    ).scalar_one_or_none()
    is not None
  )
  if not authorized:
    raise RpcRaise("Not authorized to rotate inbox for this company", "42501")

  company_name = (await session.execute(text("SELECT name FROM companies WHERE id = CAST(:c AS uuid)"), {"c": str(company_id)})).scalar_one_or_none()
  if company_name is None:
    raise RpcRaise("Company not found", "P0002")

  async with session.begin_nested():
    await session.execute(
      text("UPDATE company_inboxes SET status = 'deprecated', deprecated_at = now() WHERE company_id = CAST(:c AS uuid) AND status = 'active'"),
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


async def claim_custom_domain(session: AsyncSession, company_id: UUID, user_id: UUID, raw_domain: str) -> dict[str, Any]:
  """POST /extensions/invoice-inbox/inbox/domain with claimCustomDomain (src/extensions/general/invoice-inbox/index.ts
  and lib/custom-domains.ts): claim `raw_domain` as the company's custom inbound domain. Owner/admin only: anyone else
  gets {ok: False, status: 403, error: 'Behörighet saknas.'} and no company_inbound_domains row is written (the route's
  isCompanyAdmin check, plus the company_inbound_domains_insert policy Fortknox does not have). On success
  {ok: True, data: <the row>}; the other refusals keep the TS's status and Swedish error. Ported by purchasing.api.02
  over api.supplier_invoices.custom_domains."""
  from api.supplier_invoices import custom_domains

  if not await custom_domains.is_company_admin(session, user_id, company_id):
    return {"ok": False, "status": 403, "error": "Behörighet saknas."}
  result = await custom_domains.claim_custom_domain(session, company_id, raw_domain)
  if result.ok:
    return {"ok": True, "data": result.data}
  return {"ok": False, "status": result.status, "error": result.error}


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


async def extract_invoice_fields(*, buffer: bytes, mime_type: str, file_name: str, own_company: dict[str, Any] | None = None) -> dict[str, Any]:
  """extractInvoiceFields: the invoice/receipt reading of one file (`{data, rawText, model, skipped}`, an empty
  result on failure rather than a raise), api.supplier_invoices.extract_invoice_fields (purchasing.api.03)."""
  from api.supplier_invoices.extract_invoice_fields import extract_invoice_fields as extract

  return await extract(buffer=buffer, mime_type=mime_type, file_name=file_name, own_company=own_company)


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
) -> dict[str, Any]:
  """The `link_supplier_invoice_to_voucher(p_supplier_invoice_id, p_journal_entry_id, p_user_id, p_company_id,
  p_notes)` RPC: settle the supplier invoice against a posted voucher's settlement side and write the
  supplier_invoice_payments row (api.supplier_invoices.voucher_settlement_rpc, purchasing.tests.01)."""
  from api.supplier_invoices.voucher_settlement_rpc import link_supplier_invoice_to_voucher as link

  return await link(session, supplier_invoice_id, journal_entry_id, user_id, company_id, notes)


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
) -> dict[str, Any]:
  """The `attach_supplier_invoice_settlement_voucher(...)` RPC: attach the verifikat that paid an already settled
  invoice as its missing supplier_invoice_payments row (purchasing.tests.01)."""
  from api.supplier_invoices.voucher_settlement_rpc import attach_supplier_invoice_settlement_voucher as attach

  return await attach(session, supplier_invoice_id, journal_entry_id, user_id, company_id, notes, dry_run)


async def complete_bokio_supplier_invoice(
  session: AsyncSession,
  company_id: UUID | None,
  consent_id: UUID,
  invoice_id: UUID | None,
  run_id: UUID,
  source: Any,
  expected: dict[str, Any] | None,
  plan: dict[str, Any],
  dry_run: bool = True,
) -> dict[str, Any]:
  """The `complete_bokio_supplier_invoice(p_company_id, p_consent_id, p_invoice_id, p_run_id, p_source, p_expected,
  p_plan, p_dry_run)` RPC (db_objects: purchasing, python_service; SECURITY DEFINER, migration
  20260922172815_bokio_supplier_completion): complete a migrated Bokio supplier invoice's header, rows and paid date
  from the Bokio source under the company's completion lease (api.parties.bokio_completion), writing the
  migration_source_records provenance, a SupplierInvoiceCompleted processing_history row and a receipt in
  bokio_supplier_completion_entries. Returns `{changed, rows, outcome, ...}`; a repeat returns the saved receipt.
  Import mode (`plan = {"origin": "import"}`; `invoice_id` None and `source` a batch of `{invoice_id, source}`) only
  records provenance. Refusals raise BOKIO_* (P0001), or 42501 for a non-member. Stub (PLAN 4.10), needed by
  parties.tests.01 (tests/pg/bokio-supplier-completion)."""
  raise PortStub("function:complete_bokio_supplier_invoice")
