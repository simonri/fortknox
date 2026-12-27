"""Port of tests/pg/fortnox-invoice-on-another-card.pg.test.ts, which ran tests/pg/sql/fortnox-invoice-on-another-card.sql.

An import from before fortnox_number (the older /migrate path) holds Fortnox's löpnummer as a supplier invoice's number, on
the card that path chose for it: the one with the org number the invoice gives, which folded two Fortnox suppliers of one org
number into one card, else the one with the name the invoice gives. The background import keeps each Fortnox supplier on a
card of its own, so it can resolve the record's supplier to another card than the one holding the invoice. The invoice is
still that invoice: adopted, never inserted a second time. One booked or paid here, one on a card that does not name the
record's supplier, or two of them, are refused; the resolved card is asked first.

import_export's provider-migration RPCs are PortStubs, so the test is needs_stub.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.migration_providers.service import (
  claim_provider_migration_job,
  commit_provider_migration_records,
  create_provider_migration_job,
  save_provider_migration_page,
)
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MARCH = "2026-03-02"

# The register as Fortnox lists it, and each invoice's supplier as the invoice gives it (entity-mapper.ts mappedParty): the
# name, and an org number only where the invoice carries one.
LESSOR = {"name": "Leasing AB", "org_number": "5566778822"}
INVOICE_LESSOR = {"name": "Leasing AB", "org_number": None}
REGISTER_TELCO = {"name": "Telefoni Huvudkontor", "org_number": "5560000001"}
INVOICE_TELCO = {"name": "Telefoni AB", "org_number": None}
REGISTER_NETWORK = {"name": "Nätverk AB", "org_number": None}
INVOICE_NETWORK = {"name": "Nätverk Sverige AB", "org_number": "5562222220"}

SUPPLIERS = ["sup-a", "sup-b", "sup-t", "sup-n"]
INVOICES = ["501", "502", "503", "504", "601", "602", "603", "604", "701", "702", "703", "704", "705", "706", "801", "802"]
REFUSED = ["701", "702", "703", "704", "705", "706"]


def mapped(number: str, day: str = MARCH, due: str = "2026-04-01", total: int = 1250, **overrides: Any) -> dict[str, Any]:
  """The shape entity-mapper.ts mapSupplierInvoice hands the worker: the supplier's own number; the löpnummer is the
  chunk's source id."""
  net, vat = total * 4 // 5, total // 5
  return {
    "supplier_invoice_number": number,
    "invoice_date": day,
    "due_date": due,
    "currency": "SEK",
    "subtotal": net,
    "subtotal_sek": net,
    "vat_amount": vat,
    "vat_amount_sek": vat,
    "total": total,
    "total_sek": total,
    "vat_treatment": "standard_25",
    "status": "overdue",
    "remaining_amount": total,
    "is_credit_note": False,
    "payment_reference": None,
    **overrides,
  }


