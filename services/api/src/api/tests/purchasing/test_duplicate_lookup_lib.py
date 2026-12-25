"""Port of src/lib/supplier-invoices/__tests__/duplicate-lookup.test.ts. Its duplicateLookupQuery and
registrationPassesReview cases are the editor's (apps/web/src/lib/supplier-invoices/duplicate-lookup-query.test.ts). The TS
answered the reads from rows filtered in memory; these are real rows, and the reads are recorded by the table they ask."""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.supplier_invoices import duplicate_lookup
from api.supplier_invoices.duplicate_lookup import (
  lookup_supplier_invoice_duplicates,
  read_duplicate_number_holder,
  reference_reuse_needs_acknowledgement,
  registered_invoice_payment,
)
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import replica
from api.tests.banking.match_fakes import insert_supplier, insert_supplier_invoice
from api.tests.banking.test_payments_batch_service import insert_active_batch
from api.tests.purchasing.si_fakes import insert_payment_order
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PAID_AT = datetime(2026, 10, 28, 9, 12, tzinfo=UTC)
PAID = {"status": "paid", "paid_at": PAID_AT, "paid_amount": 1250, "remaining_amount": 0}
PAID_ON = {"state": "paid", "paid_at": "2026-10-28T09:12:00+00:00"}


class Books:
  """One supplier's invoices as rows. `reads` holds each read of the lookup, its SQL and parameters; `payment_reads` the
  invoices whose payment instructions were asked for."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, supplier: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user, self.supplier = session, company, user, supplier
    self.reads: list[tuple[str, dict[str, Any]]] = []
    self.payment_reads: list[list[str]] = []
    self._numbers = 0
    read_rows, load_open = duplicate_lookup.read_rows, duplicate_lookup.load_open_payment_instructions

    async def recorded(session: AsyncSession, sql: str, params: Any) -> Any:
      self.reads.append((sql, dict(params)))
      return await read_rows(session, sql, params)

    async def recorded_payments(session: AsyncSession, company_id: Any, invoice_ids: Any) -> Any:
      if invoice_ids:
        self.payment_reads.append(list(invoice_ids))
      return await load_open(session, company_id, invoice_ids)

    monkeypatch.setattr(duplicate_lookup, "read_rows", recorded)
    monkeypatch.setattr(duplicate_lookup, "load_open_payment_instructions", recorded_payments)

  async def add(self, *, company: UUID | None = None, **columns: Any) -> str:
    """invoiceRow: a live, unbooked, unpaid invoice of the supplier."""
    self._numbers += 1
    values = {
      "supplier_id": self.supplier,
      "supplier_invoice_number": f"F-{self._numbers}",
      "arrival_number": self._numbers,
      "invoice_date": date(2026, 10, 1),
      "due_date": date(2026, 10, 31),
      "total": 1250,
      **columns,
    }
    return str(await insert_supplier_invoice(self.session, company or self.company, self.user.id, **values))

  async def period(self, day: str, **columns: Any) -> str:
    """An invoice of a supplier with one OCR on every invoice and no invoice numbers, as an insurer's Betalningsunderlag."""
    values = {"supplier_invoice_number": None, "payment_reference": "5550001", "invoice_date": date.fromisoformat(day), "total": 2185, **columns}
    return await self.add(**values)

  async def voucher(self, series: str = "A", number: int = 71, *, company: UUID | None = None, status: str = "posted") -> str:
    """voucherRow: a verifikat with this series and number."""
    entry_id = await posted_entry(self.session, company or self.company, self.user)
    async with replica(self.session):
      await self.session.execute(
        text("UPDATE journal_entries SET voucher_series = :s, voucher_number = :n, status = :status WHERE id = :id"),
        {"s": series, "n": number, "status": status, "id": entry_id},
      )
    return str(entry_id)

  async def lookup(self, **asked: Any) -> Any:
    return await lookup_supplier_invoice_duplicates(self.session, self.company, supplier_id=self.supplier, **asked)

  async def holder(self, number: str | None = "EX-1042") -> Any:
    return await read_duplicate_number_holder(self.session, self.company, self.supplier, number)

  def reads_of(self, needle: str) -> list[dict[str, Any]]:
    return [params for sql, params in self.reads if needle in sql]

  def reads_on_a_date(self) -> list[dict[str, Any]]:
    return self.reads_of("invoice_date = CAST")


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Books:
  return Books(session, company, user, await insert_supplier(session, company, user.id), monkeypatch)


