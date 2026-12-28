"""Port of src/lib/invoices/__tests__/link-credit-note.test.ts (43 cases), on real rows: an existing credit note linked to
the existing invoice it credits (crm#1852). The kundreskontra side of an ordinary credit and nothing else: every pair an
ordinary credit would have booked, and every pair that is not one credit of one invoice, is refused before a write. Under
kontantmetoden a paid original whose refund verifikat already booked the credit is linked to that verifikat instead, with
nothing booked.

"Refused" compares every row the link could write before and after. A change between the read and the write is made just
before the write it races."""

import json
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.events.bus import event_bus
from api.invoices import invoice_payment_row, issue_credit_note, link_credit_note
from api.invoices.link_credit_note import CreditLinked, CreditLinkRefusal, CreditRefundVoucher, link_credit_note_to_invoice
from api.tests.bookkeeping.reverse_entry_harness import replica
from api.tests.fixtures.pg import Seeded, insert_company, scalar, seed_company
from api.tests.invoicing.conftest import insert_customer, upsert_settings
from api.tests.salary.conftest import rename_table
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Row = dict[str, Any]

NOT_A_CREDIT_NOTE = "INVOICE_CREDIT_LINK_NOT_A_CREDIT_NOTE"
NOT_OPEN = "INVOICE_CREDIT_LINK_ORIGINAL_NOT_OPEN"
BOOKING = "INVOICE_CREDIT_LINK_BOOKING_REQUIRED"
VOUCHER = "INVOICE_CREDIT_LINK_VOUCHER_UNSUITABLE"
AMOUNT = "INVOICE_CREDIT_LINK_AMOUNT_MISMATCH"
RACE = CreditLinkRefusal("INVOICE_CREDIT_LINK_RACE")

# The refund that took the sale back: Dr 3001 + 2611 / Cr 1930.
REFUND_LINES = (("1930", "0", "12500"), ("3001", "10000", "0"), ("2611", "2500", "0"))
PAID_ORIGINAL: Row = {"status": "paid", "paid_amount": 12500, "remaining_amount": 0, "paid_at": "2026-01-20T12:00:00Z"}
# An imported credit note the provider showed neither as sent nor as booked.
DRAFT_CREDIT: Row = {"status": "draft", "remaining_amount": -12500, "invoice_date": "2026-02-10"}


def as_insert(table: str, values: Row) -> tuple[str, Row]:
  """An INSERT whose values are JSON, cast to the columns' own types."""
  columns = ", ".join(values)
  return f"INSERT INTO {table} ({columns}) SELECT {columns} FROM jsonb_populate_record(NULL::{table}, CAST(:row AS jsonb))", values


