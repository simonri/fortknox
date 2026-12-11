"""Port of tests/pg/reskontra-population-rpc.pg.test.ts: the reskontra reads get_ar_ledger_invoices,
get_supplier_ledger_invoices (20261023093950, 20261023094010), get_invoice_register_coverage (20261023094000),
get_paid_invoice_days and get_kpi_supplier_invoices (20261023094020).

Each function returns facts that the report rules turn into figures. The ledger functions also leave out rows the
rules would drop and order the rest so the rules' first-seen order is kept. Accounted's suite ran the report generators
twice on the same books, once over the SQL and once over plain JS ports (tests/reskontra-rpc-port.ts). Those functions
are python_service in Fortknox and the plain ports were replaced (platform.knowledge.10): there is one implementation,
so the cases keep every expectation stated as a value and drop the comparisons with the second implementation:

- dropped: 'builds the same ledger live and as of every date that moves a row' (it only compared the two
  implementations' reports; FOLLOWUPS asks reports for a recorded fixture of those ledgers), the port halves of the
  drill-down, supplier-ledger, coverage, paid-days and KPI cases.
- needs_stub: every case, on the reads' owners (invoicing, parties, purchasing through reports' kpi.ts) and the report
  ports (reports.api.02, .06, .07, .13).
- 'answers nothing for another company under RLS' asks the read as a signed-in non-member (as_user), the guard the
  Python port keeps in place of RLS.

The books are built to make the shortcuts matter: a settled invoice that is a customer's first row and decides a tie,
an amount in thousandths, a paid_at on the as-of date and one after it, write-offs before, after and annulled, a ROT/RUT
invoice, a credit note set off against another invoice, an invoice without a customer, a foreign invoice without a rate.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.reskontra_reads import get_ar_ledger_invoices
from api.parties.reskontra_reads import get_supplier_ledger_invoices
from api.reports.invoice_register_coverage import fetch_invoice_register_coverage, has_pre_register_ar_in_period
from api.reports.kpi import aggregate_top_suppliers, fetch_payment_days_in_range, fetch_top_supplier_invoices
from api.reports.ledgers import generate_ar_ledger
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_posted_journal_entry, insert_user, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

AR_READS = pytest.mark.needs_stub("api.invoices.reskontra_reads.get_ar_ledger_invoices,api.reports.ledgers.generate_ar_ledger")
AR_ROWS = pytest.mark.needs_stub("api.invoices.reskontra_reads.get_ar_ledger_invoices")
SUPPLIER_ROWS = pytest.mark.needs_stub("api.parties.reskontra_reads.get_supplier_ledger_invoices")
COVERAGE = pytest.mark.needs_stub(
  "api.reports.invoice_register_coverage.fetch_invoice_register_coverage,api.reports.invoice_register_coverage.has_pre_register_ar_in_period"
)
PAID_DAYS = pytest.mark.needs_stub("api.reports.kpi.fetch_payment_days_in_range")
KPI_SUPPLIERS = pytest.mark.needs_stub("api.reports.kpi.fetch_top_supplier_invoices,api.reports.kpi.aggregate_top_suppliers")

# src/lib/reports/ar-ledger.ts AR_LEDGER_STATUSES: OWED_INVOICE_STATUSES and 'credited'.
AR_LEDGER_STATUSES = ("sent", "overdue", "partially_paid", "credited")
TODAY = "2026-10-23"


class Books:
  """A seeded company and the verifikat numbers its posted entries take, in order."""

  def __init__(self, s: Seeded) -> None:
    self.s = s
    self._voucher = 0

  def voucher(self) -> int:
    self._voucher += 1
    return self._voucher


def id_factory() -> Any:
  """Ids that sort in creation order within one run: <run>-0000-4000-8000-<n>."""
  run = uuid4().hex[:8]
  return lambda n: f"{run}-0000-4000-8000-{n:012d}"


async def posted(
  session: AsyncSession,
  b: Books,
  entry_date: str,
  *,
  lines: tuple[Line, ...] | None = None,
  source_type: str = "manual",
  source_id: str | None = None,
  description: str = "Test entry",
  voucher_number: int | None = None,
) -> UUID:
  kwargs: dict[str, Any] = {"lines": lines} if lines is not None else {}
  return await insert_posted_journal_entry(
    session,
    b.s,
    voucher_number=voucher_number if voucher_number is not None else b.voucher(),
    entry_date=date.fromisoformat(entry_date),
    source_type=source_type,
    source_id=UUID(source_id) if source_id else None,
    description=description,
    **kwargs,
  )


async def insert_customer(session: AsyncSession, b: Books, name: str) -> str:
  customer_id = str(uuid4())
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, :name, 'swedish_business')"),
    {"id": customer_id, "u": b.s.user_id, "c": b.s.company_id, "name": name},
  )
  return customer_id


@dataclass(frozen=True, slots=True)
class InvoiceSeed:
  id: str
  customer_id: str | None
  number: str
  status: str
  total: int | str
  paid: int | str | None = 0
  invoice_date: str = "2026-01-15"
  due_date: str = "2026-02-14"
  paid_at: str | None = None
  deduction: int = 0
  journal_entry_id: UUID | None = None
  document_type: str = "invoice"
  currency: str = "SEK"
  exchange_rate: Decimal | None = None


async def insert_invoice(session: AsyncSession, b: Books, inv: InvoiceSeed) -> str:
  # A written-off status is only reachable through record_invoice_write_off; the write-off rows below are seeded
  # directly, so the status is too.
  if inv.status == "written_off":
    await session.execute(text("ALTER TABLE invoices DISABLE TRIGGER guard_invoice_written_off_status"))
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency,
         exchange_rate, subtotal, vat_amount, total, vat_treatment, vat_rate, status, paid_amount,
         paid_at, deduction_total, journal_entry_id, document_type)
      VALUES (:id, :u, :c, :customer, :number, CAST(CAST(:invoice_date AS text) AS date), CAST(CAST(:due_date AS text) AS date),
              :currency, :rate, CAST(CAST(:total AS text) AS numeric), 0, CAST(CAST(:total AS text) AS numeric), 'standard_25', 25,
              :status, CAST(CAST(:paid AS text) AS numeric), CAST(CAST(:paid_at AS text) AS timestamptz), :deduction, :je,
              :document_type)
    """),
    {
      "id": inv.id,
      "u": b.s.user_id,
      "c": b.s.company_id,
      "customer": inv.customer_id,
      "number": inv.number,
      "invoice_date": inv.invoice_date,
      "due_date": inv.due_date,
      "currency": inv.currency,
      "rate": inv.exchange_rate,
      "total": str(inv.total),
      "status": inv.status,
      "paid": str(inv.paid if inv.paid is not None else 0),
      "paid_at": inv.paid_at,
      "deduction": inv.deduction,
      "je": inv.journal_entry_id,
      "document_type": inv.document_type,
    },
  )
  if inv.status == "written_off":
    await session.execute(text("ALTER TABLE invoices ENABLE TRIGGER guard_invoice_written_off_status"))
  return inv.id


