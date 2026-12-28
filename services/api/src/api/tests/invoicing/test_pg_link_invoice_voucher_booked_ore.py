"""Port of tests/pg/link-invoice-voucher-booked-ore.pg.test.ts: link_invoice_to_voucher
(api.invoices.voucher_matching.link_invoice_to_voucher_rpc) on a SEK invoice whose own verifikat booked the
öresavrundning: 1510 at the rounded "Att betala" and the öre on 3740.

A verifikat whose side has exactly what 1510 carries left settles the invoice in full; an invoice whose 1510 carries the
remainder links as before."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.voucher_matching import link_invoice_to_voucher_rpc
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = Decimal
_numbers = count(1)


def line(account: str, debit: str | int, credit: str | int) -> Line:
  return Line(account, debit_amount=debit, credit_amount=credit)


async def post_entry(session: AsyncSession, s: Seeded, day: date, lines: Sequence[Line], source_type: str = "manual") -> UUID:
  return await insert_posted_journal_entry(
    session, s, voucher_number=next(_numbers), entry_date=day, description="Verifikat", source_type=source_type, lines=lines
  )


async def insert_invoice(session: AsyncSession, s: Seeded, total: str, lines: Sequence[Line]) -> tuple[UUID, UUID]:
  """A sent SEK invoice of `total` whose issue verifikat posts `lines`: (invoice, issue verifikat)."""
  issue_id = await post_entry(session, s, date(2026, 3, 1), lines, "invoice_created")
  customer_id, invoice_id = uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": s.user_id, "c": s.company_id},
  )
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency,
         subtotal, vat_amount, total, vat_treatment, vat_rate, status, paid_amount, remaining_amount, journal_entry_id)
      VALUES (:id, :u, :c, :customer, :number, '2026-03-01', '2026-03-31', 'SEK',
              :total, 0, :total, 'standard_25', 25, 'sent', 0, :total, :issue)
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "customer": customer_id,
      "number": f"F-{str(invoice_id)[:8]}",
      "total": D(total),
      "issue": issue_id,
    },
  )
  return invoice_id, issue_id


async def rounded_up(session: AsyncSession, s: Seeded) -> tuple[UUID, UUID]:
  """999,75 issued with 1510 at 1 000 and the 0,25 credited to 3740."""
  return await insert_invoice(session, s, "999.75", [line("1510", 1000, 0), line("3001", 0, "799.8"), line("2611", 0, "199.95"), line("3740", 0, "0.25")])


async def rounded_down(session: AsyncSession, s: Seeded) -> tuple[UUID, UUID]:
  """1 000,40 issued with 1510 at 1 000 and the 0,40 debited to 3740."""
  return await insert_invoice(session, s, "1000.4", [line("1510", 1000, 0), line("3740", "0.4", 0), line("3001", 0, "800.32"), line("2611", 0, "200.08")])


async def exact(session: AsyncSession, s: Seeded) -> tuple[UUID, UUID]:
  """999,75 issued with 1510 at the total: the öre are the payment's to book."""
  return await insert_invoice(session, s, "999.75", [line("1510", "999.75", 0), line("3001", 0, "799.8"), line("2611", 0, "199.95")])


async def payment(session: AsyncSession, s: Seeded, amount: str | int) -> UUID:
  """A payment booked by hand that clears `amount` off 1510."""
  return await post_entry(session, s, date(2026, 3, 20), [line("1930", amount, 0), line("1510", 0, amount)])


async def link(session: AsyncSession, s: Seeded, invoice_id: UUID, voucher_id: UUID, amount: str | None = None) -> dict[str, Any]:
  return await link_invoice_to_voucher_rpc(session, invoice_id, voucher_id, s.user_id, s.company_id, None, D(amount) if amount else None)


def settled(result: dict[str, Any]) -> tuple[Any, ...]:
  """(ok, invoice_status, payment_amount) of the link's answer."""
  assert result["ok"], result
  return result["ok"], result["invoice_status"], D(str(result["payment_amount"]))


def refusal(result: dict[str, Any]) -> tuple[bool, str | None]:
  return result["ok"], result.get("code")


def number(value: Any) -> Decimal:
  return D(str(value))