class World:
  def __init__(self, session: AsyncSession, seeded: Seeded, customer: str) -> None:
    self.session, self.s, self.customer = session, seeded, customer
    self.original_id, self.credit_id, self.voucher_id = str(uuid4()), str(uuid4()), str(uuid4())
    self.created: list[Any] = []

  async def add(self, table: str, **values: Any) -> str:
    values = {"id": str(uuid4()), **values}
    sql, row = as_insert(table, values)
    await replica(self.session, sql, row=json.dumps(row, default=str))
    return values["id"]

  async def invoice(self, invoice_id: str, **columns: Any) -> str:
    return await self.add(
      "invoices",
      **{
        "id": invoice_id,
        "user_id": self.s.user_id,
        "company_id": self.s.company_id,
        "customer_id": self.customer,
        "invoice_number": invoice_id[:8],
        "invoice_date": "2026-01-10",
        "due_date": "2026-02-10",
        "document_type": "invoice",
        "status": "overdue",
        "total": 12500,
        "paid_amount": 0,
        "remaining_amount": 12500,
        "currency": "SEK",
        "deduction_total": 0,
        "deduction_reclaimed_total": 0,
        "is_self_billed": False,
        "default_dimensions": {},
        "qr_mode": "auto",
        "created_at": "2026-01-10T00:00:00Z",
        "updated_at": "2026-01-10T00:00:00Z",
        **columns,
      },
    )

  async def pair(self, original: Row | None = None, credit: Row | None = None) -> "World":
    await self.invoice(self.original_id, **(original or {}))
    await self.invoice(self.credit_id, **{"status": "credited", "total": -12500, "remaining_amount": 0, **(credit or {})})
    return self

  async def refund_pair(self, original: Row | None = None, credit: Row | None = None, voucher: Row | None = None, lines: Any = REFUND_LINES) -> "World":
    await self.pair({**PAID_ORIGINAL, **(original or {})}, {**DRAFT_CREDIT, **(credit or {})})
    await self.add(
      "journal_entries",
      **{
        "id": self.voucher_id,
        "company_id": self.s.company_id,
        "user_id": self.s.user_id,
        "fiscal_period_id": self.s.fiscal_period_id,
        "voucher_series": "C",
        "voucher_number": 7,
        "entry_date": "2026-02-10",
        "description": "Återbetalning",
        "source_type": "import",
        "status": "posted",
        "created_at": "2026-02-10T00:00:00Z",
        "updated_at": "2026-02-10T00:00:00Z",
        "bank_booking_context": [],
        **(voucher or {}),
      },
    )
    await self.lines(lines)
    return self

  async def lines(self, lines: Any) -> None:
    await replica(self.session, "DELETE FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid)", je=self.voucher_id)
    for order, (account, debit, credit) in enumerate(lines):
      await replica(
        self.session,
        "INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, sort_order) VALUES (:je, :a, :d, :k, :o)",
        je=self.voucher_id,
        a=account,
        d=Decimal(debit),
        k=Decimal(credit),
        o=order,
      )

  async def run(self, *, dry_run: bool = False, voucher: bool = False) -> CreditLinked | CreditLinkRefusal:
    return await link_credit_note_to_invoice(
      self.session,
      company_id=self.s.company_id,
      user_id=self.s.user_id,
      credit_note_id=self.credit_id,
      invoice_id=self.original_id,
      journal_entry_id=self.voucher_id if voucher else None,
      dry_run=dry_run,
    )

  async def linked(self, **options: Any) -> CreditLinked:
    result = await self.run(**options)
    assert isinstance(result, CreditLinked), result
    return result

  async def snapshot(self) -> Any:
    return await scalar(
      self.session,
      """
        SELECT jsonb_build_array(
          (SELECT jsonb_agg(to_jsonb(i) ORDER BY i.id) FROM invoices i),
          (SELECT jsonb_agg(to_jsonb(p) ORDER BY p.id) FROM invoice_payments p),
          (SELECT count(*) FROM journal_entries))::text
      """,
    )

  async def refused(self, *, voucher: bool = False) -> CreditLinkRefusal:
    before = await self.snapshot()
    result = await self.run(voucher=voucher)
    assert isinstance(result, CreditLinkRefusal), result
    assert await self.snapshot() == before
    assert self.created == []
    return result

  async def row(self, invoice_id: str) -> Row:
    return dict((await self.session.execute(text("SELECT * FROM invoices WHERE id = CAST(:id AS uuid)"), {"id": invoice_id})).mappings().one())

  async def original(self) -> Row:
    return await self.row(self.original_id)

  async def credit(self) -> Row:
    return await self.row(self.credit_id)

  async def payments(self) -> list[Row]:
    rows = await self.session.execute(text("SELECT * FROM invoice_payments WHERE invoice_id = CAST(:id AS uuid)"), {"id": self.credit_id})
    return [dict(row) for row in rows.mappings()]


type NewWorld = Callable[[], Awaitable[World]]


@pytest_asyncio.fixture
async def new_world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> NewWorld:
  created: list[Any] = []
  real = event_bus.emit

  async def emit(evt: Any, **kwargs: Any) -> Any:
    created.append(evt)
    return await real(evt, **kwargs)

  monkeypatch.setattr(event_bus, "emit", emit)

  async def make() -> World:
    seeded = await seed_company(session)
    await upsert_settings(session, seeded.company_id, seeded.user_id, accounting_method="cash")
    world = World(session, seeded, str(await insert_customer(session, seeded.company_id, seeded.user_id)))
    world.created = created
    return world

  return make


@pytest_asyncio.fixture
async def world(new_world: NewWorld) -> World:
  return await new_world()


def before_the_link(monkeypatch: pytest.MonkeyPatch, change: Callable[[], Awaitable[None]]) -> None:
  real = link_credit_note._point_at_original

  async def raced(*args: Any) -> Any:
    await change()
    return await real(*args)

  monkeypatch.setattr(link_credit_note, "_point_at_original", raced)


def before_the_original(monkeypatch: pytest.MonkeyPatch, change: Callable[[], Awaitable[None]]) -> None:
  real = issue_credit_note.mark_original_invoice_credited

  async def raced(*args: Any) -> Any:
    await change()
    return await real(*args)

  monkeypatch.setattr(issue_credit_note, "mark_original_invoice_credited", raced)


