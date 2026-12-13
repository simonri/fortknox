"""lib/bookkeeping/__tests__/payment-sync.test.ts: reverting the paid state behind a reversed or deleted payment
verifikat (subject ported early by bookkeeping.api.01).

The TS queued Supabase results and asserted on the recorded calls. Here every case runs against real rows: an invoice
or supplier invoice, its payment rows, bank rows and a posted payment entry. The queued shapes become those rows, the
call assertions become assertions on the rows afterwards, and the statements the sync ran are recorded off the
session (`Recorder`) where the TS asserted which tables were touched. A queued `{error}` becomes a DBAPIError raised for
the statement it stood for (`Recorder.fail`).

invoicing's invoiceCustomerOutstanding is faked with its TS body while it is a PortStub.
"""

import re
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.payment_sync import (
  PaymentEntryLinks,
  is_customer_payment_source_type,
  is_payment_source_type,
  load_payment_entry_links,
  sync_invoice_status_from_payment_entry,
)
from api.invoices import service as invoicing
from api.tests.bookkeeping.engine_fakes import insert_accounts, invoice_customer_outstanding
from api.tests.bookkeeping.journal_fixtures import entry as posted_entry
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from api.tests.port_manifest import behind_pin
from api.tests.tenancy.conftest import fake_while_stubbed
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

PAYMENT_SYNC_HEAD = "src/lib/bookkeeping/payment-sync.ts"
CREDIT_NOTE_REFUND = behind_pin("files", PAYMENT_SYNC_HEAD, "a kreditfaktura refund's storno moves the credit note's paid_amount back, status untouched")
COLLECTED_ROWS = behind_pin("files", PAYMENT_SYNC_HEAD, "leaveCollectedPaymentRows and the source column on invoice_payments")
ATTEST_MARK = behind_pin("files", PAYMENT_SYNC_HEAD, "approved_at is the attest mark: a never attested invoice returns to registered (crm#2165)")
REQUIRE_PAYMENT_ROW = behind_pin("files", PAYMENT_SYNC_HEAD, "requirePaymentRow: the storno of a correction of a payment verifikat")


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_while_stubbed(
    monkeypatch, invoicing, "invoice_customer_outstanding", invoice_customer_outstanding, {"total": 0, "deduction_total": 0, "deduction_reclaimed_total": 0}, 0
  )


# ── isPaymentSourceType / isCustomerPaymentSourceType ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("source_type", ["invoice_paid", "invoice_cash_payment", "supplier_invoice_paid", "supplier_invoice_cash_payment"])
def test_recognises_payment_source_types(source_type: str) -> None:
  assert is_payment_source_type(source_type) is True


@pytest.mark.parametrize("source_type", ["manual", "invoice_created", "supplier_invoice_registered", "", None])
def test_rejects_non_payment_source_types(source_type: str | None) -> None:
  assert is_payment_source_type(source_type) is False


@pytest.mark.parametrize("source_type", ["invoice_paid", "invoice_cash_payment"])
def test_recognises_customer_payment_source_types(source_type: str) -> None:
  assert is_customer_payment_source_type(source_type) is True


@pytest.mark.parametrize("source_type", ["supplier_invoice_paid", "supplier_invoice_cash_payment", "expense_claim", "manual", "invoice_created", "", None])
def test_rejects_non_customer_payment_source_types(source_type: str | None) -> None:
  assert is_customer_payment_source_type(source_type) is False


# ── fixtures ──────────────────────────────────────────────────────────────────────────────────────────────────