async def invoice_row(session: AsyncSession, invoice_id: UUID) -> tuple[str, Decimal, Decimal]:
  row = (await session.execute(text("SELECT status, paid_amount, remaining_amount FROM invoices WHERE id = :i"), {"i": invoice_id})).one()
  return row[0], row[1], row[2]


async def reskontra_and_1510(session: AsyncSession, invoice_ids: list[UUID], entry_ids: list[UUID]) -> tuple[Decimal, Decimal]:
  """The judge: what the kundreskontra says is open on the invoices against what 1510 holds over every verifikat that
  touched them. They must agree to the öre."""
  reskontra = await scalar(session, "SELECT COALESCE(SUM(remaining_amount), 0) FROM invoices WHERE id = ANY(:ids)", ids=invoice_ids)
  ledger = await scalar(
    session,
    "SELECT COALESCE(SUM(debit_amount - credit_amount), 0) FROM journal_entry_lines WHERE journal_entry_id = ANY(:ids) AND account_number = '1510'",
    ids=entry_ids,
  )
  return reskontra, ledger


async def journal_count(session: AsyncSession, s: Seeded) -> int:
  return await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=s.company_id)


class TestAnInvoiceWhoseIssueVerifikatBookedTheOresavrundning:
  async def test_rounded_up_the_payment_of_1000_settles_999_75_in_full_and_1510_ends_at_zero(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id, issue_id = await rounded_up(session, s)
    payment_id = await payment(session, s, 1000)
    entries = await journal_count(session, s)

    result = await link(session, s, invoice_id, payment_id)

    assert settled(result) == (True, "paid", D("999.75"))
    assert number(result["remaining_amount"]) == 0
    assert number(result["voucher_remaining"]) == 0
    assert await invoice_row(session, invoice_id) == ("paid", D("999.75"), 0)
    assert await reskontra_and_1510(session, [invoice_id], [issue_id, payment_id]) == (0, 0)
    # The link posts nothing: the voucher is the payment.
    assert await journal_count(session, s) == entries

  async def test_rounded_down_the_payment_of_1000_settles_1000_40_in_full_instead_of_leaving_0_40_open(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id, issue_id = await rounded_down(session, s)
    payment_id = await payment(session, s, 1000)

    result = await link(session, s, invoice_id, payment_id)

    assert settled(result) == (True, "paid", D("1000.4"))
    assert number(result["remaining_amount"]) == 0
    assert number(result["voucher_remaining"]) == 0
    assert await invoice_row(session, invoice_id) == ("paid", D("1000.4"), 0)
    assert await reskontra_and_1510(session, [invoice_id], [issue_id, payment_id]) == (0, 0)

    # The verifikat is used up: it pays no other invoice.
    other, _ = await exact(session, s)
    assert refusal(await link(session, s, other, payment_id)) == (False, "LINK_VOUCHER_FULLY_ALLOCATED")

  async def test_a_kreditfaktura_whose_verifikat_mirrored_the_rounding_pays_a_new_invoice_of_the_same_amount(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # The customer's credit: a kreditfaktura of 999,75 booked as Cr 1510 1 000 / Dr 3740 0,25.
    credit_id = await post_entry(
      session, s, date(2026, 3, 10), [line("1510", 0, 1000), line("3001", "799.8", 0), line("2611", "199.95", 0), line("3740", "0.25", 0)]
    )
    invoice_id, issue_id = await rounded_up(session, s)

    result = await link(session, s, invoice_id, credit_id)

    assert settled(result) == (True, "paid", D("999.75"))
    assert number(result["voucher_remaining"]) == 0
    assert await reskontra_and_1510(session, [invoice_id], [issue_id, credit_id]) == (0, 0)

  async def test_a_stated_share_of_the_whole_remainder_or_of_the_rounded_amount_settles_in_full(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    up, _ = await rounded_up(session, s)
    assert settled(await link(session, s, up, await payment(session, s, 1000), "1000")) == (True, "paid", D("999.75"))

    down, _ = await rounded_down(session, s)
    result = await link(session, s, down, await payment(session, s, 1000), "1000.4")
    assert settled(result) == (True, "paid", D("1000.4"))
    assert number(result["voucher_remaining"]) == 0

  async def test_one_verifikat_that_pays_two_invoices_the_rounded_one_settles_on_what_1510_carries_for_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    a, a_issue = await rounded_down(session, s)
    b, b_issue = await insert_invoice(session, s, "500", [line("1510", 500, 0), line("3001", 0, 400), line("2611", 0, 100)])
    bundle = await payment(session, s, 1500)

    assert settled(await link(session, s, b, bundle, "500")) == (True, "paid", 500)
    result = await link(session, s, a, bundle)
    assert settled(result) == (True, "paid", D("1000.4"))
    assert number(result["voucher_remaining"]) == 0
    assert await reskontra_and_1510(session, [a, b], [a_issue, b_issue, bundle]) == (0, 0)

  async def test_a_verifikat_with_other_than_what_1510_carries_left_links_as_before(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # A share of the remainder off a verifikat of 999,80: accepted.
    up, _ = await rounded_up(session, s)
    share = await link(session, s, up, await payment(session, s, "999.8"), "999.75")
    assert settled(share) == (True, "paid", D("999.75"))
    assert number(share["voucher_remaining"]) == D("0.05")

    # A share of the remainder past what the verifikat holds: refused.
    down, _ = await rounded_down(session, s)
    over = await payment(session, s, "1000.2")
    assert refusal(await link(session, s, down, over, "1000.4")) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_VOUCHER")
    assert await invoice_row(session, down) == ("sent", 0, D("1000.4"))

  async def test_a_part_payment_and_a_payment_past_what_1510_carries_link_as_before(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id, issue_id = await rounded_down(session, s)
    over = await payment(session, s, 1500)
    assert refusal(await link(session, s, invoice_id, over)) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING")

    part = await payment(session, s, 400)
    assert settled(await link(session, s, invoice_id, part)) == (True, "partially_paid", 400)
    assert await invoice_row(session, invoice_id) == ("partially_paid", 400, D("600.4"))

    # The rest: 600 clears what 1510 carries (1 000 less 400) and settles 600,40.
    rest = await payment(session, s, 600)
    assert settled(await link(session, s, invoice_id, rest)) == (True, "paid", D("600.4"))
    assert await reskontra_and_1510(session, [invoice_id], [issue_id, part, rest]) == (0, 0)

  async def test_after_a_part_payment_that_leaves_whole_kronor_open_the_rest_that_clears_1510_settles_in_full(self, session: AsyncSession) -> None:
    """20261127121500"""
    s = await seed_company(session)
    up, up_issue = await rounded_up(session, s)
    up_part = await payment(session, s, "499.75")
    result = await link(session, s, up, up_part)
    assert (settled(result)[1], number(result["remaining_amount"])) == ("partially_paid", 500)
    # 1510 carries 500,25, and the 500,25 that clears it is not more than the 500 open.
    up_rest = await payment(session, s, "500.25")
    assert settled(await link(session, s, up, up_rest)) == (True, "paid", 500)
    assert await reskontra_and_1510(session, [up], [up_issue, up_part, up_rest]) == (0, 0)

    down, down_issue = await rounded_down(session, s)
    down_part = await payment(session, s, "400.4")
    result = await link(session, s, down, down_part)
    assert (settled(result)[1], number(result["remaining_amount"])) == ("partially_paid", 600)
    # 1510 carries 599,60, and the 599,60 that clears it is not a part payment that leaves 0,40 open.
    down_rest = await payment(session, s, "599.6")
    assert settled(await link(session, s, down, down_rest)) == (True, "paid", 600)
    assert await reskontra_and_1510(session, [down], [down_issue, down_part, down_rest]) == (0, 0)

  async def test_an_invoice_whose_1510_carries_the_remainder_still_refuses_the_rounded_payment(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id, _ = await exact(session, s)

    # Linked as the payment, 1 000 would leave 0,25 on 1510: the öre are the payment verifikat's to book (Cr 3740), and
    # this one does not.
    assert refusal(await link(session, s, invoice_id, await payment(session, s, 1000))) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING")

    assert settled(await link(session, s, invoice_id, await payment(session, s, "999.75"))) == (True, "paid", D("999.75"))
