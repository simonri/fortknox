"""Port of src/lib/operations/__tests__/inbox-convert-booking-moment.test.ts (5 cases; renamed upstream from
src/lib/documents/__tests__/): when converting an inbox item posts the 2440 registration verifikat, with the core event
subscribers wired as in production.

convert_inbox_item_to_supplier_invoice decides with books_invoices_on_issue() and then emits
supplier_invoice.registered and supplier_invoice.confirmed. A core subscriber on .confirmed (bookkeeping's
supplier-invoice handler) used to book the registration entry itself whenever none was linked, deciding with
accounting_method alone, so for a company with defer_invoice_booking (#967) it posted the entry the convert flow
skipped on purpose. These tests therefore run the real bus, with only the registration entry faked (as the TS mocked
createSupplierInvoiceRegistrationEntry) and real rows for the item, the supplier and the settings.

The convert path calls stubs of modules that are not ported yet (the body schema's VAT default, the FX rate, the
booking moment, the arrival number, and bookkeeping's handler with them), so the cases wait for those owners. The two
EU cases (#73) also need the convert at the pin: src/lib/operations/inbox-convert.ts (agent.api.20) decides with
supplierInvoiceBooksOnRegistration, and its pair guard (refuseWhenPairBooked, mocked to let the convert through in the
TS) and the company's momskoder (none configured in the TS) come with that port.
"""

import csv
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import service as bookkeeping
from api.common.api_schemas.purchasing import CreateSupplierInvoiceSchema
from api.common.logger import create_logger
from api.documents.inbox_convert import OperationContext, convert_inbox_item_to_supplier_invoice
from api.tests.fixtures.pg import Seeded
from api.tests.port_manifest import CLOSED, MANIFEST
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_WAITS_FOR_OWNERS = (
  pytest.mark.needs_stub("api.vat.service.default_vat_rate_for_treatment"),
  pytest.mark.needs_stub("api.currency.service.resolve_supplier_invoice_exchange_rate"),
  pytest.mark.needs_stub("api.bookkeeping.service.books_invoices_on_issue"),
  pytest.mark.needs_stub("api.supplier_invoices.service.get_next_arrival_number"),
)


def _chunk_open(chunk: str) -> bool:
  with (MANIFEST / "chunks.csv").open() as f:
    return any(r["chunk"] == chunk and r["status"] not in CLOSED for r in csv.DictReader(f))


# The EU goods case needs src/lib/operations/inbox-convert.ts at the pin (supplierInvoiceBooksOnRegistration), which
# agent.api.20 ports: expected to fail (strict) once the stubs above land and until that chunk closes, then required to
# pass, so agent.api.20 repoints this test at its port (FOLLOWUPS documents.delta.03).
_HEAD_CONVERT = pytest.mark.xfail(
  condition=_chunk_open("agent.api.20"), reason="api.documents.inbox_convert is at b0b481b9d until agent.api.20 ports the head convert", strict=True
)


def waits_for_owners[T](cls: T) -> T:
  for mark in _WAITS_FOR_OWNERS:
    cls = mark(cls)
  return cls


def body(supplier_id: UUID) -> CreateSupplierInvoiceSchema:
  # Parsed like every door parses it, so schema defaults apply.
  return CreateSupplierInvoiceSchema.model_validate(
    {
      "supplier_id": str(supplier_id),
      "supplier_invoice_number": "F-2026-001",
      "invoice_date": "2026-09-15",
      "due_date": "2026-10-15",
      "items": [{"description": "Konsulttjänster", "amount": 10000, "account_number": "6200", "vat_rate": 0.25}],
    }
  )


def eu_goods_body(supplier_id: UUID, kind: str = "eu_goods") -> CreateSupplierInvoiceSchema:
  """An EU goods acquisition (ruta 20): reverse charge, no seller moms."""
  return CreateSupplierInvoiceSchema.model_validate(
    {
      "supplier_id": str(supplier_id),
      "supplier_invoice_number": "EU-2026-001",
      "invoice_date": "2026-09-15",
      "due_date": "2026-11-15",
      "reverse_charge": True,
      "reverse_charge_kind": kind,
      "items": [{"description": "Varor", "amount": 10000, "account_number": "4010", "vat_rate": 0}],
    }
  )


