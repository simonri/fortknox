"""Port of tests/pg/provider-migration-adopt-by-number.pg.test.ts (1 case), which ran
tests/pg/sql/provider-migration-adopt-by-number.sql: a resumable provider migration over registers an older importer
wrote without source receipts.

Dropped: the script's two has_function_privilege asserts (PLAN 4.1 step 4: no database roles).
"""

from typing import Any

import pytest
from api.migration_providers.migration_job_rpc import insert_provider_migration_row
from api.supplier_invoices.service import get_next_arrival_number
from api.tests.fixtures.pg import scalar
from api.tests.import_export.provider_registers import ProviderRegisters
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

AMOUNTS = {"currency": "SEK", "subtotal": 100, "subtotal_sek": 100, "vat_amount": 25, "vat_amount_sek": 25, "total": 125, "total_sek": 125}
DATES = {"invoice_date": "2026-01-05", "due_date": "2026-02-05"}
INVOICE = {"document_type": "invoice", **DATES, **AMOUNTS, "vat_treatment": "standard_25", "vat_rate": 25, "status": "draft"}
SUPPLIER_INVOICE = {
  "supplier_invoice_number": "S-1",
  **DATES,
  **AMOUNTS,
  "vat_treatment": "standard_25",
  "status": "registered",
  "remaining_amount": 125,
  "is_credit_note": False,
}
ITEMS = [
  {"sort_order": 1, "description": "Test", "quantity": 1, "unit_price": 100, "line_total": 100, "vat_rate": 25, "vat_amount": 25, "line_type": "product"}
]
LINK = {"link": {"kind": "customer", "invoiceDate": "2026-01-05", "totalSek": 125}}
SUPPLIER = {"name": "Supplier AB", "org_number": "5566778899"}


def sales(party_id: str, party: str, number: str, *, items: list[dict[str, Any]] = ITEMS, **header: Any) -> dict[str, Any]:
  return {"party_source_id": party_id, "party": {"name": party}, "row": {**INVOICE, "invoice_number": number, **header}, "items": items}


def purchase(party_id: str = "sup-1", party: dict[str, str] = SUPPLIER, **header: Any) -> dict[str, Any]:
  return {"party_source_id": party_id, "party": party, "row": {**SUPPLIER_INVOICE, **header}, "items": []}