class Recorder:
  """Records every statement the session runs; `fail(pattern)` raises a DBAPIError for statements matching it."""

  def __init__(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    self.statements: list[str] = []
    self.params: list[Any] = []
    self._failures: list[tuple[re.Pattern[str], str]] = []
    original = session.execute

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      sql = " ".join(str(statement).split())
      self.statements.append(sql)
      self.params.append(args[0] if args else kwargs.get("params"))
      for pattern, code in self._failures:
        if pattern.search(sql):
          raise DBAPIError(sql, {}, Exception(f"{code}: injected"))
      return await original(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)

  def reset(self) -> None:
    self.statements.clear()
    self.params.clear()

  def fail(self, pattern: str, code: str = "57014") -> None:
    self._failures.append((re.compile(pattern), code))

  def touched(self) -> list[tuple[str, str]]:
    """(verb, table) of each statement, the TS's recorded `from(table)` calls with their method."""
    out: list[tuple[str, str]] = []
    for sql in self.statements:
      match = re.match(r"(SELECT .*? FROM|UPDATE|DELETE FROM) (\w+)", sql)
      if match:
        out.append((match.group(1).split()[0], match.group(2)))
    return out


@pytest.fixture
def recorder(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Recorder:
  return Recorder(session, monkeypatch)


async def books(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1510", "1930", "2440", "3001")
  return s


_numbers: dict[UUID, int] = {}


async def payment_entry(session: AsyncSession, s: Seeded, source_type: str, source_id: UUID) -> UUID:
  _numbers[s.company_id] = _numbers.get(s.company_id, 0) + 1
  return await posted_entry(session, s, number=_numbers[s.company_id], source_type=source_type, source_id=source_id)


async def customer_invoice(session: AsyncSession, s: Seeded, *, total: Any, paid_amount: Any, **cols: Any) -> UUID:
  customer = await scalar(session, "INSERT INTO customers (user_id, company_id, name) VALUES (:u, :c, 'Kund AB') RETURNING id", u=s.user_id, c=s.company_id)
  values: dict[str, Any] = {
    "status": "paid",
    "due_date": date(2099, 12, 31),
    "deduction_total": 0,
    "deduction_reclaimed_total": 0,
    "remaining_amount": 0,
    **cols,
  }
  return await scalar(
    session,
    """
      INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, subtotal, vat_amount, total,
                            vat_treatment, currency, deduction_total, deduction_reclaimed_total, paid_amount, remaining_amount, paid_at)
      VALUES (:u, :c, :cu, :n, :d, :due_date, :status, :total, 0, :total, 'standard_25', 'SEK', :deduction_total, :deduction_reclaimed_total,
              :paid, :remaining_amount, now())
      RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
    cu=customer,
    n=f"F-{uuid4().hex[:8]}",
    d=date(2026, 6, 1),
    total=total,
    paid=paid_amount,
    **values,
  )


async def supplier_invoice(session: AsyncSession, s: Seeded, *, total: Any, paid_amount: Any, **cols: Any) -> UUID:
  supplier = await scalar(session, "INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Lev AB') RETURNING id", u=s.user_id, c=s.company_id)
  arrival = await scalar(session, "SELECT count(*) + 1 FROM supplier_invoices WHERE company_id = :c", c=s.company_id)
  values: dict[str, Any] = {"status": "paid", "due_date": date(2099, 12, 31), "remaining_amount": 0, **cols}
  return await scalar(
    session,
    """
      INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status, total,
                                     vat_amount, currency, paid_amount, remaining_amount, paid_at)
      VALUES (:u, :c, :sup, :a, :n, :d, :due_date, :status, :total, 0, 'SEK', :paid, :remaining_amount, now())
      RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
    sup=supplier,
    a=arrival,
    n=f"L-{arrival}",
    d=date(2026, 6, 1),
    total=total,
    paid=paid_amount,
    **values,
  )


async def payment_row(
  session: AsyncSession, s: Seeded, table: str, invoice_id: UUID, amount: Any, entry_id: UUID | None, tx: UUID | None = None, *, source: str | None = None
) -> UUID:
  column = "supplier_invoice_id" if table == "supplier_invoice_payments" else "invoice_id"
  source_column, source_value = (", source", ", :source") if source is not None else ("", "")
  return await scalar(
    session,
    f"""
      INSERT INTO {table} (user_id, company_id, {column}, payment_date, amount, journal_entry_id, transaction_id{source_column})
      VALUES (:u, :c, :i, :d, :a, :je, :tx{source_value}) RETURNING id
    """,
    source=source,
    u=s.user_id,
    c=s.company_id,
    i=invoice_id,
    d=date(2026, 6, 1),
    a=amount,
    je=entry_id,
    tx=tx,
  )


async def bank_row(session: AsyncSession, s: Seeded, *, entry_id: UUID | None = None, **links: UUID) -> UUID:
  """A categorised bank row, linked at insert (the bank-anchor guard refuses re-pointing a booked row afterwards)."""
  tx = uuid4()
  cols = "".join(f", {k}" for k in links)
  vals = "".join(f", :{k}" for k in links)
  await session.execute(
    text(f"""
      INSERT INTO transactions (id, company_id, user_id, currency, amount, date, description, journal_entry_id, is_ignored, is_business, category{cols})
      VALUES (:id, :c, :u, 'SEK', 100, :d, 'Betalning', :je, false, true, 'income_services'{vals})
    """),
    {"id": tx, "c": s.company_id, "u": s.user_id, "d": date(2026, 6, 1), "je": entry_id, **links},
  )
  return tx


async def attest(session: AsyncSession, supplier_invoice_id: UUID) -> None:
  """approved_at, the attest mark (resolveUnsettledStatus): an attested invoice goes back to 'approved'."""
  await session.execute(text("UPDATE supplier_invoices SET approved_at = '2026-09-01T10:00:00Z' WHERE id = :id"), {"id": supplier_invoice_id})


async def row(session: AsyncSession, table: str, row_id: UUID, columns: str) -> dict[str, Any]:
  return dict((await session.execute(text(f"SELECT {columns} FROM {table} WHERE id = :id"), {"id": row_id})).mappings().one())


async def exists(session: AsyncSession, table: str, row_id: UUID) -> bool:
  return bool(await scalar(session, f"SELECT count(*) FROM {table} WHERE id = :id", id=row_id))


def entry_ref(entry_id: UUID, source_type: str, source_id: UUID | None) -> dict[str, Any]:
  return {"id": str(entry_id), "source_type": source_type, "source_id": str(source_id) if source_id else None}


def links(rows: list[tuple[UUID, Any, UUID | None]], transaction_ids: list[UUID] | None = None) -> PaymentEntryLinks:
  return PaymentEntryLinks(
    payment_rows=[{"id": str(i), "amount": Decimal(str(a)), "transaction_id": str(t) if t else None} for i, a, t in rows],
    transaction_ids=[str(t) for t in transaction_ids or []],
  )


INVOICE_COLS = "status, paid_at, paid_amount, remaining_amount"
SUPPLIER_COLS = "status, paid_at, paid_amount, remaining_amount, payment_journal_entry_id"
TX_COLS = "journal_entry_id, invoice_id, supplier_invoice_id, is_business, category"


# ── syncInvoiceStatusFromPaymentEntry ─────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_is_a_no_op_when_source_type_is_not_a_payment(session: AsyncSession, recorder: Recorder) -> None:
  await sync_invoice_status_from_payment_entry(session, "co-1", entry_ref(uuid4(), "manual", uuid4()))
  assert recorder.statements == []


@pytest.mark.asyncio
async def test_is_a_no_op_when_source_id_is_missing(session: AsyncSession, recorder: Recorder) -> None:
  await sync_invoice_status_from_payment_entry(session, "co-1", entry_ref(uuid4(), "supplier_invoice_paid", None))
  assert recorder.statements == []


@pytest.mark.asyncio
async def test_reverts_a_fully_paid_supplier_invoice_back_to_approved(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  si = await supplier_invoice(session, s, total=1000, paid_amount=1000)
  await attest(session, si)
  je = await payment_entry(session, s, "supplier_invoice_paid", si)
  sip = await payment_row(session, s, "supplier_invoice_payments", si, 1000, je)
  tx = await bank_row(session, s, entry_id=je, supplier_invoice_id=si)
  recorder.reset()

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "supplier_invoice_paid", si))

  assert [t for _, t in recorder.touched()] == [
    "supplier_invoice_payments",  # load payment rows
    "transactions",  # load bank rows on the entry
    "supplier_invoices",  # select
    "supplier_invoices",  # update status/paid/remaining
    "supplier_invoice_payments",  # delete payment row by id
    "transactions",  # release linked bank line by id
  ]
  assert (await row(session, "supplier_invoices", si, "status"))["status"] == "approved"
  assert not await exists(session, "supplier_invoice_payments", sip)
  assert (await row(session, "transactions", tx, "journal_entry_id"))["journal_entry_id"] is None


@pytest.mark.asyncio
async def test_reverts_a_partially_paid_supplier_invoice_to_partially_paid(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  # Started with 1000 paid (multiple payments), reversing 500.
  si = await supplier_invoice(session, s, total=1500, paid_amount=1000, status="partially_paid", remaining_amount=500)
  je = await payment_entry(session, s, "supplier_invoice_paid", si)
  await payment_row(session, s, "supplier_invoice_payments", si, 500, je)
  recorder.reset()

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "supplier_invoice_paid", si))

  # Load payment rows, load bank rows, select invoice, update invoice, delete payment row. No bank row, no release.
  assert len(recorder.touched()) == 5
  assert (await row(session, "supplier_invoices", si, "status"))["status"] == "partially_paid"


