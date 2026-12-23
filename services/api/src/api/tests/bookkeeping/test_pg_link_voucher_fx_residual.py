"""Port of tests/pg/link-voucher-fx-residual.pg.test.ts (migration 20260830140000_link_voucher_rpcs_fx_residual_
settlement, widened to kontantmetoden by 20260919110000): a foreign invoice whose receivable/payable was booked in plain
SEK can be settled by a SEK payment voucher, the FX residual booked to 7960/3960 as its own balanced verifikat (the
linked voucher is posted and immutable), with match_batch_allocate's cross-currency sign conventions.

link_invoice_to_voucher is invoicing's (api.invoices.voucher_matching) and link_supplier_invoice_to_voucher purchasing's
(api.supplier_invoices.voucher_settlement_rpc). The case that reads a booked kontantmetod invoice on its 1510 credit
waits for invoicing.delta.18, which brings the RPC to f55bc8614. The fixture vouchers go through the
engine lifecycle (draft, lines, then commit_journal_entry), as the TS's did.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.invoices.service import link_invoice_to_voucher
from api.supplier_invoices.service import link_supplier_invoice_to_voucher
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_user, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

HEAD_SETTLEMENT_SIDE = pytest.mark.needs_stub("api.invoices.voucher_matching.link_invoice_to_voucher_rpc at f55bc8614 (invoicing.delta.18)")

_seq = 0


def next_seq() -> int:
  global _seq
  _seq += 1
  return _seq


async def seed_tenant(session: AsyncSession) -> Seeded:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, name="FX Test AB")
  await insert_company_member(session, company_id, user_id, "owner")
  return Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id))


async def use_cash_method(session: AsyncSession, s: Seeded) -> None:
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id, accounting_method) VALUES (:u, :c, 'cash')"), {"u": s.user_id, "c": s.company_id}
  )


async def seed_customer_invoice(
  session: AsyncSession, s: Seeded, *, currency: str, total: int, total_sek: int | None, exchange_rate: Decimal | int | None
) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Utländsk Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": s.user_id, "c": s.company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency, exchange_rate, subtotal,
         vat_amount, total, total_sek, vat_treatment, vat_rate, status, paid_amount, remaining_amount)
      VALUES (:id, :u, :c, :customer, :number, DATE '2026-04-01', DATE '2026-05-01', :currency, :rate, :total, 0, :total,
              :total_sek, 'standard_25', 25, 'sent', 0, :total)
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "customer": customer_id,
      "number": f"F-{next_seq()}",
      "currency": currency,
      "rate": exchange_rate,
      "total": total,
      "total_sek": total_sek,
    },
  )
  return invoice_id


async def seed_supplier_invoice(session: AsyncSession, s: Seeded, *, currency: str, total: int, exchange_rate: Decimal | int | None) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Utlandsleverantör AB', 'swedish_business', 'SE', 30, :currency)
    """),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id, "currency": currency},
  )
  invoice_id = uuid4()
  arrival_number = next_seq()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
         received_date, status, currency, exchange_rate, subtotal, vat_amount, total, paid_amount, remaining_amount,
         vat_treatment, reverse_charge, is_credit_note)
      VALUES (:id, :u, :c, :supplier, :arrival, :number, DATE '2026-04-01', DATE '2026-05-01', DATE '2026-04-01',
              'approved', :currency, :rate, :total, 0, :total, 0, :total, 'standard_25', false, false)
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "supplier": supplier_id,
      "arrival": arrival_number,
      "number": f"LF-{arrival_number}",
      "currency": currency,
      "rate": exchange_rate,
      "total": total,
    },
  )
  return invoice_id


@dataclass(frozen=True, slots=True)
class VLine:
  account: str
  debit: Decimal | int
  credit: Decimal | int
  currency: str | None = "SEK"
  amount_in_currency: Decimal | int | None = None