@dataclass
class Migration:
  session: AsyncSession
  s: Seeded
  worker: UUID = field(default_factory=uuid4)
  job_id: UUID | None = None
  attempt: int = 0
  arrivals: Any = field(default_factory=lambda: count(1))

  async def supplier(self, name: str, org_number: str | None = None) -> UUID:
    return await scalar(
      self.session,
      "INSERT INTO suppliers (user_id, company_id, name, org_number) VALUES (:u, :c, :n, :o) RETURNING id",
      u=self.s.user_id,
      c=self.s.company_id,
      n=name,
      o=org_number,
    )

  async def invoice(self, supplier: UUID, number: str, day: str = MARCH, *, currency: str = "SEK", total: int = 1250, **columns: Any) -> UUID:
    """A supplier invoice as the older import left it."""
    credit = columns.get("is_credit_note", False)
    values = {
      "user_id": self.s.user_id,
      "company_id": self.s.company_id,
      "supplier_id": supplier,
      "arrival_number": next(self.arrivals),
      "supplier_invoice_number": number,
      "invoice_date": date.fromisoformat(day),
      "due_date": date.fromisoformat(day) + timedelta(days=30),
      "currency": currency,
      "subtotal": total * Decimal("0.8"),
      "vat_amount": total * Decimal("0.2"),
      "total": Decimal(total),
      "remaining_amount": Decimal(0 if credit else total),
      "status": "credited" if credit else "overdue",
      **columns,
    }
    return await scalar(
      self.session, f"INSERT INTO supplier_invoices ({', '.join(values)}) VALUES ({', '.join(f':{name}' for name in values)}) RETURNING id", **values
    )

  async def start(self) -> None:
    consent = uuid4()
    await self.session.execute(
      text("""
        INSERT INTO provider_consents (id, company_id, name, provider, org_number, status)
        VALUES (:id, :c, 'Fortnox invoice on another card test', 'fortnox', '556000-0004', 1)
      """),
      {"id": consent, "c": self.s.company_id},
    )
    await self.session.execute(
      text("INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:id, 'fortnox', 'not-a-real-token')"), {"id": consent}
    )
    await self.session.execute(
      text("""
        INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status)
        VALUES (:c, :u, 'test.se', md5(CAST(:hash AS text)), 4, 'completed')
      """),
      {"c": self.s.company_id, "u": self.s.user_id, "hash": str(self.s.company_id)},
    )
    await create_provider_migration_job(self.session, self.s.company_id, self.s.user_id, consent, ["suppliers", "supplierInvoices"], None)
    self.job_id = await scalar(self.session, "SELECT id FROM migration_jobs WHERE company_id = :c", c=self.s.company_id)
    self.attempt = (await claim_provider_migration_job(self.session, self.worker, self.job_id))["attempt"]
    for resource, ids in (("suppliers", SUPPLIERS), ("supplierInvoices", INVOICES)):
      page = [{"source_id": source_id, "payload": "c", "payload_hash": "h"} for source_id in ids]
      await save_provider_migration_page(self.session, self.job_id, self.worker, self.attempt, resource, 1, page, None)

  async def chunk(self, source_id: str) -> Any:
    return (
      await self.session.execute(
        text("SELECT id, state, error_code, target_id, receipt FROM migration_job_chunks WHERE job_id = :j AND source_id = :s"),
        {"j": self.job_id, "s": source_id},
      )
    ).one()

  async def commit(self, records: Sequence[tuple[str, dict[str, Any]]]) -> None:
    payload = [{"id": str((await self.chunk(source_id)).id), **record} for source_id, record in records]
    await commit_provider_migration_records(self.session, self.job_id, self.worker, self.attempt, payload)

  async def adopted(self, source_id: str, invoice_id: UUID) -> None:
    """The record is the invoice the company held already."""
    chunk = await self.chunk(source_id)
    assert (chunk.state, chunk.target_id, chunk.receipt["imported"]) == ("imported", invoice_id, False), source_id

  async def stored(self, invoice_id: UUID) -> Any:
    return (await self.session.execute(text("SELECT * FROM supplier_invoices WHERE id = :id"), {"id": invoice_id})).one()