@pytest.mark.parametrize(("count", "expected"), [(0, False), (1, True), (2, False), (7, False)])
async def test_reference_reuse_needs_acknowledgement(count: int, expected: bool) -> None:
  assert reference_reuse_needs_acknowledgement(count) is expected


class TestTheNumber:
  async def test_names_the_invoice_that_holds_the_number_and_the_verifikat_it_is_booked_on(self, books: Books) -> None:
    entry = await books.voucher()
    holder = await books.add(supplier_invoice_number="F-881", arrival_number=77, registration_journal_entry_id=entry)
    await books.add()
    assert await books.lookup(number="F-881") == {
      "number": {
        "id": holder,
        "supplier_invoice_number": "F-881",
        "arrival_number": 77,
        "invoice_date": "2026-10-01",
        "total": 1250,
        "currency": "SEK",
        "ore_rounding": None,
        "status": "registered",
        "voucher": {"journal_entry_id": entry, "label": "A71"},
        "payment": {"state": "unpaid"},
      },
      "reference": None,
    }

  async def test_names_the_payment_verifikat_when_the_invoice_has_no_registration_verifikat(self, books: Books) -> None:
    """Kontantmetoden."""
    entry = await books.voucher("b", 12)
    await books.add(supplier_invoice_number="F-881", payment_journal_entry_id=entry, **PAID)
    assert (await books.lookup(number="F-881"))["number"]["voucher"] == {"journal_entry_id": entry, "label": "B12"}

  async def test_names_no_verifikat_while_the_invoice_is_not_booked_or_its_entry_has_no_number_yet(self, books: Books) -> None:
    await books.add(supplier_invoice_number="F-881")
    assert (await books.lookup(number="F-881"))["number"]["voucher"] is None
    assert books.reads_of("journal_entries WHERE") == []

    draft = await books.voucher(number=0, status="draft")
    await books.add(supplier_invoice_number="F-882", registration_journal_entry_id=draft)
    assert (await books.lookup(number="F-882"))["number"]["voucher"] is None
    assert len(books.reads_of("journal_entries WHERE")) == 1

  async def test_finds_nothing_for_a_number_only_a_credited_or_reversed_invoice_holds(self, books: Books) -> None:
    await books.add(supplier_invoice_number="F-881", status="credited")
    await books.add(supplier_invoice_number="F-881", status="reversed")
    assert await books.lookup(number="F-881") == {"number": None, "reference": None}


class TestThePaymentReference:
  async def test_on_one_other_invoice_names_it_and_asks_for_an_acknowledgement(self, books: Books) -> None:
    entry = await books.voucher()
    other = await books.add(
      supplier_invoice_number="F-700",
      arrival_number=77,
      payment_reference="73005512348",
      invoice_date=date(2026, 9, 14),
      total=4999.5,
      registration_journal_entry_id=entry,
    )
    await books.add(payment_reference="99887766")
    assert await books.lookup(number="F-701", reference="73005512348") == {
      "number": None,
      "reference": {
        "invoice": {
          "id": other,
          "supplier_invoice_number": "F-700",
          "arrival_number": 77,
          "invoice_date": "2026-09-14",
          "total": 4999.5,
          "currency": "SEK",
          "ore_rounding": None,
          "status": "registered",
          "voucher": {"journal_entry_id": entry, "label": "A71"},
          "payment": {"state": "unpaid"},
        },
        "count": 1,
        "twin": None,
        "needs_acknowledgement": True,
      },
    }

  async def test_compares_on_the_digits_an_ocr_typed_in_groups_is_the_same_reference(self, books: Books) -> None:
    grouped = await books.add(payment_reference="7300 5512 348")
    plain = await books.add(payment_reference="81005512340")
    assert (await books.lookup(reference="73005512348"))["reference"]["invoice"]["id"] == grouped
    assert (await books.lookup(reference="8100-5512-340"))["reference"]["invoice"]["id"] == plain

  async def test_is_not_found_inside_a_longer_reference(self, books: Books) -> None:
    for reference in ("973005512348", "730055123480", "730055172348"):
      await books.add(payment_reference=reference)
    assert (await books.lookup(reference="73005512348"))["reference"] is None

  async def test_on_two_or_more_invoices_it_is_how_the_supplier_invoices_no_acknowledgement_the_newest_named(self, books: Books) -> None:
    await books.add(payment_reference="5550001", invoice_date=date(2026, 8, 1))
    newest = await books.add(payment_reference="5550001", invoice_date=date(2026, 10, 1))
    await books.add(payment_reference="5550001", invoice_date=date(2026, 9, 1))
    reuse = (await books.lookup(number="F-NEW", reference="5550001"))["reference"]
    assert (reuse["count"], reuse["needs_acknowledgement"], reuse["invoice"]["id"]) == (3, False, newest)

  async def test_does_not_count_credited_or_reversed_invoices(self, books: Books) -> None:
    live = await books.add(payment_reference="5550001")
    await books.add(payment_reference="5550001", status="credited")
    await books.add(payment_reference="5550001", status="reversed")
    # Two more live ones would make the reuse routine: they are not live.
    reuse = (await books.lookup(reference="5550001"))["reference"]
    assert (reuse["count"], reuse["needs_acknowledgement"], reuse["invoice"]["id"]) == (1, True, live)

  async def test_counts_an_invoice_without_a_number_it_is_another_invoice(self, books: Books) -> None:
    numberless = await books.add(supplier_invoice_number=None, payment_reference="5550001")
    reuse = (await books.lookup(number="F-NEW", reference="5550001"))["reference"]
    assert (reuse["count"], reuse["invoice"]["id"], reuse["invoice"]["supplier_invoice_number"]) == (1, numberless, None)

  async def test_asks_the_database_nothing_for_a_reference_without_a_digit(self, books: Books) -> None:
    await books.add(payment_reference="enligt avtal")
    assert await books.lookup(reference="enligt avtal") == {"number": None, "reference": None}
    assert (books.reads, books.payment_reads) == ([], [])