async def seed_voucher_with_lines(session: AsyncSession, s: Seeded, lines: Sequence[VLine], *, entry_date: date = date(2026, 5, 5)) -> UUID:
  """A posted voucher: draft, lines (the kronor in debit/credit, the line currency and amount_in_currency as document
  metadata), then commit_journal_entry."""
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
      VALUES (:id, :u, :c, :fp, 0, 'A', :d, 'Betalning', 'manual', 'draft')
    """),
    {"id": entry_id, "u": s.user_id, "c": s.company_id, "fp": s.fiscal_period_id, "d": entry_date},
  )
  for sort_order, line in enumerate(lines):
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines
          (journal_entry_id, account_number, debit_amount, credit_amount, currency, amount_in_currency, sort_order)
        VALUES (:je, :a, :d, :c, :currency, :aic, :o)
      """),
      {
        "je": entry_id,
        "a": line.account,
        "d": line.debit,
        "c": line.credit,
        "currency": line.currency if line.currency is not None else "SEK",
        "aic": line.amount_in_currency,
        "o": sort_order,
      },
    )
  await commit_journal_entry(session, s.company_id, entry_id)
  return entry_id


async def seed_voucher(
  session: AsyncSession,
  s: Seeded,
  *,
  debit_account: str,
  credit_account: str,
  sek_amount: int,
  line_currency: str = "SEK",
  amount_in_currency: int | None = None,
  entry_date: date = date(2026, 5, 5),
) -> UUID:
  """A posted, balanced two-line voucher; the defaults model the plain-SEK voucher the migration unblocks."""
  return await seed_voucher_with_lines(
    session,
    s,
    [
      VLine(debit_account, sek_amount, 0, line_currency, amount_in_currency),
      VLine(credit_account, 0, sek_amount, line_currency, amount_in_currency),
    ],
    entry_date=entry_date,
  )


async def link_invoice(session: AsyncSession, s: Seeded, invoice_id: UUID, voucher_id: UUID) -> dict[str, Any]:
  return await link_invoice_to_voucher(session, invoice_id, voucher_id, s.user_id, s.company_id, None)


async def link_supplier_invoice(session: AsyncSession, s: Seeded, supplier_invoice_id: UUID, voucher_id: UUID) -> dict[str, Any]:
  return await link_supplier_invoice_to_voucher(session, supplier_invoice_id, voucher_id, s.user_id, s.company_id, None)


async def assert_fx_entry(session: AsyncSession, fx_entry_id: Any, expected: list[tuple[str, int, int]]) -> None:
  """The FX residual verifikat exists, is posted with a real voucher number, balances exactly and carries the
  expected lines."""
  entry = (await session.execute(text("SELECT status, voucher_number FROM journal_entries WHERE id = :id"), {"id": fx_entry_id})).all()
  assert len(entry) == 1
  assert entry[0].status == "posted"
  assert entry[0].voucher_number > 0
  lines = (
    await session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order"),
      {"id": fx_entry_id},
    )
  ).all()
  assert [(line.account_number, line.debit_amount, line.credit_amount) for line in lines] == [(a, Decimal(d), Decimal(c)) for a, d, c in expected]
  debit_total = sum((line.debit_amount for line in lines), Decimal(0))
  assert debit_total == sum((line.credit_amount for line in lines), Decimal(0))
  assert debit_total > 0


async def other_entries(session: AsyncSession, s: Seeded, voucher_id: UUID) -> int:
  return await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c AND id <> :v", c=s.company_id, v=voucher_id)


async def invoice_state(session: AsyncSession, invoice_id: UUID, table: str = "invoices") -> Any:
  return (await session.execute(text(f"SELECT status, paid_amount, remaining_amount FROM {table} WHERE id = :id"), {"id": invoice_id})).one()


async def eur_invoice(session: AsyncSession, s: Seeded) -> UUID:
  """1000 EUR booked at 11.50: the receivable carries 11 500 kr."""
  return await seed_customer_invoice(session, s, currency="EUR", total=1000, total_sek=11500, exchange_rate=Decimal("11.5"))