async def cancel_original(world: World) -> None:
  await replica(world.session, "UPDATE invoices SET status = 'cancelled' WHERE id = CAST(:id AS uuid)", id=world.original_id)


@pytest.mark.asyncio
class TestTheLink:
  async def test_links_the_credit_note_moves_the_original_to_credited_and_books_nothing(self, world: World) -> None:
    await world.pair()
    result = await world.linked()
    assert (result.dry_run, result.credit_amount, result.open_amount, result.currency, result.journal_entry) == (False, 12500, 12500, "SEK", None)
    assert (result.original["status"], result.original["remaining_amount"]) == ("credited", 0)
    credit, original = await world.credit(), await world.original()
    assert (str(credit["credited_invoice_id"]), credit["status"], credit["journal_entry_id"], credit["paid_at"]) == (world.original_id, "sent", None, None)
    # Nothing is left to pay on the credited original (crm#1886).
    assert (original["status"], original["paid_amount"], original["remaining_amount"], original["journal_entry_id"]) == ("credited", 0, 0, None)
    assert await scalar(world.session, "SELECT count(*) FROM journal_entries") == 0
    assert await world.payments() == []

  @pytest.mark.parametrize("change", ["status = 'cancelled'", "journal_entry_id = gen_random_uuid()", "credited_invoice_id = gen_random_uuid()"])
  async def test_writes_the_link_as_a_compare_and_set_on_what_was_read(self, world: World, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    await world.pair()

    async def changed() -> None:
      await replica(world.session, f"UPDATE invoices SET {change} WHERE id = CAST(:id AS uuid)", id=world.credit_id)

    before_the_link(monkeypatch, changed)
    assert await world.run() == RACE
    assert (await world.original())["status"] == "overdue"

  async def test_emits_credit_note_created_with_the_linked_credit_note(self, world: World) -> None:
    await world.pair()
    await world.linked()
    [evt] = world.created
    payload = evt.payload
    assert evt.type == "credit_note.created"
    assert (payload.company_id, payload.user_id) == (str(world.s.company_id), str(world.s.user_id))
    assert (payload.credit_note["id"], payload.credit_note["credited_invoice_id"], payload.credit_note["status"]) == (
      world.credit_id,
      world.original_id,
      "sent",
    )

  async def test_links_a_credit_note_that_already_rests_at_sent_and_a_sent_original(self, world: World) -> None:
    await world.pair({"status": "sent"}, {"status": "sent"})
    await world.linked()
    assert (await world.original())["status"] == "credited"

  async def test_a_dry_run_checks_everything_and_writes_nothing(self, world: World) -> None:
    await world.pair()
    before = await world.snapshot()
    result = await world.linked(dry_run=True)
    assert (result.dry_run, result.credit_amount) == (True, 12500)
    assert await world.snapshot() == before
    assert world.created == []


@pytest.mark.asyncio
class TestRefusals:
  async def test_a_credit_note_or_an_invoice_that_does_not_exist_in_the_company(self, new_world: NewWorld) -> None:
    alone = await new_world()
    await alone.invoice(alone.original_id)
    assert await alone.refused() == CreditLinkRefusal("INVOICE_NOT_FOUND", {"missing": "credit_note"})
    alone = await new_world()
    await alone.invoice(alone.credit_id, status="credited", total=-12500)
    assert await alone.refused() == CreditLinkRefusal("INVOICE_NOT_FOUND", {"missing": "invoice"})
    foreign = await new_world()
    await foreign.pair({"company_id": await insert_company(foreign.session, foreign.s.user_id)})
    assert await foreign.refused() == CreditLinkRefusal("INVOICE_NOT_FOUND", {"missing": "invoice"})

  async def test_the_same_document_twice(self, world: World) -> None:
    await world.pair()
    world.original_id = world.credit_id
    assert await world.refused() == CreditLinkRefusal(NOT_OPEN, {"reason": "same_document"})

  async def test_a_different_customer_or_no_customer(self, new_world: NewWorld) -> None:
    world = await new_world()
    await world.pair({}, {"customer_id": await insert_customer(world.session, world.s.company_id, world.s.user_id, "Annan AB")})
    assert await world.refused() == CreditLinkRefusal("INVOICE_CREDIT_LINK_CUSTOMER_MISMATCH")
    nobody = await (await new_world()).pair({"customer_id": None}, {"customer_id": None})
    assert await nobody.refused() == CreditLinkRefusal("INVOICE_CREDIT_LINK_CUSTOMER_MISMATCH")

  async def test_a_different_currency_and_a_foreign_pair_at_different_rates(self, new_world: NewWorld) -> None:
    code = "INVOICE_CREDIT_LINK_CURRENCY_MISMATCH"
    world = await (await new_world()).pair({}, {"currency": "EUR", "exchange_rate": 11.2})
    assert await world.refused() == CreditLinkRefusal(code, {"reason": "currency"})
    world = await (await new_world()).pair({"currency": "EUR", "exchange_rate": 11.2}, {"currency": "EUR", "exchange_rate": 11.5})
    assert await world.refused() == CreditLinkRefusal(code, {"reason": "exchange_rate"})

  async def test_a_null_currency_reads_as_kronor_on_both_sides(self, world: World) -> None:
    await world.pair({"currency": None}, {"currency": "SEK"})
    assert (await world.linked()).currency == "SEK"

  @pytest.mark.parametrize(("total", "reason", "credit"), [(-12500.01, "exceeds_open_amount", Decimal("12500.01")), (-5000, "partial_credit", Decimal(5000))])
  async def test_a_credit_that_is_not_what_the_invoice_asks_for(self, world: World, total: float, reason: str, credit: Decimal) -> None:
    await world.pair({}, {"total": total})
    assert await world.refused() == CreditLinkRefusal(AMOUNT, {"reason": reason, "credit_amount": credit, "open_amount": Decimal(12500)})

  async def test_a_credit_note_that_is_already_linked_to_this_invoice_or_another(self, new_world: NewWorld) -> None:
    code = "INVOICE_CREDIT_LINK_ALREADY_LINKED"
    world = await new_world()
    await world.pair({}, {"credited_invoice_id": world.original_id})
    assert await world.refused() == CreditLinkRefusal(code, {"credited_invoice_id": world.original_id, "same_invoice": True})
    other = str(uuid4())
    world = await (await new_world()).pair({}, {"credited_invoice_id": other})
    assert await world.refused() == CreditLinkRefusal(code, {"credited_invoice_id": other, "same_invoice": False})

  @pytest.mark.parametrize(
    ("credit", "details"),
    [
      ({"total": 12500}, {"reason": "not_negative"}),
      ({"document_type": "proforma"}, {"reason": "not_an_invoice"}),
      ({"status": "draft"}, {"reason": "status", "status": "draft"}),
      ({"status": "cancelled"}, {"reason": "status", "status": "cancelled"}),
      ({"status": "paid"}, {"reason": "status", "status": "paid"}),
      ({"paid_amount": -12500}, {"reason": "refunded"}),
    ],
  )
  async def test_a_document_that_is_not_an_issued_unused_credit_note(self, world: World, credit: Row, details: Row) -> None:
    await world.pair({}, credit)
    assert await world.refused() == CreditLinkRefusal(NOT_A_CREDIT_NOTE, details)

  @pytest.mark.parametrize(
    ("original", "details"),
    [
      *[({"status": status}, {"reason": "status", "status": status}) for status in ("draft", "cancelled", "credited", "written_off")],
      ({"document_type": "proforma"}, {"reason": "not_an_invoice"}),
      ({"total": -100}, {"reason": "is_credit_note"}),
    ],
  )
  async def test_an_original_that_is_not_an_issued_sales_invoice_still_to_be_credited(self, world: World, original: Row, details: Row) -> None:
    await world.pair(original)
    assert await world.refused() == CreditLinkRefusal(NOT_OPEN, details)

  async def test_an_original_that_already_carries_a_credit_note(self, new_world: NewWorld) -> None:
    world = await (await new_world()).pair()
    await world.invoice(str(uuid4()), status="sent", total=-12500, credited_invoice_id=world.original_id)
    assert await world.refused() == CreditLinkRefusal(NOT_OPEN, {"reason": "has_credit_note"})
    # A cancelled credit note credits nothing.
    world = await (await new_world()).pair()
    await world.invoice(str(uuid4()), status="cancelled", total=-12500, credited_invoice_id=world.original_id)
    await world.linked()

  @pytest.mark.parametrize("stored", [True, False])
  async def test_faktureringsmetoden_also_when_no_method_is_stored(self, world: World, stored: bool) -> None:
    await world.pair()
    if stored:
      await upsert_settings(world.session, world.s.company_id, world.s.user_id, accounting_method="accrual")
    else:
      await replica(world.session, "DELETE FROM company_settings WHERE company_id = :c", c=world.s.company_id)
    assert await world.refused() == CreditLinkRefusal(BOOKING, {"reason": "accrual_method"})

  @pytest.mark.parametrize(
    "original",
    [
      {"journal_entry_id": str(uuid4())},
      {"status": "paid", "paid_amount": 12500},
      {"status": "partially_paid", "paid_amount": 2500},
      {"paid_at": "2026-01-15T00:00:00Z"},
      {"paid_amount": 0.01},
    ],
  )
  async def test_an_original_with_a_verifikat_or_a_payment(self, world: World, original: Row) -> None:
    await world.pair(original)
    assert await world.refused() == CreditLinkRefusal(BOOKING, {"reason": "original_paid_or_booked"})

  async def test_a_credit_note_with_a_verifikat(self, world: World) -> None:
    await world.pair({}, {"journal_entry_id": str(uuid4())})
    assert await world.refused() == CreditLinkRefusal(BOOKING, {"reason": "credit_note_booked"})

  @pytest.mark.parametrize(("original", "credit"), [({"deduction_total": 3000}, {}), ({}, {"deduction_total": 3000})])
  async def test_rot_rut_on_either_document(self, world: World, original: Row, credit: Row) -> None:
    """The schema refuses a negative deduction_total, so the credit note's is positive here."""
    await world.pair(original, credit)
    assert await world.refused() == CreditLinkRefusal(BOOKING, {"reason": "rot_rut"})

  async def test_an_original_with_a_kundforlust_decision(self, world: World) -> None:
    await world.pair()
    await replica(
      world.session,
      """
        INSERT INTO invoice_write_offs (id, company_id, invoice_id, kind, entry_date, amount, net_amount, journal_entry_id, reason)
        VALUES (gen_random_uuid(), :c, :i, 'doubtful', DATE '2026-02-20', 12500, 12500, gen_random_uuid(), 'Konkurs')
      """,
      c=world.s.company_id,
      i=world.original_id,
    )
    assert await world.refused() == CreditLinkRefusal(BOOKING, {"reason": "customer_loss_decision"})

  async def test_a_failed_read(self, world: World) -> None:
    await world.pair()
    await rename_table(world.session, "invoices")
    result = await world.run()
    assert isinstance(result, CreditLinkRefusal)
    assert result.code == "DB_ERROR"
    assert result.cause == {"message": 'relation "invoices" does not exist', "code": "42P01"}


@pytest.mark.asyncio
class TestRaces:
  async def test_a_credit_note_linked_by_someone_else_is_left_as_it_is(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.pair()
    other = str(uuid4())

    async def link_elsewhere() -> None:
      await replica(world.session, "UPDATE invoices SET credited_invoice_id = :o WHERE id = :id", o=other, id=world.credit_id)

    before_the_link(monkeypatch, link_elsewhere)
    assert await world.run() == RACE
    credit = await world.credit()
    assert (str(credit["credited_invoice_id"]), credit["status"]) == (other, "credited")
    assert (await world.original())["status"] == "overdue"
    assert world.created == []

  async def test_an_original_that_changed_before_its_status_write_gets_the_link_undone(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.pair()
    before_the_original(monkeypatch, lambda: cancel_original(world))
    assert await world.run() == RACE
    credit = await world.credit()
    assert (credit["credited_invoice_id"], credit["status"]) == (None, "credited")
    assert (await world.original())["status"] == "cancelled"
    assert world.created == []

  # Not in the original suite: the code decides whether the caller is told to retry (_TRANSIENT_SQLSTATES).
  @pytest.mark.parametrize("voucher", [False, True])
  async def test_a_database_error_on_the_original_keeps_its_sqlstate_and_undoes_the_link(self, world: World, voucher: bool) -> None:
    await (world.refund_pair() if voucher else world.pair())
    await world.session.execute(
      text("CREATE FUNCTION pg_temp.busy() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'lock timeout' USING ERRCODE = '55P03'; END $$")
    )
    await world.session.execute(
      text(f"CREATE TRIGGER a_busy BEFORE UPDATE ON invoices FOR EACH ROW WHEN (NEW.id = '{world.original_id}') EXECUTE FUNCTION pg_temp.busy()")
    )
    before = await world.credit()
    assert await world.run(voucher=voucher) == CreditLinkRefusal("DB_ERROR", cause={"message": "lock timeout", "code": "55P03"})
    credit = await world.credit()
    assert (credit["credited_invoice_id"], credit["status"], credit["journal_entry_id"]) == (None, before["status"], None)
    assert (await world.original())["status"] == ("paid" if voucher else "overdue")
    assert await world.payments() == []
    assert world.created == []

  async def test_the_credit_cap_of_the_schema_refusing_the_pair_is_an_amount_refusal(self, world: World) -> None:
    await world.pair()
    await world.session.execute(
      text("CREATE FUNCTION pg_temp.cap() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'cap' USING ERRCODE = '23514'; END $$")
    )
    await world.session.execute(text("CREATE TRIGGER a_cap BEFORE UPDATE ON invoices FOR EACH ROW EXECUTE FUNCTION pg_temp.cap()"))
    assert await world.refused() == CreditLinkRefusal(AMOUNT, {"reason": "credit_cap", "credit_amount": Decimal(12500), "open_amount": Decimal(12500)})


@pytest.mark.asyncio
class TestACreditAlreadyBookedByItsRefund:
  async def test_links_the_pair_to_the_verifikat_records_the_refund_and_books_nothing(self, world: World) -> None:
    await world.refund_pair()
    result = await world.linked(voucher=True)
    assert (result.dry_run, result.credit_amount, result.open_amount) == (False, 12500, 0)
    assert result.journal_entry == CreditRefundVoucher(world.voucher_id, "2026-02-10", "C7")
    # The credit note carries the verifikat as its own (nothing books it again) and is settled by it, as one issued and
    # refunded here.
    credit, original = await world.credit(), await world.original()
    assert (str(credit["credited_invoice_id"]), credit["status"], str(credit["journal_entry_id"]), credit["paid_amount"]) == (
      world.original_id,
      "sent",
      world.voucher_id,
      -12500,
    )
    assert credit["paid_at"].isoformat() == "2026-02-10T12:00:00+00:00"
    assert (original["status"], original["paid_amount"], original["remaining_amount"]) == ("credited", 12500, 0)
    # The refund's date and verifikat, as the refund door records one.
    [payment] = await world.payments()
    assert (str(payment["payment_date"]), payment["amount"], str(payment["journal_entry_id"]), payment["source"], payment["link_basis"]) == (
      "2026-02-10",
      -12500,
      world.voucher_id,
      "link",
      "user_confirmed",
    )
    assert await scalar(world.session, "SELECT count(*) FROM journal_entries") == 1
    assert len(world.created) == 1

  async def test_links_a_credit_note_that_rests_at_sent_too(self, world: World) -> None:
    await world.refund_pair({}, {"status": "sent"})
    await world.linked(voucher=True)
    credit = await world.credit()
    assert (credit["status"], str(credit["journal_entry_id"])) == ("sent", world.voucher_id)

  async def test_reads_a_debit_on_an_account_the_original_posts_to_as_the_sale_taken_back(self, world: World) -> None:
    await world.refund_pair(lines=(("1930", "0", "12500"), ("2420", "12500", "0")))
    assert await world.refused(voucher=True) == CreditLinkRefusal(VOUCHER, {"reason": "no_sale_reversal"})
    await replica(
      world.session,
      """
        INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, revenue_account)
        VALUES (:i, 0, 'Förskott', 1, 'st', 12500, 12500, '2420')
      """,
      i=world.original_id,
    )
    await world.linked(voucher=True)

  async def test_a_dry_run_checks_the_verifikat_too_and_writes_nothing(self, world: World) -> None:
    await world.refund_pair()
    before = await world.snapshot()
    result = await world.linked(dry_run=True, voucher=True)
    assert result.dry_run
    assert result.journal_entry is not None
    assert result.journal_entry.id == world.voucher_id
    assert await world.snapshot() == before

  async def test_without_the_verifikat_the_paid_original_is_still_refused_and_a_draft_is_not_linkable(self, new_world: NewWorld) -> None:
    world = await (await new_world()).refund_pair({}, {"status": "sent"})
    assert await world.refused() == CreditLinkRefusal(BOOKING, {"reason": "original_paid_or_booked"})
    world = await (await new_world()).refund_pair()
    assert await world.refused() == CreditLinkRefusal(NOT_A_CREDIT_NOTE, {"reason": "status", "status": "draft"})

  @pytest.mark.parametrize("stored", [True, False])
  async def test_refuses_faktureringsmetoden_also_when_no_method_is_stored(self, world: World, stored: bool) -> None:
    await world.refund_pair()
    if stored:
      await upsert_settings(world.session, world.s.company_id, world.s.user_id, accounting_method="accrual")
    else:
      await replica(world.session, "DELETE FROM company_settings WHERE company_id = :c", c=world.s.company_id)
    assert await world.refused(voucher=True) == CreditLinkRefusal(VOUCHER, {"reason": "accrual_method"})

  @pytest.mark.parametrize(
    "original",
    [
      {"status": "overdue", "paid_amount": 0, "remaining_amount": 12500, "paid_at": None},
      {"status": "partially_paid", "paid_amount": 2500, "remaining_amount": 10000},
      # Marked paid, with an amount still open.
      {"paid_amount": 12000, "remaining_amount": 500},
    ],
  )
  async def test_refuses_an_original_not_paid_in_full_nothing_went_back(self, world: World, original: Row) -> None:
    await world.refund_pair(original)
    assert await world.refused(voucher=True) == CreditLinkRefusal(VOUCHER, {"reason": "original_not_paid"})

  async def test_refuses_a_foreign_pair(self, world: World) -> None:
    eur = {"currency": "EUR", "exchange_rate": 11.2}
    await world.refund_pair(eur, eur)
    assert await world.refused(voucher=True) == CreditLinkRefusal(VOUCHER, {"reason": "foreign_currency"})

  @pytest.mark.parametrize(
    ("credit", "refusal"),
    [
      ({"status": "credited"}, CreditLinkRefusal(NOT_A_CREDIT_NOTE, {"reason": "status", "status": "credited"})),
      ({"invoice_number": " "}, CreditLinkRefusal(NOT_A_CREDIT_NOTE, {"reason": "status", "status": "draft"})),
      # A draft names no verifikat in the schema, so the one with its own is sent.
      ({"status": "sent", "journal_entry_id": str(uuid4())}, CreditLinkRefusal(BOOKING, {"reason": "credit_note_booked"})),
    ],
  )
  async def test_refuses_a_settled_unnumbered_or_booked_credit_note(self, world: World, credit: Row, refusal: CreditLinkRefusal) -> None:
    await world.refund_pair({}, credit)
    assert await world.refused(voucher=True) == refusal

  async def test_refuses_a_partial_credit_of_the_paid_invoice(self, world: World) -> None:
    await world.refund_pair({}, {"total": -5000})
    assert await world.refused(voucher=True) == CreditLinkRefusal(
      AMOUNT, {"reason": "partial_credit", "credit_amount": Decimal(5000), "open_amount": Decimal(12500)}
    )

  async def test_refuses_a_verifikat_that_is_missing(self, new_world: NewWorld) -> None:
    world = await (await new_world()).refund_pair()
    world.voucher_id = str(uuid4())
    assert await world.refused(voucher=True) == CreditLinkRefusal(VOUCHER, {"reason": "not_found"})
    world = await new_world()
    await world.refund_pair(voucher={"company_id": await insert_company(world.session, world.s.user_id)})
    assert await world.refused(voucher=True) == CreditLinkRefusal(VOUCHER, {"reason": "not_found"})

  @pytest.mark.parametrize(
    "voucher", [{"status": "cancelled"}, {"reversed_by_id": str(uuid4())}, {"source_type": "storno"}, {"source_type": "opening_balance"}]
  )
  async def test_refuses_a_verifikat_not_posted_reversed_a_storno_or_an_ingaende_balans(self, world: World, voucher: Row) -> None:
    await world.refund_pair(voucher=voucher)
    assert await world.refused(voucher=True) == CreditLinkRefusal(VOUCHER, {"reason": "not_posted"})

  @pytest.mark.parametrize(
    "lines",
    [
      (("1930", "0", "12000"), ("3001", "12000", "0")),
      # Dr 1510 / Cr 1930: the refund of a credit booked on 1510 elsewhere.
      (("1930", "0", "12500"), ("1510", "12500", "0")),
      # What left 19xx is read net of a 19xx debit on the same verifikat.
      (("1930", "0", "12500"), ("1931", "500", "0"), ("3001", "9600", "0"), ("2611", "2400", "0")),
    ],
  )
  async def test_refuses_a_verifikat_that_does_not_pay_the_whole_credit_back_or_touches_kundfordringar(self, world: World, lines: Any) -> None:
    await world.refund_pair(lines=lines)
    assert await world.refused(voucher=True) == CreditLinkRefusal(VOUCHER, {"reason": "not_a_refund"})

  @pytest.mark.parametrize(
    "lines",
    [
      # A loan repaid.
      (("1930", "0", "12500"), ("2893", "12500", "0")),
      # A cost paid that happens to debit the öresavrundning.
      (("1930", "0", "12500"), ("3740", "0.25", "0"), ("6110", "12499.75", "0")),
      # A sale taken back beside a cost.
      (("1930", "0", "12500"), ("3001", "10000", "0"), ("2611", "2000", "0"), ("6570", "500", "0")),
    ],
  )
  async def test_refuses_a_verifikat_that_takes_back_no_sale_or_does_more_than_that(self, world: World, lines: Any) -> None:
    await world.refund_pair(lines=lines)
    assert await world.refused(voucher=True) == CreditLinkRefusal(VOUCHER, {"reason": "no_sale_reversal"})

  @pytest.mark.parametrize(
    ("credit", "voucher", "reason"),
    [
      ({}, {"entry_date": "2999-01-01"}, "future_date"),
      # Owed back on the year's last day: the year-end booking needs it unlinked.
      ({"invoice_date": "2025-12-15"}, {}, "other_fiscal_year"),
      ({}, {"fiscal_period_id": str(uuid4())}, "other_fiscal_year"),
    ],
  )
  async def test_refuses_a_verifikat_dated_ahead_of_today_or_in_another_rakenskapsar(self, world: World, credit: Row, voucher: Row, reason: str) -> None:
    await world.refund_pair({}, credit, voucher)
    assert await world.refused(voucher=True) == CreditLinkRefusal(VOUCHER, {"reason": reason})

  @pytest.mark.parametrize("user", ["invoice_payments", "supplier_invoice_payments", "invoices"])
  async def test_refuses_a_verifikat_another_document_already_uses(self, world: World, user: str) -> None:
    await world.refund_pair()
    if user == "invoices":
      await world.invoice(str(uuid4()), journal_entry_id=world.voucher_id)
    else:
      document = "invoice_id" if user == "invoice_payments" else "supplier_invoice_id"
      await replica(
        world.session,
        f"INSERT INTO {user} (user_id, company_id, {document}, payment_date, amount, journal_entry_id) VALUES (:u, :c, :i, DATE '2026-02-10', 1, :je)",
        u=world.s.user_id,
        c=world.s.company_id,
        i=str(uuid4()),
        je=world.voucher_id,
      )
    assert await world.refused(voucher=True) == CreditLinkRefusal(VOUCHER, {"reason": "in_use"})


@pytest.mark.asyncio
class TestRacesWithARefund:
  async def assert_as_it_was(self, world: World) -> None:
    credit = await world.credit()
    assert (credit["credited_invoice_id"], credit["status"], credit["journal_entry_id"], credit["paid_amount"], credit["paid_at"]) == (
      None,
      "draft",
      None,
      0,
      None,
    )

  async def test_a_refund_row_that_cannot_be_written_puts_the_credit_note_back(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.refund_pair()

    async def refuse(*_args: Any) -> Row:
      return {"ok": False, "error": "duplicate", "code": "23505"}

    monkeypatch.setattr(invoice_payment_row, "record_invoice_payment_row", refuse)
    assert await world.run(voucher=True) == CreditLinkRefusal("DB_ERROR", cause={"message": "duplicate", "code": "23505"})
    await self.assert_as_it_was(world)
    assert (await world.original())["status"] == "paid"
    assert world.created == []

  async def test_an_original_that_changed_before_its_status_write_removes_the_refund_row_and_the_link(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await world.refund_pair()
    before_the_original(monkeypatch, lambda: cancel_original(world))
    assert await world.run(voucher=True) == RACE
    assert await world.payments() == []
    await self.assert_as_it_was(world)

  async def test_a_refund_row_that_cannot_be_removed_keeps_the_credit_note_settled_by_it(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.refund_pair()
    before_the_original(monkeypatch, lambda: cancel_original(world))

    async def stranded(*_args: Any) -> bool:
      return False

    monkeypatch.setattr(invoice_payment_row, "remove_invoice_payment_row", stranded)
    assert await world.run(voucher=True) == RACE
    credit = await world.credit()
    assert (str(credit["credited_invoice_id"]), credit["status"], str(credit["journal_entry_id"]), credit["paid_amount"]) == (
      world.original_id,
      "sent",
      world.voucher_id,
      -12500,
    )
    assert len(await world.payments()) == 1