class TestTheNumberAndTheReferenceTogether:
  async def test_the_invoice_that_holds_the_number_is_the_number_hit_not_a_reused_reference(self, books: Books) -> None:
    holder = await books.add(supplier_invoice_number="F-881", payment_reference="5550001")
    found = await books.lookup(number="F-881", reference="5550001")
    assert (found["number"]["id"], found["reference"]) == (holder, None)

  async def test_answers_both_when_the_number_is_on_one_invoice_and_the_reference_on_another(self, books: Books) -> None:
    holder = await books.add(supplier_invoice_number="F-881", registration_journal_entry_id=await books.voucher())
    sharing = await books.add(supplier_invoice_number="F-500", payment_reference="5550001", registration_journal_entry_id=await books.voucher(number=40))
    found = await books.lookup(number="F-881", reference="5550001")
    assert (found["number"]["id"], found["number"]["voucher"]["label"]) == (holder, "A71")
    reuse = found["reference"]
    assert (reuse["count"], reuse["needs_acknowledgement"], reuse["invoice"]["id"], reuse["invoice"]["voucher"]["label"]) == (1, True, sharing, "A40")


class TestWhoseInvoices:
  async def test_never_reads_another_supplier_or_another_company(self, books: Books) -> None:
    other = await make_company(books.session, books.user, name="Other AB", active=False)
    await books.add(
      supplier_invoice_number="F-881", payment_reference="5550001", supplier_id=await insert_supplier(books.session, books.company, books.user.id)
    )
    async with replica(books.session):  # the same supplier card in another company, which the composite FK refuses
      await books.add(company=other, supplier_invoice_number="F-881", payment_reference="5550001")
    assert await books.lookup(number="F-881", reference="5550001") == {"number": None, "reference": None}

  async def test_names_no_verifikat_that_belongs_to_another_company(self, books: Books) -> None:
    other = await make_company(books.session, books.user, name="Other AB", active=False)
    entry = await books.voucher(company=other)
    async with replica(books.session):
      holder = await books.add(supplier_invoice_number="F-881", registration_journal_entry_id=entry)
    number = (await books.lookup(number="F-881"))["number"]
    assert (number["id"], number["voucher"]) == (holder, None)

  async def test_throws_a_database_error_with_its_code_instead_of_answering_no_duplicate(self, books: Books) -> None:
    await books.session.execute(text("ALTER TABLE supplier_invoices RENAME COLUMN supplier_invoice_number TO supplier_invoice_number_hidden"))
    with pytest.raises(DBAPIError) as raised:
      await books.lookup(number="F-881")
    assert getattr(raised.value.orig, "sqlstate", None) == "42703"


