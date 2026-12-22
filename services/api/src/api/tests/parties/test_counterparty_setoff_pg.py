"""Port of tests/pg/counterparty-setoff.pg.test.ts (20 cases): kvittning of a customer invoice against a supplier
invoice of the same counterparty (crm#1367; öresavrundning crm#1644).

- book_counterparty_setoff books Dr 244x / Cr 151x, lowers both invoices, writes a payment row on each side and the
  set-off row, in one transaction, and refuses everything else before writing;
- one live voucher per set-off id, so a double booking fails;
- the voucher is never corrected in place and the set-off row never deleted;
- reverse_counterparty_setoff restores both invoices exactly after the voucher's storno.

The July case: a customer invoice of 1 388 kr and a self-billed supplier invoice of 4 504 kr to Exempel Energi AB, set
off for 1 388 kr, leaving 3 116 kr to pay.

Both RPCs are api.parties.setoff_rpc. The RLS read is the company scope over the ORM. Not ported: "grants the functions
to signed-in users and the service role, never to anon" and the "permission denied" half of a person's direct write
(PLAN 4.1 step 4: no database roles). The preview case reads the planner through its door's dry run (invoicing's stub).
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.service import BookkeepingDatabaseError
from api.common.db import DBContext, set_session_context
from api.common.logger import create_logger
from api.companies.scoping import company_scope
from api.documents.carried_sek import document_carried_sek
from api.invoices import counterparty_setoff
from api.models.parties import CounterpartySetoff
from api.money import js_round2
from api.parties.setoff_rpc import book_counterparty_setoff, reverse_counterparty_setoff
from api.tests.fixtures.pg import Line, Seeded, commit_checks, insert_company_member, insert_posted_journal_entry, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORG = "5599887766"
SERVICE = DBContext(actor_type="system")
SETOFF_DATE = date(2026, 9, 30)
# Clear of the numbers the bookings draw from voucher_sequences.
fixture_numbers = count(5001)

Lines = list[tuple[str, Decimal, Decimal]]


def d(value: str | int) -> Decimal:
  return Decimal(str(value))


def lines(*rows: tuple[str, str | int, str | int]) -> Lines:
  return [(account, d(debit), d(credit)) for account, debit, credit in rows]


@dataclass(frozen=True, slots=True)
class Pair:
  invoice_id: UUID
  supplier_invoice_id: UUID
  party_id: UUID
  customer_id: UUID
  supplier_id: UUID
  issue_id: UUID | None = None


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[tuple[Any, ...]]:
  return [tuple(row) for row in (await session.execute(text(sql), params)).all()]


async def insert_counterparty(session: AsyncSession, s: Seeded, org: str = ORG) -> tuple[UUID, UUID, UUID]:
  """The party, one customer card and one supplier card of it."""
  party_id, customer_id, supplier_id = uuid4(), uuid4(), uuid4()
  ids = {"u": s.user_id, "c": s.company_id}
  await run(
    session,
    """INSERT INTO parties (id, company_id, user_id, display_name, org_number, kind, status)
       VALUES (:id, :c, :u, 'Exempel Energi AB', :org, 'company', 'confirmed')""",
    id=party_id,
    org=org,
    **ids,
  )
  await run(
    session,
    """INSERT INTO customers (id, user_id, company_id, name, customer_type, org_number, party_id)
       VALUES (:id, :u, :c, 'Exempel Energi AB (Anläggning Norr)', 'swedish_business', :org, :party)""",
    id=customer_id,
    org=f"{org[:6]}-{org[6:]}",
    party=party_id,
    **ids,
  )
  await run(
    session,
    """INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, org_number, party_id)
       VALUES (:id, :u, :c, 'Exempel Energi AB (Anläggning)', 'swedish_business', :org, :party)""",
    id=supplier_id,
    org=org,
    party=party_id,
    **ids,
  )
  return party_id, customer_id, supplier_id


async def insert_verifikat(session: AsyncSession, s: Seeded, day: date, source_type: str, source_id: UUID | None, entry_lines: Sequence[Line]) -> UUID:
  return await insert_posted_journal_entry(
    session, s, voucher_number=next(fixture_numbers), lines=entry_lines, entry_date=day, source_type=source_type, source_id=source_id
  )


async def insert_invoice_row(
  session: AsyncSession,
  s: Seeded,
  customer_id: UUID,
  invoice_id: UUID,
  *,
  net: Decimal,
  vat: Decimal,
  journal_entry_id: UUID | None,
  currency: str = "SEK",
  status: str = "sent",
  deduction: int = 0,
  vat_treatment: str = "standard_25",
  vat_rate: int = 25,
) -> None:
  await run(
    session,
    """INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency, subtotal, vat_amount, total,
                             vat_treatment, vat_rate, status, paid_amount, remaining_amount, deduction_total, journal_entry_id)
       VALUES (:id, :u, :c, :customer, :number, '2026-08-31', '2026-09-10', :currency, :net, :vat, :total, :treatment, :rate, :status, 0, :total,
               :deduction, :je)""",
    id=invoice_id,
    u=s.user_id,
    c=s.company_id,
    customer=customer_id,
    number=f"F-{str(invoice_id)[:8]}",
    currency=currency,
    net=net,
    vat=vat,
    total=net + vat,
    treatment=vat_treatment,
    rate=vat_rate,
    status=status,
    deduction=deduction,
    je=journal_entry_id,
  )


def net_and_vat(total: Decimal) -> tuple[Decimal, Decimal]:
  net = js_round2(total / d("1.25"))
  return net, js_round2(total - net)


async def insert_booked_invoice(session: AsyncSession, s: Seeded, customer_id: UUID, total: str | int = 1388, *, booked: bool = True, **columns: Any) -> UUID:
  """A sent customer invoice with its invoice_created voucher (Dr 1510 / Cr 3001 + 2611)."""
  invoice_id = uuid4()
  net, vat = net_and_vat(d(total))
  voucher = None
  if booked:
    entry_lines = (Line("1510", debit_amount=d(total)), Line("3001", credit_amount=net), Line("2611", credit_amount=vat))
    voucher = await insert_verifikat(session, s, date(2026, 8, 31), "invoice_created", invoice_id, entry_lines)
  await insert_invoice_row(session, s, customer_id, invoice_id, net=net, vat=vat, journal_entry_id=voucher, **columns)
  return invoice_id


async def insert_registered_supplier_invoice(
  session: AsyncSession, s: Seeded, supplier_id: UUID, total: str | int = 4504, *, bank_entered: bool = False
) -> UUID:
  """A registered supplier invoice with its registration voucher (Dr 4010 + 2641 / Cr 2440)."""
  invoice_id = uuid4()
  net, vat = net_and_vat(d(total))
  entry_lines = (Line("4010", debit_amount=net), Line("2641", debit_amount=vat), Line("2440", credit_amount=d(total)))
  voucher = await insert_verifikat(session, s, date(2026, 9, 11), "supplier_invoice_registered", invoice_id, entry_lines)
  await run(
    session,
    """INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status,
                                      currency, subtotal, vat_amount, total, remaining_amount, registration_journal_entry_id, bank_entered_at)
       VALUES (:id, :u, :c, :supplier, :arrival, :number, '2026-09-11', '2026-10-11', 'registered', 'SEK', :net, :vat, :total, :total, :je,
               CASE WHEN :bank_entered THEN now() END)""",
    id=invoice_id,
    u=s.user_id,
    c=s.company_id,
    supplier=supplier_id,
    arrival=next(fixture_numbers),
    number=f"SF-CE-{str(invoice_id)[:6]}",
    net=net,
    vat=vat,
    total=d(total),
    je=voucher,
    bank_entered=bank_entered,
  )
  return invoice_id


async def insert_pair(session: AsyncSession, s: Seeded, invoice_total: str | int = 1388, supplier_total: str | int = 4504) -> Pair:
  party_id, customer_id, supplier_id = await insert_counterparty(session, s)
  invoice_id = await insert_booked_invoice(session, s, customer_id, invoice_total)
  return Pair(invoice_id, await insert_registered_supplier_invoice(session, s, supplier_id, supplier_total), party_id, customer_id, supplier_id)


async def rounded_pair(session: AsyncSession, s: Seeded, total: str, receivable: int) -> Pair:
  """A pair whose customer invoice of `total` was issued with 1510 at `receivable` and the gap on 3740."""
  party_id, customer_id, supplier_id = await insert_counterparty(session, s)
  gap = d(receivable) - d(total)
  invoice_id = uuid4()
  rounding = Line("3740", credit_amount=gap) if gap > 0 else Line("3740", debit_amount=-gap)
  entry_lines = (Line("1510", debit_amount=receivable), rounding, Line("3001", credit_amount=d(total)))
  issue_id = await insert_verifikat(session, s, date(2026, 8, 31), "invoice_created", invoice_id, entry_lines)
  await insert_invoice_row(
    session, s, customer_id, invoice_id, net=d(total), vat=d(0), journal_entry_id=issue_id, vat_treatment="exempt", vat_rate=0
  )
  supplier_invoice_id = await insert_registered_supplier_invoice(session, s, supplier_id, 4504)
  return Pair(invoice_id, supplier_invoice_id, party_id, customer_id, supplier_id, issue_id)


async def book(
  session: AsyncSession,
  s: Seeded,
  pair: Pair,
  *,
  setoff_id: UUID | None = None,
  amount: str | int = 1388,
  day: date = SETOFF_DATE,
  note: str | None = None,
  context: DBContext = SERVICE,
  invoice_id: UUID | None = None,
  supplier_invoice_id: UUID | None = None,
) -> dict[str, Any]:
  """As the v1 and MCP doors call it by default: a backend session, naming the person."""
  await set_session_context(session, context)
  try:
    result = await book_counterparty_setoff(
      session,
      s.company_id,
      setoff_id or uuid4(),
      invoice_id or pair.invoice_id,
      supplier_invoice_id or pair.supplier_invoice_id,
      d(amount),
      day,
      note,
      s.user_id,
    )
    await commit_checks(session)
    return result
  finally:
    await set_session_context(session, DBContext())


async def reverse(session: AsyncSession, s: Seeded, setoff_id: UUID, storno_id: UUID) -> dict[str, Any]:
  await set_session_context(session, SERVICE)
  try:
    return await reverse_counterparty_setoff(session, s.company_id, setoff_id, storno_id, s.user_id)
  finally:
    await set_session_context(session, DBContext())


async def insert_storno(session: AsyncSession, s: Seeded, original_id: UUID | str) -> UUID:
  """The storno of a posted voucher, as reverse_entry() leaves it."""
  original = UUID(str(original_id))
  mirrored = [
    Line(account, debit_amount=credit, credit_amount=debit)
    for account, debit, credit in await voucher_lines(session, original)
  ]
  storno_id = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=next(fixture_numbers),
    lines=mirrored,
    entry_date=date(2026, 10, 5),
    description="Storno",
    source_type="storno",
    reverses_id=original,
  )
  await run(session, "UPDATE journal_entries SET status = 'reversed', reversed_by_id = :storno WHERE id = :id", storno=storno_id, id=original)
  return storno_id


async def voucher_lines(session: AsyncSession, entry_id: UUID | str) -> Lines:
  found = await rows(
    session,
    "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order",
    id=UUID(str(entry_id)),
  )
  return [(account, debit, credit) for account, debit, credit in found]


async def balance(session: AsyncSession, entry_ids: Iterable[UUID | str | None], account: str) -> Decimal:
  """Debit less credit on `account` over the given verifikat."""
  return await scalar(
    session,
    """SELECT COALESCE(SUM(debit_amount - credit_amount), 0) FROM journal_entry_lines
        WHERE journal_entry_id = ANY(:ids) AND account_number = :account""",
    ids=[UUID(str(entry_id)) for entry_id in entry_ids],
    account=account,
  )


async def setoff_voucher_count(session: AsyncSession, company_id: UUID) -> int:
  return await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c AND source_type = 'counterparty_setoff'", c=company_id)


async def invoice_state(session: AsyncSession, invoice_id: UUID) -> tuple[Any, ...]:
  """(status, paid_amount, remaining_amount)."""
  [state] = await rows(session, "SELECT status, paid_amount, remaining_amount FROM invoices WHERE id = :id", id=invoice_id)
  return state


async def supplier_invoice_state(session: AsyncSession, invoice_id: UUID) -> tuple[Any, ...]:
  """(status, paid_amount, remaining_amount, payment_journal_entry_id)."""
  [state] = await rows(
    session, "SELECT status, paid_amount, remaining_amount, payment_journal_entry_id FROM supplier_invoices WHERE id = :id", id=invoice_id
  )
  return state


async def payment_amounts(session: AsyncSession, pair: Pair) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
  return (
    await rows(session, "SELECT amount FROM invoice_payments WHERE invoice_id = :id", id=pair.invoice_id),
    await rows(session, "SELECT amount FROM supplier_invoice_payments WHERE supplier_invoice_id = :id", id=pair.supplier_invoice_id),
  )


def refusal(result: dict[str, Any]) -> tuple[bool, str | None]:
  return result["ok"], result.get("code")


class TestCounterpartySetoff:
  async def test_books_the_july_setoff(self, session: AsyncSession) -> None:
    """Dr 2440 / Cr 1510, both invoices lowered, a payment row on each side."""
    s = await seed_company(session)
    pair = await insert_pair(session, s)
    setoff_id = uuid4()

    result = await book(session, s, pair, setoff_id=setoff_id, note="Kvittning enligt flexavtal")

    assert result["ok"] is True
    assert result["setoff_id"] == str(setoff_id)
    assert result["voucher_series"] == "A"
    assert result["party_id"] == str(pair.party_id)
    assert (result["receivable_account"], result["payable_account"]) == ("1510", "2440")
    assert (result["invoice"]["status"], result["supplier_invoice"]["status"]) == ("paid", "partially_paid")

    entry_id = UUID(result["journal_entry_id"])
    [entry] = await rows(session, "SELECT status, source_type, source_id, entry_date, voucher_number FROM journal_entries WHERE id = :id", id=entry_id)
    assert entry[:4] == ("posted", "counterparty_setoff", setoff_id, SETOFF_DATE)
    assert entry[4] > 0
    assert await voucher_lines(session, entry_id) == lines(("2440", 1388, 0), ("1510", 0, 1388))

    assert await invoice_state(session, pair.invoice_id) == ("paid", d(1388), d(0))
    assert await supplier_invoice_state(session, pair.supplier_invoice_id) == ("partially_paid", d(1388), d(3116), entry_id)

    assert await rows(session, "SELECT amount, source, journal_entry_id, payment_date FROM invoice_payments WHERE invoice_id = :id", id=pair.invoice_id) == [
      (d(1388), "setoff", entry_id, SETOFF_DATE)
    ]
    assert await rows(
      session, "SELECT amount, journal_entry_id, payment_date FROM supplier_invoice_payments WHERE supplier_invoice_id = :id", id=pair.supplier_invoice_id
    ) == [(d(1388), entry_id, SETOFF_DATE)]
    assert await rows(session, "SELECT status, party_id, user_id, amount, note FROM counterparty_setoffs WHERE id = :id", id=setoff_id) == [
      ("booked", pair.party_id, s.user_id, d(1388), "Kvittning enligt flexavtal")
    ]

  async def test_books_for_a_signed_in_writer_and_refuses_a_viewer_and_a_stranger(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    pair = await insert_pair(session, s)

    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    stranger = await seed_company(session)
    for user_id in (viewer, stranger.user_id):
      # user_id names the owner: a signed-in session is pinned to its own user.
      context = DBContext(user_id=user_id, company_id=s.company_id, actor_type="user")
      assert await book(session, s, pair, context=context) == {"ok": False, "code": "SETOFF_FORBIDDEN"}
    assert await book(session, s, pair, context=DBContext()) == {"ok": False, "code": "SETOFF_FORBIDDEN"}
    assert await setoff_voucher_count(session, s.company_id) == 0

    writer = DBContext(user_id=s.user_id, company_id=s.company_id, actor_type="user")
    assert (await book(session, s, pair, context=writer))["ok"] is True

  async def test_refuses_before_writing_anything(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    pair = await insert_pair(session, s)
    _, _, other_supplier = await insert_counterparty(session, s, "5560000001")

    async def invoice(**columns: Any) -> dict[str, UUID]:
      return {"invoice_id": await insert_booked_invoice(session, s, pair.customer_id, **columns)}

    refusals: list[tuple[dict[str, Any], str]] = [
      # A whole krona over what the invoice owes is no öresavrundning, so it is refused.
      ({"amount": 1389}, "SETOFF_AMOUNT_EXCEEDS_REMAINING"),
      ({"amount": 0}, "SETOFF_INVALID_AMOUNT"),
      ({"amount": "10.005"}, "SETOFF_INVALID_AMOUNT"),
      ({"day": date(2099, 1, 1)}, "SETOFF_DATE_INVALID"),
      ({"day": date(2026, 9, 1)}, "SETOFF_DATE_INVALID"),
      # Another counterparty's supplier invoice.
      ({"supplier_invoice_id": await insert_registered_supplier_invoice(session, s, other_supplier)}, "SETOFF_PARTY_MISMATCH"),
      # A foreign-currency invoice, a ROT/RUT invoice, an unbooked invoice, a paid invoice.
      (await invoice(currency="EUR"), "SETOFF_CURRENCY_UNSUPPORTED"),
      ({"amount": 100, **await invoice(deduction=500)}, "SETOFF_DEDUCTION_UNSUPPORTED"),
      (await invoice(booked=False), "SETOFF_INVOICE_NOT_BOOKED"),
      (await invoice(status="paid"), "SETOFF_INVOICE_NOT_OPEN"),
      # A supplier invoice entered at the bank: the bank would pay it in full.
      (
        {"supplier_invoice_id": await insert_registered_supplier_invoice(session, s, pair.supplier_id, bank_entered=True)},
        "SETOFF_PAYMENT_IN_FLIGHT",
      ),
      # Unknown invoices.
      ({"invoice_id": uuid4()}, "SETOFF_INVOICE_NOT_FOUND"),
      ({"supplier_invoice_id": uuid4()}, "SETOFF_SUPPLIER_INVOICE_NOT_FOUND"),
    ]
    for args, code in refusals:
      assert refusal(await book(session, s, pair, **args)) == (False, code)
    assert await setoff_voucher_count(session, s.company_id) == 0
    assert (await invoice_state(session, pair.invoice_id))[0] == "sent"

  async def test_refuses_a_date_in_a_closed_period_or_on_or_before_the_lock_date(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    pair = await insert_pair(session, s)
    await run(session, "INSERT INTO company_settings (company_id, bookkeeping_locked_through) VALUES (:c, '2026-09-30')", c=s.company_id)
    assert refusal(await book(session, s, pair, day=date(2026, 9, 30))) == (False, "SETOFF_PERIOD_LOCKED")

    locked = await seed_company(session)
    locked_pair = await insert_pair(session, locked)
    await run(session, "UPDATE fiscal_periods SET locked_at = now() WHERE id = :id", id=locked.fiscal_period_id)
    assert refusal(await book(session, locked, locked_pair)) == (False, "SETOFF_PERIOD_LOCKED")
    assert await setoff_voucher_count(session, s.company_id) == 0
    assert await setoff_voucher_count(session, locked.company_id) == 0

  async def test_books_one_setoff_per_id_a_double_booking_fails_before_a_second_voucher(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    pair = await insert_pair(session, s)
    setoff_id = uuid4()
    assert (await book(session, s, pair, setoff_id=setoff_id, amount=500))["ok"] is True
    with pytest.raises(BookkeepingDatabaseError, match="journal_entries_counterparty_setoff_live_unique") as raced:
      await book(session, s, pair, setoff_id=setoff_id, amount=500)
    assert raced.value.pgCode == "23505"
    assert await setoff_voucher_count(session, s.company_id) == 1
    assert (await invoice_state(session, pair.invoice_id))[2] == d(888)

  async def test_never_corrects_a_setoff_voucher_in_place_and_never_deletes_a_setoff(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    pair = await insert_pair(session, s)
    setoff_id = uuid4()
    entry_id = UUID((await book(session, s, pair, setoff_id=setoff_id))["journal_entry_id"])

    async with refused(session, "SETOFF_VOUCHER_LOCKED"):
      await run(session, "SELECT set_config('gnubok.allow_line_rattelse', 'true', true)")
      await run(
        session,
        """INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency, sort_order)
           VALUES (:je, '1930', 1, 0, 'SEK', 9)""",
        je=entry_id,
      )
    # correct_entry_metadata opens the posted row for a new date this way.
    async with refused(session, "SETOFF_VOUCHER_LOCKED"):
      await run(session, "SELECT set_config('gnubok.allow_metadata_rattelse', 'true', true)")
      await run(session, "UPDATE journal_entries SET entry_date = '2026-09-29' WHERE id = :id", id=entry_id)

    async with refused(session, "SETOFF_DELETE_BLOCKED"):
      await run(session, "DELETE FROM counterparty_setoffs WHERE id = :id", id=setoff_id)
    async with refused(session, "SETOFF_IMMUTABLE"):
      await run(session, "UPDATE counterparty_setoffs SET amount = 1 WHERE id = :id", id=setoff_id)
    async with refused(session, "SETOFF_IMMUTABLE"):
      await run(session, "UPDATE counterparty_setoffs SET note = 'x' WHERE id = :id", id=setoff_id)

  async def test_restores_both_invoices_exactly_after_a_storno_of_the_setoff_voucher(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    pair = await insert_pair(session, s)
    setoff_id = uuid4()
    entry_id = (await book(session, s, pair, setoff_id=setoff_id))["journal_entry_id"]

    # Only the storno of this set-off's voucher undoes it.
    other_entry = await insert_verifikat(session, s, date(2026, 6, 1), "manual", None, (Line("1930", debit_amount=1000), Line("3001", credit_amount=1000)))
    other_storno = await insert_storno(session, s, other_entry)
    assert await reverse(session, s, setoff_id, other_storno) == {"ok": False, "code": "SETOFF_STORNO_MISMATCH"}

    storno_id = await insert_storno(session, s, entry_id)
    assert (await reverse(session, s, setoff_id, storno_id))["ok"] is True

    assert await invoice_state(session, pair.invoice_id) == ("overdue", d(0), d(1388))  # due 2026-09-10, long past
    assert (await supplier_invoice_state(session, pair.supplier_invoice_id))[1:] == (d(0), d(4504), None)
    assert await payment_amounts(session, pair) == ([], [])
    assert await rows(session, "SELECT status, reversal_journal_entry_id FROM counterparty_setoffs WHERE id = :id", id=setoff_id) == [("reversed", storno_id)]

    assert await reverse(session, s, setoff_id, storno_id) == {"ok": False, "code": "SETOFF_ALREADY_REVERSED"}
    # A new set-off of the same pair books again.
    assert (await book(session, s, pair))["ok"] is True

  async def test_shows_a_setoff_to_the_members_of_its_company_only(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    setoff_id = uuid4()
    await book(session, s, await insert_pair(session, s), setoff_id=setoff_id)
    stranger = await seed_company(session)

    async def seen_by(user_id: UUID, company_id: UUID) -> list[UUID]:
      async with company_scope(session, user_id, company_id):
        return list((await session.execute(select(CounterpartySetoff.id).where(CounterpartySetoff.id == setoff_id))).scalars().all())

    assert await seen_by(s.user_id, s.company_id) == [setoff_id]
    assert await seen_by(stranger.user_id, stranger.company_id) == []
    assert await seen_by(stranger.user_id, s.company_id) == []

  async def test_accepts_the_pending_operation_type_book_counterparty_setoff(self, session: AsyncSession) -> None:
    definition = await scalar(
      session,
      """SELECT pg_get_constraintdef(oid) FROM pg_constraint
          WHERE conrelid = 'public.pending_operations'::regclass AND conname = 'pending_operations_operation_type_check'""",
    )
    assert "'book_counterparty_setoff'" in definition


class TestAbsorbsOresavrundning:
  """crm#1644: within a krona of what the customer invoice owes, the set-off settles it in full and 3740 carries the gap."""

  async def test_an_invoice_rounded_down_debits_3740_and_a_storno_gives_it_all_back(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    pair = await insert_pair(session, s, "3136.18", "4012.13")
    setoff_id = uuid4()

    result = await book(session, s, pair, setoff_id=setoff_id, amount=3136)

    assert (result["ok"], result["invoice"]["status"], result["supplier_invoice"]["status"]) == (True, "paid", "partially_paid")
    assert await voucher_lines(session, result["journal_entry_id"]) == lines(("2440", 3136, 0), ("1510", 0, "3136.18"), ("3740", "0.18", 0))
    assert (await invoice_state(session, pair.invoice_id))[1:] == (d("3136.18"), d(0))
    assert (await supplier_invoice_state(session, pair.supplier_invoice_id))[2] == d("876.13")
    assert await payment_amounts(session, pair) == ([(d("3136.18"),)], [(d(3136),)])
    assert await scalar(session, "SELECT amount FROM counterparty_setoffs WHERE id = :id", id=setoff_id) == d(3136)

    storno_id = await insert_storno(session, s, result["journal_entry_id"])
    assert (await reverse(session, s, setoff_id, storno_id))["ok"] is True
    assert (await invoice_state(session, pair.invoice_id))[1:] == (d(0), d("3136.18"))
    assert (await supplier_invoice_state(session, pair.supplier_invoice_id))[2] == d("4012.13")

  async def test_an_invoice_rounded_up_credits_3740_and_a_krona_or_more_over_is_refused(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    pair = await insert_pair(session, s, "3135.82", "4012.13")

    assert refusal(await book(session, s, pair, amount="3136.82")) == (False, "SETOFF_AMOUNT_EXCEEDS_REMAINING")
    assert await setoff_voucher_count(session, s.company_id) == 0

    result = await book(session, s, pair, amount=3136)
    assert (result["ok"], result["invoice"]["status"]) == (True, "paid")
    assert await voucher_lines(session, result["journal_entry_id"]) == lines(("2440", 3136, 0), ("1510", 0, "3135.82"), ("3740", 0, "0.18"))
    assert (await invoice_state(session, pair.invoice_id))[1] == d("3135.82")
    assert (await supplier_invoice_state(session, pair.supplier_invoice_id))[2] == d("876.13")
    assert await payment_amounts(session, pair) == ([(d("3135.82"),)], [(d(3136),)])

  async def test_leaves_a_gap_of_a_krona_or_more_open_as_a_part_settlement(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    result = await book(session, s, await insert_pair(session, s), amount=1387)
    assert (result["ok"], result["invoice"]["status"], result["invoice"]["remaining_amount"]) == (True, "partially_paid", d(1))
    assert await voucher_lines(session, result["journal_entry_id"]) == lines(("2440", 1387, 0), ("1510", 0, 1387))


class TestClearsWhat1510CarriesWhenTheIssueVerifikatBookedTheOre:
  """A customer invoice whose issue verifikat already booked its öresavrundning: 1510 at the rounded "Att betala" and
  the öre on 3740. The set-off clears what 1510 carries and books on 3740 only the rest of the öre."""

  async def test_the_rounded_att_betala_of_an_invoice_issued_rounded_up(self, session: AsyncSession) -> None:
    """1510 cleared, no second 3740."""
    s = await seed_company(session)
    pair = await rounded_pair(session, s, "999.75", 1000)

    result = await book(session, s, pair, amount=1000)

    assert (result["ok"], result["invoice"]["status"], result["invoice"]["remaining_amount"]) == (True, "paid", d(0))
    assert await voucher_lines(session, result["journal_entry_id"]) == lines(("2440", 1000, 0), ("1510", 0, 1000))
    entries = (pair.issue_id, result["journal_entry_id"])
    assert await balance(session, entries, "1510") == 0
    assert await balance(session, entries, "3740") == d("-0.25")
    assert (await invoice_state(session, pair.invoice_id))[1] == d("999.75")
    assert (await supplier_invoice_state(session, pair.supplier_invoice_id))[2] == d(3504)

  async def test_what_the_reskontra_owes_of_an_invoice_issued_rounded_up(self, session: AsyncSession) -> None:
    """1510 cleared, the issue öre given back on 3740."""
    s = await seed_company(session)
    pair = await rounded_pair(session, s, "999.75", 1000)

    result = await book(session, s, pair, amount="999.75")

    assert (result["ok"], result["invoice"]["status"]) == (True, "paid")
    assert await voucher_lines(session, result["journal_entry_id"]) == lines(("2440", "999.75", 0), ("1510", 0, 1000), ("3740", "0.25", 0))
    entries = (pair.issue_id, result["journal_entry_id"])
    assert await balance(session, entries, "1510") == 0
    assert await balance(session, entries, "3740") == 0

  async def test_the_rounded_att_betala_of_an_invoice_issued_rounded_down(self, session: AsyncSession) -> None:
    """1510 cleared, no second 3740."""
    s = await seed_company(session)
    pair = await rounded_pair(session, s, "1000.4", 1000)

    result = await book(session, s, pair, amount=1000)

    assert (result["ok"], result["invoice"]["status"]) == (True, "paid")
    assert await voucher_lines(session, result["journal_entry_id"]) == lines(("2440", 1000, 0), ("1510", 0, 1000))
    entries = (pair.issue_id, result["journal_entry_id"])
    assert await balance(session, entries, "1510") == 0
    assert await balance(session, entries, "3740") == d("0.4")

  async def test_clears_its_own_kronor_on_a_part_setoff_and_what_1510_still_carries_on_the_last_one(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    pair = await rounded_pair(session, s, "999.75", 1000)

    part = await book(session, s, pair, amount=500)
    assert (part["ok"], part["invoice"]["status"], part["invoice"]["remaining_amount"]) == (True, "partially_paid", d("499.75"))
    assert await voucher_lines(session, part["journal_entry_id"]) == lines(("2440", 500, 0), ("1510", 0, 500))
    rest = await book(session, s, pair, amount=500)
    assert (rest["ok"], rest["invoice"]["status"], rest["invoice"]["remaining_amount"]) == (True, "paid", d(0))
    assert await voucher_lines(session, rest["journal_entry_id"]) == lines(("2440", 500, 0), ("1510", 0, 500))
    assert await balance(session, (pair.issue_id, part["journal_entry_id"], rest["journal_entry_id"]), "1510") == 0

  async def test_a_part_setoff_that_leaves_whole_kronor_open_the_last_one_clears_what_1510_still_carries(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    pair = await rounded_pair(session, s, "999.75", 1000)

    part = await book(session, s, pair, amount="499.75")
    assert (part["ok"], part["invoice"]["status"], part["invoice"]["remaining_amount"]) == (True, "partially_paid", d(500))
    assert await document_carried_sek(session, s.company_id, "customer", pair.invoice_id) == {"ok": True, "sek": d("500.25")}

    rest = await book(session, s, pair, amount=500)
    assert (rest["ok"], rest["invoice"]["status"], rest["invoice"]["remaining_amount"]) == (True, "paid", d(0))
    assert await voucher_lines(session, rest["journal_entry_id"]) == lines(("2440", 500, 0), ("1510", 0, "500.25"), ("3740", "0.25", 0))
    entries = (pair.issue_id, part["journal_entry_id"], rest["journal_entry_id"])
    assert await balance(session, entries, "1510") == 0
    assert await balance(session, entries, "3740") == 0

  @pytest.mark.needs_stub("api.invoices.counterparty_setoff.book_counterparty_setoff")
  @pytest.mark.parametrize(
    ("total", "receivable", "amount"), [("999.75", 1000, "1000"), ("999.75", 1000, "999.75"), ("1000.4", 1000, "1000"), ("999.75", 1000, "500")]
  )
  async def test_previews_the_lines_it_posts(self, session: AsyncSession, total: str, receivable: int, amount: str) -> None:
    """The planner reads what 1510 carries off the same rows."""
    s = await seed_company(session)
    pair = await rounded_pair(session, s, total, receivable)
    setoff = counterparty_setoff.BookSetoffInput(str(pair.invoice_id), str(pair.supplier_invoice_id), d(amount), SETOFF_DATE.isoformat())
    ctx = OperationContext(session, s.company_id, s.user_id, create_logger("counterparty-setoff"))
    planned = await counterparty_setoff.book_counterparty_setoff(ctx, setoff, dry_run=True)
    assert planned.ok, planned
    assert isinstance(planned.preview, dict)
    previewed = [(line["account_number"], d(line["debit_amount"]), d(line["credit_amount"])) for line in planned.preview["lines"]]

    result = await book(session, s, pair, amount=amount)
    assert result["ok"] is True
    assert await voucher_lines(session, result["journal_entry_id"]) == previewed

  async def test_gives_the_invoice_back_exactly_what_the_setoff_applied_after_a_storno(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    pair = await rounded_pair(session, s, "999.75", 1000)
    setoff_id = uuid4()
    result = await book(session, s, pair, setoff_id=setoff_id, amount=1000)
    storno_id = await insert_storno(session, s, result["journal_entry_id"])
    assert (await reverse(session, s, setoff_id, storno_id))["ok"] is True
    assert (await invoice_state(session, pair.invoice_id))[1:] == (d(0), d("999.75"))
    assert await balance(session, (pair.issue_id, result["journal_entry_id"], storno_id), "1510") == d(1000)
