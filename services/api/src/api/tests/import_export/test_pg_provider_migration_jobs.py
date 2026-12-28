"""Port of tests/pg/provider-migration-jobs.pg.test.ts (1 case), which ran tests/pg/sql/provider-migration-jobs.sql: the
durability and atomicity of a provider migration job.

The script's parts run as three tests, each on a company of its own: a job of customers, the same number-less sales
invoice over two jobs, and supplier invoices up to who sees the job. RLS reads go through the CompanyScoped hook
(api.companies.scoping.company_scope). Dropped (PLAN 4.1 step 4: no database roles): the two has_function_privilege
asserts, and the outsider's empty provider_migration_counts, which read the chunks under the caller's RLS; the route
that serves the counts looks the job up in the caller's company first.
"""

from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.migration_providers import service as migration
from api.migration_providers.migration_job_rpc import insert_provider_migration_row
from api.models.import_export import MigrationJob, MigrationJobChunk
from api.parties.rpc import RpcError
from api.supplier_invoices.service import get_next_arrival_number
from api.tests.fixtures.pg import insert_user, scalar, seed_company
from api.tests.import_export.provider_registers import ProviderRegisters
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

HEADER = {
  "invoice_date": "2026-01-05",
  "due_date": "2026-02-05",
  "currency": "SEK",
  "subtotal": 100,
  "subtotal_sek": 100,
  "vat_amount": 25,
  "vat_amount_sek": 25,
  "total": 125,
  "total_sek": 125,
  "vat_treatment": "standard_25",
}
LINE = {"sort_order": 1, "description": "Test", "quantity": 1, "unit_price": 100, "line_total": 100, "vat_amount": 25}
ROWS_COMPLETED = "SELECT count(*) FROM processing_history WHERE aggregate_id = :id AND event_type = 'InvoiceRowsCompleted'"


def business(name: str) -> dict[str, Any]:
  return {"row": {"name": name, "customer_type": "swedish_business"}}


@pytest_asyncio.fixture
async def registers(session: AsyncSession) -> ProviderRegisters:
  return await ProviderRegisters.open(session, "visma", "556000-0000")


async def end_job(registers: ProviderRegisters) -> None:
  """The fixture's job is over, for the next one to be admitted."""
  await registers.session.execute(
    text("UPDATE migration_jobs SET state = 'completed', worker_id = NULL, lease_until = NULL WHERE id = :j"), {"j": registers.job["id"]}
  )


