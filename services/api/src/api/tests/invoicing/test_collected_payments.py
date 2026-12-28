"""Port of src/lib/collections/__tests__/collected-payments.test.ts: booking the payments the provider collected, against the
migrated database. The settlement, the recovery and the archive are the TS's injected doubles; what they write is real vouchers,
payment rows and documents."""

import itertools
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices import collected_payments
from api.invoices.collected_payments import auto_book_collected_payments, automatic_booking_user, book_collected_payment, preview_collected_payment
from api.invoices.collections_collected_payment_record import record_collected_payments
from api.invoices.collections_rows import Row, insert_row, read_row, read_rows
from api.models.platform import CollectionCase, CollectionCollectedPayment, CollectionConnection
from api.models.user import User
from api.settings import settings
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_fiscal_period, insert_posted_journal_entry, insert_user
from api.tests.invoicing.conftest import insert_customer, insert_document, insert_invoice, insert_items, upsert_settings
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

NOW = datetime(2026, 10, 6, 12, tzinfo=UTC)
NOTHING = {"booked": 0, "needsReview": 0, "skipped": 0, "failed": 0, "deferred": 0}
_numbers = itertools.count(100)


@dataclass
class World:
  session: AsyncSession
  user: UUID
  opener: UUID
  company: UUID
  seeded: Seeded
  connection: str
  invoice: str
  case: str
  settled: list[dict[str, Any]] = field(default_factory=list)
  recovered: list[dict[str, Any]] = field(default_factory=list)
  archived: list[dict[str, Any]] = field(default_factory=list)
  # What the doubles answer or raise next, instead of doing their work.
  settle_answer: Any = None
  recover_answer: Any = None
  archive_error: Exception | None = None
  on_settle: Callable[[], Any] = lambda: None

  async def set(self, table: str, row_id: Any, **values: Any) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in values)
    await self.session.execute(text(f"UPDATE {table} SET {sets} WHERE id = CAST(:row_id AS uuid)"), {**values, "row_id": str(row_id)})

  async def write_off(self) -> None:
    """The invoice as a recorded customer loss leaves it (its status changes only there)."""
    await self.session.execute(text("ALTER TABLE invoices DISABLE TRIGGER guard_invoice_written_off_status"))
    await self.set("invoices", self.invoice, status="written_off")
    await self.session.execute(text("ALTER TABLE invoices ENABLE TRIGGER guard_invoice_written_off_status"))

  async def collected(self, **overrides: Any) -> str:
    row = await insert_row(
      self.session,
      CollectionCollectedPayment,
      {
        "company_id": str(self.company),
        "case_id": self.case,
        "invoice_id": self.invoice,
        "provider_payment_ref": "pay-1",
        "paid_at": "2026-09-27",
        "total": 1100,
        "capital_paid": 1000,
        "to_agency": 100,
        "status": "pending",
        **overrides,
      },
    )
    return row["id"]

  async def row(self, payment_id: str) -> Row:
    row = await read_row(self.session, "SELECT * FROM collection_collected_payments WHERE id = CAST(:i AS uuid)", i=payment_id)
    assert row is not None
    return row

  async def voucher(self, status: str = "posted") -> str:
    lines = [Line("1689", debit_amount=1000), Line("1510", credit_amount=1000)]
    kwargs = {"entry_date": date(2026, 9, 27), "voucher_series": "C", "voucher_number": next(_numbers), "source_type": "invoice_paid"}
    if status == "cancelled":
      entry = await insert_draft_journal_entry(self.session, self.seeded, entry_date=date(2026, 9, 27), voucher_series="C")
      await self.set("journal_entries", entry, status="cancelled")
      return str(entry)
    entry = await insert_posted_journal_entry(self.session, self.seeded, lines=lines, **kwargs)
    if status == "reversed":
      kwargs |= {"voucher_number": next(_numbers), "source_type": "storno"}
      storno = await insert_posted_journal_entry(self.session, self.seeded, lines=lines, reverses_id=entry, **kwargs)
      await self.set("journal_entries", entry, status="reversed", reversed_by_id=storno)
    return str(entry)

  async def label(self, entry_id: str) -> str:
    row = await read_row(self.session, "SELECT voucher_series || voucher_number AS label FROM journal_entries WHERE id = CAST(:i AS uuid)", i=entry_id)
    assert row is not None
    return row["label"]

  async def payment_row(self, entry_id: str | None, ref: str = "pay-1", amount: int = 1000) -> str:
    row = await read_row(
      self.session,
      """
      INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, source, external_ref, journal_entry_id)
      VALUES (:u, :c, CAST(:i AS uuid), '2026-09-27', :amount, 'SEK', 'collections', :ref, CAST(:e AS uuid)) RETURNING id
      """,
      u=self.user,
      c=self.company,
      i=self.invoice,
      amount=amount,
      ref=ref,
      e=entry_id,
    )
    assert row is not None
    return row["id"]

  async def recovery(self, entry_id: str, document_id: str | None) -> str:
    write_off = str(uuid4())
    await self.session.execute(text("ALTER TABLE invoice_write_offs DISABLE TRIGGER USER"))
    await self.session.execute(
      text("""
        INSERT INTO invoice_write_offs (id, company_id, invoice_id, kind, entry_date, amount, net_amount, reason, journal_entry_id, evidence_document_id)
        VALUES (CAST(:id AS uuid), :c, CAST(:i AS uuid), 'recovered', '2026-09-27', 1000, 1000, 'x', CAST(:e AS uuid), CAST(:d AS uuid))
      """),
      {"id": write_off, "c": self.company, "i": self.invoice, "e": entry_id, "d": document_id},
    )
    await self.session.execute(text("ALTER TABLE invoice_write_offs ENABLE TRIGGER USER"))
    return write_off

  async def document(self, file_name: str = "record.pdf", *, company: UUID | None = None, voucher: str | None = None, hour: int = 11) -> str:
    document = await insert_document(self.session, company or self.company, self.user, file_name=file_name)
    await self.set("document_attachments", document, upload_source="system", created_at=datetime(2026, 10, 6, hour, tzinfo=UTC))
    if voucher:
      await self.set("document_attachments", document, journal_entry_id=UUID(voucher))
    return str(document)

  async def documents(self) -> dict[str, str | None]:
    """Document id to its voucher, for the company."""
    rows = await read_rows(self.session, "SELECT id, journal_entry_id FROM document_attachments WHERE company_id = :c", c=self.company)
    return {r["id"]: r["journal_entry_id"] for r in rows}

  # ── the injected doubles ──

  async def settle(self, _session: AsyncSession, company_id: Any, user_id: Any, **params: Any) -> dict[str, Any]:
    documents = await self.documents()
    self.settled.append({"company_id": company_id, "user_id": user_id, "documents": documents, **params})
    self.on_settle()
    if isinstance(self.settle_answer, Exception):
      raise self.settle_answer
    if self.settle_answer is not None:
      return self.settle_answer
    entry = await self.voucher()
    await self.payment_row(entry, params["external_ref"], int(params["payment_amount_in_invoice_currency"]))
    return {"ok": True, "newStatus": "paid", "newPaidAmount": 1000, "newRemaining": 0, "journalEntryId": entry}

  async def recover(self, _session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> dict[str, Any]:
    self.recovered.append({"company_id": company_id, "user_id": user_id, "params": params})
    if self.recover_answer is not None:
      return self.recover_answer
    entry = await self.voucher()
    write_off = await self.recovery(entry, params["evidenceDocumentId"])
    return {"ok": True, "writeOffId": write_off, "journalEntryId": entry, "invoiceStatus": "written_off", "amount": params["amount"]}

  async def archive(self, _session: AsyncSession, *, company_id: Any, user_id: Any, model: Any) -> str:
    self.archived.append({"company_id": company_id, "user_id": user_id, "model": model})
    if self.archive_error:
      raise self.archive_error
    return await self.document()

  def doubles(self) -> dict[str, Any]:
    return {"now": NOW, "settle": self.settle, "recover_loss": self.recover, "archive_record": self.archive}

  async def book(self, payment_id: str, user_id: UUID | None = None, *, company: UUID | None = None, **overrides: Any) -> dict[str, Any]:
    return await book_collected_payment(self.session, company or self.company, payment_id, user_id=user_id, **{**self.doubles(), **overrides})


async def open_case(session: AsyncSession, company: UUID, user: UUID, opener: UUID) -> tuple[str, str, str]:
  """An active connection, a sent invoice of 1000 SEK and its case: their ids."""
  connection = await insert_row(
    session,
    CollectionConnection,
    {
      "company_id": str(company),
      "user_id": str(user),
      "route": "fake",
      "provider_ref": "acme-inkasso",
      "display_name": "Acme Inkasso",
      "state": "active",
      "activated_at": NOW,
      "catalogue_terms_version": "v1",
      "consented_by": str(user),
      "consented_at": NOW,
    },
  )
  customer = await insert_customer(session, company, user, "Kund AB", customer_type="swedish_business")
  invoice = await insert_invoice(
    session, company, user, status="sent", invoice_number="1042", customer_id=customer, subtotal=800, vat_amount=200, total=1000, remaining_amount=1000
  )
  await insert_items(
    session, invoice, [{"description": "Konsult", "quantity": 1, "unit": "st", "unit_price": 800, "line_total": 800, "vat_rate": 25, "vat_amount": 200}]
  )
  case = await insert_row(
    session,
    CollectionCase,
    {
      "company_id": str(company),
      "invoice_id": str(invoice),
      "connection_id": connection["id"],
      "origin": "handover",
      "start_step": "reminder",
      "submission_status": "registered",
      "provider_case_ref": f"ref-{uuid4()}",
      "provider_case_number": "CASE-77",
      "stage": "reminder",
      "claim_amount": 1000,
      "bank_check": {"outcome": "pass"},
      "opened_by": str(opener),
    },
  )
  return connection["id"], str(invoice), case["id"]


async def set_profile(session: AsyncSession, user_id: UUID, full_name: str | None, email: str) -> None:
  await session.execute(
    text("""
      INSERT INTO profiles (id, full_name, email) VALUES (:u, :n, :e)
      ON CONFLICT (id) DO UPDATE SET full_name = EXCLUDED.full_name, email = EXCLUDED.email
    """),
    {"u": user_id, "n": full_name, "e": email},
  )


@pytest_asyncio.fixture
async def world(session: AsyncSession, user: User) -> World:
  company = await make_company(session, user, name="Testbolaget AB", entity_type="aktiebolag")
  await upsert_settings(session, company, user.id, company_name="Testbolaget AB", accounting_method="accrual", entity_type="aktiebolag")
  opener = await insert_user(session)
  await set_profile(session, user.id, "Anna Andersson", "anna@example.test")
  await set_profile(session, opener, None, "opener@example.test")
  period = await insert_fiscal_period(session, user.id, company)
  connection, invoice, case = await open_case(session, company, user.id, opener)
  return World(session, user.id, opener, company, Seeded(user.id, company, period), connection, invoice, case)


def assert_matches(row: Any, expected: dict[str, Any]) -> None:
  assert {key: row[key] for key in expected} == expected


@pytest.mark.asyncio
class TestRecordCollectedPayments:
  @staticmethod
  def payment(ref: str, capital: int) -> dict[str, Any]:
    return {"paymentRef": ref, "paidAt": "2026-09-27", "total": capital + 100, "capitalPaid": capital, "toCreditorOther": 0, "toAgency": 100}

  async def test_stores_each_payment_with_capital_once_and_nothing_for_fees_the_provider_keeps(self, world: World) -> None:
    case = {"id": world.case, "company_id": str(world.company), "invoice_id": world.invoice}
    snapshot = {"collectedPayments": [self.payment("pay-1", 1000), self.payment("pay-fees", 0)]}
    assert await record_collected_payments(world.session, case, snapshot) == 1
    assert await record_collected_payments(world.session, case, snapshot) == 0
    [stored] = await read_rows(world.session, "SELECT * FROM collection_collected_payments WHERE company_id = :c", c=world.company)
    assert_matches(
      stored,
      {
        "case_id": world.case,
        "invoice_id": world.invoice,
        "provider_payment_ref": "pay-1",
        "capital_paid": 1000,
        "to_agency": 100,
        "paid_at": "2026-09-27",
      },
    )

  async def test_writes_nothing_for_a_case_without_collected_payments(self, world: World) -> None:
    case = {"id": world.case, "company_id": str(world.company), "invoice_id": world.invoice}
    assert await record_collected_payments(world.session, case, {"collectedPayments": []}) == 0
    assert await read_rows(world.session, "SELECT id FROM collection_collected_payments WHERE company_id = :c", c=world.company) == []


@pytest.mark.asyncio
class TestBookCollectedPayment:
  async def test_settles_the_invoice_against_the_clearing_account_at_the_capital_and_records_the_booking(self, world: World) -> None:
    payment = await world.collected()
    result = await world.book(payment, world.user)
    [call] = world.settled
    assert_matches(
      call,
      {
        "company_id": str(world.company),
        "user_id": str(world.user),
        "payment_amount_in_invoice_currency": 1000,
        "payment_date": "2026-09-27",
        "accounting_method": "accrual",
        "entity_type": "aktiebolag",
        "settlement_account_number": "1689",
        "payment_source": "collections",
        "external_ref": "pay-1",
      },
    )
    assert (call["invoice"]["id"], call["invoice"]["customer"]["name"], len(call["invoice"]["items"])) == (world.invoice, "Kund AB", 1)
    [settled] = await read_rows(world.session, "SELECT id, journal_entry_id FROM invoice_payments WHERE company_id = :c", c=world.company)
    assert result == {
      "ok": True,
      "journalEntryId": settled["journal_entry_id"],
      "invoicePaymentId": settled["id"],
      "writeOffId": None,
      "alreadyBooked": False,
    }
    assert_matches(
      await world.row(payment),
      {
        "status": "booked",
        "invoice_payment_id": settled["id"],
        "journal_entry_id": settled["journal_entry_id"],
        "booked_by": str(world.user),
        "booked_at": "2026-10-06T12:00:00+00:00",
        "booking_lease_until": None,
      },
    )

  async def test_passes_kontantmetoden_through_so_a_part_payment_books_its_pro_rata_cash_entry(self, world: World) -> None:
    await upsert_settings(world.session, world.company, world.user, accounting_method="cash")
    await world.book(await world.collected(capital_paid=400))
    assert_matches(world.settled[0], {"accounting_method": "cash", "payment_amount_in_invoice_currency": 400, "settlement_account_number": "1689"})

  async def test_a_kontantmetoden_part_payment_waits_for_a_person_with_the_old_refusal_while_the_switch_is_unset(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "CASH_PARTIAL_PAYMENTS_ENABLED", "")
    await upsert_settings(world.session, world.company, world.user, accounting_method="cash")
    payment = await world.collected(capital_paid=400)
    await world.book(payment, settle=collected_payments.settle_invoice_payment)
    assert_matches(await world.row(payment), {"status": "needs_review", "review_reason": "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED", "journal_entry_id": None})

  async def test_a_kontantmetoden_part_payment_books_the_pro_rata_voucher_on_the_clearing_account_once_the_switch_is_set(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "CASH_PARTIAL_PAYMENTS_ENABLED", "1")
    await upsert_settings(world.session, world.company, world.user, accounting_method="cash")
    payment = await world.collected(capital_paid=400)
    result = await world.book(payment, settle=collected_payments.settle_invoice_payment)
    assert result["ok"] is True, result
    lines = await read_rows(
      world.session,
      "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) ORDER BY account_number",
      e=result["journalEntryId"],
    )
    booked = [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines]
    assert booked == [("1689", 400, 0), ("2611", 0, 80), ("3001", 0, 320)]
    entry = await read_row(world.session, "SELECT user_id, entry_date, status FROM journal_entries WHERE id = CAST(:e AS uuid)", e=result["journalEntryId"])
    assert entry == {"user_id": str(world.opener), "entry_date": "2026-09-27", "status": "posted"}
    row = await world.row(payment)
    assert row["status"] == "booked"
    assert (await world.documents())[row["payment_record_document_id"]] == result["journalEntryId"]

  async def test_a_booking_the_real_settlement_refuses_on_the_amount_waits_with_the_reason(self, world: World) -> None:
    payment = await world.collected(capital_paid=1500)
    result = await world.book(payment, world.user, settle=collected_payments.settle_invoice_payment)
    assert result == {"ok": False, "outcome": "needs_review", "reason": "MATCH_AMOUNT_EXCEEDS_REMAINING"}

  async def test_books_as_the_person_who_handed_the_invoice_over_when_nobody_clicked(self, world: World) -> None:
    payment = await world.collected()
    await world.book(payment)
    assert world.settled[0]["user_id"] == str(world.opener)
    assert_matches(await world.row(payment), {"status": "booked", "booked_by": None})
    assert automatic_booking_user(None, {"user_id": None, "consented_by": "consenter"}) == "consenter"

  async def test_answers_a_booked_row_without_settling_again(self, world: World) -> None:
    entry = await world.voucher()
    paid = await world.payment_row(entry)
    payment = await world.collected(status="booked", invoice_payment_id=paid, journal_entry_id=entry, booked_at=NOW)
    assert await world.book(payment, world.user) == {
      "ok": True,
      "journalEntryId": entry,
      "invoicePaymentId": paid,
      "writeOffId": None,
      "alreadyBooked": True,
    }
    assert world.settled == []

  async def test_records_a_payment_the_invoice_already_carries_without_a_second_voucher(self, world: World) -> None:
    payment = await world.collected()
    entry = await world.voucher()
    paid = await world.payment_row(entry)
    assert_matches(await world.book(payment, world.user), {"ok": True, "invoicePaymentId": paid, "alreadyBooked": True})
    assert world.settled == []
    # The voucher gets its payment record all the same.
    assert len(world.archived) == 1
    row = await world.row(payment)
    assert row["status"] == "booked"
    assert await world.documents() == {row["payment_record_document_id"]: entry}

  async def test_removes_the_row_a_settlement_that_lost_its_race_left_on_a_cancelled_voucher_and_books_the_payment_again(self, world: World) -> None:
    payment = await world.collected(status="needs_review", review_reason="INVOICE_PAID_RACE")
    stranded = await world.payment_row(await world.voucher("cancelled"))
    result = await world.book(payment, world.user)
    assert_matches(result, {"ok": True, "alreadyBooked": False})
    assert len(world.settled) == 1
    paid = await read_rows(world.session, "SELECT id FROM invoice_payments WHERE company_id = :c", c=world.company)
    assert [p["id"] for p in paid] == [result["invoicePaymentId"]] != [stranded]
    row = await world.row(payment)
    assert_matches(row, {"status": "booked", "journal_entry_id": result["journalEntryId"]})
    # The record goes on the voucher in the books, never on the cancelled one.
    assert await world.documents() == {row["payment_record_document_id"]: result["journalEntryId"]}

  @pytest.mark.parametrize("status", ["reversed", None], ids=["a_reversed_voucher", "a_voucher_the_books_do_not_hold"])
  async def test_never_marks_a_payment_booked_on_another_voucher_a_person_looks(self, world: World, status: str | None) -> None:
    payment = await world.collected()
    other = await world.payment_row(await world.voucher(status) if status else None)
    assert await world.book(payment, world.user) == {"ok": False, "outcome": "needs_review", "reason": "INVOICE_PAID_BOOK_FAILED"}
    assert world.settled == []
    assert [p["id"] for p in await read_rows(world.session, "SELECT id FROM invoice_payments WHERE company_id = :c", c=world.company)] == [other]
    assert_matches(await world.row(payment), {"status": "needs_review", "journal_entry_id": None})

  async def test_archives_the_payment_record_before_the_voucher_and_links_it_as_the_vouchers_underlag(self, world: World) -> None:
    payment = await world.collected()
    result = await world.book(payment, world.user)
    # The record exists, archived and not yet on a voucher, when the voucher is booked.
    assert list(world.settled[0]["documents"].values()) == [None]
    [archived] = world.archived
    assert (archived["company_id"], archived["user_id"]) == (str(world.company), str(world.user))
    model = archived["model"]
    assert {
      "provider_name": model.provider_name,
      "company_name": model.company_name,
      "invoice_number": model.invoice_number,
      "customer_name": model.customer_name,
      "case_number": model.case_number,
      "provider_payment_ref": model.provider_payment_ref,
      "paid_at": model.paid_at,
      "capital_paid": model.capital_paid,
      "to_agency": model.to_agency,
      "clearing_account": model.clearing_account,
      "booked_at": model.booked_at,
      "booked_by": model.booked_by,
      "automatic": model.automatic,
      "replaces": model.replaces,
    } == {
      "provider_name": "Acme Inkasso",
      "company_name": "Testbolaget AB",
      "invoice_number": "1042",
      "customer_name": "Kund AB",
      "case_number": "CASE-77",
      "provider_payment_ref": "pay-1",
      "paid_at": "2026-09-27",
      "capital_paid": 1000,
      "to_agency": 100,
      "clearing_account": "1689",
      "booked_at": "2026-10-06 14:00",
      "booked_by": "Anna Andersson",
      "automatic": False,
      "replaces": None,
    }
    row = await world.row(payment)
    assert row["status"] == "booked"
    assert await world.documents() == {row["payment_record_document_id"]: result["journalEntryId"]}

  async def test_names_the_reversed_voucher_and_its_storno_on_the_record_of_a_rebooked_payment(self, world: World) -> None:
    reversed_entry = await world.voucher("reversed")
    storno = await read_row(world.session, "SELECT reversed_by_id FROM journal_entries WHERE id = CAST(:i AS uuid)", i=reversed_entry)
    assert storno is not None
    await world.book(await world.collected(rebooked_entry_ids=[reversed_entry]), world.user)
    expected = f"{await world.label(reversed_entry)}, stornerad genom {await world.label(storno['reversed_by_id'])}"
    assert world.archived[0]["model"].replaces == expected

  async def test_keeps_the_archived_record_when_the_booking_is_refused_and_books_with_that_one_record_on_the_next_attempt(self, world: World) -> None:
    payment = await world.collected()
    world.settle_answer = {"ok": False, "code": "INVOICE_PAID_NO_FISCAL_PERIOD", "details": {}}
    assert_matches(await world.book(payment, world.user), {"ok": False, "outcome": "needs_review"})
    row = await world.row(payment)
    record = row["payment_record_document_id"]
    assert row["status"] == "needs_review"
    assert await world.documents() == {record: None}

    world.settle_answer = None
    result = await world.book(payment, world.user)
    assert len(world.archived) == 1
    assert await world.documents() == {record: result["journalEntryId"]}

  async def test_uses_the_record_an_attempt_archived_but_died_before_noting_on_the_row_never_archiving_a_second(self, world: World, user: User) -> None:
    payment = await world.collected()
    name = "Inbetalning_inkasso_1042_2026-09-27_pay-1.pdf"
    # The earlier attempt's record: archived, not on a voucher, not on the row.
    earlier = await world.document(name, hour=11)
    # Another company's document of the same name, and a record already on a voucher: never taken.
    await world.document(name, company=await make_company(world.session, user), hour=10)
    old = await world.voucher()
    linked = await world.document(name, voucher=old, hour=9)
    result = await world.book(payment, world.user)
    assert result["ok"] is True
    assert world.archived == []
    assert (await world.row(payment))["payment_record_document_id"] == earlier
    assert await world.documents() == {earlier: result["journalEntryId"], linked: old}

  async def test_books_nothing_when_the_record_cannot_be_archived(self, world: World) -> None:
    payment = await world.collected()
    world.archive_error = RuntimeError("storage down")
    with pytest.raises(RuntimeError, match="storage down"):
      await world.book(payment, world.user)
    assert world.settled == []
    assert_matches(await world.row(payment), {"status": "pending", "booking_lease_until": None})

  async def test_names_the_automatic_booking_and_the_person_it_runs_for_on_the_record(self, world: World) -> None:
    await world.book(await world.collected())
    [archived] = world.archived
    assert (archived["user_id"], archived["model"].booked_by, archived["model"].automatic) == (str(world.opener), "opener@example.test", True)

  async def test_leaves_a_row_another_booking_holds_alone(self, world: World) -> None:
    payment = await world.collected(booking_lease_until=NOW + timedelta(minutes=1))
    assert await world.book(payment, world.user) == {"ok": False, "outcome": "busy"}
    assert world.settled == []

  async def test_takes_over_a_lease_that_ran_out(self, world: World) -> None:
    payment = await world.collected(booking_lease_until=NOW - timedelta(milliseconds=1))
    assert (await world.book(payment, world.user))["ok"] is True

  async def test_puts_a_refused_settlement_in_needs_review_with_the_reason(self, world: World) -> None:
    payment = await world.collected()
    world.settle_answer = {"ok": False, "code": "MATCH_AMOUNT_EXCEEDS_REMAINING", "details": {}}
    assert await world.book(payment, world.user) == {"ok": False, "outcome": "needs_review", "reason": "MATCH_AMOUNT_EXCEEDS_REMAINING"}
    assert_matches(await world.row(payment), {"status": "needs_review", "review_reason": "MATCH_AMOUNT_EXCEEDS_REMAINING", "booking_lease_until": None})
    # Booked again once the cause is fixed.
    world.settle_answer = None
    assert (await world.book(payment, world.user))["ok"] is True
    assert_matches(await world.row(payment), {"status": "booked", "review_reason": None})

  async def test_names_the_bookkeeping_error_code_when_the_engine_refused(self, world: World) -> None:
    class LockedError(Exception):
      code = "TARGET_PERIOD_LOCKED"

    payment = await world.collected()
    world.settle_answer = {"ok": False, "code": "BOOKKEEPING_ERROR", "error": LockedError("locked")}
    assert_matches(await world.book(payment), {"outcome": "needs_review", "reason": "TARGET_PERIOD_LOCKED"})
    world.settle_answer = {"ok": False, "code": "BOOKKEEPING_ERROR", "error": RuntimeError("no code")}
    assert_matches(await world.book(payment), {"outcome": "needs_review", "reason": "BOOKKEEPING_ERROR"})

  async def test_never_books_an_invoice_in_another_currency(self, world: World) -> None:
    await world.set("invoices", world.invoice, currency="EUR")
    assert_matches(await world.book(await world.collected()), {"outcome": "needs_review", "reason": "CURRENCY_NOT_SEK"})
    assert world.settled == []

  async def test_never_reaches_another_companys_row_and_refuses_an_ignored_one(self, world: World, user: User) -> None:
    payment = await world.collected()
    other = await make_company(world.session, user)
    assert await world.book(payment, company=other) == {"ok": False, "outcome": "not_found"}
    ignored = await world.collected(provider_payment_ref="pay-2", status="ignored", review_reason="handled by hand")
    assert await world.book(ignored) == {"ok": False, "outcome": "ignored"}
    assert world.settled == []

  async def test_releases_the_row_when_the_booking_throws(self, world: World) -> None:
    payment = await world.collected()
    world.settle_answer = RuntimeError("network")
    with pytest.raises(RuntimeError, match="network"):
      await world.book(payment)
    assert_matches(await world.row(payment), {"status": "pending", "booking_lease_until": None})
    # The booking is one unit: the record it archived went with it, and the next attempt archives its own.
    assert await world.documents() == {}


@pytest.mark.asyncio
class TestBookCollectedPaymentOnAWrittenOffInvoice:
  async def test_books_it_as_a_recovered_loss_against_the_clearing_account_and_never_settles_the_invoice(self, world: World) -> None:
    await world.write_off()
    payment = await world.collected()
    result = await world.book(payment, world.user)
    row = await world.row(payment)
    record = row["payment_record_document_id"]
    assert world.settled == []
    assert world.recovered == [
      {
        "company_id": str(world.company),
        "user_id": str(world.user),
        "params": {
          "invoiceId": world.invoice,
          "amount": 1000,
          "entryDate": "2026-09-27",
          "paymentAccount": "1689",
          "reason": "Inbetalning via inkasso, betalningsreferens pay-1",
          "decidedBy": str(world.user),
          "fromCollectedPayment": True,
          "evidenceDocumentId": record,
        },
      }
    ]
    [write_off] = await read_rows(world.session, "SELECT id, journal_entry_id FROM invoice_write_offs WHERE company_id = :c", c=world.company)
    assert result == {
      "ok": True,
      "journalEntryId": write_off["journal_entry_id"],
      "invoicePaymentId": None,
      "writeOffId": write_off["id"],
      "alreadyBooked": False,
    }
    assert_matches(
      row,
      {
        "status": "booked",
        "invoice_payment_id": None,
        "write_off_id": write_off["id"],
        "journal_entry_id": write_off["journal_entry_id"],
        "booked_by": str(world.user),
        "booking_lease_until": None,
      },
    )
    assert await world.documents() == {record: write_off["journal_entry_id"]}
    assert await read_row(world.session, "SELECT status FROM invoices WHERE id = CAST(:i AS uuid)", i=world.invoice) == {"status": "written_off"}

  async def test_debits_the_clearing_account_the_connection_names(self, world: World) -> None:
    await world.write_off()
    await world.set("collection_connections", world.connection, clearing_account="1680")
    await world.book(await world.collected(), world.user)
    assert world.recovered[0]["params"]["paymentAccount"] == "1680"

  async def test_leaves_it_to_a_person_the_automatic_booking_never_books_a_recovery(self, world: World) -> None:
    await world.write_off()
    payment = await world.collected()
    assert await world.book(payment) == {"ok": False, "outcome": "needs_review", "reason": "WRITTEN_OFF_RECOVERY"}
    assert (world.recovered, world.settled, world.archived) == ([], [], [])
    assert_matches(await world.row(payment), {"status": "needs_review", "review_reason": "WRITTEN_OFF_RECOVERY"})
    # The person's click books it.
    result = await world.book(payment, world.user)
    assert result["ok"] is True and result["writeOffId"]

  async def test_puts_a_refused_recovery_in_needs_review_with_its_code_and_keeps_the_record_for_the_next_attempt(self, world: World) -> None:
    await world.write_off()
    payment = await world.collected()
    world.recover_answer = {"ok": False, "code": "CUSTOMER_LOSS_RECOVERY_EXCEEDS", "details": {"left": 500}}
    assert await world.book(payment, world.user) == {"ok": False, "outcome": "needs_review", "reason": "CUSTOMER_LOSS_RECOVERY_EXCEEDS"}
    row = await world.row(payment)
    assert_matches(row, {"status": "needs_review", "review_reason": "CUSTOMER_LOSS_RECOVERY_EXCEEDS", "write_off_id": None})
    assert await world.documents() == {row["payment_record_document_id"]: None}

  async def test_records_a_recovery_a_run_booked_and_died_before_noting_without_recovering_twice(self, world: World) -> None:
    await world.write_off()
    record, entry = await world.document(), await world.voucher()
    write_off = await world.recovery(entry, record)
    payment = await world.collected(payment_record_document_id=record)
    assert await world.book(payment, world.user) == {
      "ok": True,
      "journalEntryId": entry,
      "invoicePaymentId": None,
      "writeOffId": write_off,
      "alreadyBooked": True,
    }
    assert world.recovered == []
    assert_matches(await world.row(payment), {"status": "booked", "write_off_id": write_off, "journal_entry_id": entry})
    assert await world.documents() == {record: entry}

  async def test_recovers_again_when_the_earlier_recovery_of_this_record_was_reversed(self, world: World) -> None:
    await world.write_off()
    record = await world.document()
    first = await world.recovery(await world.voucher("reversed"), record)
    payment = await world.collected(payment_record_document_id=record)
    result = await world.book(payment, world.user)
    assert_matches(result, {"ok": True, "alreadyBooked": False})
    assert result["writeOffId"] != first
    assert len(world.recovered) == 1

  async def test_answers_a_row_booked_as_a_recovery_without_booking_again(self, world: World) -> None:
    await world.write_off()
    entry = await world.voucher()
    write_off = await world.recovery(entry, None)
    payment = await world.collected(status="booked", write_off_id=write_off, journal_entry_id=entry, booked_at=NOW)
    assert await world.book(payment, world.user) == {
      "ok": True,
      "journalEntryId": entry,
      "invoicePaymentId": None,
      "writeOffId": write_off,
      "alreadyBooked": True,
    }
    assert world.recovered == []


@pytest.mark.asyncio
class TestAutoBookCollectedPayments:
  @pytest.fixture(autouse=True)
  def _sessions(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """The run's own sessions are savepoints on the test's connection, committed as the worker commits them."""
    maker = async_sessionmaker(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")
    monkeypatch.setattr(collected_payments, "AsyncSessionMaker", maker.begin)

  @staticmethod
  async def automatic(world: World, on: bool = True) -> None:
    await world.set("collection_connections", world.connection, auto_book_collected_payments=on)

  async def test_books_only_for_companies_that_turned_automatic_booking_on(self, world: World) -> None:
    await world.collected()
    assert await auto_book_collected_payments(**world.doubles()) == NOTHING
    assert world.settled == []
    await self.automatic(world)
    assert await auto_book_collected_payments(**world.doubles()) == {**NOTHING, "booked": 1}
    assert world.settled[0]["user_id"] == str(world.opener)

  async def test_is_not_crowded_out_by_payments_that_wait_for_a_click_in_other_companies(self, world: World, user: User) -> None:
    await self.automatic(world)
    # Older payments of a company without automatic booking, more than one run takes.
    other = await make_company(world.session, user)
    _, invoice, case = await open_case(world.session, other, user.id, user.id)
    for i in range(60):
      await world.collected(company_id=str(other), case_id=case, invoice_id=invoice, provider_payment_ref=f"other-pay-{i}", paid_at="2026-09-01")
    own = await world.collected()
    assert await auto_book_collected_payments(**world.doubles()) == {**NOTHING, "booked": 1}
    assert len(world.settled) == 1
    assert (await world.row(own))["status"] == "booked"
    touched = await read_rows(world.session, "SELECT id FROM collection_collected_payments WHERE company_id = :c AND status <> 'pending'", c=other)
    assert touched == []

  async def test_starts_no_booking_once_the_run_budget_is_spent_the_next_run_books_the_rest(self, world: World) -> None:
    await self.automatic(world)
    first = await world.collected(provider_payment_ref="pay-1", paid_at="2026-09-26", capital_paid=500)
    second = await world.collected(provider_payment_ref="pay-2", paid_at="2026-09-27", capital_paid=500)
    elapsed = 0

    def advance() -> None:
      nonlocal elapsed
      elapsed += 10

    world.on_settle = advance

    async def run() -> dict[str, int]:
      return await auto_book_collected_payments(budget_ms=5, clock=lambda: elapsed, **world.doubles())

    assert await run() == {**NOTHING, "booked": 1, "deferred": 1}
    assert [(await world.row(p))["status"] for p in (first, second)] == ["booked", "pending"]
    assert await run() == {**NOTHING, "booked": 1}

  async def test_a_failure_on_one_payment_never_stops_the_rest(self, world: World) -> None:
    await self.automatic(world)
    first = await world.collected(provider_payment_ref="pay-1", paid_at="2026-09-26")
    second = await world.collected(provider_payment_ref="pay-2", paid_at="2026-09-27")

    def fail_first() -> None:
      world.settle_answer = RuntimeError("network") if len(world.settled) == 1 else None

    world.on_settle = fail_first
    assert await auto_book_collected_payments(**world.doubles()) == {**NOTHING, "booked": 1, "failed": 1}
    assert_matches(await world.row(first), {"status": "pending", "booking_lease_until": None})
    assert (await world.row(second))["status"] == "booked"

  async def test_makes_no_call_at_all_when_nothing_waits(self, world: World) -> None:
    await self.automatic(world)
    assert await auto_book_collected_payments(**world.doubles()) == NOTHING
    assert (world.settled, world.archived) == ([], [])


@pytest.mark.asyncio
class TestPreviewCollectedPayment:
  async def test_names_the_invoice_and_the_clearing_account_the_booking_would_debit_and_writes_nothing(self, world: World, user: User) -> None:
    await world.set("collection_connections", world.connection, clearing_account="1680")
    payment = await world.collected()
    before = await world.row(payment)
    preview = await preview_collected_payment(world.session, world.company, payment)
    assert preview == {"row": before, "invoiceNumber": "1042", "clearingAccount": "1680"}
    assert_matches(before, {"paid_at": "2026-09-27", "capital_paid": 1000, "status": "pending"})
    assert (await world.row(payment), world.settled, world.archived) == (before, [], [])
    assert await preview_collected_payment(world.session, await make_company(world.session, user), payment) is None
