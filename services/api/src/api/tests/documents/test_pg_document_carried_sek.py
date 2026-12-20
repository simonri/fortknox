"""Port of tests/pg/document-carried-sek.pg.test.ts: what a foreign document still carries on the ledger, read off the
vouchers linked to it, on both ledgers (api.documents.carried_sek.document_carried_sek, the Python port of the RPC).

"reads as the caller: RLS hides another company from a member" is the company the caller acts for here: a member of
another company passes its own company and finds no document (PLAN 4.2), the same refusal as "stays inside the company".
Not ported, as EXECUTE grants on SQL functions that do not exist here: "the API roles" (3 cases).
"""

from decimal import Decimal
from itertools import count
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.live_journal_entry import live_journal_entry
from api.companies.scoping import company_scope
from api.documents.carried_sek import document_carried_sek
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = Decimal
type Side = Literal["customer", "supplier"]
LEDGER: dict[Side, str] = {"customer": "1510", "supplier": "2440"}
USD = "9.6414"

_seq = count(900_001)


@pytest.fixture(params=["customer", "supplier"])
def side(request: pytest.FixtureRequest) -> Side:
  return request.param  # type: ignore[no-any-return]


@pytest_asyncio.fixture
async def company(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def voucher(session: AsyncSession, company: Seeded, side: Side, sek: str, kind: Literal["registration", "payment"]) -> UUID:
  """A verifikat that puts `sek` on the ledger of the side (registration) or takes it off (payment)."""
  if (side == "customer") == (kind == "registration"):
    lines = [Line(LEDGER[side], debit_amount=sek), Line("1930", credit_amount=sek)]
  else:
    lines = [Line(LEDGER[side], credit_amount=sek), Line("1930", debit_amount=sek)]
  return await insert_posted_journal_entry(session, company, voucher_number=0, lines=lines)


async def document(
  session: AsyncSession,
  company: Seeded,
  side: Side,
  registration: UUID | None,
  *,
  total: str = "37.5",
  paid: str = "0",
  remaining: str | None = None,
  rate: str | None = USD,
) -> UUID:
  document_id, party = uuid4(), uuid4()
  seq = next(_seq)
  status = "partially_paid" if D(paid) > 0 else "sent" if side == "customer" else "approved"
  params = {
    "id": document_id,
    "u": company.user_id,
    "c": company.company_id,
    "party": party,
    "seq": seq,
    "status": status,
    "rate": D(rate) if rate is not None else None,
    "total": D(total),
    "paid": D(paid),
    "remaining": D(remaining) if remaining is not None else D(total) - D(paid),
    "je": registration,
  }
  if side == "customer":
    await session.execute(
      text("INSERT INTO customers (id, user_id, company_id, name, customer_type, country) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business', 'SE')"),
      {"id": party, "u": company.user_id, "c": company.company_id},
    )
    await session.execute(
      text("""
        INSERT INTO invoices
          (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency, exchange_rate,
           subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, journal_entry_id)
        VALUES (:id, :u, :c, :party, 'F-' || CAST(:seq AS int), '2026-06-01', '2026-07-01', :status, 'USD', :rate, :total, 0, :total,
                :paid, :remaining, 'export', :je)
      """),
      params,
    )
  else:
    await session.execute(
      text("""
        INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
        VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, 'SEK')
      """),
      {"id": party, "u": company.user_id, "c": company.company_id},
    )
    await session.execute(
      text("""
        INSERT INTO supplier_invoices
          (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, received_date,
           status, currency, exchange_rate, subtotal, vat_amount, total, paid_amount, remaining_amount,
           vat_treatment, reverse_charge, is_credit_note, registration_journal_entry_id)
        VALUES (:id, :u, :c, :party, CAST(:seq AS int), 'LF-' || CAST(:seq AS int), '2026-06-01', '2026-07-01', '2026-06-01',
                :status, 'USD', :rate, :total, 0, :total, :paid, :remaining, 'standard_25', false, false, :je)
      """),
      params,
    )
  return document_id


async def payment_row(session: AsyncSession, company: Seeded, side: Side, document_id: UUID, amount: str, entry_id: UUID | None) -> None:
  table, column = ("invoice_payments", "invoice_id") if side == "customer" else ("supplier_invoice_payments", "supplier_invoice_id")
  await session.execute(
    text(f"""
      INSERT INTO {table} (user_id, company_id, {column}, payment_date, amount, currency, journal_entry_id)
      VALUES (:u, :c, :d, '2026-06-05', :amount, 'USD', :je)
    """),
    {"u": company.user_id, "c": company.company_id, "d": document_id, "amount": D(amount), "je": entry_id},
  )


async def reverse(session: AsyncSession, entry_id: UUID, correction_id: UUID | None) -> None:
  """A posted verifikat stornoed, with or without a correction, by the real status columns."""
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry_id})
  if correction_id is not None:
    await session.execute(text("UPDATE journal_entries SET correction_of_id = :e WHERE id = :id"), {"e": entry_id, "id": correction_id})
  await session.execute(text("SET LOCAL session_replication_role = origin"))


