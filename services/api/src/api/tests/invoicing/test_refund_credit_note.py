"""Port of src/lib/invoices/__tests__/refund-credit-note.test.ts (27 cases, the parametrized one counted once). The TS mocked
the posting port, the period lock and the payment-row writer and queued a Supabase answer per read; here the credit note, its
original and their verifikat are rows, the refund runs the real engine, and what it wrote is read back from the ledger."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import posting_port
from api.bookkeeping.rows import pg_row
from api.invoices import credit_note_booked_ore
from api.invoices.credit_note_refund_plan import RefundRefusal
from api.invoices.refund_credit_note import RefundLines, RefundRecorded, build_credit_note_refund_lines, describe_refund_failure, refund_credit_note
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry
from api.tests.invoicing.conftest import insert_customer, insert_invoice
from api.tests.invoicing.deferred_invoices import deferring_company
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

D = Decimal

# A kreditfaktura of 10 500 in whole kronor.
CREDIT_LINES = (Line("1510", credit_amount=10500), Line("3001", debit_amount=8400), Line("2611", debit_amount=2100))
CREDIT_AMOUNTS = {"subtotal": D(8400), "vat_amount": D(2100), "total": D(10500)}
# A credit of 999,75 whose verifikat mirrors an original issued at the rounded "Att betala": the customer paid 1 000 for the
# original, and 1510 carries -1 000 for the credit.
ORE_LINES = (
  Line("1510", credit_amount=1000),
  Line("3001", debit_amount=D("799.8")),
  Line("2611", debit_amount=D("199.95")),
  Line("3740", debit_amount=D("0.25")),
)
EXACT_ORE_LINES = (Line("1510", credit_amount=D("999.75")), Line("3001", debit_amount=D("799.8")), Line("2611", debit_amount=D("199.95")))
ORE_AMOUNTS = {"subtotal": D("799.8"), "vat_amount": D("199.95"), "total": D("999.75")}
# A credit rounded down: Cr 1510 1 000 / Cr 3740 0,25 on 1 000,25.
DOWN_LINES = (
  Line("1510", credit_amount=1000),
  Line("3001", debit_amount=D("800.2")),
  Line("2611", debit_amount=D("200.05")),
  Line("3740", credit_amount=D("0.25")),
)
DOWN_AMOUNTS = {"subtotal": D("800.2"), "vat_amount": D("200.05"), "total": D("1000.25")}


def own_rows(amount: Any, debit: str = "1510", credit: str = "1930") -> list[dict[str, Any]]:
  """The person's own rows: `amount` from `debit` to `credit`."""
  return [
    {"account_number": debit, "debit_amount": D(str(amount)), "credit_amount": D(0)},
    {"account_number": credit, "debit_amount": D(0), "credit_amount": D(str(amount))},
  ]