async def insert_payment(
  session: AsyncSession, b: Books, payment_id: str, invoice_id: str, day: str, amount: int | str, journal_entry_id: UUID | None = None
) -> None:
  await session.execute(
    text("""
      INSERT INTO invoice_payments (id, user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
      VALUES (:id, :u, :c, :invoice, CAST(CAST(:day AS text) AS date), CAST(CAST(:amount AS text) AS numeric), 'SEK', :je)
    """),
    {"id": payment_id, "u": b.s.user_id, "c": b.s.company_id, "invoice": invoice_id, "day": day, "amount": str(amount), "je": journal_entry_id},
  )


async def insert_document(session: AsyncSession, b: Books) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments
        (id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source)
      VALUES (:id, :u, :c, 'konkursbesked.pdf', 'application/pdf', 1024, :path, :sha, 'file_upload')
    """),
    {"id": document_id, "u": b.s.user_id, "c": b.s.company_id, "path": f"documents/{b.s.company_id}/{document_id}.pdf", "sha": uuid4().hex.ljust(64, "0")},
  )
  return document_id


async def insert_write_off(session: AsyncSession, b: Books, invoice_id: str, confirmed_on: str, annulled_on: str | None = None) -> None:
  """A konstaterad decision, and optionally its annulment, dated as given."""
  confirmed_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoice_write_offs
        (id, company_id, invoice_id, kind, entry_date, amount, net_amount, vat_amount, vat_by_rate, reason, evidence_document_id)
      VALUES (:id, :c, :invoice, 'confirmed', CAST(CAST(:day AS text) AS date), 100, 100, 0, '[]', 'Konkurs', :doc)
    """),
    {"id": confirmed_id, "c": b.s.company_id, "invoice": invoice_id, "day": confirmed_on, "doc": await insert_document(session, b)},
  )
  if not annulled_on:
    return
  voucher = await posted(session, b, annulled_on)
  await session.execute(
    text("""
      INSERT INTO invoice_write_offs
        (id, company_id, invoice_id, kind, entry_date, amount, net_amount, vat_amount, vat_by_rate, reason, reverses_id, journal_entry_id)
      VALUES (:id, :c, :invoice, 'annulled', CAST(CAST(:day AS text) AS date), 100, 100, 0, '[]', 'Annullerad', :reverses, :je)
    """),
    {"id": uuid4(), "c": b.s.company_id, "invoice": invoice_id, "day": annulled_on, "reverses": confirmed_id, "je": voucher},
  )