class _World:
  """The helpers above on one company and one side, as the TS file's closures had them."""

  def __init__(self, session: AsyncSession, company: Seeded, side: Side) -> None:
    self.session, self.company, self.side = session, company, side

  async def registration(self, sek: str) -> UUID:
    return await voucher(self.session, self.company, self.side, sek, "registration")

  async def payment(self, sek: str) -> UUID:
    return await voucher(self.session, self.company, self.side, sek, "payment")

  async def document(self, registration: UUID | None, **kw: Any) -> UUID:
    return await document(self.session, self.company, self.side, registration, **kw)

  async def row(self, document_id: UUID, amount: str, entry_id: UUID | None) -> None:
    await payment_row(self.session, self.company, self.side, document_id, amount, entry_id)

  async def carried(self, document_id: UUID, company_id: UUID | None = None) -> dict[str, Any]:
    return await document_carried_sek(self.session, company_id or self.company.company_id, self.side, document_id)


@pytest.fixture
def w(session: AsyncSession, company: Seeded, side: Side) -> _World:
  return _World(session, company, side)


def refusal(reason: str) -> dict[str, Any]:
  return {"ok": False, "reason": reason}


def carries(sek: str) -> dict[str, Any]:
  return {"ok": True, "sek": D(sek)}


class TestEachSide:
  async def test_reads_the_registration_not_the_rate_per_line_rounding_to_the_ore(self, w: _World) -> None:
    doc = await w.document(await w.registration("742.12"), total="76.97", rate="9.6418")
    assert await w.carried(doc) == carries("742.12")

  async def test_takes_off_what_a_payment_voucher_cleared_as_booked(self, w: _World) -> None:
    registration, payment = await w.registration("361.55"), await w.payment("125")
    doc = await w.document(registration, paid="12.5")
    await w.row(doc, "12.5", payment)
    assert await w.carried(doc) == carries("236.55")

  async def test_follows_a_stornoed_registration_to_its_correction_whose_ledger_line_is_the_debt_now(self, w: _World) -> None:
    registration, correction = await w.registration("37.5"), await w.registration("361.55")
    await reverse(w.session, registration, correction)
    assert await w.carried(await w.document(registration)) == carries("361.55")

  async def test_follows_a_stornoed_payment_voucher_to_its_correction(self, w: _World) -> None:
    registration, payment, correction = await w.registration("361.55"), await w.payment("130"), await w.payment("125")
    await reverse(w.session, payment, correction)
    doc = await w.document(registration, paid="12.5")
    await w.row(doc, "12.5", payment)
    assert await w.carried(doc) == carries("236.55")

  async def test_a_document_with_no_registration_answers_the_reason(self, w: _World) -> None:
    assert await w.carried(await w.document(None)) == refusal("no_registration_voucher")

  async def test_a_registration_stornoed_with_no_correction_is_not_live(self, w: _World) -> None:
    registration = await w.registration("361.55")
    await reverse(w.session, registration, None)
    assert await w.carried(await w.document(registration)) == refusal("registration_voucher_not_live")

  async def test_a_registration_another_document_names_is_refused_or_reported_as_shared(self, w: _World) -> None:
    registration = await w.registration("361.55")
    doc = await w.document(registration)
    if w.side == "customer":
      async with refused(w.session) as r:
        await w.document(registration)
      assert r.sqlstate == "23505"
      return
    await w.document(registration)
    assert await w.carried(doc) == refusal("registration_voucher_shared")

  async def test_payment_rows_that_do_not_add_up_to_paid_amount_are_a_mismatch(self, w: _World) -> None:
    registration, payment = await w.registration("361.55"), await w.payment("125")
    doc = await w.document(registration, paid="12.5")
    await w.row(doc, "10", payment)
    assert await w.carried(doc) == refusal("payment_history_mismatch")

  async def test_a_payment_row_with_no_voucher_is_a_mismatch(self, w: _World) -> None:
    doc = await w.document(await w.registration("361.55"), paid="12.5")
    await w.row(doc, "12.5", None)
    assert await w.carried(doc) == refusal("payment_history_mismatch")

  async def test_a_payment_voucher_stornoed_with_no_correction_is_not_posted(self, w: _World) -> None:
    registration, payment = await w.registration("361.55"), await w.payment("125")
    await reverse(w.session, payment, None)
    doc = await w.document(registration, paid="12.5")
    await w.row(doc, "12.5", payment)
    assert await w.carried(doc) == refusal("payment_voucher_not_posted")

  async def test_a_batch_voucher_that_also_settles_another_document_is_shared(self, w: _World) -> None:
    registration, payment = await w.registration("361.55"), await w.payment("250")
    doc = await w.document(registration, paid="12.5")
    other = await w.document(await w.registration("361.55"), paid="12.5")
    await w.row(doc, "12.5", payment)
    await w.row(other, "12.5", payment)
    assert await w.carried(doc) == refusal("payment_voucher_shared")

  async def test_nothing_left_on_the_ledger_of_an_open_document_answers_the_reason(self, w: _World) -> None:
    registration, payment = await w.registration("361.55"), await w.payment("361.55")
    doc = await w.document(registration, paid="12.5")
    await w.row(doc, "12.5", payment)
    assert await w.carried(doc) == refusal("no_liability_left")

  async def test_a_ledger_past_the_limit_from_the_document_is_a_rattelse_of_the_debt_not_a_rate(self, w: _World) -> None:
    # 99.58 USD at 9.2738 owes 923.49 kr; the rättelse left 738.75 kr.
    doc = await w.document(await w.registration("738.75"), total="99.58", rate="9.2738")
    assert await w.carried(doc) == {**refusal("ledger_rate_mismatch"), "expected_sek": D("923.49"), "ledger_sek": D("738.75")}

  async def test_a_ledger_inside_the_limit_answers_what_it_says(self, w: _World) -> None:
    # 37.50 x 9.6414 = 361.55; the registration carries 330 kr, 8.7 % off.
    assert await w.carried(await w.document(await w.registration("330"))) == carries("330")

  async def test_a_document_with_no_rate_cannot_stray_from_one(self, w: _World) -> None:
    assert await w.carried(await w.document(await w.registration("100"), rate=None)) == carries("100")

  async def test_more_payment_rows_than_any_real_document_are_refused(self, w: _World) -> None:
    doc = await w.document(await w.registration("3615.5"), total="375", paid="51")
    for _ in range(51):
      await w.row(doc, "1", await w.payment("9"))
    assert await w.carried(doc) == refusal("ledger_history_too_long")

  async def test_stays_inside_the_company_another_company_asking_finds_no_document(self, w: _World) -> None:
    doc = await w.document(await w.registration("361.55"))
    other = await seed_company(w.session)
    assert await w.carried(doc, other.company_id) == refusal("document_not_found")

  async def test_reads_as_the_caller_another_company_is_hidden_from_a_member(self, w: _World) -> None:
    doc = await w.document(await w.registration("361.55"))
    other = await seed_company(w.session)
    async with company_scope(w.session, other.user_id, other.company_id):
      assert await w.carried(doc, other.company_id) == refusal("document_not_found")

  async def test_a_member_reads_their_own_document(self, w: _World) -> None:
    doc = await w.document(await w.registration("361.55"))
    async with company_scope(w.session, w.company.user_id, w.company.company_id):
      assert await w.carried(doc) == carries("361.55")