@pytest.mark.asyncio
async def test_routes_customer_invoice_entries_through_the_invoices_table(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  inv = await customer_invoice(session, s, total=1000, paid_amount=1000)
  je = await payment_entry(session, s, "invoice_paid", inv)
  tx = await bank_row(session, s, invoice_id=inv)
  await payment_row(session, s, "invoice_payments", inv, 1000, je, tx)
  recorder.reset()

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "invoice_paid", inv))

  assert [t for _, t in recorder.touched()] == ["invoice_payments", "transactions", "invoices", "invoices", "invoice_payments", "transactions"]


@pytest.mark.asyncio
async def test_handles_invoice_cash_payment_the_same_way_as_invoice_paid(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  inv = await customer_invoice(session, s, total=500, paid_amount=500)
  je = await payment_entry(session, s, "invoice_cash_payment", inv)
  await payment_row(session, s, "invoice_payments", inv, 500, je)
  recorder.reset()

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "invoice_cash_payment", inv))

  tables = [t for _, t in recorder.touched()]
  assert tables[0] == "invoice_payments"
  assert tables[2] == "invoices"


@pytest.mark.asyncio
async def test_handles_supplier_invoice_cash_payment_the_same_way(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  si = await supplier_invoice(session, s, total=1000, paid_amount=1000)
  je = await payment_entry(session, s, "supplier_invoice_cash_payment", si)
  await payment_row(session, s, "supplier_invoice_payments", si, 1000, je)
  recorder.reset()

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "supplier_invoice_cash_payment", si))

  tables = [t for _, t in recorder.touched()]
  assert tables[0] == "supplier_invoice_payments"
  assert tables[2] == "supplier_invoices"


@pytest.mark.asyncio
async def test_does_not_error_when_no_payment_row_exists_for_the_supplier_entry(session: AsyncSession) -> None:
  s = await books(session)
  si = await supplier_invoice(session, s, total=1000, paid_amount=1000)
  je = await payment_entry(session, s, "supplier_invoice_paid", si)
  assert await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "supplier_invoice_paid", si)) is None