@pytest.fixture
def registration_entries(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  calls: list[dict[str, Any]] = []

  async def create_entry(session: AsyncSession, company_id: Any, user_id: Any, invoice: Any, items: Any, supplier_type: Any, supplier_name: Any) -> Any:
    calls.append(invoice)
    return {"id": "je-1"}

  monkeypatch.setattr(bookkeeping, "create_supplier_invoice_registration_entry", create_entry)
  return calls


async def convert(session: AsyncSession, seeded: Seeded, settings: dict[str, Any], kind: str | None = None, supplier_type: str = "swedish_business") -> Any:
  params = {"c": seeded.company_id, "u": seeded.user_id}
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, accounting_method, defer_invoice_booking)
      VALUES (:c, :u, :method, :defer)
      ON CONFLICT (company_id) DO UPDATE SET accounting_method = EXCLUDED.accounting_method, defer_invoice_booking = EXCLUDED.defer_invoice_booking
    """),
    {**params, "method": settings["accounting_method"], "defer": settings["defer_invoice_booking"]},
  )
  supplier = (
    await session.execute(
      text("INSERT INTO suppliers (company_id, user_id, name, supplier_type) VALUES (:c, :u, 'Konsult AB', :t) RETURNING id"),
      {**params, "t": supplier_type},
    )
  ).scalar_one()
  item = (
    await session.execute(
      text("INSERT INTO invoice_inbox_items (company_id, user_id, status, source) VALUES (:c, :u, 'received', 'upload') RETURNING id"), params
    )
  ).scalar_one()
  ctx = OperationContext(session=session, company_id=seeded.company_id, user_id=seeded.user_id, log=create_logger("inbox-convert-test"))
  return await convert_inbox_item_to_supplier_invoice(ctx, str(item), body(supplier) if kind is None else eu_goods_body(supplier, kind))


class TestRefusalsBeforeTheOwnersRules:
  """Python-only: the refusals the convert answers before it reaches another module's rules, which run today."""

  async def test_refuses_an_unknown_an_already_converted_item_and_an_unknown_supplier(self, session: AsyncSession, seeded: Seeded) -> None:
    from api.tests.documents.conftest import seed

    ctx = OperationContext(session=session, company_id=seeded.company_id, user_id=seeded.user_id, log=create_logger("inbox-convert-test"))
    params = {"c": seeded.company_id, "u": seeded.user_id}
    supplier = (
      await session.execute(text("INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, 'Konsult AB') RETURNING id"), params)
    ).scalar_one()
    unparsed = CreateSupplierInvoiceSchema.model_construct(supplier_id=supplier, items=[])

    assert (await convert_inbox_item_to_supplier_invoice(ctx, "not-a-uuid", unparsed)).code == "INBOX_ITEM_NOT_FOUND"
    foreign = await seed(session, name="Annat AB")
    other = (
      await session.execute(
        text("INSERT INTO invoice_inbox_items (company_id, user_id, status, source) VALUES (:c, :u, 'received', 'upload') RETURNING id"),
        {"c": foreign.company_id, "u": foreign.user_id},
      )
    ).scalar_one()
    assert (await convert_inbox_item_to_supplier_invoice(ctx, str(other), unparsed)).code == "INBOX_ITEM_NOT_FOUND"

    item = (
      await session.execute(
        text("INSERT INTO invoice_inbox_items (company_id, user_id, status, source) VALUES (:c, :u, 'received', 'upload') RETURNING id"), params
      )
    ).scalar_one()
    missing_supplier = CreateSupplierInvoiceSchema.model_construct(supplier_id=UUID(int=1), items=[])
    assert (await convert_inbox_item_to_supplier_invoice(ctx, str(item), missing_supplier)).code == "SUPPLIER_NOT_FOUND"

    await session.execute(
      text("""
        INSERT INTO supplier_invoices (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date)
        VALUES (:c, :u, :s, 1, 'F-1', DATE '2026-06-01', DATE '2026-06-30')
      """),
      {**params, "s": supplier},
    )
    invoice = (await session.execute(text("SELECT id FROM supplier_invoices WHERE company_id = :c"), params)).scalar_one()
    await session.execute(text("UPDATE invoice_inbox_items SET created_supplier_invoice_id = :si WHERE id = :id"), {"si": invoice, "id": item})
    converted = await convert_inbox_item_to_supplier_invoice(ctx, str(item), unparsed)
    assert (converted.code, converted.details) == ("INBOX_ITEM_ALREADY_CONVERTED", {"supplier_invoice_id": str(invoice)})


@waits_for_owners
class TestRegistrationVerifikatFollowsBooksInvoicesOnIssue:
  async def test_posts_nothing_for_a_faktureringsmetoden_company_that_defers_booking(
    self, session: AsyncSession, seeded: Seeded, registration_entries: list[Any]
  ) -> None:
    outcome = await convert(session, seeded, {"accounting_method": "accrual", "defer_invoice_booking": True})
    assert outcome.ok is True
    assert outcome.data["registration_journal_entry_id"] is None
    assert registration_entries == []

  async def test_posts_exactly_one_entry_inline_for_a_faktureringsmetoden_company_that_books_at_registration(
    self, session: AsyncSession, seeded: Seeded, registration_entries: list[Any]
  ) -> None:
    outcome = await convert(session, seeded, {"accounting_method": "accrual", "defer_invoice_booking": False})
    assert outcome.ok is True
    assert outcome.data["registration_journal_entry_id"] == "je-1"
    assert len(registration_entries) == 1

  async def test_posts_nothing_for_a_kontantmetoden_company(self, session: AsyncSession, seeded: Seeded, registration_entries: list[Any]) -> None:
    outcome = await convert(session, seeded, {"accounting_method": "cash", "defer_invoice_booking": False})
    assert outcome.ok is True
    assert outcome.data["registration_journal_entry_id"] is None
    assert registration_entries == []

  # #73: ML 2023:200 7 kap. 26 § puts an EU goods acquisition's moms in the invoice's period whatever the method, so
  # kontantmetoden registers it too.
  @_HEAD_CONVERT
  async def test_posts_the_registration_for_a_kontantmetoden_company_buying_goods_from_another_eu_country(
    self, session: AsyncSession, seeded: Seeded, registration_entries: list[Any]
  ) -> None:
    outcome = await convert(session, seeded, {"accounting_method": "cash", "defer_invoice_booking": False}, "eu_goods", "eu_business")
    assert outcome.ok is True
    assert outcome.data["registration_journal_entry_id"] == "je-1"
    assert len(registration_entries) == 1

  async def test_still_posts_nothing_for_a_kontantmetoden_company_buying_eu_services_paid_then_reported(
    self, session: AsyncSession, seeded: Seeded, registration_entries: list[Any]
  ) -> None:
    outcome = await convert(session, seeded, {"accounting_method": "cash", "defer_invoice_booking": False}, "eu_services", "eu_business")
    assert outcome.ok is True
    assert outcome.data["registration_journal_entry_id"] is None
    assert registration_entries == []