TODAY = "2026-11-25"
ORDER: dict[str, Any] = {
  "id": "po-1",
  "status": "submitted",
  "created_at": "2026-11-20T08:00:00Z",
  "provider_status": None,
  "provider_error_code": None,
}


def payment_of(**overrides: Any) -> Any:
  facts = {
    "status": "registered",
    "is_credit_note": False,
    "bank_entered_at": None,
    "due_date": "2026-12-10",
    "remaining_amount": 2185,
    "paid_at": None,
    "paid_amount": 0,
    "open_payment": None,
    **overrides,
  }
  return registered_invoice_payment(facts, TODAY)


class TestRegisteredInvoicePayment:
  async def test_paid_the_status_says_it_with_the_day_it_was_paid_when_that_is_known(self) -> None:
    paid_at = "2026-10-28T09:12:00Z"
    assert payment_of(status="paid", paid_at=paid_at, remaining_amount=0) == {"state": "paid", "paid_at": paid_at}
    assert payment_of(status="paid", remaining_amount=0) == {"state": "paid", "paid_at": None}

  async def test_partly_paid_how_much_has_been_paid(self) -> None:
    assert payment_of(status="partially_paid", paid_amount=1000, remaining_amount=1185) == {"state": "partially_paid", "paid_amount": 1000}

  @pytest.mark.parametrize(
    "open_payment",
    [
      pytest.param({"payment_order": ORDER, "batch": None}, id="a bank payment at the bank"),
      pytest.param({"payment_order": {**ORDER, "status": "approved"}, "batch": None}, id="a bank payment waiting for its signature"),
      pytest.param({"payment_order": None, "batch": {"id": "batch-1", "created_at": "2026-11-20T08:00:00Z"}}, id="a payment file"),
    ],
  )
  async def test_on_its_way_the_i_betalning_marker(self, open_payment: dict[str, Any]) -> None:
    assert payment_of(open_payment=open_payment) == {"state": "in_payment"}

  async def test_on_its_way_while_the_inlagd_i_banken_tick_holds_not_once_the_invoice_has_fallen_due_unpaid(self) -> None:
    assert payment_of(bank_entered_at="2026-11-20T08:00:00Z") == {"state": "in_payment"}
    assert payment_of(bank_entered_at="2026-11-01T08:00:00Z", due_date="2026-11-10") == {"state": "unpaid"}

  async def test_a_payment_on_its_way_is_told_before_a_part_payment_what_is_left_is_being_paid(self) -> None:
    assert payment_of(status="partially_paid", paid_amount=1000, open_payment={"payment_order": ORDER, "batch": None}) == {"state": "in_payment"}

  @pytest.mark.parametrize("status", ["registered", "approved", "overdue", "disputed"])
  async def test_not_paid_a_live_invoice_that_nothing_covers(self, status: str) -> None:
    assert payment_of(status=status) == {"state": "unpaid"}


class TestWhereTheNamedInvoicesPaymentStands:
  async def test_a_paid_invoice_paid_on_the_day_it_was_and_no_payment_instruction_is_read(self, books: Books) -> None:
    await books.add(supplier_invoice_number="EX-1042", **PAID)
    assert (await books.lookup(number="EX-1042"))["number"]["payment"] == PAID_ON
    assert books.payment_reads == []

  async def test_a_part_paid_invoice_what_has_been_paid(self, books: Books) -> None:
    await books.add(supplier_invoice_number="EX-1042", status="partially_paid", paid_amount=500, remaining_amount=750)
    assert (await books.lookup(number="EX-1042"))["number"]["payment"] == {"state": "partially_paid", "paid_amount": 500}

  async def test_an_invoice_an_open_bank_payment_or_payment_file_covers_in_a_payment(self, books: Books) -> None:
    """Read for the invoices the answer names."""
    ordered = await books.add(supplier_invoice_number="EX-1042", status="approved")
    filed = await books.add(supplier_invoice_number="EX-0990", payment_reference="5550001")
    await insert_payment_order(books.session, books.company, books.user, ordered, status="awaiting_signature", provider="open_payments")
    await insert_active_batch(books.session, books.company, books.user.id, filed)
    answer = await books.lookup(number="EX-1042", reference="5550001")
    assert answer["number"]["payment"] == {"state": "in_payment"}
    assert answer["reference"]["invoice"]["payment"] == {"state": "in_payment"}
    assert books.payment_reads == [[ordered, filed]]

  async def test_a_cancelled_payment_file_or_a_failed_bank_payment_covers_nothing_not_paid(self, books: Books) -> None:
    holder = await books.add(supplier_invoice_number="EX-1042")
    await insert_payment_order(books.session, books.company, books.user, holder, status="failed")
    batch = await insert_active_batch(books.session, books.company, books.user.id, holder)
    async with replica(books.session):
      await books.session.execute(text("UPDATE supplier_payment_batches SET status = 'cancelled' WHERE id = :id"), {"id": batch})
    assert (await books.lookup(number="EX-1042"))["number"]["payment"] == {"state": "unpaid"}