@pytest.mark.asyncio
async def test_customer_cash_payment_reversal_resets_paid_remaining_and_status(session: AsyncSession) -> None:
  # Regression for the stuck-invoice deadlock (F-2026080): the cash path has no invoice_payments row, so the full
  # paid_amount is reverted.
  s = await books(session)
  inv = await customer_invoice(session, s, total=Decimal("5212.5"), paid_amount=Decimal("5212.5"))
  je = await payment_entry(session, s, "invoice_cash_payment", inv)

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "invoice_cash_payment", inv))

  assert await row(session, "invoices", inv, INVOICE_COLS) == {"status": "sent", "paid_at": None, "paid_amount": 0, "remaining_amount": Decimal("5212.5")}


@pytest.mark.asyncio
async def test_customer_cash_payment_reversal_keeps_remaining_net_of_the_rot_rut_deduction(session: AsyncSession) -> None:
  s = await books(session)
  inv = await customer_invoice(session, s, total=124000, paid_amount=86800, deduction_total=37200)
  je = await payment_entry(session, s, "invoice_cash_payment", inv)

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "invoice_cash_payment", inv))

  assert await row(session, "invoices", inv, INVOICE_COLS) == {"status": "sent", "paid_at": None, "paid_amount": 0, "remaining_amount": 86800}


@pytest.mark.asyncio
async def test_customer_partial_reversal_keeps_remaining_total_minus_new_paid(session: AsyncSession) -> None:
  s = await books(session)
  inv = await customer_invoice(session, s, total=2000, paid_amount=1500, status="partially_paid", remaining_amount=500)
  je = await payment_entry(session, s, "invoice_paid", inv)
  await payment_row(session, s, "invoice_payments", inv, 500, je)

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "invoice_paid", inv))

  assert await row(session, "invoices", inv, INVOICE_COLS) == {"status": "partially_paid", "paid_at": None, "paid_amount": 1000, "remaining_amount": 1000}


async def credit_note(session: AsyncSession, s: Seeded, *, total: Any, paid_amount: Any) -> UUID:
  """A kreditfaktura (negative total, credited_invoice_id set) refunded by its paid_amount (lib/invoices/refund-credit-note.ts)."""
  original = await customer_invoice(session, s, total=-total, paid_amount=0, status="sent", remaining_amount=-total)
  cn = await customer_invoice(session, s, total=total, paid_amount=paid_amount, status="sent", due_date=date(2026, 10, 11))
  await session.execute(text("UPDATE invoices SET credited_invoice_id = :o WHERE id = :id"), {"o": original, "id": cn})
  return cn


# A kreditfaktura refund (lib/invoices/refund-credit-note.ts): its storno moves the credit note's negative paid_amount
# back by the refund's row and leaves the status alone (credit notes never take the payment states).
@CREDIT_NOTE_REFUND
@pytest.mark.asyncio
async def test_restores_a_credit_note_refund_without_touching_its_status(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  cn = await credit_note(session, s, total=-10500, paid_amount=-10500)
  je = await payment_entry(session, s, "invoice_paid", cn)
  ip = await payment_row(session, s, "invoice_payments", cn, -10500, je)
  recorder.reset()

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "invoice_paid", cn))

  assert await row(session, "invoices", cn, "status, paid_amount, paid_at") == {"status": "sent", "paid_amount": 0, "paid_at": None}
  # The update is held to the open states, as the TS's .in('status', ['sent', 'overdue']).
  update = next(sql for sql in recorder.statements if sql.startswith("UPDATE invoices"))
  assert re.search(r"status IN|status = ANY", update)
  assert not await exists(session, "invoice_payments", ip)


@CREDIT_NOTE_REFUND
@pytest.mark.asyncio
async def test_restores_only_the_reversed_part_of_a_credit_note_refund(session: AsyncSession) -> None:
  s = await books(session)
  cn = await credit_note(session, s, total=-2000, paid_amount=-1500)
  je = await payment_entry(session, s, "invoice_paid", cn)
  await payment_row(session, s, "invoice_payments", cn, -500, je)

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "invoice_paid", cn))

  assert await row(session, "invoices", cn, "paid_amount, paid_at") == {"paid_amount": -1000, "paid_at": None}


# The collections rebook removes the payment the provider collected itself, inside the window
# block_delete_collected_payment opens for it: the sync reopens the invoice and leaves that row (deleting it would only
# be refused).
@COLLECTED_ROWS
@pytest.mark.asyncio
async def test_reopens_the_invoice_but_leaves_a_collected_payment_row_when_the_collections_rebook_asks(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  inv = await customer_invoice(session, s, total=1000, paid_amount=1000)
  je = await payment_entry(session, s, "invoice_paid", inv)
  ip = await payment_row(session, s, "invoice_payments", inv, 1000, je, source="collections")
  recorder.reset()

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "invoice_paid", inv), None, {"leaveCollectedPaymentRows": True})

  restored = await row(session, "invoices", inv, INVOICE_COLS)
  assert (restored["status"], restored["paid_amount"], restored["remaining_amount"]) == ("sent", 0, 1000)
  assert not any(sql.startswith("DELETE FROM invoice_payments") for sql in recorder.statements)
  assert await exists(session, "invoice_payments", ip)


