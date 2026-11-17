"""Port of tests/pg/match-batch-allocate-series-description.pg.test.ts (migration
20260929015251_match_batch_allocate_series_from_settings, feedback 708521).

match_batch_allocate booked every batch in voucher series A as "Samlingsbetalning <date>", also for a company whose
settings route supplier_invoice_paid to E and for a batch that settled ONE invoice. Pinned against the function:

- the series is company_settings.default_voucher_series_per_source_type for the entry's source_type, exactly as
  resolve_default_series_for_source answers for the same settings row (A without a row, a key or a valid letter);
- one invoice: the header names it the way the single-invoice routes do;
- two or more: "Samlingsbetalning <date>" / "Samlingsinbetalning <date>", unchanged;
- the staged preview (build_batch_allocation_preview) states the same wording, without the invoice number and
  counterparty (GDPR Art. 25).

match_batch_allocate is reconciliation's and build_batch_allocation_preview invoicing's (PortStubs until those land),
so those cases are needs_stub with their full scenario. resolve_default_series_for_source is bookkeeping's and ported:
its halves of the series cases run now as twins. Accounted rolled each RPC call back (withUserContext), so one seeded
transaction could be booked again under other settings; here each call runs in a savepoint that is rolled back.
"""

import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.voucher_series_resolver import resolve_default_series_for_source
from api.invoices.service import build_batch_allocation_preview
from api.reconciliation.service import match_batch_allocate
from api.tests.fixtures.pg import Seeded, as_user, insert_transaction, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

needs_match_batch = pytest.mark.needs_stub("api.reconciliation.service.match_batch_allocate")
needs_preview = pytest.mark.needs_stub("api.invoices.service.build_batch_allocation_preview")

_UNSET: Any = object()


async def insert_settings(session: AsyncSession, s: Seeded, map_: Any = _UNSET) -> None:
  """A company_settings row; without `map_` the column default (the standard set) applies."""
  if map_ is _UNSET:
    await session.execute(text("INSERT INTO company_settings (user_id, company_id) VALUES (:u, :c)"), {"u": s.user_id, "c": s.company_id})
    return
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, default_voucher_series_per_source_type)
      VALUES (:u, :c, CAST(:map AS jsonb))
      ON CONFLICT (company_id)
      DO UPDATE SET default_voucher_series_per_source_type = EXCLUDED.default_voucher_series_per_source_type
    """),
    {"u": s.user_id, "c": s.company_id, "map": json.dumps(map_)},
  )


async def read_settings_row(session: AsyncSession, s: Seeded) -> dict[str, Any] | None:
  row = (
    (await session.execute(text("SELECT default_voucher_series_per_source_type FROM company_settings WHERE company_id = :c"), {"c": s.company_id}))
    .mappings()
    .one_or_none()
  )
  return dict(row) if row is not None else None


async def insert_supplier(session: AsyncSession, s: Seeded, name: str) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country) VALUES (:id, :u, :c, :name, 'swedish_business', 'SE')"),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id, "name": name},
  )
  return supplier_id


async def insert_supplier_invoice(session: AsyncSession, s: Seeded, *, supplier_id: UUID, arrival_number: int, number: str, total: int) -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
         received_date, status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment,
         reverse_charge, is_credit_note)
      VALUES (:id, :u, :c, :supplier, :arrival, :number, DATE '2026-01-02', DATE '2026-02-01', DATE '2026-01-02',
              'approved', 'SEK', :total, 0, :total, 0, :total, 'standard_25', false, false)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "supplier": supplier_id, "arrival": arrival_number, "number": number, "total": total},
  )
  return invoice_id


async def insert_customer(session: AsyncSession, s: Seeded, name: str) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type, country) VALUES (:id, :u, :c, :name, 'swedish_business', 'SE')"),
    {"id": customer_id, "u": s.user_id, "c": s.company_id, "name": name},
  )
  return customer_id


async def insert_customer_invoice(
  session: AsyncSession, s: Seeded, *, customer_id: UUID | None, number: str | None, total: int, external_number: str | None = None
) -> UUID:
  """Self-billed (`external_number` given): no own number, the counterparty's in external_invoice_number."""
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, external_invoice_number, is_self_billed, invoice_date,
         due_date, status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment)
      VALUES (:id, :u, :c, :customer, :number, :external, :self_billed, DATE '2026-06-01', DATE '2026-07-01', 'sent', 'SEK',
              :total, 0, :total, 0, :total, 'standard_25')
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "customer": customer_id,
      "number": number,
      "external": external_number,
      "self_billed": external_number is not None,
      "total": total,
    },
  )
  return invoice_id