async def test_adopts_an_already_imported_invoice_on_its_own_number_folds_the_duplicate_customer_and_names_number_collisions(
  session: AsyncSession,
) -> None:
  registers = await ProviderRegisters.open(session, "visma", "556000-0001")
  owner = {"company_id": str(registers.company_id), "user_id": str(registers.user_id)}

  async def legacy(table: str, **row: Any) -> Any:
    return await insert_provider_migration_row(session, table, {**row, **owner})

  async def customer_of(invoice_id: Any) -> Any:
    return await scalar(session, "SELECT customer_id FROM invoices WHERE id = :id", id=invoice_id)

  async def items_of(invoice_id: Any) -> int:
    return await scalar(session, "SELECT count(*) FROM invoice_items WHERE invoice_id = :id", id=invoice_id)

  async def exists(table: str, row_id: Any) -> bool:
    return await scalar(session, f"SELECT EXISTS (SELECT 1 FROM {table} WHERE id = :id)", id=row_id)

  # Legacy state: an older importer wrote consumers (no org number) and their invoices without any source receipts.
  legacy_customer = await legacy("customers", name="Consumer One", customer_type="individual")
  other_customer = await legacy("customers", name="Consumer Three", customer_type="individual")
  kept_customer = await legacy("customers", name="Consumer Five", customer_type="individual")
  inv1 = await legacy("invoices", **INVOICE, customer_id=str(legacy_customer), invoice_number="1001")
  await legacy("invoices", **INVOICE, customer_id=str(legacy_customer), invoice_number="1002")
  inv3 = await legacy("invoices", **INVOICE, customer_id=str(other_customer), invoice_number="1003")
  inv5 = await legacy("invoices", **INVOICE, customer_id=str(kept_customer), invoice_number="1005")
  legacy_supplier = await legacy("suppliers", name="Supplier AB", org_number="556677-8899")
  arrival = await get_next_arrival_number(session, registers.company_id)
  await legacy("supplier_invoices", **SUPPLIER_INVOICE, supplier_id=str(legacy_supplier), arrival_number=arrival)

  # The resumable job re-reads every resource.
  await registers.start("customers", "suppliers", "salesInvoices", "supplierInvoices")
  await registers.page("customers", ["cust-1", "cust-4"])
  await registers.page("suppliers", ["sup-1"])
  await registers.page("salesInvoices", ["inv-1", "inv-2", "inv-3", "inv-4", "inv-5", "inv-6", "inv-9"])
  await registers.page("supplierInvoices", ["si-1", "si-2", "si-3"])

  # Customers phase: consumers carry no org number, so the resolver cannot adopt the legacy rows and creates new ones.
  await registers.commit(
    {
      "cust-1": {"row": {"name": "Consumer One", "customer_type": "individual"}},
      "cust-4": {"row": {"name": "Consumer Five", "customer_type": "individual"}},
      "sup-1": {"row": SUPPLIER},
    }
  )
  duplicate = (await registers.chunk("cust-1")).target_id
  assert duplicate not in (None, legacy_customer), "fixture: resolver adopted a customer without org number"
  duplicate_party = await scalar(session, "SELECT party_id FROM customers WHERE id = :id", id=duplicate)
  assert duplicate_party is not None
  assert (await registers.chunk("sup-1")).target_id == legacy_supplier, "fixture: supplier not adopted on org number"

  # An invoice that exists only in the provider is inserted as before; it makes the cust-4 duplicate referenced, so that
  # one must never be folded.
  await registers.commit({"inv-9": {**sales("cust-4", "Consumer Five", "1009"), **LINK}})
  new = await registers.chunk("inv-9")
  assert (new.state, new.receipt["imported"]) == ("imported", True)
  referenced = (await registers.chunk("cust-4")).target_id
  assert await customer_of(new.target_id) == referenced

  # 1. Same number, date, currency and total: adopt the legacy invoice even though it points at the legacy customer, and
  # fold the duplicate customer.
  adopted = {**sales("cust-1", "Consumer One", "1001"), **LINK}
  await registers.commit({"inv-1": adopted})
  first = await registers.chunk("inv-1")
  assert (first.state, first.target_id, first.receipt["imported"]) == ("imported", inv1, False)
  assert await customer_of(inv1) == legacy_customer
  assert not await exists("customers", duplicate), "duplicate customer created by this job survived"
  assert not await exists("parties", duplicate_party), "orphan party of the duplicate survived"
  assert await registers.mapped_to("customers", "cust-1") == legacy_customer
  assert (await registers.chunk("cust-1")).target_id == legacy_customer
  assert await items_of(inv1) == 1, "adopted legacy invoice rows were not completed"
  # A retry is a no-op.
  await registers.commit({"inv-1": adopted})
  assert await items_of(inv1) == 1

  # 2. Same number, different total: never overwritten, a named code instead of 23505.
  await registers.commit({"inv-2": sales("cust-1", "Consumer One", "1002", items=[], total=999, total_sek=999)})
  taken = await registers.chunk("inv-2")
  assert (taken.state, taken.error_code) == ("needs_attention", "MIGRATION_INVOICE_NUMBER_TAKEN")
  numbered = "FROM invoices WHERE company_id = :c AND invoice_number = :n"
  assert await scalar(session, f"SELECT total {numbered}", c=registers.company_id, n="1002") == 125
  # 2b. The same number in another spelling (01002 next to 1002) is the same löpnummer (20261012161600): refused like a
  # taken number, never a second invoice.
  await registers.commit({"inv-6": sales("cust-1", "Consumer One", "01002")})
  respelled = await registers.chunk("inv-6")
  assert (respelled.state, respelled.error_code) == ("needs_attention", "23505")
  assert await scalar(session, f"SELECT count(*) {numbered}", c=registers.company_id, n="01002") == 0

  # 3. A party the job never saw (invoice-scoped id) maps to the adopted invoice's customer instead of creating one.
  customers = await registers.count("customers")
  await registers.commit({"inv-3": sales("invoice-party:abc", "Consumer Three", "1003")})
  third = await registers.chunk("inv-3")
  assert (third.state, third.target_id) == ("imported", inv3)
  assert await registers.count("customers") == customers
  assert await registers.mapped_to("customers", "invoice-party:abc") == other_customer

  # 4. The same legacy invoice claimed by a second source id is ambiguous.
  await registers.commit({"inv-4": sales("cust-1", "Consumer One", "1001")})
  second = await registers.chunk("inv-4")
  assert (second.state, second.error_code) == ("needs_attention", "MIGRATION_INVOICE_AMBIGUOUS")

  # 5. A referenced (non-duplicate) mapping is never folded or deleted; the adopted invoice keeps its own customer.
  await registers.commit({"inv-5": sales("cust-4", "Consumer Five", "1005")})
  fifth = await registers.chunk("inv-5")
  assert (fifth.state, fifth.target_id) == ("imported", inv5)
  assert await exists("customers", referenced)
  assert await registers.mapped_to("customers", "cust-4") == referenced
  assert await customer_of(inv5) == kept_customer
  assert await registers.count("invoices") == 5

  # Supplier invoices: numbers are unique per supplier only.
  # 6. Same supplier and number, same header: adopted.
  await registers.commit({"si-1": purchase()})
  matching = await registers.chunk("si-1")
  assert (matching.state, matching.receipt["imported"]) == ("imported", False)
  # 7. Same supplier and number, different total: named code, not 23505.
  await registers.commit({"si-2": purchase(total=999, total_sek=999, remaining_amount=999)})
  collision = await registers.chunk("si-2")
  assert (collision.state, collision.error_code) == ("needs_attention", "MIGRATION_INVOICE_NUMBER_TAKEN")
  # 8. Same number from a different supplier is a different invoice.
  await registers.commit({"si-3": purchase("sup-2", {"name": "Other supplier AB", "org_number": "5561112222"})})
  other = await registers.chunk("si-3")
  assert (other.state, other.receipt["imported"]) == ("imported", True)
  assert await registers.count("supplier_invoices") == 2