async def insert_settled_payout(session: AsyncSession, b: Books, invoice_id: str, status: str, decided: int, settled_on: str) -> None:
  """A begäran settled by a payout voucher dated `settled_on`, with one item for the invoice."""
  settlement = await posted(
    session, b, settled_on, source_type="rot_rut_payout", lines=(Line("1930", debit_amount=decided), Line("1513", credit_amount=decided))
  )
  request_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO rot_rut_payout_requests
        (id, company_id, user_id, deduction_type, name, status, requested_total, decided_total, file_name, settlement_journal_entry_id)
      VALUES (:id, :c, :u, 'rut', 'Begaran 1', :status, :decided, :decided, 'begaran.xml', :je)
    """),
    {"id": request_id, "c": b.s.company_id, "u": b.s.user_id, "status": status, "decided": decided, "je": settlement},
  )
  await session.execute(
    text("INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount, decided_amount) VALUES (:r, :invoice, :d, :d)"),
    {"r": request_id, "invoice": invoice_id, "d": decided},
  )


@dataclass(frozen=True, slots=True)
class Receivables:
  books: Books
  id: Any
  cust_a: str
  cust_b: str
  credit_voucher: UUID


async def seed_receivables(session: AsyncSession) -> Receivables:
  """The kundreskontra books. The as-of date that matters is 2026-06-30. Ids sort in seed order, so customer B is met
  first (by a settled invoice), then A, and on that date B and A owe the same 1 000."""
  b = Books(await seed_company(session))
  id_ = id_factory()
  cust_a = await insert_customer(session, b, "Kund A AB")
  cust_b = await insert_customer(session, b, "Kund B AB")
  cust_c = await insert_customer(session, b, "Kund C AB")
  cust_d = await insert_customer(session, b, "Kund D AB")
  cust_e = await insert_customer(session, b, "Kund E AB")

  async def invoice(**kw: Any) -> None:
    await insert_invoice(session, b, InvoiceSeed(**kw))

  # B: paid in full on 2026-03-01 (dropped as of 2026-06-30), then 1 000 open.
  await invoice(id=id_(1), customer_id=cust_b, number="1", status="paid", total=1000, paid=1000, paid_at="2026-03-01T10:00:00Z")
  await insert_payment(session, b, id_(101), id_(1), "2026-03-01", 1000)
  # A: 500 open here, and 200 + 300 written off below.
  await invoice(id=id_(2), customer_id=cust_a, number="2", status="sent", total=500, due_date="2026-06-15")
  await invoice(id=id_(3), customer_id=cust_b, number="3", status="overdue", total=1000, due_date="2026-06-15")
  # C: paid in two parts, the second after the date: 200 open on 2026-06-30.
  await invoice(id=id_(4), customer_id=cust_c, number="4", status="paid", total=300, paid=300, paid_at="2026-07-15T08:00:00Z")
  await insert_payment(session, b, id_(102), id_(4), "2026-05-01", 100)
  await insert_payment(session, b, id_(103), id_(4), "2026-07-15", 200)
  # C: thousandths that the öre walk leaves 0.01 open on (never dropped).
  await invoice(id=id_(5), customer_id=cust_c, number="5", status="paid", total="99.999", paid="99.999", paid_at="2026-03-03T10:00:00Z")
  for n, day in ((104, "01"), (105, "02"), (106, "03")):
    await insert_payment(session, b, id_(n), id_(5), f"2026-03-{day}", "33.333")
  # D: paid without payment rows, paid_at on the date itself (dropped), and after it (open).
  await invoice(id=id_(6), customer_id=cust_d, number="6", status="paid", total=750, paid=750, paid_at="2026-06-30T23:30:00Z")
  await invoice(id=id_(7), customer_id=cust_d, number="7", status="paid", total=400, paid=400, paid_at="2026-07-02T09:00:00Z")
  # A: written off before the date, annulled before it, written off after it.
  await invoice(id=id_(8), customer_id=cust_a, number="8", status="written_off", total=100)
  await insert_write_off(session, b, id_(8), "2026-06-01")
  await invoice(id=id_(9), customer_id=cust_a, number="9", status="written_off", total=200)
  await insert_write_off(session, b, id_(9), "2026-05-01", "2026-06-15")
  await invoice(id=id_(10), customer_id=cust_a, number="10", status="written_off", total=300)
  await insert_write_off(session, b, id_(10), "2026-07-10")
  # B: a migrated, settled credit note (never in the reskontra).
  await invoice(id=id_(11), customer_id=cust_b, number="11", status="credited", total=-500)
  # No customer: 100 open.
  await invoice(id=id_(12), customer_id=None, number="12", status="sent", total=100)
  # E: a RUT invoice, the buyer's 7 000 paid, Skatteverket's 3 000 paid out on 2026-05-10.
  await invoice(id=id_(13), customer_id=cust_e, number="13", status="paid", total=10000, paid=7000, paid_at="2026-03-01T12:00:00Z", deduction=3000)
  await insert_payment(session, b, id_(107), id_(13), "2026-03-01", 7000)
  await insert_settled_payout(session, b, id_(13), "paid", 3000, "2026-05-10")
  # E: a credit note whose verifikat paid 2 000 of a later invoice.
  credit_voucher = await posted(session, b, "2026-04-01", source_type="credit_note", lines=(Line("3001", debit_amount=2000), Line("1510", credit_amount=2000)))
  await invoice(id=id_(14), customer_id=cust_e, number="14", status="sent", total=-2000, invoice_date="2026-04-01", journal_entry_id=credit_voucher)
  await invoice(id=id_(15), customer_id=cust_e, number="15", status="partially_paid", total=5000, paid=2000, invoice_date="2026-04-05")
  await insert_payment(session, b, id_(108), id_(15), "2026-04-01", 2000, credit_voucher)
  # Never receivables: a proforma and a draft.
  await invoice(id=id_(16), customer_id=cust_a, number="16", status="sent", total=900, document_type="proforma")
  await invoice(id=id_(17), customer_id=cust_a, number="17", status="draft", total=800)
  # C: a foreign invoice without a rate (listed, kept out of the SEK totals).
  await invoice(id=id_(18), customer_id=cust_c, number="18", status="sent", total=250, currency="EUR")
  # D: a credited original, kept so it nets against its credit note.
  await invoice(id=id_(19), customer_id=cust_d, number="19", status="credited", total=300, paid=0)
  # E: two more paid RUT invoices: 2 000 of the 3 000 paid out (1 000 still owed by Skatteverket), and nothing paid
  # out yet.
  await invoice(id=id_(20), customer_id=cust_e, number="20", status="paid", total=10000, paid=7000, paid_at="2026-03-01T12:00:00Z", deduction=3000)
  await insert_payment(session, b, id_(109), id_(20), "2026-03-01", 7000)
  await insert_settled_payout(session, b, id_(20), "partially_paid", 2000, "2026-05-10")
  await invoice(id=id_(21), customer_id=cust_e, number="21", status="paid", total=10000, paid=7000, paid_at="2026-03-01T12:00:00Z", deduction=3000)
  return Receivables(b, id_, cust_a, cust_b, credit_voucher)


class TestArLedgerInvoices:
  @AR_READS
  async def test_leaves_out_what_the_walk_would_drop_and_keeps_the_first_seen_customer_order(self, session: AsyncSession) -> None:
    r = await seed_receivables(session)
    s = r.books.s
    async with as_user(session, s.user_id, s.company_id):
      rows = await get_ar_ledger_invoices(session, s.company_id, "2026-06-30")
    # Dropped: the settled 1 and 6, the written-off 8, the settled credit note 11, the proforma and the draft.
    assert sorted(str(row["id"]) for row in rows) == sorted(r.id(n) for n in (2, 3, 4, 5, 7, 9, 10, 12, 13, 14, 15, 18, 19, 20, 21))
    # B is met first (by the dropped 1), so its rows come before A's.
    customers = list(dict.fromkeys(str(row["customer_id"]) if row["customer_id"] else None for row in rows))
    assert customers.index(r.cust_b) < customers.index(r.cust_a)
    # Payment amounts as of the date, in id order.
    by_id = {str(row["id"]): row for row in rows}
    assert by_id[r.id(4)]["payment_amounts"] == [100]
    assert by_id[r.id(5)]["payment_amounts"] == [33.333, 33.333, 33.333]

    # In the report B (met first) comes before A at the same 1 000.
    async with as_user(session, s.user_id, s.company_id):
      ledger = await generate_ar_ledger(session, s.company_id, "2026-06-30", strict=True)
    tied = [e for e in ledger["entries"] if e["customer_id"] in (r.cust_a, r.cust_b)]
    assert [[e["customer_id"], e["total_outstanding"]] for e in tied] == [[r.cust_b, 1000], [r.cust_a, 1000]]

  @AR_ROWS
  async def test_reads_the_live_statuses_plus_paid_rot_rut_invoices(self, session: AsyncSession) -> None:
    r = await seed_receivables(session)
    s = r.books.s
    async with as_user(session, s.user_id, s.company_id):
      rows = await get_ar_ledger_invoices(session, s.company_id)
    assert sorted({row["status"] for row in rows}) == sorted([*AR_LEDGER_STATUSES, "paid"])
    # Paid invoices are read live only for a deduction Skatteverket still owes on: not 13, whose share is paid out in
    # full.
    assert sorted(str(row["id"]) for row in rows if row["status"] == "paid") == sorted([r.id(20), r.id(21)])

  @AR_ROWS
  async def test_names_the_drill_down_rows_with_their_registration_verifikat(self, session: AsyncSession) -> None:
    r = await seed_receivables(session)
    s = r.books.s
    cust_e = str(await scalar(session, "SELECT customer_id FROM invoices WHERE id = :id", id=r.id(15)))
    engine = await posted(
      session,
      r.books,
      "2026-04-05",
      description="Faktura 15",
      source_type="invoice_created",
      source_id=r.id(15),
      voucher_number=7,
      lines=(Line("1510", debit_amount=5000), Line("3001", credit_amount=5000)),
    )
    async with as_user(session, s.user_id, s.company_id):
      rows = await get_ar_ledger_invoices(session, s.company_id, customer_id=cust_e)
    by_id = {str(row["id"]): row for row in rows}
    # The engine's own verifikat; the credit note is found by the one it is linked to.
    assert str(by_id[r.id(15)]["voucher"]["id"]) == str(engine)
    assert by_id[r.id(15)]["voucher"]["voucher_number"] == 7
    assert by_id[r.id(14)]["voucher"]["id"]
    # 13's Skatteverket share is paid out in full: a row the live read leaves out.
    assert r.id(13) not in by_id

  @AR_ROWS
  async def test_answers_nothing_for_another_company(self, session: AsyncSession) -> None:
    r = await seed_receivables(session)
    stranger = await insert_user(session)
    async with as_user(session, stranger):
      assert await get_ar_ledger_invoices(session, r.books.s.company_id) == []


async def insert_supplier(session: AsyncSession, b: Books) -> str:
  supplier_id = str(uuid4())
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Leverantör AB')"),
    {"id": supplier_id, "u": b.s.user_id, "c": b.s.company_id},
  )
  return supplier_id


class TestSupplierLedgerInvoices:
  @SUPPLIER_ROWS
  async def test_leaves_out_the_invoices_settled_by_the_date(self, session: AsyncSession) -> None:
    b = Books(await seed_company(session))
    id_ = id_factory()
    supplier = await insert_supplier(session, b)

    async def supplier_invoice(n: int, status: str, total: int, remaining: int, paid_at: str | None = None, currency: str = "SEK") -> None:
      await session.execute(
        text("""
          INSERT INTO supplier_invoices
            (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
             status, currency, exchange_rate, subtotal, vat_amount, total, paid_amount, remaining_amount, paid_at)
          VALUES (:id, :u, :c, :supplier, :n, :number, '2026-02-01', '2026-03-01', :status, :currency, NULL, :total, 0, :total,
                  :paid, :remaining, CAST(CAST(:paid_at AS text) AS timestamptz))
        """),
        {
          "id": id_(n),
          "u": b.s.user_id,
          "c": b.s.company_id,
          "supplier": supplier,
          "n": n,
          "number": f"L-{n}",
          "status": status,
          "currency": currency,
          "total": total,
          "paid": total - remaining,
          "remaining": remaining,
          "paid_at": paid_at,
        },
      )

    # Paid with payment rows before the date (dropped as of 2026-06-30).
    await supplier_invoice(1, "paid", 1000, 0, "2026-03-01T10:00:00Z")
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount)
        VALUES (:u, :c, :si, '2026-03-01', 1000)
      """),
      {"u": b.s.user_id, "c": b.s.company_id, "si": id_(1)},
    )
    # Paid, no payment rows, paid after the date (open on it).
    await supplier_invoice(2, "paid", 400, 0, "2026-07-02T10:00:00Z")
    # Paid in a foreign currency without a rate: counted as unconverted, never dropped.
    await supplier_invoice(3, "paid", 50, 0, "2026-03-01T10:00:00Z", "EUR")
    # Open.
    await supplier_invoice(4, "approved", 600, 600)

    async with as_user(session, b.s.user_id, b.s.company_id):
      rows = await get_supplier_ledger_invoices(session, b.s.company_id, "2026-06-30")
    assert [str(row["id"]) for row in rows] == [id_(2), id_(3), id_(4)]


