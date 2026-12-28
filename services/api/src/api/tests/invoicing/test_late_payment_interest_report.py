"""Port of src/lib/invoices/__tests__/late-payment-interest-report.test.ts (16) over real invoices, payments and verifikat."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.common.db_error import DatabaseError
from api.invoices.late_payment_interest_report import get_late_payment_interest_report
from api.models.user import User
from api.tests.fixtures.pg import scalar
from api.tests.invoicing.conftest import insert_customer, insert_invoice, upsert_settings
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

AS_OF = "2026-10-26"


class Books:
  """A company's invoices and the payments on them. The rows are only read, so they are written with triggers and foreign
  keys off (a payment names a verifikat of any source_type)."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.vouchers = 0

  async def invoice(self, number: str | None = "1042", **columns: Any) -> UUID:
    values: dict[str, Any] = {"status": "paid", "due_date": date(2026, 9, 1), "invoice_date": date(2026, 8, 1), **columns}
    if "customer_id" not in values:
      values["customer_id"] = await insert_customer(self.session, self.company, self.user.id, "Kund AB")
    return await insert_invoice(self.session, self.company, self.user.id, invoice_number=number, **values)

  async def pay(self, invoice: UUID, on: str = "2026-09-21", amount: Any = 12500, source_type: str | None = "invoice_paid") -> None:
    session = self.session
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    entry = None
    if source_type is not None:
      self.vouchers += 1
      entry = await scalar(
        session,
        """
        INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
        VALUES (:u, :c, gen_random_uuid(), :n, 'A', :d, 'Betalning', :s, 'posted') RETURNING id
        """,
        u=self.user.id,
        c=self.company,
        n=self.vouchers,
        d=date.fromisoformat(on),
        s=source_type,
      )
    await session.execute(
      text("""
        INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
        VALUES (:u, :c, :i, :d, :a, 'SEK', :e)
      """),
      {"u": self.user.id, "c": self.company, "i": invoice, "d": date.fromisoformat(on), "a": Decimal(str(amount)), "e": entry},
    )
    await session.execute(text("SET LOCAL session_replication_role = origin"))

  async def paid_late(self, number: str = "1042", **columns: Any) -> UUID:
    invoice = await self.invoice(number, **columns)
    await self.pay(invoice)
    return invoice

  async def report(self) -> dict[str, Any]:
    return await get_late_payment_interest_report(self.session, self.company, AS_OF)

  async def charge(self, invoice: UUID, by: UUID) -> None:
    await self.session.execute(text("UPDATE invoices SET late_interest_invoice_id = :by WHERE id = :id"), {"by": by, "id": invoice})


@pytest.fixture
def books(session: AsyncSession, company: UUID, user: User) -> Books:
  return Books(session, company, user)


async def test_charges_a_payment_booked_after_the_due_date_at_referensranta_plus_8_pp(books: Books, session: AsyncSession, company: UUID, user: User) -> None:
  customer = await insert_customer(session, company, user.id, "Kund AB")
  invoice = await books.paid_late(customer_id=customer)
  report = await books.report()
  # 12 500 x 0.10 x 20 / 365 = 68.49
  assert report["paid_late"] == [
    {
      "invoice_id": str(invoice),
      "invoice_number": "1042",
      "customer_id": str(customer),
      "customer_name": "Kund AB",
      "currency": "SEK",
      "due_date": "2026-09-01",
      "paid_late_amount": 12500,
      "last_payment_date": "2026-09-21",
      "days_late": 20,
      "interest": Decimal("68.49"),
      "fully_paid": True,
      "interest_invoice": None,
    }
  ]
  assert (report["as_of"], report["rate"], report["rate_is_override"]) == (AS_OF, Decimal("0.1"), False)
  assert report["totals"] == [{"currency": "SEK", "paid_late_interest": Decimal("68.49"), "overdue_interest": 0}]