class TestTheSameDocumentAgain:
  async def test_among_three_invoices_on_the_reference_the_one_with_the_same_date_and_amount_asks_and_is_named(self, books: Books) -> None:
    await books.period("2026-09-05")
    october = await books.period("2026-10-05", arrival_number=77, registration_journal_entry_id=await books.voucher(number=64), **{**PAID, "paid_amount": 2185})
    november = await books.period("2026-11-05")
    reuse = (await books.lookup(reference="5550001", invoice_date="2026-10-05", total=2185, currency="SEK"))["reference"]
    assert (reuse["count"], reuse["needs_acknowledgement"], reuse["invoice"]["id"]) == (3, True, november)
    twin = reuse["twin"]
    assert (twin["id"], twin["supplier_invoice_number"], twin["arrival_number"], twin["voucher"]["label"]) == (october, None, 77, "A64")
    assert twin["payment"] == PAID_ON

  async def test_the_next_periods_invoice_on_the_reference_is_not_asked_about_another_date(self, books: Books) -> None:
    for day in ("2026-09-05", "2026-10-05", "2026-11-05"):
      await books.period(day)
    reuse = (await books.lookup(reference="5550001", invoice_date="2026-12-05", total=2185))["reference"]
    assert (reuse["count"], reuse["twin"], reuse["needs_acknowledgement"]) == (3, None, False)

  async def test_the_same_date_with_another_amount_or_another_currency_is_not_a_twin(self, books: Books) -> None:
    await books.period("2026-09-05")
    await books.period("2026-10-05")
    euro = await books.period("2026-11-05", currency="EUR")

    async def ask(day: str, total: float, currency: str | None = None) -> Any:
      return (await books.lookup(reference="5550001", invoice_date=day, total=total, currency=currency))["reference"]

    other_amount = await ask("2026-10-05", 2185.01)
    assert (other_amount["twin"], other_amount["needs_acknowledgement"]) == (None, False)
    other_currency = await ask("2026-11-05", 2185, "SEK")
    assert (other_currency["twin"], other_currency["needs_acknowledgement"]) == (None, False)
    assert (await ask("2026-11-05", 2185, "eur"))["twin"]["id"] == euro

  async def test_compares_the_amount_the_list_shows_oresavrundning_applied(self, books: Books) -> None:
    await books.period("2026-09-05")
    rounded = await books.period("2026-10-05", total=2184.6, ore_rounding=True)
    assert (await books.lookup(reference="5550001", invoice_date="2026-10-05", total=2185))["reference"]["twin"]["id"] == rounded
    assert (await books.lookup(reference="5550001", invoice_date="2026-10-05", total=2184.6))["reference"]["twin"] is None

  async def test_credited_and_reversed_invoices_are_no_twin(self, books: Books) -> None:
    await books.period("2026-09-05")
    await books.period("2026-11-05")
    await books.period("2026-10-05", status="credited")
    await books.period("2026-10-05", status="reversed")
    reuse = (await books.lookup(reference="5550001", invoice_date="2026-10-05", total=2185))["reference"]
    assert (reuse["count"], reuse["twin"], reuse["needs_acknowledgement"]) == (2, None, False)

  async def test_on_the_only_other_invoice_the_twin_is_named_instead_of_the_reuse(self, books: Books) -> None:
    only = await books.period("2026-10-05")
    reuse = (await books.lookup(reference="5550001", invoice_date="2026-10-05", total=2185))["reference"]
    assert (reuse["count"], reuse["needs_acknowledgement"], reuse["twin"]["id"], reuse["invoice"]["id"]) == (1, True, only, only)

  async def test_finds_a_twin_older_than_the_newest_candidates_the_reference_read_returns_on_its_own_date(self, books: Books) -> None:
    # A supplier that has invoiced on the reference every day: 200 newer invoices fill the read.
    for i in range(200):
      await books.period(str(date(2026, 1, 1) + timedelta(days=i)), total=999)
    older = await books.period("2025-06-05", status="paid", paid_at=datetime(2025, 6, 20, 10, tzinfo=UTC), remaining_amount=0)
    reuse = (await books.lookup(reference="5550001", invoice_date="2025-06-05", total=2185))["reference"]
    assert (reuse["count"], reuse["needs_acknowledgement"], reuse["twin"]["id"], reuse["twin"]["payment"]["state"]) == (200, True, older, "paid")
    assert [read["day"] for read in books.reads_on_a_date()] == ["2025-06-05"]

  async def test_never_counts_the_invoice_just_registered_and_leaves_it_out_before_the_newest_candidates_are_cut(self, books: Books) -> None:
    for i in range(199):
      await books.period(str(date(2026, 1, 1) + timedelta(days=i)), total=999)
    older = await books.period("2025-06-05")
    registered = await books.period("2026-12-31", supplier_invoice_number="F-NEW")
    answer = await books.lookup(number="F-NEW", reference="5550001", invoice_date="2025-06-05", total=2185, exclude_invoice_id=registered)
    # Its own number is not a duplicate, and with it left out the 200 newest hold the twin.
    assert answer["number"] is None
    assert (answer["reference"]["count"], answer["reference"]["twin"]["id"]) == (200, older)
    assert [read["exclude"] for read in books.reads_of("supplier_invoices WHERE")] == [registered, registered]
    assert books.reads_on_a_date() == []

  async def test_asks_no_second_read_while_the_reference_read_holds_every_candidate(self, books: Books) -> None:
    await books.period("2026-09-05")
    await books.period("2026-10-05")
    assert (await books.lookup(reference="5550001", invoice_date="2026-12-05", total=2185))["reference"]["twin"] is None
    assert books.reads_on_a_date() == []

  async def test_looks_for_no_twin_without_both_the_date_and_the_amount(self, books: Books) -> None:
    await books.period("2026-09-05")
    await books.period("2026-10-05")
    assert (await books.lookup(reference="5550001", invoice_date="2026-10-05"))["reference"]["twin"] is None
    assert (await books.lookup(reference="5550001", total=2185))["reference"]["twin"] is None