class TestProviderMigrationJobs:
  async def test_persists_cursors_and_receipts_fences_stale_workers_and_isolates_bad_rows(self, session: AsyncSession, registers: ProviderRegisters) -> None:
    outsider = await insert_user(session)
    with pytest.raises(RpcError, match="^MIGRATION_WRITE_FORBIDDEN$"):
      await migration.create_provider_migration_job(session, registers.company_id, outsider, registers.consent_id, ["customers"], None)
    registers.job = await registers.create("customers")
    assert (await registers.create("customers"))["id"] == registers.job["id"], "admission retry created another job"
    await registers.claim()
    other_worker = uuid4()
    assert await migration.claim_provider_migration_job(session, other_worker, registers.job["id"]) is None, "active lease claimed twice"

    await registers.page("customers", ["c1", "c2"], next_page=0)
    # A lost segment acknowledgement repeats the page safely.
    await registers.page("customers", ["c1", "c2"], next_page=2)
    assert await registers.count("migration_job_chunks") == 2
    assert await scalar(session, "SELECT next_page FROM migration_jobs WHERE id = :j", j=registers.job["id"]) == 2
    await registers.page("customers", ["bad"], page=2)

    records = {"c1": business("First"), "bad": {"row": {"name": None}}, "c2": business("Second")}
    # Reclaim an abandoned lease. The stale attempt must not write anything.
    await session.execute(text("UPDATE migration_jobs SET lease_until = clock_timestamp() - interval '1 second' WHERE id = :j"), {"j": registers.job["id"]})
    reclaimed = await migration.claim_provider_migration_job(session, other_worker, registers.job["id"])
    assert reclaimed is not None
    with pytest.raises(RpcError, match="^MIGRATION_LEASE_LOST$"):
      await registers.commit(records)
    assert await registers.count("customers") == 0
    registers.job, registers.worker_id = reclaimed, other_worker
    await registers.commit(records)
    await registers.commit(records)
    assert await registers.count("customers") == 2, "healthy rows dropped, duplicated, or failed row left a partial write"
    assert [(await registers.chunk(source)).state for source in ("c1", "bad", "c2")] == ["done", "needs_attention", "done"]

    async def party(resource: str, source_id: str, **row: str) -> Any:
      return await migration.resolve_provider_migration_party(session, registers.job["id"], resource, source_id, row)

    # A display name is not identity, even when it matches only one party.
    unidentified = await party("customers", "invoice-party:fallback", name="First", customer_type="swedish_business")
    assert unidentified != await registers.mapped_to("customers", "c1")
    assert unidentified == await party("customers", "invoice-party:fallback", name="First", customer_type="swedish_business")
    assert await party("suppliers", "supplier-name-a", name="Same supplier") != await party("suppliers", "supplier-name-b", name="Same supplier")
    verified = await party("customers", "org-party", name="Verified party", org_number="556000-0000", customer_type="swedish_business")
    assert verified == await party(
      "customers", "invoice-party:verified", name="Different display name", org_number="5560000000", customer_type="swedish_business"
    )

    await registers.advance(4)
    assert await registers.state() == "needs_attention", "failed records falsely marked completed"
    await migration.retry_provider_migration_job(session, registers.job["id"], registers.company_id, registers.user_id)
    await registers.claim()
    await registers.commit({"bad": business("Repaired")})
    await registers.advance(4)
    assert await registers.state() == "completed"

  async def test_deduplicates_a_number_less_invoice_across_jobs_and_pauses_on_a_lost_consent(self, session: AsyncSession, registers: ProviderRegisters) -> None:
    await registers.start("salesInvoices")
    await registers.page("salesInvoices", ["invoice-no-number", "invalid-lines"])
    invoice = {
      "party_source_id": "c1",
      "party": {"name": "First"},
      "row": {**HEADER, "invoice_number": None, "document_type": "invoice", "vat_rate": 25, "status": "draft"},
      "items": [{**LINE, "vat_rate": 25, "line_type": "product"}],
      "link": {"kind": "customer", "invoiceDate": "2026-01-05", "totalSek": 125},
    }
    await registers.commit({"invoice-no-number": invoice, "invalid-lines": {**invoice, "items": [{"description": "invalid"}]}})
    target = (await registers.chunk("invoice-no-number")).target_id
    assert target is not None
    assert (await registers.chunk("invalid-lines")).state == "needs_attention"
    assert await registers.count("invoices") == 1, "failed invoice left a header behind"
    assert await scalar(session, ROWS_COMPLETED, id=target) == 1
    await registers.commit({"invoice-no-number": invoice})
    assert await scalar(session, "SELECT count(*) FROM invoice_items WHERE invoice_id = :id", id=target) == 1

    # A second import or reconnect of the same source id.
    await end_job(registers)
    await registers.start("salesInvoices")
    await registers.page("salesInvoices", ["invoice-no-number"])
    await registers.commit({"invoice-no-number": invoice})
    assert (await registers.chunk("invoice-no-number")).target_id == target
    assert await registers.count("invoices") == 1
    assert await scalar(session, ROWS_COMPLETED, id=target) == 1

    # The job pauses on consent loss without losing any receipt.
    await session.execute(text("UPDATE provider_consents SET status = 2 WHERE id = :id"), {"id": registers.consent_id})
    with pytest.raises(RpcError, match="^PROVIDER_AUTH_EXPIRED$"):
      await registers.advance()
    await migration.release_provider_migration_job(session, *registers.lease, error_code="PROVIDER_AUTH_EXPIRED", retry_seconds=-1)
    assert await registers.state() == "needs_attention"
    assert (await registers.chunk("invoice-no-number")).target_id == target

  async def test_keeps_supplier_identities_apart_plans_payments_over_all_batches_and_hides_the_job_from_other_companies(
    self, session: AsyncSession, registers: ProviderRegisters
  ) -> None:
    # Supplier invoices and credit notes may share a display number; their provider ids and credit-note kind stay distinct.
    await registers.start("supplierInvoices")
    await registers.page("supplierInvoices", ["supplier-invoice", "supplier-credit", "supplier-adopted"])
    row = {**HEADER, "supplier_invoice_number": "same-number", "status": "registered", "remaining_amount": 125, "is_credit_note": False}
    invoice = {
      "party_source_id": "supplier-1",
      "party": {"name": "Supplier"},
      "row": row,
      "items": [{**LINE, "account_number": "4000", "vat_rate": 0.25}],
      "link": {"kind": "supplier", "invoiceDate": "2026-01-05", "totalSek": 125},
    }
    credit = {**invoice, "row": {**row, "is_credit_note": True, "status": "credited", "remaining_amount": 0}, "warnings": {"creditNoteUnlinked": True}}
    both = {"supplier-invoice": invoice, "supplier-credit": credit}
    items_of = "SELECT count(*) FROM supplier_invoice_items WHERE supplier_invoice_id = :id"
    await registers.commit(both)
    assert await registers.count("supplier_invoices") == 2, "credit note was merged with its same-number supplier invoice"
    targets = [(await registers.chunk(source)).target_id for source in both]
    assert None not in targets and targets[0] != targets[1]
    assert [counts["credit_notes_unlinked"] for counts in await migration.provider_migration_counts(session, registers.job["id"])] == [1]
    await registers.commit(both)
    assert [await scalar(session, items_of, id=target) for target in targets] == [1, 1]

    # Adoption may fill missing rows, but must preserve the existing VAT header.
    exempt = {"subtotal": 125, "subtotal_sek": 125, "vat_amount": 0, "vat_amount_sek": 0, "vat_treatment": "exempt"}
    header_only = {
      **row,
      **exempt,
      "supplier_invoice_number": "adopted-number",
      "company_id": str(registers.company_id),
      "user_id": str(registers.user_id),
      "supplier_id": str(await scalar(session, "SELECT supplier_id FROM supplier_invoices WHERE id = :id", id=targets[0])),
      "arrival_number": await get_next_arrival_number(session, registers.company_id),
    }
    existing = await insert_provider_migration_row(session, "supplier_invoices", header_only)
    adopted = {"supplier-adopted": {**invoice, "row": {**row, "supplier_invoice_number": "adopted-number"}}}
    await registers.commit(adopted)
    chunk = await registers.chunk("supplier-adopted")
    assert (chunk.state, chunk.target_id) == ("imported", existing)
    kept = await session.execute(text(f"SELECT {', '.join(exempt)} FROM supplier_invoices WHERE id = :id"), {"id": existing})
    assert dict(kept.mappings().one()) == exempt, "adoption overwrote existing supplier VAT fields"
    await registers.commit(adopted)
    assert await scalar(session, items_of, id=existing) == 1

    # Payment matching is planned across ALL batches before any write. Two independently planned candidates for one
    # voucher both require review.
    await registers.advance()
    await registers.follow_up({"supplier-invoice": {}, "supplier-credit": {}, "supplier-adopted": {}})
    await registers.advance()
    payment = {"payment": {"journal_entry_id": str(uuid4())}}
    for source_id, plan in (("supplier-invoice", payment), ("supplier-credit", payment), ("supplier-adopted", {})):
      await registers.follow_up({source_id: plan})
    await registers.advance()
    for source_id in ("supplier-invoice", "supplier-credit", "supplier-adopted"):
      await registers.follow_up({source_id: {}})
    codes = [(await registers.chunk(source)).error_code for source in ("supplier-invoice", "supplier-credit", "supplier-adopted")]
    assert codes == ["MIGRATION_PAYMENT_AMBIGUOUS", "MIGRATION_PAYMENT_AMBIGUOUS", None]
    assert await registers.count("supplier_invoice_payments") == 0
    assert await registers.count("journal_entries") == 0, "register import created a journal entry"
    for table in ("journal_entries", "journal_entry_lines"):
      with pytest.raises(RpcError, match="^MIGRATION_TABLE_FORBIDDEN$"):
        await insert_provider_migration_row(session, table, {})
    await registers.advance()

    # Disconnecting keeps the durable job.
    await session.execute(text("DELETE FROM provider_consent_tokens WHERE consent_id = :id"), {"id": registers.consent_id})
    await session.execute(text("DELETE FROM provider_consents WHERE id = :id"), {"id": registers.consent_id})
    assert await scalar(session, "SELECT consent_id IS NULL FROM migration_jobs WHERE id = :j", j=registers.job["id"]) is True

    outsider = await seed_company(session)
    jobs, chunks = [select(func.count()).select_from(model).where(model.company_id == registers.company_id) for model in (MigrationJob, MigrationJobChunk)]
    async with company_scope(session, outsider.user_id, outsider.company_id):
      assert (await session.scalar(jobs), await session.scalar(chunks)) == (0, 0)
    async with company_scope(session, registers.user_id, registers.company_id):
      assert (await session.scalar(jobs), await session.scalar(chunks)) == (1, 3)