@pytest.mark.needs_stub("api.migration_providers.service.commit_provider_migration_records")
async def test_adopts_a_fortnox_invoice_the_company_holds_on_another_supplier_card(session: AsyncSession) -> None:
  s = await seed_company(session)
  m = Migration(session, s)

  # What the older import left, with no source map: one card for a lessor Fortnox holds twice under one org number, a card
  # named (in its own case and spacing) as an invoice named its supplier, a card with the org number an invoice gives, and
  # invoices with the löpnummer as their number. Beside them, a card of the lessor's name with no org number, and cards that
  # do not name the lessor: another supplier, and a namesake with another org number.
  folded = await m.supplier("Leasing AB", "5566778822")
  stub = await m.supplier("TELEFONI  AB ")
  network_card = await m.supplier("NV Drift AB", "5562222220")
  other = await m.supplier("Leasing AB")
  stranger = await m.supplier("Byrå AB", "5569999990")
  namesake = await m.supplier("Leasing AB", "5561111110")

  # 1. The lessor's invoices on the folded card, a credit note on the card named as the invoice names its supplier, an
  # invoice on the card with the org number the invoice gives.
  lease_march = await m.invoice(folded, "501")
  lease_april = await m.invoice(folded, "502", "2026-04-02")
  credit = await m.invoice(stub, "503", "2026-01-10", total=500, is_credit_note=True)
  network_invoice = await m.invoice(network_card, "504", "2026-01-20", total=750)
  # 2. The löpnummer on another header, one field at a time.
  other_headers = [
    await m.invoice(folded, "601", "2026-02-01"),
    await m.invoice(folded, "602", total=1300),
    await m.invoice(folded, "603", currency="EUR"),
    await m.invoice(folded, "604", is_credit_note=True),
  ]
  not_left_by_the_older_import = [
    # 3. One löpnummer and header on two cards that name the lessor: by its org number, and by its name.
    await m.invoice(folded, "701"),
    await m.invoice(other, "701"),
    # 4. Another supplier's own invoice, and a namesake's with another org number.
    await m.invoice(stranger, "702"),
    await m.invoice(namesake, "703"),
  ]
  # 5. On the folded card, beside invoices on the resolved card below.
  later_copy = await m.invoice(folded, "801", "2026-06-01")
  held_elsewhere = await m.invoice(folded, "802", "2026-07-01")
  # 4. also: invoices of the lessor's on the folded card that were booked or paid here (a payment row under kontantmetoden, a
  # payment verifikat), so registered here, not by the older import.
  booking = await insert_draft_journal_entry(session, s, voucher_number=1, entry_date=date(2026, 3, 2), source_type="supplier_invoice_registered")
  cash_payment = await insert_draft_journal_entry(session, s, voucher_number=2, entry_date=date(2026, 3, 20), source_type="supplier_invoice_cash_payment")
  payment_booking = await insert_draft_journal_entry(session, s, voucher_number=3, entry_date=date(2026, 3, 21), source_type="supplier_invoice_paid")
  paid = {"paid_amount": Decimal(1250), "remaining_amount": Decimal(0), "status": "paid"}
  booked_here = await m.invoice(folded, "704", registration_journal_entry_id=booking)
  paid_here = await m.invoice(folded, "705", **paid)
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_payments (supplier_invoice_id, payment_date, amount, currency, journal_entry_id, user_id, company_id)
      VALUES (:i, '2026-03-20', 1250, 'SEK', :je, :u, :c)
    """),
    {"i": paid_here, "je": cash_payment, "u": s.user_id, "c": s.company_id},
  )
  payment_linked = await m.invoice(folded, "706", payment_journal_entry_id=payment_booking, **paid)
  not_left_by_the_older_import += [booked_here, paid_here, payment_linked]

  await m.start()

  # The first Fortnox supplier of the org number takes the folded card, the second gets a card of its own, the other two are
  # new.
  await m.commit([("sup-a", {"row": LESSOR}), ("sup-b", {"row": LESSOR}), ("sup-t", {"row": REGISTER_TELCO}), ("sup-n", {"row": REGISTER_NETWORK})])
  cards = {source_id: (await m.chunk(source_id)).target_id for source_id in SUPPLIERS}
  second_card = cards["sup-b"]
  assert cards["sup-a"] == folded, "fixture: the first lessor did not take the folded card"
  assert second_card not in (None, folded, other, namesake), "fixture: the second lessor did not get a card of its own"
  assert cards["sup-t"] not in (None, stub), "fixture: the telecom supplier was not new"
  assert cards["sup-n"] not in (None, network_card), "fixture: the network supplier was not new"

  # On the resolved card: the record of 801 under the supplier's own number, and the supplier's number of 802 on the same date
  # for another amount.
  own_first = await m.invoice(second_card, "LEAS-21", "2026-06-01")
  number_holder = await m.invoice(second_card, "LEAS-22", "2026-07-01", total=999)

  records: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = [
    ("501", "sup-b", INVOICE_LESSOR, mapped("LEAS-1")),
    ("502", "sup-b", INVOICE_LESSOR, mapped("LEAS-2", "2026-04-02", "2026-05-02")),
    ("503", "sup-t", INVOICE_TELCO, mapped("TEL-K1", "2026-01-10", "2026-02-09", 500, status="credited", remaining_amount=0, is_credit_note=True)),
    ("504", "sup-n", INVOICE_NETWORK, mapped("NET-1", "2026-01-20", "2026-02-19", 750)),
    *((source, "sup-b", INVOICE_LESSOR, mapped(f"LEAS-{number}")) for number, source in enumerate(["601", "602", "603", "604", *REFUSED], start=11)),
    ("801", "sup-b", INVOICE_LESSOR, mapped("LEAS-21", "2026-06-01", "2026-07-01")),
    ("802", "sup-b", INVOICE_LESSOR, mapped("LEAS-22", "2026-07-01", "2026-07-31")),
  ]
  for source_id, party_source_id, party, row in records:
    await m.commit([(source_id, {"party_source_id": party_source_id, "party": party, "row": row, "items": []})])

  # 1. The invoices the company holds on a card that names the record's supplier: by the org number Fortnox's register gives it
  # (the invoice gives none), by the name the invoice gives, or by the org number the invoice gives. Adopted, each on its own
  # card and header, with the löpnummer and the source map from now on.
  await m.adopted("501", lease_march)
  await m.adopted("502", lease_april)
  await m.adopted("503", credit)
  await m.adopted("504", network_invoice)
  march, credited = await m.stored(lease_march), await m.stored(credit)
  assert (march.fortnox_number, march.supplier_id, march.supplier_invoice_number, march.total) == ("501", folded, "501", 1250)
  assert (credited.fortnox_number, credited.supplier_id, credited.is_credit_note) == ("503", stub, True)
  sources = await session.execute(
    text("SELECT source_id, target_id FROM migration_source_records WHERE company_id = :c AND resource = 'supplierInvoices'"), {"c": s.company_id}
  )
  source_map = {source_id: target_id for source_id, target_id in sources}
  assert source_map["501"] == lease_march

  # 2. The löpnummer on another date, total, currency or kind: another invoice, left alone, and the record is stored on its own
  # card.
  for source_id in ("601", "602", "603", "604"):
    chunk = await m.chunk(source_id)
    assert (chunk.state, chunk.receipt["imported"]) == ("imported", True), source_id
  own_card = await session.execute(
    text("SELECT fortnox_number FROM supplier_invoices WHERE company_id = :c AND supplier_id = :s AND fortnox_number LIKE '60_' ORDER BY fortnox_number"),
    {"c": s.company_id, "s": second_card},
  )
  assert own_card.scalars().all() == ["601", "602", "603", "604"]
  for invoice_id in other_headers:
    assert (await m.stored(invoice_id)).fortnox_number is None

  # 3. and 4. Two candidates, another supplier's own invoice, a namesake's with another org number than the register gives the
  # lessor, and ones booked or paid here: refused for a person, nothing written to them and nothing stored a second time.
  for source_id in REFUSED:
    chunk = await m.chunk(source_id)
    assert (chunk.state, chunk.error_code) == ("needs_attention", "MIGRATION_INVOICE_AMBIGUOUS"), source_id
  for invoice_id in not_left_by_the_older_import:
    assert (await m.stored(invoice_id)).fortnox_number is None
  assert source_map.keys().isdisjoint(REFUSED)

  # 5. The resolved card is asked first: its invoice under the supplier's own number is the record, and the copy on the folded
  # card is left alone. Where it holds only the supplier's number on another amount, the record found on the folded card is
  # adopted, not refused as a taken number.
  await m.adopted("801", own_first)
  assert (await m.stored(later_copy)).fortnox_number is None
  await m.adopted("802", held_elsewhere)
  holder = await m.stored(number_holder)
  assert (holder.fortnox_number, holder.total) == (None, 999)

  assert await scalar(session, "SELECT count(*) FROM supplier_invoices WHERE company_id = :c", c=s.company_id) == 23
