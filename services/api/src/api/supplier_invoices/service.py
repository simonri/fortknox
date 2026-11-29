"""Supplier invoice services. Stubs for the parts other modules need before purchasing is ported (PLAN 4.10)."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def attach_supplier_invoice_settlement_voucher(
  session: AsyncSession,
  *,
  supplier_invoice_id: str,
  journal_entry_id: str,
  user_id: UUID | str,
  company_id: UUID | str,
  notes: str | None,
  dry_run: bool,
) -> dict[str, Any] | None:
  """The `attach_supplier_invoice_settlement_voucher(p_supplier_invoice_id, p_journal_entry_id, p_user_id,
  p_company_id, p_notes, p_dry_run)` RPC (db_objects: purchasing, python_service; migration 20260921084700): record the
  verifikat that paid an ALREADY settled supplier invoice as its single supplier_invoice_payments row. Returns the
  jsonb `{ok: true, dry_run, payment_id, supplier_invoice_id, journal_entry_id, payment_date, amount,
  voucher_capacity_after}` or a refusal `{ok: false, code: 'ATTACH_SI_SETTLEMENT_*', details?}`; a database error
  raises. Stub (PLAN 4.10), needed by invoicing.api.03 (lib/invoices/attach-settlement-voucher.ts)."""
  raise PortStub("function:attach_supplier_invoice_settlement_voucher")


async def get_next_arrival_number(session: AsyncSession, company_id: UUID) -> int:
  """The `get_next_arrival_number(p_company_id)` RPC (db_objects: purchasing, python_service; called by
  src/lib/supplier-invoices/create.ts and credit.ts): the next ankomstnummer for the company. A caller with a user in
  its context must be a member of the company (42501)."""
  raise PortStub("function:get_next_arrival_number")


async def backfill_supplier_payment_details(session: AsyncSession, company_id: UUID, supplier_id: str, details: dict[str, Any]) -> Any:
  """src/lib/supplier-invoices/payment-details-backfill.ts backfillSupplierPaymentDetails: give a supplier the
  bankgiro, plusgiro or IBAN a scan read when it lacks them. Stub (PLAN 4.10), needed by documents.api.01."""
  raise PortStub("src/lib/supplier-invoices/payment-details-backfill.ts:backfillSupplierPaymentDetails")


def is_valid_iban(raw: str | None) -> bool:
  """src/lib/supplier-invoices/payment-details-backfill.ts isValidIban: the IBAN normalized (normalizeIban) has the
  `^[A-Z]{2}\\d{2}[A-Z0-9]{11,30}$` shape and passes the ISO 7064 mod-97 check. Stub (PLAN 4.10), needed by
  invoicing.api.01 (lib/invoices/peppol-bis-billing.ts)."""
  raise PortStub("src/lib/supplier-invoices/payment-details-backfill.ts:isValidIban")


def is_valid_bic(raw: str | None) -> bool:
  """src/lib/supplier-invoices/payment-details-backfill.ts isValidBic: whitespace removed and upper-cased, the value
  matches `^[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?$`. Stub (PLAN 4.10), needed by invoicing.api.01."""
  raise PortStub("src/lib/supplier-invoices/payment-details-backfill.ts:isValidBic")


async def resolve_inbox_credit_target(session: AsyncSession, company_id: UUID, item: dict[str, Any], *, supplier_id: str | None = None) -> Any:
  """src/lib/supplier-invoices/credit-target.ts resolveInboxCreditTarget: the invoice an inbox credit note credits.
  Stub (PLAN 4.10), needed by documents.api.01."""
  raise PortStub("src/lib/supplier-invoices/credit-target.ts:resolveInboxCreditTarget")


async def rotate_company_inbox(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """The `rotate_company_inbox(p_company_id)` RPC (db_objects: purchasing, python_service): retire the company's
  active inbox address and create a new active `company_inboxes` row, returned. Owner/admin only (sqlstate 42501 for
  anyone else, including a caller without a user); a signed-in caller that is not a member of the company is refused
  first with sqlstate 42501 'caller is not a member of company ...'."""
  raise PortStub("function:rotate_company_inbox")


async def claim_custom_domain(session: AsyncSession, company_id: UUID, user_id: UUID, raw_domain: str) -> dict[str, Any]:
  """POST /extensions/invoice-inbox/inbox/domain with claimCustomDomain (src/extensions/general/invoice-inbox/index.ts
  and lib/custom-domains.ts): claim `raw_domain` as the company's custom inbound domain. Owner/admin only: anyone else
  gets {ok: False, status: 403, error: 'Behörighet saknas.'} and no company_inbound_domains row is written (the route's
  isCompanyAdmin check, plus the company_inbound_domains_insert policy Fortknox does not have). On success
  {ok: True, data: <the row>}; the other refusals keep the TS's status and Swedish error."""
  raise PortStub("src/extensions/general/invoice-inbox/lib/custom-domains.ts:claimCustomDomain")