async def test_the_supplier_ledger_counts_two_rows_on_one_voucher_once(session: AsyncSession, company: Seeded) -> None:
  w = _World(session, company, "supplier")
  registration, payment = await w.registration("361.55"), await w.payment("125")
  doc = await w.document(registration, paid="12.5")
  await w.row(doc, "5", payment)
  await w.row(doc, "7.5", payment)
  assert await w.carried(doc) == carries("236.55")


async def test_the_customer_ledger_leaves_1513_out_skatteverkets_share_is_never_the_customers_to_pay(session: AsyncSession, company: Seeded) -> None:
  w = _World(session, company, "customer")
  registration = await insert_posted_journal_entry(
    session,
    company,
    voucher_number=0,
    lines=[Line("1510", debit_amount=300), Line("1513", debit_amount="61.55"), Line("3001", credit_amount="361.55")],
  )
  assert await w.carried(await w.document(registration, remaining="31.12")) == carries("300")


class TestLiveJournalEntry:
  """Python-only: the branches of live_journal_entry the suite above does not reach."""

  async def test_two_corrections_of_one_verifikat_answer_none(self, session: AsyncSession, company: Seeded) -> None:
    original, first, second = [await voucher(session, company, "customer", "100", "registration") for _ in range(3)]
    await reverse(session, original, first)
    await reverse(session, original, second)
    assert await live_journal_entry(session, company.company_id, original) == (None, False)

  async def test_follows_ten_corrections_and_calls_an_eleventh_exhausted(self, session: AsyncSession, company: Seeded) -> None:
    chain = [await voucher(session, company, "customer", "100", "registration") for _ in range(12)]
    for entry, correction in zip(chain, chain[1:], strict=False):
      await reverse(session, entry, correction)
    assert await live_journal_entry(session, company.company_id, chain[1]) == (chain[-1], False)
    assert await live_journal_entry(session, company.company_id, chain[0]) == (None, True)