async def allocate(session: AsyncSession, s: Seeded, transaction_id: UUID, allocations: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
  """Runs the RPC as the owner and reads the posted header; everything is rolled back."""
  savepoint = await session.begin_nested()
  try:
    async with as_user(session, s.user_id, s.company_id):
      result = await match_batch_allocate(session, transaction_id, allocations, s.company_id)
      assert result["ok"] is True
      entry = (
        (
          await session.execute(
            text("SELECT voucher_series, voucher_number, description, source_type FROM journal_entries WHERE id = :id"),
            {"id": result["journal_entry_id"]},
          )
        )
        .mappings()
        .one()
      )
      return result, dict(entry)
  finally:
    await savepoint.rollback()


SETTINGS_SHAPES: list[tuple[Any, str]] = [
  ({"supplier_invoice_paid": "K"}, "K"),
  ({}, "A"),  # no key
  ({"invoice_paid": "C"}, "A"),  # another source type's key only
  ({"supplier_invoice_paid": "e"}, "A"),  # not uppercase
  ({"supplier_invoice_paid": "EE"}, "A"),  # not one letter
  ({"supplier_invoice_paid": "Å"}, "A"),  # outside A-Z
  ({"supplier_invoice_paid": 5}, "A"),  # not a string
  ({"supplier_invoice_paid": None}, "A"),
  (None, "A"),  # JSON null instead of an object
  (["E"], "A"),  # an array instead of an object
]


class TestMatchBatchAllocateVoucherSeriesFromCompanySettings:
  @needs_match_batch
  async def test_books_a_one_invoice_supplier_batch_in_the_series_the_settings_map_supplier_invoice_paid_to(self, session: AsyncSession) -> None:
    # Feedback 708521's shape: the standard set routes supplier payments to E.
    s = await seed_company(session)
    await insert_settings(session, s)
    supplier_id = await insert_supplier(session, s, "Bryggleverantören AB")
    invoice_id = await insert_supplier_invoice(session, s, supplier_id=supplier_id, arrival_number=1, number="5571", total=1250)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=-1250, transaction_date=date(2026, 1, 16))
    result, entry = await allocate(session, s, tx, [{"kind": "supplier_invoice", "supplier_invoice_id": str(invoice_id), "amount": 1250}])
    assert result["voucher_series"] == "E"
    assert (entry["voucher_series"], entry["voucher_number"], entry["source_type"]) == ("E", 1, "supplier_invoice_paid")
    # The engine's rule on the same settings row gives the same letter.
    assert resolve_default_series_for_source(await read_settings_row(session, s), "supplier_invoice_paid") == "E"

  async def test_the_engine_rule_routes_supplier_invoice_paid_to_e_on_the_standard_settings_row(self, session: AsyncSession) -> None:
    """The resolve_default_series_for_source half of the case above."""
    s = await seed_company(session)
    await insert_settings(session, s)
    assert resolve_default_series_for_source(await read_settings_row(session, s), "supplier_invoice_paid") == "E"

  @needs_match_batch
  async def test_books_a_one_invoice_customer_batch_in_the_invoice_paid_series(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_settings(session, s)
    customer_id = await insert_customer(session, s, "Kund AB")
    invoice_id = await insert_customer_invoice(session, s, customer_id=customer_id, number="1001", total=500)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=500, transaction_date=date(2026, 6, 5))
    result, entry = await allocate(session, s, tx, [{"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": 500}])
    assert result["voucher_series"] == "C"
    assert (entry["voucher_series"], entry["voucher_number"], entry["source_type"]) == ("C", 1, "invoice_paid")

  @needs_match_batch
  async def test_falls_back_to_a_when_the_company_has_no_settings_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    supplier_id = await insert_supplier(session, s, "Leverantör AB")
    invoice_id = await insert_supplier_invoice(session, s, supplier_id=supplier_id, arrival_number=1, number="LF-1", total=300)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=-300, transaction_date=date(2026, 6, 5))
    result, entry = await allocate(session, s, tx, [{"kind": "supplier_invoice", "supplier_invoice_id": str(invoice_id), "amount": 300}])
    assert await read_settings_row(session, s) is None
    assert result["voucher_series"] == "A"
    assert entry["voucher_series"] == "A"
    assert resolve_default_series_for_source(None, "supplier_invoice_paid") == "A"

  async def test_the_engine_rule_falls_back_to_a_without_a_settings_row(self, session: AsyncSession) -> None:
    """The resolve_default_series_for_source half of the case above."""
    s = await seed_company(session)
    assert await read_settings_row(session, s) is None
    assert resolve_default_series_for_source(await read_settings_row(session, s), "supplier_invoice_paid") == "A"

  @needs_match_batch
  async def test_answers_exactly_what_resolve_default_series_for_source_answers_for_every_settings_shape(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    supplier_id = await insert_supplier(session, s, "Leverantör AB")
    invoice_id = await insert_supplier_invoice(session, s, supplier_id=supplier_id, arrival_number=1, number="LF-2", total=400)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=-400, transaction_date=date(2026, 6, 5))
    for map_, expected in SETTINGS_SHAPES:
      await insert_settings(session, s, map_)
      result, entry = await allocate(session, s, tx, [{"kind": "supplier_invoice", "supplier_invoice_id": str(invoice_id), "amount": 400}])
      engine = resolve_default_series_for_source({"default_voucher_series_per_source_type": map_}, "supplier_invoice_paid")
      assert {"map": map_, "rpc": result["voucher_series"], "entry": entry["voucher_series"], "engine": engine} == {
        "map": map_,
        "rpc": expected,
        "entry": expected,
        "engine": expected,
      }

  async def test_the_engine_rule_for_every_settings_shape(self, session: AsyncSession) -> None:
    """The resolve_default_series_for_source half of the case above, each shape stored and read back too."""
    s = await seed_company(session)
    for map_, expected in SETTINGS_SHAPES:
      await insert_settings(session, s, map_)
      assert (map_, resolve_default_series_for_source({"default_voucher_series_per_source_type": map_}, "supplier_invoice_paid")) == (map_, expected)
      assert (map_, resolve_default_series_for_source(await read_settings_row(session, s), "supplier_invoice_paid")) == (map_, expected)