class TestReadDuplicateNumberHolder:
  """What the 409 names."""

  async def test_the_invoice_with_the_number_whether_it_is_paid_what_is_left_and_the_verifikat_it_is_on(self, books: Books) -> None:
    entry = await books.voucher()
    holder = await books.add(supplier_invoice_number="EX-1042", registration_journal_entry_id=entry, **PAID)
    assert await books.holder() == {
      "id": holder,
      "supplier_invoice_number": "EX-1042",
      "status": "paid",
      "credit_note_id": None,
      "paid_at": "2026-10-28T09:12:00+00:00",
      "remaining_amount": 0,
      "voucher": {"journal_entry_id": entry, "label": "A71"},
    }

  async def test_names_the_live_re_issue_when_a_credited_original_carries_the_number_too(self, books: Books) -> None:
    await books.add(supplier_invoice_number="EX-1042", status="credited")
    reissue = await books.add(supplier_invoice_number="EX-1042", status="approved", remaining_amount=1250)
    holder = await books.holder()
    assert (holder["id"], holder["status"], holder["credit_note_id"]) == (reissue, "approved", None)
    assert (holder["paid_at"], holder["remaining_amount"]) == (None, 1250)

  async def test_a_credited_one_alone_names_its_credit_note_so_the_editor_can_offer_to_undo_the_crediting(self, books: Books) -> None:
    original = await books.add(supplier_invoice_number="EX-1042", status="credited")
    credit_note = await books.add(supplier_invoice_number="KR-1", is_credit_note=True, credited_invoice_id=UUID(original), status="reversed")
    holder = await books.holder()
    assert (holder["id"], holder["credit_note_id"], holder["voucher"]) == (original, credit_note, None)

  async def test_nothing_without_a_number_or_once_the_row_is_gone(self, books: Books) -> None:
    await books.add(supplier_invoice_number="EX-1042")
    assert await books.holder(None) is None
    assert await books.holder(f"gone-{uuid4()}") is None
