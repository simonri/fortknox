"""The payment state of migrated supplier invoices, asked of the provider again (port of
src/extensions/general/arcim-migration/lib/refresh-migrated-payment-state.ts).

A migration writes only what its mapper read. Bokio's mapper once read two fields Bokio does not publish, so every
imported invoice landed as "Registrerad" with its whole total outstanding. Marking those rows paid would fabricate
payments, since some are open; this pass asks the provider and reads the answer by the rule the import uses
(resolve_invoice_settlement), so the repair cannot contradict the import.

- Only status, paid_amount, remaining_amount and paid_at are written, on rows of this company.
- A row already booked or paid here, or a credit note, is never a candidate.
- The join is strict: invoice number and date, only when that pair is unique on both sides.
- An invoice still open at the provider is left as it is.

The list endpoint is enough: Bokio's list carries the remaining amount, and detail hydration would spend the whole time
budget on fields that add nothing here."""

from collections.abc import Sequence, Set
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt, db_message
from api.common.execution_budget import query_in_execution_budget
from api.common.logger import create_logger
from api.migration_providers import provider_client, provider_data_fetcher
from api.migration_providers.settlement import InvoiceSettlement, resolve_invoice_settlement
from api.migration_providers.supplier_invoice_identity import join_key, listed_match_number, stored_match_number, unique_by_key

log = create_logger("extensions/arcim-migration/refresh-payment-state")

_REFRESHABLE = """company_id = CAST(:c AS uuid) AND registration_journal_entry_id IS NULL AND payment_journal_entry_id IS NULL
  AND paid_amount = 0 AND is_credit_note = false AND status IN ('registered', 'approved', 'overdue')"""
"""Still standing as an open payable here: 'paid', 'partially_paid', 'credited' and 'reversed' are outcomes something
already decided."""


async def _open_rows(session: AsyncSession, company_id: str) -> list[dict[str, Any]]:
  found = await query_in_execution_budget(
    attempt(
      session,
      f"""SELECT CAST(id AS text) AS id, supplier_invoice_number, fortnox_number, CAST(invoice_date AS text) AS invoice_date, total
            FROM supplier_invoices WHERE {_REFRESHABLE} ORDER BY id""",
      {"c": company_id},
    )
  )
  if found.error is not None:
    raise found.error
  return found.rows


async def _settle(session: AsyncSession, company_id: str, row: dict[str, Any], settlement: InvoiceSettlement) -> DbResult:
  """Write the settlement on the row as it was read: a user may have booked, paid or edited the invoice while the
  provider was being asked, and then no row is written."""
  same_number = " AND fortnox_number = :fortnox" if row["fortnox_number"] else ""
  return await query_in_execution_budget(
    attempt(
      session,
      f"""UPDATE supplier_invoices
             SET status = :status, paid_amount = :paid, remaining_amount = :remaining, paid_at = CAST(CAST(:paid_at AS text) AS timestamptz)
           WHERE id = CAST(:id AS uuid) AND {_REFRESHABLE} AND total = :total AND invoice_date = CAST(CAST(:day AS text) AS date)
             AND supplier_invoice_number IS NOT DISTINCT FROM CAST(:number AS text){same_number}
       RETURNING CAST(id AS text) AS id""",
      {
        "id": row["id"],
        "c": company_id,
        "status": settlement.status,
        "paid": settlement.paid_amount,
        "remaining": settlement.remaining_amount,
        "paid_at": settlement.paid_at,
        "total": row["total"],
        "day": row["invoice_date"],
        "number": row["supplier_invoice_number"],
        **({"fortnox": row["fortnox_number"]} if row["fortnox_number"] else {}),
      },
    )
  )


async def refresh_migrated_supplier_payment_state(
  session: AsyncSession,
  *,
  company_id: str,
  consent_id: str,
  dry_run: bool = False,
  exclude_invoice_ids: Sequence[str] = (),
  snapshot: Any = None,
  eligible_invoice_ids: Set[str] | None = None,
) -> dict[str, Any]:
  """`{providerInvoices, matched, updated, unchanged, unmatched, dryRun}`: the provider's invoices, those that joined an
  open invoice here, the ones settled (or that a dry run would settle), the ones left alone, and those without an open
  or unambiguous counterpart.

  `exclude_invoice_ids`: payment verifikat already linked, or planned in a dry run, by the reconciliation. `snapshot` is a
  BokioSupplierSnapshot already read (complete_bokio_supplier_invoices); `eligible_invoice_ids` narrows the refresh to
  invoices matched on their full identity.

  A real run commits after each invoice it writes, as each was a transaction of its own in Accounted: POST /reconcile
  rolls back what a database error leaves open. A failed write raises: linking the registration verifikat afterwards
  would make the failed rows ineligible for the next refresh."""
  resolved = snapshot.connection if snapshot else await provider_client.resolve_consent(session, company_id, consent_id)
  provider = resolved["consent"]["provider"]
  provider_invoices = (
    snapshot.invoices
    if snapshot
    else await provider_data_fetcher.fetch_supplier_invoices_direct(provider, resolved["accessToken"], resolved.get("providerCompanyId"))
  )

  excluded = set(exclude_invoice_ids)
  candidates = [
    row for row in await _open_rows(session, company_id) if row["id"] not in excluded and (eligible_invoice_ids is None or row["id"] in eligible_invoice_ids)
  ]
  open_by_key = unique_by_key(candidates, lambda row: join_key(stored_match_number(provider, row), row["invoice_date"]))
  provider_by_key = unique_by_key(provider_invoices, lambda dto: join_key(listed_match_number(provider, dto), dto.get("issueDate")))

  matched = updated = unchanged = 0
  for key, dto in provider_by_key.items():
    row = open_by_key.get(key)
    if row is None:
      continue
    matched += 1
    # What the row's paid and remaining amounts are denominated in; a row without an amount has nothing to settle.
    total: Decimal = row["total"]
    if not total.is_finite() or total <= 0:
      unchanged += 1
      continue
    settlement = resolve_invoice_settlement(dto["paymentStatus"], dto.get("status") or "", total)
    if settlement.status is None:
      unchanged += 1
      continue
    if not dry_run:
      written = await _settle(session, company_id, row, settlement)
      if written.error is not None:
        failure = RuntimeError(db_message(written.error))
        log.error("supplier invoice payment-state update failed", failure, {"companyId": company_id, "invoiceId": row["id"]})
        raise failure
      if written.first is None:
        unchanged += 1
        continue
      await session.commit()
    updated += 1

  result = {
    "providerInvoices": len(provider_invoices),
    "matched": matched,
    "updated": updated,
    "unchanged": unchanged,
    "unmatched": len(provider_invoices) - matched,
    "dryRun": dry_run,
  }
  log.info("refreshed migrated supplier payment state", {"companyId": company_id, "provider": provider, **result})
  return result