@pytest.mark.asyncio
async def test_deletes_a_collected_payment_row_without_the_rebook_option_the_guard_then_refuses_it(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  inv = await customer_invoice(session, s, total=1000, paid_amount=1000)
  je = await payment_entry(session, s, "invoice_paid", inv)
  ip = await payment_row(session, s, "invoice_payments", inv, 1000, je, source="collections")
  recorder.reset()

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "invoice_paid", inv))

  # The sync asks for the delete; on real rows block_delete_collected_payment refuses it, and the sync logs and goes on.
  assert any(sql.startswith("DELETE FROM invoice_payments") for sql in recorder.statements)
  assert await exists(session, "invoice_payments", ip)
  assert (await row(session, "invoices", inv, INVOICE_COLS))["status"] == "sent"


# crm#2165: approved_at is the attest mark (resolveUnsettledStatus). An undone payment puts an invoice nobody attested
# back in front of attest; it never comes back 'approved'.
@ATTEST_MARK
@pytest.mark.asyncio
async def test_a_supplier_payment_storno_returns_a_never_attested_invoice_to_registered(session: AsyncSession) -> None:
  s = await books(session)
  si = await supplier_invoice(session, s, total=1000, paid_amount=1000)
  je = await payment_entry(session, s, "supplier_invoice_paid", si)
  await payment_row(session, s, "supplier_invoice_payments", si, 1000, je)

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "supplier_invoice_paid", si))

  restored = await row(session, "supplier_invoices", si, SUPPLIER_COLS)
  assert (restored["status"], restored["paid_amount"], restored["remaining_amount"]) == ("registered", 0, 1000)


@pytest.mark.asyncio
async def test_releases_the_linked_bank_transactions(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  inv = await customer_invoice(session, s, total=Decimal("5212.5"), paid_amount=Decimal("5212.5"))
  je = await payment_entry(session, s, "invoice_paid", inv)
  tx8 = await bank_row(session, s, entry_id=je, invoice_id=inv)
  tx9 = await bank_row(session, s, entry_id=je, invoice_id=inv)
  await payment_row(session, s, "invoice_payments", inv, Decimal("5212.5"), je, tx9)
  recorder.reset()

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "invoice_paid", inv))

  # One update by id, deduplicated (tx-9 is both on the entry and on the payment row).
  updates = [i for i, sql in enumerate(recorder.statements) if sql.startswith("UPDATE transactions")]
  assert len(updates) == 1
  assert recorder.params[updates[0]]["ids"] == [str(tx8), str(tx9)]
  for tx in (tx8, tx9):
    released = await row(session, "transactions", tx, TX_COLS)
    assert released == {"journal_entry_id": None, "invoice_id": None, "supplier_invoice_id": None, "is_business": None, "category": None}


@pytest.mark.asyncio
async def test_supplier_reversal_deletes_the_payment_row_and_releases_the_bank_line(session: AsyncSession) -> None:
  s = await books(session)
  # An attested invoice: it goes back to 'approved'.
  si = await supplier_invoice(session, s, total=1000, paid_amount=1000)
  await attest(session, si)
  je = await payment_entry(session, s, "supplier_invoice_paid", si)
  tx7 = await bank_row(session, s, supplier_invoice_id=si)
  sip = await payment_row(session, s, "supplier_invoice_payments", si, 1000, je, tx7)

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "supplier_invoice_paid", si))

  restored = await row(session, "supplier_invoices", si, SUPPLIER_COLS)
  assert (restored["status"], restored["paid_amount"], restored["remaining_amount"]) == ("approved", 0, 1000)
  assert not await exists(session, "supplier_invoice_payments", sip)
  assert await row(session, "transactions", tx7, TX_COLS) == {
    "journal_entry_id": None,
    "invoice_id": None,
    "supplier_invoice_id": None,
    "is_business": None,
    "category": None,
  }


@ATTEST_MARK
@pytest.mark.asyncio
async def test_supplier_cash_payment_reversal_restores_status_without_a_payment_row(session: AsyncSession) -> None:
  s = await books(session)
  si = await supplier_invoice(session, s, total=1000, paid_amount=1000)
  je = await payment_entry(session, s, "supplier_invoice_cash_payment", si)
  await session.execute(text("UPDATE supplier_invoices SET payment_journal_entry_id = :je WHERE id = :id"), {"je": je, "id": si})

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "supplier_invoice_cash_payment", si))

  # Kontantmetoden has no attest step, so the invoice was never attested.
  assert await row(session, "supplier_invoices", si, SUPPLIER_COLS) == {
    "status": "registered",
    "paid_at": None,
    "paid_amount": 0,
    "remaining_amount": 1000,
    "payment_journal_entry_id": None,
  }