async def fetch_own_company_identity(session: AsyncSession, company_id: str) -> dict[str, Any]:
  """src/extensions/general/invoice-inbox/lib/extract-invoice-fields.ts fetchOwnCompanyIdentity: the company's name
  and org number for the extraction's own-company guard (`{name, orgNumber}`, nulls on any failure). Stub (PLAN
  4.10), needed by documents.api.01 (the document-extraction handler)."""
  raise PortStub("src/extensions/general/invoice-inbox/lib/extract-invoice-fields.ts:fetchOwnCompanyIdentity")


async def extract_invoice_fields(*, buffer: bytes, mime_type: str, file_name: str, own_company: dict[str, Any]) -> dict[str, Any]:
  """extractInvoiceFields: the invoice/receipt reading of one file (`{data, rawText, model, skipped}`, an empty
  result on failure rather than a raise). Stub (PLAN 4.10), needed by documents.api.01 (the document-extraction
  handler)."""
  raise PortStub("src/extensions/general/invoice-inbox/lib/extract-invoice-fields.ts:extractInvoiceFields")


def is_supplier_invoice_rounding_item(item: Any, amount: Any, currency: str | None) -> bool:
  """src/lib/supplier-invoices/rounding-item.ts isSupplierInvoiceRoundingItem: the zero-VAT 3740 öresavrundning row
  the SEK editor creates (currency 'SEK', account 3740, vat_rate 0, |amount| <= 0.5). Stub (PLAN 4.10) for
  bookkeeping.api.07's early port of the supplier-invoice payment lines."""
  raise PortStub("src/lib/supplier-invoices/rounding-item.ts:isSupplierInvoiceRoundingItem")


def supplier_invoice_display_figures(invoice: Any) -> dict[str, Any]:
  """src/lib/supplier-invoices/display-figures.ts supplierInvoiceDisplayFigures: {exactTotal, rounding, toPay} of
  {total, currency, ore_rounding?}: getDisplayTotal with the company fallback `{ore_rounding: False}`, toPay its
  `displayed`. Stub (PLAN 4.10) for bookkeeping.api.07's early port of supplier-payment-lines.ts."""
  raise PortStub("src/lib/supplier-invoices/display-figures.ts:supplierInvoiceDisplayFigures")


async def link_supplier_invoice_to_voucher(
  session: AsyncSession,
  supplier_invoice_id: UUID | str,
  journal_entry_id: UUID | str,
  user_id: UUID | str | None,
  company_id: UUID | str,
  notes: str | None = None,
) -> dict[str, Any]:
  """The `link_supplier_invoice_to_voucher(p_supplier_invoice_id, p_journal_entry_id, p_user_id, p_company_id,
  p_notes)` RPC (db_objects: purchasing, python_service; SECURITY DEFINER): settle the supplier invoice against a
  posted voucher's 244x debit and write the supplier_invoice_payments row. Returns {ok: True, invoice_status,
  paid_amount, remaining_amount, payment_amount, fx_settled_sek, fx_residual_sek, fx_journal_entry_id,
  fx_voucher_number} or {ok: False, code ('LINK_SI_VOUCHER_*'), details}. A plain-SEK voucher settles a foreign invoice
  within the 10 % band, the residual booked as its own verifikat (underpayment 2440/3960, overpayment 7960/2440). The
  tenant guard (20260615120000): a signed-in non-member gets LINK_SI_VOUCHER_INVOICE_NOT_FOUND; for a signed-in caller
  the session's user, not `user_id`, is the payment row's user."""
  raise PortStub("function:link_supplier_invoice_to_voucher")


async def supplier_invoice_settlement_side(session: AsyncSession, supplier_invoice_id: UUID | str, company_id: UUID | str) -> dict[str, Any] | None:
  """The `supplier_invoice_settlement_side(p_supplier_invoice_id, p_company_id)` function (db_objects: purchasing,
  python_service; SECURITY INVOKER): {settlement_side: 'bank_credit', account_prefix: '19', entry_side: 'credit'} for
  a kontantmetod company's invoice with no registration_journal_entry_id, {'ap_debit', '244', 'debit'} otherwise, None
  when the caller cannot see the invoice. Stub (PLAN 4.10) for invoicing.api.04's early port of
  supplier-settlement-side.ts."""
  raise PortStub("function:supplier_invoice_settlement_side")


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


async def create_supplier_payment_batch(
  session: AsyncSession,
  company_id: UUID | str,
  batch_id: str,
  format_: str,
  msg_id: str,
  debtor_snapshot: dict[str, Any],
  items: list[dict[str, Any]],
  confirm_already_batched: bool = False,
  user_id: UUID | str | None = None,
) -> dict[str, Any] | None:
  """The `create_supplier_payment_batch(p_company_id, p_batch_id, p_format, p_msg_id, p_debtor_snapshot, p_items,
  p_confirm_already_batched, p_user_id)` RPC (db_objects: purchasing, python_service): lock the selected invoices,
  re-check active batches inside the transaction and insert the header and its items atomically. Returns the jsonb
  `{ok: true, batch}` or a domain refusal `{ok: false, code, details?}` (already_batched, amount_exceeds_remaining,
  ineligible, ...); the tenant guard (42501) and constraint violations raise. Stub (PLAN 4.10), needed by
  banking.api.06 (lib/payments/batch-service.ts)."""
  raise PortStub("function:create_supplier_payment_batch")
