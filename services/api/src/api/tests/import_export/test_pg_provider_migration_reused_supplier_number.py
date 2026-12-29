"""Port of tests/pg/provider-migration-reused-supplier-number.pg.test.ts (1 case), which ran
tests/pg/sql/provider-migration-reused-supplier-number.sql (crm#1039): a supplier puts the same reference (an autogiro
reference) in the invoice number field of every monthly invoice. The first imports with the number, each later one without
it, the reference kept as its payment_reference; the same number on the same date stays a refusal.
"""

from typing import Any
from uuid import uuid4

import pytest
from api.migration_providers.migration_job_rpc import insert_provider_migration_row
from api.supplier_invoices.rpc_common import RpcRaise
from api.supplier_invoices.service import complete_bokio_supplier_invoice, get_next_arrival_number
from api.tests.fixtures.pg import refused
from api.tests.import_export.provider_registers import ProviderRegisters
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PARTY = {"name": "Försäkring AB", "org_number": "5566778811"}
# The shape map_supplier_invoice hands the worker.
HEADER = {
  "supplier_invoice_number": "AG-77",
  "invoice_date": "2026-01-28",
  "due_date": "2026-02-28",
  "currency": "SEK",
  "subtotal": 450,
  "subtotal_sek": 450,
  "vat_amount": 0,
  "vat_amount_sek": 0,
  "total": 450,
  "total_sek": 450,
  "vat_treatment": "exempt",
  "status": "registered",
  "remaining_amount": 450,
  "is_credit_note": False,
  "payment_reference": None,
}
FEBRUARY = {"invoice_date": "2026-02-28", "due_date": "2026-03-28"}
MARCH = {"invoice_date": "2026-03-28", "due_date": "2026-04-28"}
ONE_KRONA_MORE = {"total": 451, "total_sek": 451, "subtotal": 451, "subtotal_sek": 451, "remaining_amount": 451}


async def test_imports_a_reused_supplier_number_on_another_date_as_payment_reference_and_keeps_refusing_duplicates(session: AsyncSession) -> None:
  registers = await ProviderRegisters.open(session, "bokio", "556000-0003")
  await session.execute(text("UPDATE provider_consents SET status = 1 WHERE id = :id"), {"id": registers.consent_id})
  await registers.start("suppliers", "supplierInvoices")
  await registers.page("suppliers", ["sup-1"])
  await registers.page("supplierInvoices", ["si-jan", "si-feb", "si-mar", "si-jan-dup", "si-feb-dup", "si-ocr", "si-same-ref", "si-feb-again"])
  await registers.commit({"sup-1": {"row": PARTY}})
  supplier = (await registers.chunk("sup-1")).target_id
  assert supplier is not None

  async def imported(source_id: str, *, warnings: dict[str, Any] | None = None, **header: Any) -> Any:
    """The chunk of the invoice after its import."""
    record = {"party_source_id": "sup-1", "party": PARTY, "row": {**HEADER, **header}, "items": [], **({"warnings": warnings} if warnings else {})}
    await registers.commit({source_id: record})
    return await registers.chunk(source_id)

  async def refused_as_taken(source_id: str, **header: Any) -> None:
    chunk = await imported(source_id, **header)
    assert (chunk.state, chunk.error_code) == ("needs_attention", "MIGRATION_INVOICE_NUMBER_TAKEN"), source_id

  async def references(source_id: str) -> tuple[str | None, str | None]:
    row = await registers.invoice(source_id, "supplier_invoices")
    return row["supplier_invoice_number"], row["payment_reference"]

  # 1. The first invoice with the reference keeps it as its number.
  await imported("si-jan")
  assert await references("si-jan") == ("AG-77", None)

  # 2. Another month: stored without a number, the reference as its payment_reference, named in the receipt.
  february = await imported("si-feb", warnings={"fxUnresolved": False}, **FEBRUARY)
  assert (february.state, february.error_code, february.receipt["imported"]) == ("imported", None, True)
  assert february.receipt["warnings"] == {"numberAsPaymentReference": True, "fxUnresolved": False}
  assert await references("si-feb") == (None, "AG-77")
  stored = await registers.invoice("si-feb", "supplier_invoices")
  assert (stored["supplier_id"], stored["invoice_date"].isoformat()) == (supplier, "2026-02-28")
  assert stored["arrival_number"] is not None

  # 3. And the month after, an invoice of its own.
  march = await imported("si-mar", **MARCH)
  assert await references("si-mar") == (None, "AG-77")
  assert march.target_id != february.target_id

  # 4. The first invoice's reference and date with another amount. 5. The same of an invoice stored without the number.
  await refused_as_taken("si-jan-dup", **ONE_KRONA_MORE)
  await refused_as_taken("si-feb-dup", **FEBRUARY, **ONE_KRONA_MORE)
  # 6. Another date, but the record carries its own payment reference: storing both is not possible.
  await refused_as_taken("si-ocr", invoice_date="2026-04-28", due_date="2026-05-28", payment_reference="7350001234")

  # 7. Another date with the reference already as its payment reference.
  assert (await imported("si-same-ref", invoice_date="2026-05-28", due_date="2026-06-28", payment_reference="AG-77")).state == "imported"
  assert await registers.count("supplier_invoices") == 4

  # 8. A run that has lost its source map adopts the moved invoice on its header instead of storing it twice.
  await session.execute(
    text("DELETE FROM migration_source_records WHERE company_id = :c AND resource = 'supplierInvoices' AND source_id = 'si-feb'"),
    {"c": registers.company_id},
  )
  again = await imported("si-feb-again", **FEBRUARY)
  assert (again.state, again.target_id, again.receipt["imported"]) == ("imported", february.target_id, False)
  assert await registers.count("supplier_invoices") == 4

  # 9. The unique index still guards the real number.
  duplicate = {**HEADER, "company_id": str(registers.company_id), "user_id": str(registers.user_id), "supplier_id": str(supplier), "invoice_date": "2026-06-28"}
  duplicate["arrival_number"] = await get_next_arrival_number(session, registers.company_id)
  async with refused(session) as taken:
    await insert_provider_migration_row(session, "supplier_invoices", duplicate)
  assert taken.sqlstate == "23505"

  # 10. The Bokio completion pass recognises the moved invoice as its source (dry run), and refuses another source number.
  stored = await registers.invoice("si-mar", "supplier_invoices")
  source = {
    "id": "si-mar",
    "supplier_id": str(supplier),
    "invoice_number": "AG-77",
    "invoice_date": "2026-03-28",
    "total": 450,
    "currency": "SEK",
    "is_credit_note": False,
  }

  async def complete(**changed: Any) -> dict[str, Any]:
    expected = {"updated_at": stored["updated_at"], "total": stored["total"], "supplier_id": str(supplier)}
    return await complete_bokio_supplier_invoice(
      session, registers.company_id, registers.consent_id, stored["id"], uuid4(), {**source, **changed}, expected, {"reason": "unresolved"}, True
    )

  assert (await complete())["dry_run"] is True
  with pytest.raises(RpcRaise, match="^BOKIO_SOURCE_IDENTITY_MISMATCH$"):
    await complete(invoice_number="AG-78")
