"""The verifikat that booked each migrated invoice, linked again (port of
src/extensions/general/arcim-migration/lib/relink-registration-vouchers.ts): for a company migrated before the migration
wrote the link, or whose ledger arrived by SIE after its invoices.

An imported invoice does not keep the provider's voucher reference, so the registers are fetched again with their detail
forms, joined to the invoices still unlinked, and handed to the linker of the migration itself, which decides and writes.
Nothing is inserted: an invoice the provider has and this company does not is skipped.

The join is strict, number and date, and only when that pair is unique on both sides. The unlinked rows are the whole
company's, so an invoice made here that is unbooked for reasons of its own stands beside the migrated ones, and two
suppliers can both issue "1001" in one year. Sales drafts are left out: a migrated row is a draft only when the source
had no voucher for it."""

import asyncio
from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.link_migrated_registration_vouchers import link_migrated_registration_vouchers
from api.migration_providers import provider_client, provider_data_fetcher
from api.migration_providers.supplier_invoice_identity import join_key, listed_match_number, stored_match_number, unique_by_key
from api.supplier_invoices.credit_note import supplier_payable_effect_sek

_UNLINKED_SALES = """SELECT CAST(id AS text) AS id, invoice_number, CAST(invoice_date AS text) AS invoice_date, total_sek, currency
  FROM invoices WHERE company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL AND status <> 'draft' ORDER BY id"""
_UNLINKED_SUPPLIER = """SELECT CAST(id AS text) AS id, supplier_invoice_number, fortnox_number, CAST(invoice_date AS text) AS invoice_date,
  total_sek, currency, is_credit_note
  FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND registration_journal_entry_id IS NULL ORDER BY id"""


async def _rows(session: AsyncSession, statement: str, company_id: str) -> list[dict[str, Any]]:
  return [dict(row) for row in (await session.execute(text(statement), {"c": company_id})).mappings()]


def _link_input(row: Mapping[str, Any], dto: Mapping[str, Any], kind: str, total_sek: Any, unhydrated: frozenset[str]) -> dict[str, Any]:
  return {
    "invoiceId": row["id"],
    "kind": kind,
    "sourceVoucher": dto.get("sourceVoucher"),
    "refNotFetched": dto["id"] in unhydrated,
    "invoiceDate": row["invoice_date"],
    "totalSek": total_sek,
    "currencyCode": row["currency"],
    "invoiceNumber": dto.get("invoiceNumber") or None,
  }


async def relink_registration_vouchers(session: AsyncSession, *, company_id: str, consent_id: str, dry_run: bool = False) -> dict[str, Any]:
  """The linker's counts and reports, with `providerInvoices` (both registers), `matched` (joined to an unlinked invoice
  here), `unmatched`, and `hydration`: an invoice whose detail form the budget did not reach is under `refNotFetched`,
  and another run can still link it.

  A real run commits after each link it writes, so a database error keeps the ones before it."""
  resolved = await provider_client.resolve_consent(session, company_id, consent_id)
  provider = resolved["consent"]["provider"]
  source = (provider, resolved["accessToken"], resolved.get("providerCompanyId"))
  sales, supplier = await asyncio.gather(
    provider_data_fetcher.fetch_sales_invoices_hydrated(*source), provider_data_fetcher.fetch_supplier_invoices_hydrated(*source)
  )

  sales_rows = unique_by_key(await _rows(session, _UNLINKED_SALES, company_id), lambda row: join_key(row["invoice_number"], row["invoice_date"]))
  supplier_rows = unique_by_key(
    await _rows(session, _UNLINKED_SUPPLIER, company_id), lambda row: join_key(stored_match_number(provider, row), row["invoice_date"])
  )
  listed_sales = unique_by_key(sales.invoices, lambda dto: join_key(dto.get("invoiceNumber"), dto.get("issueDate")))
  listed_supplier = unique_by_key(supplier.invoices, lambda dto: join_key(listed_match_number(provider, dto), dto.get("issueDate")))

  inputs = [
    *(_link_input(row, dto, "customer", row["total_sek"], sales.unhydrated_ids) for key, dto in listed_sales.items() if (row := sales_rows.get(key))),
    *(
      # A credit note is stored in magnitudes but debits 2440.
      _link_input(row, dto, "supplier", supplier_payable_effect_sek(row["total_sek"], row["is_credit_note"]), supplier.unhydrated_ids)
      for key, dto in listed_supplier.items()
      if (row := supplier_rows.get(key))
    ),
  ]
  links = await link_migrated_registration_vouchers(session, company_id=company_id, invoices=inputs, dry_run=dry_run, after_link=session.commit)
  listed = len(sales.invoices) + len(supplier.invoices)
  return {
    **links,
    "providerInvoices": listed,
    "matched": len(inputs),
    "unmatched": listed - len(inputs),
    "hydration": {"sales": sales.hydration, "supplier": supplier.hydration},
  }