class World:
  """The credit note KR-7 of 2026-10-11, its original paid by the customer, and what the refund writes."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.period: UUID
    self.verifikat: UUID
    self.note_id: UUID
    self.voucher_number = 0

  async def entry(self, lines: Sequence[Line], **columns: Any) -> UUID:
    self.voucher_number += 1
    values = {"voucher_number": self.voucher_number, "entry_date": date(2026, 10, 11), "source_type": "credit_note", **columns}
    return await insert_posted_journal_entry(self.session, Seeded(self.user.id, self.company, self.period), lines=lines, **values)

  async def credit(self, lines: Sequence[Line], amounts: dict[str, Decimal], *, original_paid: Any = None) -> None:
    """The credit note over its verifikat; the original is paid in full unless `original_paid` says otherwise."""
    self.period = await self.scalar("SELECT id FROM fiscal_periods WHERE company_id = :c", c=self.company)
    customer = await insert_customer(self.session, self.company, self.user.id, "Kund AB")
    paid = amounts["total"] if original_paid is None else D(original_paid)
    original = await insert_invoice(
      self.session,
      self.company,
      self.user.id,
      status="credited",
      invoice_number="7",
      customer_id=customer,
      invoice_date=date(2026, 9, 1),
      paid_amount=paid,
      remaining_amount=amounts["total"] - paid,
      **amounts,
    )
    self.verifikat = await self.entry(lines)
    self.note_id = await insert_invoice(
      self.session,
      self.company,
      self.user.id,
      status="sent",
      invoice_number="KR-7",
      customer_id=customer,
      invoice_date=date(2026, 10, 11),
      credited_invoice_id=original,
      journal_entry_id=self.verifikat,
      remaining_amount=0,
      **{name: -value for name, value in amounts.items()},
    )

  async def scalar(self, sql: str, **params: Any) -> Any:
    return (await self.session.execute(text(sql), params)).scalar_one()

  async def rows(self, sql: str, **params: Any) -> list[dict[str, Any]]:
    return [dict(row) for row in (await self.session.execute(text(sql), params)).mappings()]

  async def note(self) -> dict[str, Any]:
    (row,) = await self.rows("SELECT * FROM invoices WHERE id = :id", id=self.note_id)
    return {**pg_row(row), "customer": {"name": "Kund AB"}}

  async def refund(self, refund_date: str = "2026-10-26", account: str = "1930", **params: Any) -> RefundRecorded | RefundRefusal:
    note = params.pop("credit_note", None) or await self.note()
    return await refund_credit_note(
      self.session, self.company, self.user.id, credit_note=note, refund_date=refund_date, settlement_account_number=account, **params
    )

  async def recorded(self, *args: Any, **params: Any) -> RefundRecorded:
    result = await self.refund(*args, **params)
    assert isinstance(result, RefundRecorded), result
    return result

  async def refused(self, *args: Any, **params: Any) -> RefundRefusal:
    """The refusal, and nothing written for it: no refund verifikat, no payment row, the credit note untouched."""
    before = await self.written()
    result = await self.refund(*args, **params)
    assert isinstance(result, RefundRefusal), result
    assert await self.written() == before
    return result

  async def refund_entries(self) -> list[dict[str, Any]]:
    return await self.rows("SELECT * FROM journal_entries WHERE company_id = :c AND source_type = 'invoice_paid' ORDER BY created_at", c=self.company)

  async def lines(self, entry_id: str | None) -> list[tuple[str, Decimal, Decimal]]:
    rows = await self.rows(
      "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) ORDER BY sort_order", e=entry_id
    )
    return [(row["account_number"], row["debit_amount"], row["credit_amount"]) for row in rows]

  async def payments(self) -> list[dict[str, Any]]:
    return await self.rows("SELECT * FROM invoice_payments WHERE company_id = :c AND invoice_id = :i", c=self.company, i=self.note_id)

  async def written(self) -> tuple[Any, ...]:
    note = await self.note()
    return len(await self.refund_entries()), len(await self.payments()), note["paid_amount"], note["paid_at"], note["status"]


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  await deferring_company(session, monkeypatch, company, user)
  return World(session, company, user)


@pytest_asyncio.fixture
async def paid(world: World) -> World:
  """The credit of 10 500, its original paid in full."""
  await world.credit(CREDIT_LINES, CREDIT_AMOUNTS)
  return world


@pytest_asyncio.fixture
async def ore(world: World) -> World:
  """The credit of 999,75 whose verifikat booked the öresavrundning, its original paid in full."""
  await world.credit(ORE_LINES, ORE_AMOUNTS)
  return world


@pytest_asyncio.fixture
async def down(world: World) -> World:
  """The credit of 1 000,25 whose verifikat rounded down, its original paid in full."""
  await world.credit(DOWN_LINES, DOWN_AMOUNTS)
  return world


@pytest.mark.asyncio
class TestRefundCreditNote:
  async def test_refuses_a_refund_dated_ahead_of_today_before_it_reads_anything_the_dry_run_included(
    self, paid: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    note = await paid.note()

    async def execute(*_: Any, **__: Any) -> Any:
      raise AssertionError("read")

    with monkeypatch.context() as patched:
      patched.setattr(paid.session, "execute", execute)
      for dry_run in (False, True):
        result = await paid.refund("2099-01-01", credit_note=note, dry_run=dry_run)
        assert isinstance(result, RefundRefusal)
        assert result.code == "PAYMENT_DATE_IN_FUTURE"
        details = result.details or {}
        assert (details["field"], details["attempted"]) == ("payment_date", "2099-01-01")
    assert await paid.refund_entries() == []

  async def test_books_1510_against_the_bank_for_what_the_customer_has_tillgodo_and_records_it_on_the_credit_note(self, paid: World) -> None:
    result = await paid.recorded()
    assert (result.dry_run, result.amount, result.owed_after, result.paid_amount, result.refunded_at) == (False, 10500, 0, -10500, "2026-10-26T12:00:00Z")
    (entry,) = await paid.refund_entries()
    assert (str(entry["id"]), entry["status"], entry["entry_date"], entry["source_id"], entry["fiscal_period_id"], entry["description"]) == (
      result.journal_entry_id,
      "posted",
      date(2026, 10, 26),
      paid.note_id,
      paid.period,
      "Återbetalning kreditfaktura KR-7, Kund AB",
    )
    assert await paid.lines(result.journal_entry_id) == [("1510", 10500, 0), ("1930", 0, 10500)]
    # The sub-ledger row carries the refund as a negative amount on the credit note.
    (payment,) = await paid.payments()
    assert (payment["amount"], payment["payment_date"], str(payment["journal_entry_id"]), payment["source"]) == (
      -10500,
      date(2026, 10, 26),
      result.journal_entry_id,
      "manual",
    )
    # Its status never moves: credit notes stay out of the payment states.
    note = await paid.note()
    assert (note["paid_amount"], note["paid_at"][:19], note["status"]) == (-10500, "2026-10-26T12:00:00", "sent")

  async def test_refunds_only_what_was_paid_on_a_part_paid_original(self, world: World) -> None:
    await world.credit(CREDIT_LINES, CREDIT_AMOUNTS, original_paid=4000)
    result = await world.recorded()
    assert (result.amount, result.paid_amount) == (4000, -4000)

  async def test_refuses_when_nothing_is_owed_and_writes_nothing(self, world: World) -> None:
    await world.credit(CREDIT_LINES, CREDIT_AMOUNTS, original_paid=0)
    assert (await world.refused()).code == "CREDIT_NOTE_REFUND_NOTHING_OWED"

  async def test_refuses_when_a_hand_booked_verifikat_already_debits_1510_with_the_amount_unless_forced(self, paid: World) -> None:
    by_hand = (Line("1510", debit_amount=10500), Line("1930", credit_amount=10500))
    # Outside the guard: more than a week before the credit note, another source, another amount, another account.
    await paid.entry(by_hand, source_type="manual", entry_date=date(2026, 10, 3))
    await paid.entry(by_hand, source_type="import", entry_date=date(2026, 10, 20))
    await paid.entry((Line("1510", debit_amount=10499), Line("1930", credit_amount=10499)), source_type="manual", entry_date=date(2026, 10, 20))
    await paid.entry((Line("3001", debit_amount=10500), Line("1930", credit_amount=10500)), source_type="manual", entry_date=date(2026, 10, 20))
    # The outgoing bank row categorised to 1510, a week to the day before the credit note.
    manual = await paid.entry(by_hand, source_type="manual", entry_date=date(2026, 10, 4), voucher_number=1077)
    async with replica(paid.session):
      await paid.session.execute(text("UPDATE journal_entries SET source_type = 'bank_transaction' WHERE id = :id"), {"id": manual})

    refusal = await paid.refused()
    assert refusal.code == "CREDIT_NOTE_REFUND_LIKELY_BOOKED"
    assert refusal.details == {
      "amount": 10500,
      "candidates": [{"journal_entry_id": str(manual), "entry_date": "2026-10-04", "voucher": "A1077", "source_type": "bank_transaction"}],
    }
    assert (await paid.recorded(force=True)).journal_entry_id is not None

  async def test_ignores_a_matching_verifikat_that_a_payment_row_already_claims(self, paid: World) -> None:
    claimed = await paid.entry((Line("1510", debit_amount=10500), Line("1930", credit_amount=10500)), source_type="manual", entry_date=date(2026, 10, 20))
    assert (await paid.refused()).code == "CREDIT_NOTE_REFUND_LIKELY_BOOKED"
    other = await insert_invoice(paid.session, paid.company, paid.user.id, status="sent", invoice_number="8")
    async with replica(paid.session):
      await paid.session.execute(
        text("""INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
                VALUES (:u, :c, :i, '2026-10-20', -10500, 'SEK', :je)"""),
        {"u": paid.user.id, "c": paid.company, "i": other, "je": claimed},
      )
    await paid.recorded()

  async def test_refuses_a_locked_refund_date_before_anything_is_written(self, paid: World) -> None:
    await paid.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": paid.period})
    refusal = await paid.refused("2026-01-15")
    assert (refusal.code, refusal.details) == ("PERIOD_LOCKED", {"payment_date": "2026-01-15", "reason": "period_locked_at_set"})

  async def test_plans_without_writing_on_a_dry_run(self, paid: World) -> None:
    before = await paid.written()
    result = await paid.recorded(account="1931", dry_run=True)
    assert (result.dry_run, result.amount, result.journal_entry_id) == (True, 10500, None)
    assert [line["account_number"] for line in result.lines] == ["1510", "1931"]
    assert await paid.written() == before

  async def test_cancels_the_voucher_and_removes_the_row_when_another_refund_won_the_race(self, paid: World) -> None:
    read = await paid.note()
    won = await paid.recorded()
    lost = await paid.refund(credit_note=read, force=True)
    assert lost == RefundRefusal("CREDIT_NOTE_REFUND_RACE")
    assert sorted((str(entry["id"]) == won.journal_entry_id, entry["status"]) for entry in await paid.refund_entries()) == [
      (False, "cancelled"),
      (True, "posted"),
    ]
    assert [str(row["journal_entry_id"]) for row in await paid.payments()] == [won.journal_entry_id]
    assert (await paid.note())["paid_amount"] == -10500

  async def test_cancels_the_voucher_when_the_payment_row_cannot_be_saved(self, paid: World) -> None:
    await refuse_writes(paid.session, "invoice_payments")
    result = await paid.refund()
    assert isinstance(result, RefundRefusal)
    assert (result.code, (result.details or {})["reason"]) == ("INVOICE_PAID_BOOK_FAILED", "payment_row_insert_failed")
    assert [entry["status"] for entry in await paid.refund_entries()] == ["cancelled"]
    assert (await paid.note())["paid_amount"] in (None, 0)


@pytest.mark.asyncio
class TestWhenTheCreditNotesVerifikatBookedTheOresavrundning:
  async def test_pays_back_what_1510_carries_and_records_the_credit_note_settled_at_its_total(self, ore: World, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[dict[str, Any]] = []
    post = posting_port.post_journal_entry

    async def posted(*args: Any, event: Any, **kwargs: Any) -> Any:
      events.append(event())
      return await post(*args, event=event, **kwargs)

    monkeypatch.setattr(posting_port, "post_journal_entry", posted)
    result = await ore.recorded()
    assert (result.amount, result.owed_after, result.paid_amount, result.refunded_at) == (1000, 0, D("-999.75"), "2026-10-26T12:00:00Z")
    assert await ore.lines(result.journal_entry_id) == [("1510", 1000, 0), ("1930", 0, 1000)]
    assert [row["amount"] for row in await ore.payments()] == [D("-999.75")]
    note = await ore.note()
    assert (note["paid_amount"], note["paid_at"][:19]) == (-999.75, "2026-10-26T12:00:00")
    assert [event["amount"] for event in events] == [D("999.75")]

  async def test_reads_the_correction_a_storno_left_not_the_reversed_verifikat(self, world: World) -> None:
    await world.credit(EXACT_ORE_LINES, ORE_AMOUNTS)
    await world.entry(ORE_LINES, source_type="correction", correction_of_id=world.verifikat)
    await self.reverse(world)
    assert (await world.recorded()).amount == 1000

  async def test_pays_back_the_credit_notes_own_figure_when_its_verifikat_is_not_live(self, ore: World) -> None:
    await self.reverse(ore)
    result = await ore.recorded()
    assert (result.amount, result.paid_amount) == (D("999.75"), D("-999.75"))

  async def reverse(self, world: World) -> None:
    async with replica(world.session):
      await world.session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": world.verifikat})

  async def test_leaves_the_ore_to_the_last_of_two_part_refunds(self, ore: World) -> None:
    first = await ore.recorded(custom_lines=own_rows(400))
    assert (first.amount, first.owed_after, first.paid_amount, first.refunded_at) == (400, D("599.75"), -400, None)
    # 400 + 600 = the 1 000 1510 carries; 400 + 599,75 = the credit's 999,75.
    last = await ore.recorded("2026-10-27")
    assert (last.amount, last.owed_after, last.paid_amount) == (600, 0, D("-999.75"))

  async def test_takes_the_persons_own_rows_for_what_1510_carries_and_no_more(self, ore: World) -> None:
    refusal = await ore.refused(custom_lines=own_rows(1000.5))
    assert (refusal.code, refusal.details) == ("CREDIT_NOTE_REFUND_EXCEEDS_OWED", {"owed": 1000, "amount": D("1000.5")})
    taken = await ore.recorded(custom_lines=own_rows(1000))
    assert (taken.amount, taken.owed_after, taken.paid_amount) == (1000, 0, D("-999.75"))

  @pytest.mark.parametrize("amount", [pytest.param("999.75", id="the kundreskontra's figure"), pytest.param("999.9", id="an amount between the two")])
  async def test_refuses_the_persons_rows_that_would_close_the_credit_with_ore_on_1510(self, ore: World, amount: str) -> None:
    refusal = await ore.refused(custom_lines=own_rows(amount))
    assert (refusal.code, refusal.details) == ("CREDIT_NOTE_REFUND_ORE_LEFT", {"owed": 1000, "amount": D(amount)})

  async def test_rounded_down_pays_back_the_1000_1510_carries_and_records_1000_25_settled(self, down: World) -> None:
    result = await down.recorded()
    assert (result.amount, result.owed_after, result.paid_amount) == (1000, 0, D("-1000.25"))

  async def test_rounded_down_refuses_rows_at_the_kundreskontras_1000_25(self, down: World) -> None:
    refusal = await down.refused(custom_lines=own_rows(1000.25))
    assert (refusal.code, refusal.details) == ("CREDIT_NOTE_REFUND_EXCEEDS_OWED", {"owed": 1000, "amount": D("1000.25")})

  async def test_rounded_down_pays_out_nothing_once_earlier_refunds_took_all_of_what_1510_carries(self, down: World) -> None:
    # An earlier refund of 1 000 recorded as a part refund left 0,25 open on the credit note, but 1510 carries nothing more.
    refusal = await down.refused(credit_note={**await down.note(), "paid_amount": -1000})
    assert refusal.code == "CREDIT_NOTE_REFUND_NOTHING_OWED"

  async def test_reads_nothing_more_for_a_credit_note_in_whole_kronor(self, paid: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def live_journal_entry(*_: Any) -> Any:
      raise AssertionError("the verifikat was read")

    monkeypatch.setattr(credit_note_booked_ore, "live_journal_entry", live_journal_entry)
    assert (await paid.recorded()).amount == 10500

  async def test_refuses_with_nothing_written_when_the_verifikat_cannot_be_read(self, ore: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def live_journal_entry(*_: Any) -> Any:
      raise SQLAlchemyError("timeout")

    monkeypatch.setattr(credit_note_booked_ore, "live_journal_entry", live_journal_entry)
    assert (await ore.refused()).code == "DB_ERROR"


NOTE: dict[str, Any] = {"invoice_number": "KR-7", "customer": None, "default_dimensions": {}}


class TestBuildCreditNoteRefundLines:
  def test_takes_the_persons_own_rows_for_a_part_refund(self) -> None:
    built = build_credit_note_refund_lines(NOTE, D(10500), "1930", own_rows(500, credit="1686"))
    assert isinstance(built, RefundLines)
    assert built.amount == 500
    assert [line["account_number"] for line in built.lines] == ["1510", "1686"]

  def test_refuses_rows_that_debit_anything_but_1510(self) -> None:
    built = build_credit_note_refund_lines(NOTE, D(10500), "1930", own_rows(500, debit="3001"))
    assert built == RefundRefusal("CREDIT_NOTE_REFUND_LINES_INVALID", {"reason": "debit_not_receivable"})

  def test_refuses_rows_that_credit_a_receivable(self) -> None:
    built = build_credit_note_refund_lines(NOTE, D(10500), "1930", own_rows(500, credit="1513"))
    assert built == RefundRefusal("CREDIT_NOTE_REFUND_LINES_INVALID", {"reason": "credit_on_receivable"})

  def test_refuses_more_than_is_owed_and_unbalanced_rows(self) -> None:
    built = build_credit_note_refund_lines(NOTE, D(100), "1930", own_rows(200))
    assert built == RefundRefusal("CREDIT_NOTE_REFUND_EXCEEDS_OWED", {"owed": 100, "amount": 200})
    unbalanced = build_credit_note_refund_lines(NOTE, D(100), "1930", [own_rows(100)[0], own_rows(90)[1]])
    assert isinstance(unbalanced, RefundRefusal)
    assert unbalanced.code == "INVOICE_PAID_LINES_UNBALANCED"
    # Raw sums that balance, stored amounts that do not.
    stored = build_credit_note_refund_lines(NOTE, D(300), "1930", [own_rows("100.004")[0], own_rows("100.004")[0], own_rows("200.01")[1]])
    assert isinstance(stored, RefundRefusal)
    assert stored.code == "INVOICE_PAID_LINES_UNBALANCED"

  def test_carries_the_credit_notes_dimensions_onto_the_generated_pair(self) -> None:
    built = build_credit_note_refund_lines({**NOTE, "default_dimensions": {"6": "P1"}}, D(100), "1930")
    assert isinstance(built, RefundLines)
    assert [line["dimensions"] for line in built.lines] == [{"6": "P1"}, {"6": "P1"}]


class TestDescribeRefundFailure:
  def test_names_the_vouchers_that_already_look_like_the_refund(self) -> None:
    candidate = {"journal_entry_id": "je", "entry_date": "2026-10-20", "voucher": "A1077", "source_type": "manual"}
    described = describe_refund_failure(RefundRefusal("CREDIT_NOTE_REFUND_LIKELY_BOOKED", {"amount": 100, "candidates": [candidate]}))
    assert (described["code"], described["status"]) == ("CREDIT_NOTE_REFUND_LIKELY_BOOKED", 409)
    assert "A1077" in described["message"]