async def test_reads_only_this_company_payments_with_a_verifikat_up_to_as_of(books: Books, session: AsyncSession, user: User) -> None:
  other = Books(session, await make_company(session, user, name="Other AB", active=False), user)
  await other.paid_late()
  await other.invoice("1050", status="sent", remaining_amount=Decimal(100))
  await books.pay(await books.invoice("1"), on="2026-10-27")
  await books.pay(await books.invoice("2"), source_type=None)
  report = await books.report()
  assert (report["paid_late"], report["overdue_open"], report["totals"]) == ([], [], [])


async def test_leaves_out_payments_whose_verifikat_came_with_an_import_and_other_non_payments(books: Books) -> None:
  for source in ("import", "opening_balance", "credit_note", "customer_loss", "collection_settlement"):
    await books.pay(await books.invoice(source), source_type=source)
  report = await books.report()
  assert (report["paid_late"], report["totals"]) == ([], [])


async def test_does_not_list_a_payment_made_on_or_before_the_due_date(books: Books) -> None:
  invoice = await books.invoice()
  await books.pay(invoice, on="2026-09-01", amount=100)
  await books.pay(invoice, on="2026-08-20", amount=100)
  assert (await books.report())["paid_late"] == []


async def test_charges_only_the_part_that_was_paid_late_per_payment(books: Books) -> None:
  invoice = await books.invoice()
  await books.pay(invoice, on="2026-08-30", amount=10000)
  # 2 500 x 0.10 x 10 / 365 = 6.849..., 3 650 x 0.10 x 30 / 365 = 30.00
  await books.pay(invoice, on="2026-09-11", amount=2500)
  await books.pay(invoice, on="2026-10-01", amount=3650)
  [row] = (await books.report())["paid_late"]
  assert (row["paid_late_amount"], row["last_payment_date"], row["days_late"], row["interest"]) == (6150, "2026-10-01", 30, Decimal("36.85"))


async def test_skips_credit_notes_quotes_and_other_document_types(books: Books) -> None:
  original = await books.invoice("1041")
  await books.pay(await books.invoice("K1", status="sent", credited_invoice_id=original, total=Decimal(-500)))
  await books.pay(await books.invoice("K2", total=Decimal(-500), subtotal=Decimal(-400), vat_amount=Decimal(-100)))
  await books.pay(await books.invoice("Q1", document_type="quote"))
  assert (await books.report())["paid_late"] == []


async def test_accrues_interest_on_an_overdue_open_invoice_up_to_as_of(books: Books) -> None:
  due, amount = date(2026, 10, 16), Decimal(3650)
  invoice = await books.invoice("1050", status="sent", due_date=due, remaining_amount=amount, total=amount)
  await books.invoice("1051", status="sent", due_date=date(2026, 10, 26), remaining_amount=amount, total=amount)
  await books.invoice(None, status="draft", due_date=due, remaining_amount=amount, total=amount)
  report = await books.report()
  # 3 650 x 0.10 x 10 / 365 = 10.00
  assert report["overdue_open"] == [
    {
      "invoice_id": str(invoice),
      "invoice_number": "1050",
      "customer_name": "Kund AB",
      "currency": "SEK",
      "due_date": "2026-10-16",
      "remaining_amount": 3650,
      "days_overdue": 10,
      "interest": 10,
    }
  ]
  assert report["totals"] == [{"currency": "SEK", "paid_late_interest": 0, "overdue_interest": 10}]


# Not in the original suite: localeCompare's order, where code points put every capital first.
async def test_orders_ties_on_the_invoice_number_as_locale_compare_does(books: Books) -> None:
  for number in ("F-2", "f-1", "f-3"):
    await books.paid_late(number)
    await books.invoice(number + "0", status="sent", remaining_amount=Decimal(3650), total=Decimal(3650))
  report = await books.report()
  assert [row["invoice_number"] for row in report["paid_late"]] == ["f-1", "F-2", "f-3"]
  assert [row["invoice_number"] for row in report["overdue_open"]] == ["f-10", "F-20", "f-30"]


async def own_rate(books: Books, rate: str) -> None:
  await upsert_settings(books.session, books.company, books.user.id, reminder_interest_rate_override=Decimal(rate))