@ATTEST_MARK
@pytest.mark.asyncio
async def test_selects_supplier_invoices_total_never_the_non_existent_total_amount(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  si = await supplier_invoice(session, s, total=1000, paid_amount=1000)
  je = await payment_entry(session, s, "supplier_invoice_paid", si)
  await payment_row(session, s, "supplier_invoice_payments", si, 1000, je)
  recorder.reset()

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "supplier_invoice_paid", si))

  projection = next(sql for sql in recorder.statements if sql.startswith("SELECT") and "FROM supplier_invoices" in sql)
  assert projection.startswith("SELECT paid_amount, total, due_date, approved_at FROM supplier_invoices")
  assert "total_amount" not in projection


@pytest.mark.asyncio
async def test_recomputes_remaining_amount_from_total_on_a_partial_supplier_reversal(session: AsyncSession) -> None:
  s = await books(session)
  si = await supplier_invoice(session, s, total=2000, paid_amount=1500, status="partially_paid", remaining_amount=500)
  je = await payment_entry(session, s, "supplier_invoice_paid", si)
  await payment_row(session, s, "supplier_invoice_payments", si, 500, je)

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "supplier_invoice_paid", si))

  restored = await row(session, "supplier_invoices", si, SUPPLIER_COLS)
  assert (restored["status"], restored["paid_amount"], restored["remaining_amount"]) == ("partially_paid", 1000, 1000)


@pytest.mark.asyncio
async def test_aborts_the_whole_sync_when_the_supplier_invoice_read_errors(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  si = await supplier_invoice(session, s, total=1000, paid_amount=1000)
  je = await payment_entry(session, s, "supplier_invoice_paid", si)
  tx1 = await bank_row(session, s, entry_id=je, supplier_invoice_id=si)
  sip = await payment_row(session, s, "supplier_invoice_payments", si, 1000, je, tx1)
  recorder.reset()
  recorder.fail(r"^SELECT paid_amount, total, due_date FROM supplier_invoices", "42703")

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "supplier_invoice_paid", si))

  assert [t for _, t in recorder.touched()] == ["supplier_invoice_payments", "transactions", "supplier_invoices"]
  assert (await row(session, "supplier_invoices", si, "status"))["status"] == "paid"
  assert await exists(session, "supplier_invoice_payments", sip)
  assert (await row(session, "transactions", tx1, "journal_entry_id"))["journal_entry_id"] == je


@pytest.mark.asyncio
async def test_still_cleans_up_when_the_supplier_invoice_row_no_longer_exists(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  si = await supplier_invoice(session, s, total=1000, paid_amount=1000)
  je = await payment_entry(session, s, "supplier_invoice_paid", si)
  tx3 = await bank_row(session, s, supplier_invoice_id=si)
  sip = await payment_row(session, s, "supplier_invoice_payments", si, 1000, je, tx3)
  recorder.reset()

  # The source id names no supplier invoice of this company: the select finds no row (PGRST116), not a failure.
  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "supplier_invoice_paid", uuid4()), links([(sip, 1000, tx3)]))

  assert not any(verb == "UPDATE" and t == "supplier_invoices" for verb, t in recorder.touched())
  assert not await exists(session, "supplier_invoice_payments", sip)
  assert (await row(session, "transactions", tx3, "journal_entry_id"))["journal_entry_id"] is None


# ── with links loaded before the entry was deleted ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reverts_only_this_payment_deletes_its_row_by_id_and_never_queries_by_entry_id(session: AsyncSession, recorder: Recorder) -> None:
  # Two partial payments (1 500 + 2 250); the second voucher is deleted.
  s = await books(session)
  si = await supplier_invoice(session, s, total=3750, paid_amount=3750)
  je1 = await payment_entry(session, s, "supplier_invoice_paid", si)
  je2 = await payment_entry(session, s, "supplier_invoice_paid", si)
  sip1 = await payment_row(session, s, "supplier_invoice_payments", si, 1500, je1)
  tx2 = await bank_row(session, s, supplier_invoice_id=si)
  sip2 = await payment_row(session, s, "supplier_invoice_payments", si, 2250, je2, tx2)
  recorder.reset()

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je2, "supplier_invoice_paid", si), links([(sip2, 2250, tx2)]))

  restored = await row(session, "supplier_invoices", si, SUPPLIER_COLS)
  assert (restored["status"], restored["paid_amount"], restored["remaining_amount"]) == ("partially_paid", 1500, 2250)
  assert not await exists(session, "supplier_invoice_payments", sip2)
  assert await exists(session, "supplier_invoice_payments", sip1)
  assert (await row(session, "transactions", tx2, "supplier_invoice_id"))["supplier_invoice_id"] is None
  assert not any("journal_entry_id = CAST(:je" in sql for sql in recorder.statements)


# ── loadPaymentEntryLinks ─────────────────────────────────────────────────────────────────────────────────────