class TestLinkInvoiceToVoucherFxResidual:
  async def test_books_the_shortfall_to_7960_loss_and_marks_the_invoice_paid(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    invoice_id = await eur_invoice(session, s)
    # The bank received 11 200 kr, booked plain SEK with no FX metadata.
    voucher_id = await seed_voucher(session, s, debit_account="1930", credit_account="1510", sek_amount=11200)
    result = await link_invoice(session, s, invoice_id, voucher_id)
    # Before the migration this was LINK_VOUCHER_CURRENCY_MISMATCH.
    assert (result["ok"], result["invoice_status"]) == (True, "paid")
    assert Decimal(str(result["payment_amount"])) == 1000
    assert Decimal(str(result["remaining_amount"])) == 0
    assert Decimal(str(result["fx_settled_sek"])) == 11200
    assert Decimal(str(result["fx_residual_sek"])) == 300
    assert result["fx_journal_entry_id"]
    # Residual verifikat: Dr 7960 300 / Cr 1510 300, balanced and posted.
    await assert_fx_entry(session, result["fx_journal_entry_id"], [("7960", 300, 0), ("1510", 0, 300)])
    # Payment row: full remaining in EUR, effective rate 11.2.
    payments = (
      await session.execute(
        text("SELECT amount, currency, payment_exchange_rate FROM invoice_payments WHERE invoice_id = :i AND journal_entry_id = :v"),
        {"i": invoice_id, "v": voucher_id},
      )
    ).all()
    assert [(p.amount, p.currency, p.payment_exchange_rate) for p in payments] == [(Decimal(1000), "EUR", Decimal("11.2"))]

  async def test_books_the_excess_to_3960_gain(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    invoice_id = await eur_invoice(session, s)
    # The bank received 11 800 kr: 300 kr above the booked receivable.
    voucher_id = await seed_voucher(session, s, debit_account="1930", credit_account="1510", sek_amount=11800)
    result = await link_invoice(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["invoice_status"]) == (True, "paid")
    assert Decimal(str(result["fx_residual_sek"])) == -300
    await assert_fx_entry(session, result["fx_journal_entry_id"], [("1510", 300, 0), ("3960", 0, 300)])

  async def test_books_no_residual_verifikat_when_the_sek_amounts_agree_exactly(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    invoice_id = await eur_invoice(session, s)
    voucher_id = await seed_voucher(session, s, debit_account="1930", credit_account="1510", sek_amount=11500)
    result = await link_invoice(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["invoice_status"]) == (True, "paid")
    assert Decimal(str(result["payment_amount"])) == 1000
    assert Decimal(str(result["fx_residual_sek"])) == 0
    assert result["fx_journal_entry_id"] is None
    assert await other_entries(session, s, voucher_id) == 0

  async def test_still_refuses_a_sek_voucher_far_off_the_booked_value(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    invoice_id = await eur_invoice(session, s)
    # Same magnitude, wrong unit: 1 000 kr is not 1 000 EUR. The 10 % band trips.
    voucher_id = await seed_voucher(session, s, debit_account="1930", credit_account="1510", sek_amount=1000)
    result = await link_invoice(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["code"]) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")
    assert result["details"]["reason"] == "fx_deviation_too_large"
    state = await invoice_state(session, invoice_id)
    assert (state.status, state.paid_amount, state.remaining_amount) == ("sent", 0, 1000)

  async def test_still_refuses_when_the_invoice_has_no_usable_exchange_rate(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    invoice_id = await seed_customer_invoice(session, s, currency="EUR", total=1000, total_sek=None, exchange_rate=None)
    voucher_id = await seed_voucher(session, s, debit_account="1930", credit_account="1510", sek_amount=11500)
    result = await link_invoice(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["code"]) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")

  async def test_still_refuses_an_invoice_labelled_line_that_carries_no_foreign_figure(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    invoice_id = await eur_invoice(session, s)
    # Labelled EUR but amount_in_currency NULL: malformed metadata, not a SEK-booked line. The refusal must survive.
    voucher_id = await seed_voucher(session, s, debit_account="1930", credit_account="1510", sek_amount=11500, line_currency="EUR", amount_in_currency=None)
    result = await link_invoice(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["code"]) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")

  async def test_refuses_a_mixed_voucher_whose_readable_line_carries_amount_in_currency_0(self, session: AsyncSession) -> None:
    # A 1510 credit labelled EUR with amount_in_currency 0 sums to 0 on the readable side, but its 50 kr ledger credit
    # is real and excluded from the SEK sum. A sum-based gate would settle 950 against a voucher crediting 1510 by
    # 1 000 kr (over-crediting AR by 50 and booking a phantom 7960 loss); the line-count gate refuses instead.
    s = await seed_tenant(session)
    invoice_id = await seed_customer_invoice(session, s, currency="EUR", total=100, total_sek=1000, exchange_rate=10)
    voucher_id = await seed_voucher_with_lines(
      session,
      s,
      [VLine("1930", 1000, 0), VLine("1510", 0, 950, currency=None), VLine("1510", 0, 50, currency="EUR", amount_in_currency=0)],
    )
    result = await link_invoice(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["code"]) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")
    state = await invoice_state(session, invoice_id)
    assert (state.status, state.paid_amount, state.remaining_amount) == ("sent", 0, 100)
    # No residual verifikat: the voucher is the only entry.
    assert await other_entries(session, s, voucher_id) == 0

  async def test_settles_a_foreign_invoice_on_kontantmetoden_without_writing_a_residual(self, session: AsyncSession) -> None:
    # A kontantmetod invoice never booked has no receivable, so there is no kursdifferens to true up: the link marks the
    # invoice paid against the verifikat that already holds the money and books nothing new.
    s = await seed_tenant(session)
    await use_cash_method(session, s)
    invoice_id = await eur_invoice(session, s)
    # Cash method matches the 19xx debit. 11 450 against 11 500 is the ordinary spread between the bank's rate and
    # Riksbankens.
    voucher_id = await seed_voucher(session, s, debit_account="1930", credit_account="3001", sek_amount=11450)
    result = await link_invoice(session, s, invoice_id, voucher_id)
    assert result["ok"] is True
    state = await invoice_state(session, invoice_id)
    assert (state.status, state.paid_amount, state.remaining_amount) == ("paid", 1000, 0)
    # No residual verifikat: the linked voucher stays the only entry.
    assert await other_entries(session, s, voucher_id) == 0
    # The payment row is the whole trace of the link: which voucher, and the rate the kronor settled at.
    payments = (
      await session.execute(
        text("SELECT journal_entry_id, amount, exchange_rate, payment_exchange_rate FROM invoice_payments WHERE invoice_id = :i"),
        {"i": invoice_id},
      )
    ).all()
    assert [(p.journal_entry_id, p.amount, p.exchange_rate, p.payment_exchange_rate) for p in payments] == [
      (voucher_id, Decimal(1000), Decimal("11.5"), Decimal("11.45"))
    ]

  @HEAD_SETTLEMENT_SIDE
  async def test_settles_a_booked_kontantmetod_invoice_on_its_1510_credit_and_books_the_residual(self, session: AsyncSession) -> None:
    # A kontantmetod company can still hold an invoice that reached the ledger (a year-end carry, #3440; a method switch,
    # the explicit Bokför route, migrated data). It has a 1510 balance at the invoice rate, so it is read on the 1510
    # credit like faktureringsmetoden (invoice_settlement_side) and the kronor settlement leaves a kursdifferens that is
    # booked. Same voucher as the unbooked case above; only journal_entry_id differs.
    s = await seed_tenant(session)
    await use_cash_method(session, s)
    invoice_id = await eur_invoice(session, s)
    registration_id = await seed_voucher(session, s, debit_account="1510", credit_account="3001", sek_amount=11500, entry_date=date(2026, 5, 1))
    await session.execute(text("UPDATE invoices SET journal_entry_id = :e WHERE id = :id"), {"e": registration_id, "id": invoice_id})
    voucher_id = await seed_voucher(session, s, debit_account="1930", credit_account="1510", sek_amount=11450)
    result = await link_invoice(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["invoice_status"]) == (True, "paid")
    assert Decimal(str(result["payment_amount"])) == 1000
    assert Decimal(str(result["fx_settled_sek"])) == 11450
    assert Decimal(str(result["fx_residual_sek"])) == 50
    # Booked 11 500 at the invoice rate, settled 11 450: Dr 7960 50 / Cr 1510 50.
    await assert_fx_entry(session, result["fx_journal_entry_id"], [("7960", 50, 0), ("1510", 0, 50)])
    state = await invoice_state(session, invoice_id)
    assert (state.status, state.remaining_amount) == ("paid", 0)
    assert await scalar(session, "SELECT count(*) FROM invoice_payments WHERE invoice_id = :i", i=invoice_id) == 1

  async def test_still_refuses_on_kontantmetoden_when_the_voucher_is_the_wrong_one(self, session: AsyncSession) -> None:
    # The widened gate must not widen the deviation band: 1 000 kr against a 1 000 EUR remainder is another voucher.
    s = await seed_tenant(session)
    await use_cash_method(session, s)
    invoice_id = await eur_invoice(session, s)
    voucher_id = await seed_voucher(session, s, debit_account="1930", credit_account="3001", sek_amount=1000)
    result = await link_invoice(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["code"]) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")
    assert result["details"]["reason"] == "fx_deviation_too_large"

  async def test_refuses_when_the_residual_would_land_in_a_locked_period_without_writing_anything(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    invoice_id = await eur_invoice(session, s)
    voucher_id = await seed_voucher(session, s, debit_account="1930", credit_account="1510", sek_amount=11200)
    # Lock the period AFTER the voucher exists: the residual verifikat may not be booked there, so the link is refused.
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :fp"), {"fp": s.fiscal_period_id})
    result = await link_invoice(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["code"]) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")
    assert result["details"]["reason"] == "fx_residual_period_locked"
    state = await invoice_state(session, invoice_id)
    assert (state.status, state.paid_amount) == ("sent", 0)

  async def test_regression_a_voucher_readable_in_the_invoice_currency_links_exactly_as_before(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    invoice_id = await eur_invoice(session, s)
    voucher_id = await seed_voucher(session, s, debit_account="1930", credit_account="1510", sek_amount=11500, line_currency="EUR", amount_in_currency=1000)
    result = await link_invoice(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["invoice_status"]) == (True, "paid")
    assert Decimal(str(result["payment_amount"])) == 1000
    # The readable path never engages the fallback: no residual verifikat.
    assert result["fx_journal_entry_id"] is None


async def eur_supplier_invoice(session: AsyncSession, s: Seeded) -> UUID:
  return await seed_supplier_invoice(session, s, currency="EUR", total=1000, exchange_rate=Decimal("11.5"))


class TestLinkSupplierInvoiceToVoucherFxResidual:
  async def test_books_the_underpayment_to_3960_gain_and_marks_the_invoice_paid(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    supplier_invoice_id = await eur_supplier_invoice(session, s)
    # Paid 11 200 kr against an 11 500 kr booked liability: 300 kr gain.
    voucher_id = await seed_voucher(session, s, debit_account="2440", credit_account="1930", sek_amount=11200)
    result = await link_supplier_invoice(session, s, supplier_invoice_id, voucher_id)
    assert (result["ok"], result["invoice_status"]) == (True, "paid")
    assert Decimal(str(result["payment_amount"])) == 1000
    assert Decimal(str(result["fx_residual_sek"])) == 300
    await assert_fx_entry(session, result["fx_journal_entry_id"], [("2440", 300, 0), ("3960", 0, 300)])
    payments = (
      await session.execute(
        text("""
          SELECT amount, currency, payment_exchange_rate FROM supplier_invoice_payments
          WHERE supplier_invoice_id = :i AND journal_entry_id = :v
        """),
        {"i": supplier_invoice_id, "v": voucher_id},
      )
    ).all()
    assert [(p.amount, p.currency, p.payment_exchange_rate) for p in payments] == [(Decimal(1000), "EUR", Decimal("11.2"))]

  async def test_books_the_overpayment_to_7960_loss(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    supplier_invoice_id = await eur_supplier_invoice(session, s)
    # Paid 11 800 kr against the 11 500 kr booked liability: 300 kr loss.
    voucher_id = await seed_voucher(session, s, debit_account="2440", credit_account="1930", sek_amount=11800)
    result = await link_supplier_invoice(session, s, supplier_invoice_id, voucher_id)
    assert (result["ok"], result["invoice_status"]) == (True, "paid")
    assert Decimal(str(result["fx_residual_sek"])) == -300
    await assert_fx_entry(session, result["fx_journal_entry_id"], [("7960", 300, 0), ("2440", 0, 300)])

  async def test_still_refuses_a_sek_voucher_far_off_the_booked_value(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    supplier_invoice_id = await eur_supplier_invoice(session, s)
    voucher_id = await seed_voucher(session, s, debit_account="2440", credit_account="1930", sek_amount=1000)
    result = await link_supplier_invoice(session, s, supplier_invoice_id, voucher_id)
    assert (result["ok"], result["code"]) == (False, "LINK_SI_VOUCHER_CURRENCY_MISMATCH")
    assert result["details"]["reason"] == "fx_deviation_too_large"
    state = await invoice_state(session, supplier_invoice_id, "supplier_invoices")
    assert (state.status, state.paid_amount, state.remaining_amount) == ("approved", 0, 1000)

  async def test_still_refuses_a_244x_debit_labelled_with_the_invoice_currency_but_no_figure(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    supplier_invoice_id = await eur_supplier_invoice(session, s)
    voucher_id = await seed_voucher(session, s, debit_account="2440", credit_account="1930", sek_amount=11500, line_currency="EUR", amount_in_currency=None)
    result = await link_supplier_invoice(session, s, supplier_invoice_id, voucher_id)
    assert (result["ok"], result["code"]) == (False, "LINK_SI_VOUCHER_CURRENCY_MISMATCH")

  async def test_refuses_a_mixed_voucher_whose_readable_244x_line_carries_amount_in_currency_0(self, session: AsyncSession) -> None:
    # The supplier mirror: the EUR-labelled 244x debit with amount_in_currency 0 is a readable LINE even though it sums
    # to 0, so the fallback stays off instead of settling an understated SEK sum with a phantom 3960 gain.
    s = await seed_tenant(session)
    supplier_invoice_id = await seed_supplier_invoice(session, s, currency="EUR", total=100, exchange_rate=10)
    voucher_id = await seed_voucher_with_lines(
      session,
      s,
      [VLine("2440", 950, 0, currency=None), VLine("2440", 50, 0, currency="EUR", amount_in_currency=0), VLine("1930", 0, 1000)],
    )
    result = await link_supplier_invoice(session, s, supplier_invoice_id, voucher_id)
    assert (result["ok"], result["code"]) == (False, "LINK_SI_VOUCHER_CURRENCY_MISMATCH")
    state = await invoice_state(session, supplier_invoice_id, "supplier_invoices")
    assert (state.status, state.paid_amount, state.remaining_amount) == ("approved", 0, 100)
    assert await other_entries(session, s, voucher_id) == 0