async def test_uses_the_companys_own_rate_flat_when_it_set_one(books: Books) -> None:
  await own_rate(books, "0.12")
  await books.paid_late()
  report = await books.report()
  # 12 500 x 0.12 x 20 / 365 = 82.19
  assert report["paid_late"][0]["interest"] == Decimal("82.19")
  assert (report["rate"], report["rate_is_override"]) == (Decimal("0.12"), True)


async def test_holds_a_private_person_at_the_consumer_ceiling_and_says_so(books: Books, session: AsyncSession, company: UUID, user: User) -> None:
  await own_rate(books, "0.25")
  await books.paid_late("1", customer_id=await insert_customer(session, company, user.id, "Anna", customer_type="individual"))
  await books.paid_late("2", customer_id=await insert_customer(session, company, user.id, "Kund AB", customer_type="swedish_business"))
  report = await books.report()
  # Ceiling 2% + 20 = 22%: 12 500 x 0.22 x 20 / 365 = 150.68. The company debtor pays the agreed 25%: 171.23.
  assert {r["customer_name"]: r["interest"] for r in report["paid_late"]} == {"Anna": Decimal("150.68"), "Kund AB": Decimal("171.23")}
  assert (report["rate"], report["consumer_rate_ceiling"]) == (Decimal("0.25"), Decimal("0.22"))


async def test_reports_no_ceiling_when_the_own_rate_is_under_it(books: Books) -> None:
  await own_rate(books, "0.12")
  await books.paid_late()
  assert (await books.report())["consumer_rate_ceiling"] is None


async def test_keeps_each_currency_apart_in_the_totals(books: Books) -> None:
  await books.pay(await books.invoice("E1", currency="EUR", exchange_rate=Decimal(11)), amount=1000)
  await books.paid_late()
  report = await books.report()
  assert [t["currency"] for t in report["totals"]] == ["EUR", "SEK"]
  assert [r["interest"] for r in report["paid_late"] if r["currency"] == "EUR"] == [Decimal("5.48")]


async def test_never_lists_a_rantefaktura_it_earns_no_interest_of_its_own(books: Books) -> None:
  await books.paid_late("1060", is_late_interest_invoice=True)
  await books.invoice("1061", is_late_interest_invoice=True, status="sent", remaining_amount=Decimal("68.49"))
  report = await books.report()
  assert (report["paid_late"], report["overdue_open"], report["totals"]) == ([], [], [])


async def test_names_the_rantefaktura_that_charges_an_invoice_its_number_or_the_draft_label(books: Books) -> None:
  first, second = await books.paid_late("1"), await books.paid_late("2")
  sent = await books.invoice("1060", is_late_interest_invoice=True, status="sent")
  draft = await books.invoice(None, is_late_interest_invoice=True, status="draft")
  await books.charge(first, sent)
  await books.charge(second, draft)
  assert {r["invoice_number"]: r["interest_invoice"] for r in (await books.report())["paid_late"]} == {
    "1": {"id": str(sent), "invoice_number": "1060", "status": "sent"},
    "2": {"id": str(draft), "invoice_number": "(Utkast)", "status": "draft"},
  }


async def test_reads_a_cancelled_rantefaktura_as_charging_nothing(books: Books) -> None:
  await books.charge(await books.paid_late(), await books.invoice("1060", is_late_interest_invoice=True, status="cancelled"))
  assert (await books.report())["paid_late"][0]["interest_invoice"] is None


async def test_says_whether_the_invoice_is_paid_in_full_so_its_interest_is_final(books: Books) -> None:
  await books.paid_late("1")
  await books.paid_late("2", status="partially_paid", remaining_amount=Decimal(10))
  # Added in the port: equal payment dates come in number order.
  assert [(r["invoice_number"], r["fully_paid"]) for r in (await books.report())["paid_late"]] == [("1", True), ("2", False)]


async def test_surfaces_a_database_error_instead_of_an_empty_list(books: Books, session: AsyncSession) -> None:
  await session.execute(text("ALTER TABLE invoice_payments RENAME TO invoice_payments_gone"))
  with pytest.raises(DatabaseError):
    await books.report()