# The storno of a correction of a payment verifikat (lib/composition/reversal-hooks.ts) reads the payment rows by the
# correction's id. Rows that stayed on the reversed original mean the payment did not follow, and the fallback for a
# voucher without a row would revert the whole paid amount.
@REQUIRE_PAYMENT_ROW
@pytest.mark.asyncio
async def test_require_payment_row_changes_nothing_when_no_payment_row_of_the_invoice_names_the_entry(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  inv = await customer_invoice(session, s, total=1000, paid_amount=1000)
  original = await payment_entry(session, s, "invoice_paid", inv)
  ip = await payment_row(session, s, "invoice_payments", inv, 1000, original)  # stayed on the reversed original
  correction = await payment_entry(session, s, "invoice_paid", inv)
  recorder.reset()

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(correction, "invoice_paid", inv), None, {"requirePaymentRow": True})

  assert [t for _, t in recorder.touched()] == ["invoice_payments", "transactions"]
  assert (await row(session, "invoices", inv, INVOICE_COLS))["status"] == "paid"
  assert await exists(session, "invoice_payments", ip)


@REQUIRE_PAYMENT_ROW
@pytest.mark.asyncio
async def test_require_payment_row_reverts_the_invoice_by_the_rows_that_name_the_entry(session: AsyncSession) -> None:
  s = await books(session)
  inv = await customer_invoice(session, s, total=1000, paid_amount=1000)
  correction = await payment_entry(session, s, "invoice_paid", inv)
  ip = await payment_row(session, s, "invoice_payments", inv, 400, correction)  # the row that followed the correction

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(correction, "invoice_paid", inv), None, {"requirePaymentRow": True})

  restored = await row(session, "invoices", inv, INVOICE_COLS)
  assert (restored["status"], restored["paid_amount"], restored["remaining_amount"]) == ("partially_paid", 600, 400)
  assert not await exists(session, "invoice_payments", ip)


@pytest.mark.asyncio
async def test_load_returns_none_without_querying_for_a_non_payment_entry(session: AsyncSession, recorder: Recorder) -> None:
  assert await load_payment_entry_links(session, "co-1", entry_ref(uuid4(), "manual", None)) is None
  assert recorder.statements == []


@COLLECTED_ROWS
@pytest.mark.asyncio
async def test_load_reads_this_invoices_payment_rows_and_the_bank_rows_pointing_at_the_entry(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  inv = await customer_invoice(session, s, total=100, paid_amount=100)
  je = await payment_entry(session, s, "invoice_paid", inv)
  tx1 = await bank_row(session, s, entry_id=je)
  tx2 = await bank_row(session, s, entry_id=je)
  ip = await payment_row(session, s, "invoice_payments", inv, 100, je, tx1)
  # Another invoice's row on the same entry, and another company's: neither is this invoice's.
  other_inv = await customer_invoice(session, s, total=50, paid_amount=50)
  await payment_row(session, s, "invoice_payments", other_inv, 50, je)
  recorder.reset()

  result = await load_payment_entry_links(session, s.company_id, entry_ref(je, "invoice_paid", inv))

  assert result is not None
  assert [{k: r[k] for k in ("id", "amount", "transaction_id")} for r in result.payment_rows] == [{"id": str(ip), "amount": 100, "transaction_id": str(tx1)}]
  assert sorted(result.transaction_ids) == sorted([str(tx1), str(tx2)])
  assert [t for _, t in recorder.touched()] == ["invoice_payments", "transactions"]
  assert "journal_entry_id = CAST(:je AS uuid) AND invoice_id = CAST(:src AS uuid) AND company_id = :c" in recorder.statements[0]
  # The projection is id, amount, transaction_id, source.
  assert re.search(r"\bsource\b", recorder.statements[0].split(" FROM invoice_payments")[0])


@pytest.mark.asyncio
async def test_load_reads_no_source_column_from_supplier_invoice_payments_which_has_none(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  si = await supplier_invoice(session, s, total=100, paid_amount=100)
  je = await payment_entry(session, s, "supplier_invoice_paid", si)
  sip = await payment_row(session, s, "supplier_invoice_payments", si, 100, je)
  recorder.reset()

  result = await load_payment_entry_links(session, s.company_id, entry_ref(je, "supplier_invoice_paid", si))

  assert result is not None
  assert result.payment_rows == [{"id": str(sip), "amount": 100, "transaction_id": None}]
  assert recorder.touched()[0] == ("SELECT", "supplier_invoice_payments")
  # The projection is id, amount, transaction_id: no source.
  projection = recorder.statements[0].split(" FROM supplier_invoice_payments")[0]
  assert re.search(r"\bamount\b", projection) and not re.search(r"\bsource\b", projection)


# ── reclaimed ROT/RUT share (rot_rut_reclaim) ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_keeps_the_refused_share_in_the_remaining_after_a_payment_storno(session: AsyncSession) -> None:
  # 25 000 invoice, 7 500 deduction, Skatteverket refused 2 500; the customer paid 17 500 + 2 500 (#2397 R1).
  s = await books(session)
  inv = await customer_invoice(session, s, total=25000, paid_amount=20000, deduction_total=7500, deduction_reclaimed_total=2500)
  je = await payment_entry(session, s, "invoice_paid", inv)
  await payment_row(session, s, "invoice_payments", inv, 2500, je)

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "invoice_paid", inv))

  assert await row(session, "invoices", inv, INVOICE_COLS) == {"status": "partially_paid", "paid_at": None, "paid_amount": 17500, "remaining_amount": 2500}