class TestMatchBatchAllocateVerifikatDescription:
  @needs_match_batch
  @needs_preview
  async def test_names_the_one_supplier_invoice_like_the_single_invoice_route_and_the_preview_states_the_same_wording(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_settings(session, s)
    supplier_id = await insert_supplier(session, s, "Bryggleverantören AB")
    invoice_id = await insert_supplier_invoice(session, s, supplier_id=supplier_id, arrival_number=1, number="5571", total=1250)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=-1250, transaction_date=date(2026, 1, 16))
    allocations: list[dict[str, Any]] = [{"kind": "supplier_invoice", "supplier_invoice_id": str(invoice_id), "amount": 1250}]
    _, entry = await allocate(session, s, tx, allocations)
    # match-supplier-invoice: `Utbetalning leverantörsfaktura ${number}, ${supplier.name}`
    assert entry["description"] == "Utbetalning leverantörsfaktura 5571, Bryggleverantören AB"
    preview = build_batch_allocation_preview(
      {
        "transaction": {"amount": -1250, "currency": "SEK", "date": "2026-01-16"},
        "bankAccount": "1930",
        "allocations": allocations,
        "invoices": {str(invoice_id): {"currency": "SEK", "remaining_amount": 1250, "total": 1250}},
      }
    )
    assert preview["description"] == "Utbetalning leverantörsfaktura"
    assert entry["description"] == f"{preview['description']} 5571, Bryggleverantören AB"

  @needs_match_batch
  async def test_names_the_one_customer_invoice_like_the_single_invoice_route(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer_id = await insert_customer(session, s, "Kund AB")
    invoice_id = await insert_customer_invoice(session, s, customer_id=customer_id, number="1001", total=500)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=500, transaction_date=date(2026, 6, 5))
    _, entry = await allocate(session, s, tx, [{"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": 500}])
    # match-invoice: `Inbetalning kundfaktura ${invoice_number}, ${customer.name}`
    assert entry["description"] == "Inbetalning kundfaktura 1001, Kund AB"

  @needs_match_batch
  async def test_uses_the_displayed_number_of_a_self_billed_invoice_and_leaves_the_name_off_without_a_customer(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer_id = await insert_customer(session, s, "Kund AB")
    self_billed = await insert_customer_invoice(session, s, customer_id=customer_id, number=None, external_number="SJF-77", total=500)
    no_customer = await insert_customer_invoice(session, s, customer_id=None, number="F-9", total=500)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=500, transaction_date=date(2026, 6, 5))
    _, self_billed_entry = await allocate(session, s, tx, [{"kind": "customer_invoice", "invoice_id": str(self_billed), "amount": 500}])
    _, no_customer_entry = await allocate(session, s, tx, [{"kind": "customer_invoice", "invoice_id": str(no_customer), "amount": 500}])
    # invoiceDisplayNumber (lib/invoices/display.ts): invoice_number ?? external_invoice_number.
    assert self_billed_entry["description"] == "Inbetalning kundfaktura SJF-77, Kund AB"
    assert no_customer_entry["description"] == "Inbetalning kundfaktura F-9"

  @needs_match_batch
  @needs_preview
  async def test_keeps_samlingsbetalning_date_for_two_supplier_invoices_booked_in_the_configured_series(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_settings(session, s)
    supplier_id = await insert_supplier(session, s, "Leverantör AB")
    a = await insert_supplier_invoice(session, s, supplier_id=supplier_id, arrival_number=1, number="LF-10", total=1000)
    b = await insert_supplier_invoice(session, s, supplier_id=supplier_id, arrival_number=2, number="LF-11", total=2000)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=-3000, transaction_date=date(2026, 6, 5))
    allocations: list[dict[str, Any]] = [
      {"kind": "supplier_invoice", "supplier_invoice_id": str(a), "amount": 1000},
      {"kind": "supplier_invoice", "supplier_invoice_id": str(b), "amount": 2000},
    ]
    result, entry = await allocate(session, s, tx, allocations)
    assert entry["description"] == "Samlingsbetalning 2026-06-05"
    assert result["voucher_series"] == "E"
    preview = build_batch_allocation_preview(
      {
        "transaction": {"amount": -3000, "currency": "SEK", "date": "2026-06-05"},
        "bankAccount": "1930",
        "allocations": allocations,
        "invoices": {
          str(a): {"currency": "SEK", "remaining_amount": 1000, "total": 1000},
          str(b): {"currency": "SEK", "remaining_amount": 2000, "total": 2000},
        },
      }
    )
    assert preview["description"] == entry["description"]

  @needs_match_batch
  async def test_keeps_samlingsinbetalning_date_for_two_customer_invoices(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer_id = await insert_customer(session, s, "Kund AB")
    a = await insert_customer_invoice(session, s, customer_id=customer_id, number="2001", total=700)
    b = await insert_customer_invoice(session, s, customer_id=customer_id, number="2002", total=300)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=1000, transaction_date=date(2026, 6, 5))
    _, entry = await allocate(
      session,
      s,
      tx,
      [{"kind": "customer_invoice", "invoice_id": str(a), "amount": 700}, {"kind": "customer_invoice", "invoice_id": str(b), "amount": 300}],
    )
    assert entry["description"] == "Samlingsinbetalning 2026-06-05"