AR = ("1510", "1513")


class TestInvoiceRegisterCoverage:
  @COVERAGE
  async def test_reads_an_empty_register_with_no_ar_in_the_books_as_complete_from_today(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with as_user(session, s.user_id, s.company_id):
      coverage = await fetch_invoice_register_coverage(session, s.company_id, today=TODAY)
    assert coverage == {"covers_from": TODAY, "has_pre_register_invoices": False}

  @COVERAGE
  async def test_probes_the_books_for_an_empty_register_imported_ar_debits_are_disclosed_from_today(self, session: AsyncSession) -> None:
    # crm#1759 (20261110100000): after an SIE migration the register is empty and the customer invoices are imported
    # verifikat; the function answered "no coverage" before looking at the books.
    b = Books(await seed_company(session))
    customer = await insert_customer(session, b, "Kund AB")
    await posted(session, b, "2026-01-10", source_type="import", lines=(Line(AR[0], debit_amount=1250), Line("3001", credit_amount=1250)))
    # A draft is not the register: it neither moves the boundary nor hides the disclosure.
    await insert_invoice(session, b, InvoiceSeed(id=str(uuid4()), customer_id=customer, number="D1", status="draft", total=1250, invoice_date="2026-01-10"))
    async with as_user(session, b.s.user_id, b.s.company_id):
      assert await fetch_invoice_register_coverage(session, b.s.company_id, today=TODAY) == {"covers_from": TODAY, "has_pre_register_invoices": True}
      assert await has_pre_register_ar_in_period(session, b.s.company_id, b.s.fiscal_period_id) is True
      assert await has_pre_register_ar_in_period(session, b.s.company_id, uuid4()) is False

  @COVERAGE
  async def test_starts_the_register_at_its_first_complete_invoice_and_probes_the_books_before_it(self, session: AsyncSession) -> None:
    b = Books(await seed_company(session))
    customer = await insert_customer(session, b, "Kund AB")
    imported = await posted(session, b, "2026-01-10", source_type="import", lines=(Line(AR[0], debit_amount=1250), Line("3001", credit_amount=1250)))
    # Registered from the books (linked, no lines): not where the register is complete.
    await insert_invoice(
      session,
      b,
      InvoiceSeed(id=str(uuid4()), customer_id=customer, number="R1", status="sent", total=1250, invoice_date="2026-01-10", journal_entry_id=imported),
    )
    # Unlinked: complete from here.
    await insert_invoice(session, b, InvoiceSeed(id=str(uuid4()), customer_id=customer, number="2", status="sent", total=500, invoice_date="2026-02-01"))
    async with as_user(session, b.s.user_id, b.s.company_id):
      assert await fetch_invoice_register_coverage(session, b.s.company_id, today=TODAY) == {"covers_from": "2026-02-01", "has_pre_register_invoices": True}
      assert await has_pre_register_ar_in_period(session, b.s.company_id, b.s.fiscal_period_id) is True
      assert await has_pre_register_ar_in_period(session, b.s.company_id, uuid4()) is False

  @COVERAGE
  async def test_reads_a_register_of_registrations_only_as_complete_from_today(self, session: AsyncSession) -> None:
    b = Books(await seed_company(session))
    customer = await insert_customer(session, b, "Kund AB")
    imported = await posted(session, b, "2026-01-10")
    await insert_invoice(session, b, InvoiceSeed(id=str(uuid4()), customer_id=customer, number="R1", status="sent", total=1000, journal_entry_id=imported))
    async with as_user(session, b.s.user_id, b.s.company_id):
      coverage = await fetch_invoice_register_coverage(session, b.s.company_id, today=TODAY)
    assert coverage["covers_from"] == TODAY
    # The only verifikat debits no receivable: nothing before the register.
    assert coverage["has_pre_register_invoices"] is False


class TestPaidInvoiceDaysAndKpiSupplierInvoices:
  @PAID_DAYS
  async def test_counts_payment_days_as_a_javascript_date_reads_paid_at_in_the_range_only(self, session: AsyncSession) -> None:
    b = Books(await seed_company(session))
    customer = await insert_customer(session, b, "Kund AB")

    async def paid(number: str, invoice_date: str, paid_at: str) -> None:
      await insert_invoice(
        session,
        b,
        InvoiceSeed(id=str(uuid4()), customer_id=customer, number=number, status="paid", total=100, paid=100, invoice_date=invoice_date, paid_at=paid_at),
      )

    await paid("1", "2026-03-01", "2026-03-31T23:59:59.9995Z")  # 30 days: the sub-millisecond part is dropped
    await paid("2", "2026-03-01", "2026-03-02T00:00:00Z")  # 1 day
    await paid("3", "2026-03-10", "2026-03-05T12:00:00Z")  # paid before the invoice date: 0
    await paid("4", "2025-12-01", "2026-01-01T00:00:00Z")  # first instant of the range
    await paid("5", "2026-12-01", "2027-01-01T00:00:00Z")  # first instant after it: outside
    async with as_user(session, b.s.user_id, b.s.company_id):
      days = await fetch_payment_days_in_range(session, b.s.company_id, "2026-01-01", "2026-12-31")
    assert days == {"invoiceCount": 4, "totalDays": 30 + 1 + 0 + 31}

  @KPI_SUPPLIERS
  async def test_returns_the_periods_supplier_invoices_in_id_order_credited_ones_left_out(self, session: AsyncSession) -> None:
    b = Books(await seed_company(session))
    id_ = id_factory()
    supplier = await insert_supplier(session, b)
    for n, status, invoice_date, total in (
      (1, "approved", "2026-01-01", 100),
      (2, "credited", "2026-02-01", 200),
      (3, "paid", "2026-12-31", 300),
      (4, "approved", "2027-01-01", 400),
    ):
      await session.execute(
        text("""
          INSERT INTO supplier_invoices
            (id, user_id, company_id, supplier_id, arrival_number, invoice_date, due_date, status, subtotal, vat_amount, total, remaining_amount)
          VALUES (:id, :u, :c, :supplier, :n, CAST(CAST(:d AS text) AS date), CAST(CAST(:d AS text) AS date), :status, :total, 0, :total, :total)
        """),
        {"id": id_(n), "u": b.s.user_id, "c": b.s.company_id, "supplier": supplier, "n": n, "d": invoice_date, "status": status, "total": total},
      )
    async with as_user(session, b.s.user_id, b.s.company_id):
      top = await fetch_top_supplier_invoices(session, b.s.company_id, "2026-01-01", "2026-12-31")
    assert top["error"] is None
    assert [row["total"] for row in top["data"]] == [100, 300]
    assert aggregate_top_suppliers(top["data"]) == {
      "suppliers": [{"supplier_id": supplier, "supplier_name": "Leverantör AB", "total": 400}],
      "unconvertedFxCount": 0,
    }