# ── failures leave everything untouched ───────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_load_raises_when_the_payment_rows_cannot_be_read(session: AsyncSession, recorder: Recorder) -> None:
  recorder.fail(r"FROM supplier_invoice_payments")
  with pytest.raises(DBAPIError, match="57014"):
    await load_payment_entry_links(session, uuid4(), entry_ref(uuid4(), "supplier_invoice_paid", uuid4()))


@pytest.mark.asyncio
async def test_load_raises_when_the_bank_rows_cannot_be_read(session: AsyncSession, recorder: Recorder) -> None:
  recorder.fail(r"FROM transactions")
  with pytest.raises(DBAPIError, match="57014"):
    await load_payment_entry_links(session, uuid4(), entry_ref(uuid4(), "supplier_invoice_paid", uuid4()))


@pytest.mark.asyncio
async def test_aborts_the_sync_when_its_own_link_load_fails(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  si = await supplier_invoice(session, s, total=1000, paid_amount=1000)
  je = await payment_entry(session, s, "supplier_invoice_paid", si)
  sip = await payment_row(session, s, "supplier_invoice_payments", si, 1000, je)
  recorder.reset()
  recorder.fail(r"^SELECT id::text AS id, amount, transaction_id::text AS transaction_id FROM supplier_invoice_payments")

  assert await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "supplier_invoice_paid", si)) is None

  assert [t for _, t in recorder.touched()] == ["supplier_invoice_payments"]
  assert (await row(session, "supplier_invoices", si, "status"))["status"] == "paid"
  assert await exists(session, "supplier_invoice_payments", sip)


@pytest.mark.asyncio
async def test_does_not_delete_or_release_when_the_supplier_invoice_update_fails(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  si = await supplier_invoice(session, s, total=1000, paid_amount=1000)
  je = await payment_entry(session, s, "supplier_invoice_paid", si)
  tx1 = await bank_row(session, s, supplier_invoice_id=si)
  sip = await payment_row(session, s, "supplier_invoice_payments", si, 1000, je, tx1)
  recorder.fail(r"^UPDATE supplier_invoices", "42501")

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "supplier_invoice_paid", si), links([(sip, 1000, tx1)]))

  assert await exists(session, "supplier_invoice_payments", sip)
  assert (await row(session, "transactions", tx1, "supplier_invoice_id"))["supplier_invoice_id"] == si


@pytest.mark.asyncio
async def test_does_not_delete_or_release_when_the_customer_invoice_read_errors(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  inv = await customer_invoice(session, s, total=500, paid_amount=500)
  je = await payment_entry(session, s, "invoice_paid", inv)
  tx1 = await bank_row(session, s, invoice_id=inv)
  ip = await payment_row(session, s, "invoice_payments", inv, 500, je, tx1)
  recorder.reset()
  recorder.fail(r"FROM invoices", "42703")

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "invoice_paid", inv), links([(ip, 500, tx1)]))

  assert [t for _, t in recorder.touched()] == ["invoices"]
  assert await exists(session, "invoice_payments", ip)
  assert (await row(session, "transactions", tx1, "invoice_id"))["invoice_id"] == inv


@pytest.mark.asyncio
async def test_does_not_delete_or_release_when_the_customer_invoice_update_fails(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  inv = await customer_invoice(session, s, total=500, paid_amount=500)
  je = await payment_entry(session, s, "invoice_paid", inv)
  tx1 = await bank_row(session, s, invoice_id=inv)
  ip = await payment_row(session, s, "invoice_payments", inv, 500, je, tx1)
  recorder.fail(r"^UPDATE invoices", "42501")

  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "invoice_paid", inv), links([(ip, 500, tx1)]))

  assert await exists(session, "invoice_payments", ip)
  assert (await row(session, "transactions", tx1, "invoice_id"))["invoice_id"] == inv


@pytest.mark.asyncio
async def test_still_cleans_up_when_the_customer_invoice_no_longer_exists(session: AsyncSession, recorder: Recorder) -> None:
  s = await books(session)
  inv = await customer_invoice(session, s, total=500, paid_amount=500)
  je = await payment_entry(session, s, "invoice_paid", inv)
  tx1 = await bank_row(session, s, invoice_id=inv)
  ip = await payment_row(session, s, "invoice_payments", inv, 500, je, tx1)
  recorder.reset()

  # The invoice id names no invoice of this company: the select finds no row (PGRST116), which is not a failure.
  missing = uuid4()
  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, "invoice_paid", missing), links([(ip, 500, tx1)]))

  assert not any(verb == "UPDATE" and t == "invoices" for verb, t in recorder.touched())
  assert not await exists(session, "invoice_payments", ip)
  assert (await row(session, "transactions", tx1, "invoice_id"))["invoice_id"] is None
