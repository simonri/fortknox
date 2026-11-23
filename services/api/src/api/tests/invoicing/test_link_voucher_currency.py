"""src/lib/invoices/__tests__/link-voucher-currency.pg.test.ts (invoicing.api.13): both link RPCs resolve the voucher's
amount in the invoice's currency (migration 20260726140000, restated by 20260727130000).

`journal_entry_lines.debit_amount` / `credit_amount` are always SEK; `currency` + `amount_in_currency` describe the
underlying document. The customer side runs against invoicing's port of link_invoice_to_voucher
(api.invoices.voucher_matching.link_invoice_to_voucher_rpc). The supplier side is purchasing's
link_supplier_invoice_to_voucher, still a stub: those cases wait for it (needs_stub) and run unchanged once it lands.
"""

from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.voucher_matching import link_invoice_to_voucher_rpc
from api.supplier_invoices import service as supplier_invoices_service
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_SEQ = count(1)


async def seed_customer(session: AsyncSession, t: Seeded) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Utländsk Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": t.user_id, "c": t.company_id},
  )
  return customer_id


async def seed_invoice(
  session: AsyncSession, t: Seeded, customer_id: UUID, *, currency: str | None, total: float, total_sek: float | None = None, exchange_rate: float | None = None
) -> UUID:
  """A customer invoice quoted in `currency` (None: the legacy row shape that has always meant kronor)."""
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency, exchange_rate, subtotal, vat_amount,
                            total, total_sek, vat_treatment, vat_rate, status, paid_amount, remaining_amount)
      VALUES (:id, :u, :c, :cust, :n, '2026-04-01', '2026-05-01', :cur, :rate, :t, 0, :t, :tsek, 'standard_25', 25, 'sent', 0, :t)
    """),
    {
      "id": invoice_id,
      "u": t.user_id,
      "c": t.company_id,
      "cust": customer_id,
      "n": f"F-{next(_SEQ)}",
      "cur": currency,
      "rate": None if exchange_rate is None else Decimal(str(exchange_rate)),
      "t": Decimal(str(total)),
      "tsek": None if total_sek is None else Decimal(str(total_sek)),
    },
  )
  return invoice_id


async def seed_supplier_invoice(session: AsyncSession, t: Seeded, *, currency: str, total: float) -> UUID:
  supplier_id, invoice_id, arrival = uuid4(), uuid4(), next(_SEQ)
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Utlandsleverantör AB', 'swedish_business', 'SE', 30, :cur)
    """),
    {"id": supplier_id, "u": t.user_id, "c": t.company_id, "cur": currency},
  )
  await session.execute(
    text("""
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, received_date,
                                     status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, reverse_charge,
                                     is_credit_note)
      VALUES (:id, :u, :c, :s, :a, :n, '2026-04-01', '2026-05-01', '2026-04-01', 'approved', :cur, :t, 0, :t, 0, :t, 'standard_25', false, false)
    """),
    {"id": invoice_id, "u": t.user_id, "c": t.company_id, "s": supplier_id, "a": arrival, "n": f"LF-{arrival}", "cur": currency, "t": Decimal(str(total))},
  )
  return invoice_id


async def seed_entry(session: AsyncSession, t: Seeded, lines: list[tuple[str, float, float, str, float | None]]) -> UUID:
  """A posted, balanced voucher: (account, debit, credit, currency, amount_in_currency) per line, the amounts in SEK
  (the ledger is always kronor) and the currency metadata as the document's."""
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
      VALUES (:id, :u, :c, :p, :n, 'A', '2026-05-05', 'Betalning', 'manual', 'draft')
    """),
    {"id": entry_id, "u": t.user_id, "c": t.company_id, "p": t.fiscal_period_id, "n": next(_SEQ)},
  )
  for i, (account, debit, credit, currency, amount_in_currency) in enumerate(lines):
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency, amount_in_currency, sort_order)
        VALUES (:e, :a, :d, :cr, :cur, :aic, :s)
      """),
      {
        "e": entry_id,
        "a": account,
        "d": Decimal(str(debit)),
        "cr": Decimal(str(credit)),
        "cur": currency,
        "aic": None if amount_in_currency is None else Decimal(str(amount_in_currency)),
        "s": i,
      },
    )
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
  return entry_id


async def seed_voucher(
  session: AsyncSession, t: Seeded, debit_account: str, credit_account: str, sek_amount: float, line_currency: str = "SEK", amount_in_currency: float | None = None
) -> UUID:
  return await seed_entry(
    session, t, [(debit_account, sek_amount, 0, line_currency, amount_in_currency), (credit_account, 0, sek_amount, line_currency, amount_in_currency)]
  )


async def link_invoice(session: AsyncSession, t: Seeded, invoice_id: UUID, voucher_id: UUID) -> dict[str, Any]:
  return await link_invoice_to_voucher_rpc(session, invoice_id, voucher_id, t.user_id, t.company_id, None)


async def link_supplier_invoice(session: AsyncSession, t: Seeded, supplier_invoice_id: UUID, voucher_id: UUID) -> dict[str, Any]:
  return await supplier_invoices_service.link_supplier_invoice_to_voucher(session, supplier_invoice_id, voucher_id, t.user_id, t.company_id, None)


async def payment_rows(session: AsyncSession, table: str, column: str, invoice_id: UUID, voucher_id: UUID) -> list[dict[str, Any]]:
  found = await session.execute(
    text(f"SELECT amount, currency FROM {table} WHERE {column} = :i AND journal_entry_id = :je"), {"i": invoice_id, "je": voucher_id}
  )
  return [dict(r) for r in found.mappings()]


async def eur_invoice(session: AsyncSession, t: Seeded) -> UUID:
  """1000 EUR outstanding, booked at 11.50 SEK/EUR."""
  return await seed_invoice(session, t, await seed_customer(session, t), currency="EUR", total=1000, total_sek=11500, exchange_rate=11.5)


class TestLinkInvoiceToVoucher:
  async def test_links_a_1000_eur_invoice_to_its_11_500_kr_voucher_instead_of_exceeds_remaining(self, session: AsyncSession) -> None:
    t = await seed_company(session)
    invoice = await eur_invoice(session, t)
    voucher = await seed_voucher(session, t, "1930", "1510", 11500, "EUR", 1000)

    result = await link_invoice(session, t, invoice, voucher)

    assert (result["ok"], result["invoice_status"]) == (True, "paid")
    assert (Decimal(str(result["payment_amount"])), Decimal(str(result["remaining_amount"]))) == (1000, 0)

  async def test_writes_the_payment_row_in_the_invoice_currency_not_in_kronor(self, session: AsyncSession) -> None:
    t = await seed_company(session)
    invoice = await eur_invoice(session, t)
    # 400 EUR of the 1000: 4600 kr in the ledger.
    voucher = await seed_voucher(session, t, "1930", "1510", 4600, "EUR", 400)

    result = await link_invoice(session, t, invoice, voucher)

    assert (result["ok"], result["invoice_status"]) == (True, "partially_paid")
    assert (Decimal(str(result["payment_amount"])), Decimal(str(result["remaining_amount"]))) == (400, 600)
    [row] = await payment_rows(session, "invoice_payments", "invoice_id", invoice, voucher)
    assert (row["amount"], row["currency"]) == (400, "EUR")

  async def test_still_rejects_a_voucher_that_genuinely_exceeds_the_remainder(self, session: AsyncSession) -> None:
    t = await seed_company(session)
    invoice = await eur_invoice(session, t)
    # 1500 EUR against a 1000 EUR remainder.
    voucher = await seed_voucher(session, t, "1930", "1510", 17250, "EUR", 1500)

    result = await link_invoice(session, t, invoice, voucher)

    assert (result["ok"], result["code"]) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING")
    assert (Decimal(str(result["details"]["ar_credit"])), Decimal(str(result["details"]["remaining"]))) == (1500, 1000)

  async def test_refuses_an_ar_credit_that_carries_no_amount_in_the_invoice_currency(self, session: AsyncSession) -> None:
    t = await seed_company(session)
    invoice = await eur_invoice(session, t)
    # Labelled EUR but with no rate: reading the 11 500 as euro would advance the invoice by eleven times its value.
    voucher = await seed_voucher(session, t, "1930", "1510", 11500, "EUR", None)

    result = await link_invoice(session, t, invoice, voucher)

    assert (result["ok"], result["code"]) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")
    row = (await session.execute(text("SELECT status, paid_amount, remaining_amount FROM invoices WHERE id = :i"), {"i": invoice})).mappings().one()
    assert (row["status"], row["paid_amount"], row["remaining_amount"]) == ("sent", 0, 1000)

  async def test_refuses_a_domestic_sek_credit_as_settlement_of_a_eur_invoice(self, session: AsyncSession) -> None:
    t = await seed_company(session)
    invoice = await eur_invoice(session, t)
    # Same magnitude, wrong unit: 1000 kr is not 1000 EUR.
    voucher = await seed_voucher(session, t, "1930", "1510", 1000, "SEK")

    result = await link_invoice(session, t, invoice, voucher)

    assert (result["ok"], result["code"]) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")

  async def test_sek_a_plain_domestic_link_is_unchanged(self, session: AsyncSession) -> None:
    t = await seed_company(session)
    invoice = await seed_invoice(session, t, await seed_customer(session, t), currency="SEK", total=1000)
    voucher = await seed_voucher(session, t, "1930", "1510", 1000, "SEK")

    result = await link_invoice(session, t, invoice, voucher)

    assert (result["ok"], result["invoice_status"], Decimal(str(result["payment_amount"]))) == (True, "paid", 1000)

  async def test_sek_a_partial_domestic_link_is_unchanged(self, session: AsyncSession) -> None:
    t = await seed_company(session)
    invoice = await seed_invoice(session, t, await seed_customer(session, t), currency="SEK", total=1000)
    voucher = await seed_voucher(session, t, "1930", "1510", 400, "SEK")

    result = await link_invoice(session, t, invoice, voucher)

    assert (result["ok"], result["invoice_status"]) == (True, "partially_paid")
    assert (Decimal(str(result["payment_amount"])), Decimal(str(result["remaining_amount"]))) == (400, 600)

  async def test_links_a_legacy_null_currency_invoice_meaning_sek_with_a_sek_payment_line(self, session: AsyncSession) -> None:
    # The label guard used to compare against the RAW nullable column, so an ordinary domestic payment against a
    # NULL-currency invoice raised LINK_VOUCHER_CURRENCY_MISMATCH forever. Both now use the resolved currency.
    t = await seed_company(session)
    invoice = await seed_invoice(session, t, await seed_customer(session, t), currency=None, total=1000)
    voucher = await seed_voucher(session, t, "1930", "1510", 1000, "SEK")

    result = await link_invoice(session, t, invoice, voucher)

    assert (result["ok"], result["invoice_status"], Decimal(str(result["payment_amount"]))) == (True, "paid", 1000)
    # The payment row carries the resolved unit, not the raw NULL.
    [row] = await payment_rows(session, "invoice_payments", "invoice_id", invoice, voucher)
    assert (row["amount"], row["currency"]) == (1000, "SEK")

  async def test_sek_the_ledger_column_wins_even_when_the_line_carries_fx_metadata(self, session: AsyncSession) -> None:
    t = await seed_company(session)
    invoice = await seed_invoice(session, t, await seed_customer(session, t), currency="SEK", total=1000)
    voucher = await seed_voucher(session, t, "1930", "1510", 1000, "SEK", 87)

    result = await link_invoice(session, t, invoice, voucher)

    assert result["ok"] is True
    assert Decimal(str(result["payment_amount"])) == 1000


NEEDS_PURCHASING_RPC = pytest.mark.needs_stub("api.supplier_invoices.service.link_supplier_invoice_to_voucher")


@NEEDS_PURCHASING_RPC
class TestLinkSupplierInvoiceToVoucher:
  async def test_links_a_1000_eur_supplier_invoice_to_its_11_500_kr_2440_debit(self, session: AsyncSession) -> None:
    t = await seed_company(session)
    invoice = await seed_supplier_invoice(session, t, currency="EUR", total=1000)
    voucher = await seed_voucher(session, t, "2440", "1930", 11500, "EUR", 1000)

    result = await link_supplier_invoice(session, t, invoice, voucher)

    assert (result["ok"], result["invoice_status"], Decimal(str(result["payment_amount"]))) == (True, "paid", 1000)
    [row] = await payment_rows(session, "supplier_invoice_payments", "supplier_invoice_id", invoice, voucher)
    assert (row["amount"], row["currency"]) == (1000, "EUR")

  async def test_sums_a_244x_debit_across_accounts_in_the_invoice_currency(self, session: AsyncSession) -> None:
    # BAS reserves 2440-2449; 600 + 400 EUR on 2440 and 2441 must settle a 1000 EUR invoice exactly.
    t = await seed_company(session)
    invoice = await seed_supplier_invoice(session, t, currency="EUR", total=1000)
    voucher = await seed_entry(session, t, [("2440", 6900, 0, "EUR", 600), ("2441", 4600, 0, "EUR", 400), ("1930", 0, 11500, "EUR", 1000)])

    result = await link_supplier_invoice(session, t, invoice, voucher)

    assert (result["ok"], result["invoice_status"], Decimal(str(result["payment_amount"]))) == (True, "paid", 1000)

  async def test_refuses_a_244x_debit_that_carries_no_amount_in_the_invoice_currency(self, session: AsyncSession) -> None:
    t = await seed_company(session)
    invoice = await seed_supplier_invoice(session, t, currency="EUR", total=1000)
    voucher = await seed_voucher(session, t, "2440", "1930", 11500, "EUR", None)

    result = await link_supplier_invoice(session, t, invoice, voucher)

    assert (result["ok"], result["code"]) == (False, "LINK_SI_VOUCHER_CURRENCY_MISMATCH")
    row = (
      (await session.execute(text("SELECT status, paid_amount, remaining_amount FROM supplier_invoices WHERE id = :i"), {"i": invoice})).mappings().one()
    )
    assert (row["status"], row["paid_amount"], row["remaining_amount"]) == ("approved", 0, 1000)

  async def test_still_rejects_a_244x_debit_that_genuinely_exceeds_the_remainder(self, session: AsyncSession) -> None:
    t = await seed_company(session)
    invoice = await seed_supplier_invoice(session, t, currency="EUR", total=1000)
    voucher = await seed_voucher(session, t, "2440", "1930", 17250, "EUR", 1500)

    result = await link_supplier_invoice(session, t, invoice, voucher)

    assert (result["ok"], result["code"]) == (False, "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING")
    assert (Decimal(str(result["details"]["ap_debit"])), Decimal(str(result["details"]["remaining"]))) == (1500, 1000)

  async def test_sek_a_plain_domestic_supplier_link_is_unchanged(self, session: AsyncSession) -> None:
    t = await seed_company(session)
    invoice = await seed_supplier_invoice(session, t, currency="SEK", total=1000)
    voucher = await seed_voucher(session, t, "2440", "1930", 1000, "SEK")

    result = await link_supplier_invoice(session, t, invoice, voucher)

    assert (result["ok"], result["invoice_status"], Decimal(str(result["payment_amount"]))) == (True, "paid", 1000)

  async def test_sek_a_partial_domestic_supplier_link_is_unchanged(self, session: AsyncSession) -> None:
    t = await seed_company(session)
    invoice = await seed_supplier_invoice(session, t, currency="SEK", total=1000)
    voucher = await seed_voucher(session, t, "2440", "1930", 400, "SEK")

    result = await link_supplier_invoice(session, t, invoice, voucher)

    assert (result["ok"], result["invoice_status"]) == (True, "partially_paid")
    assert (Decimal(str(result["payment_amount"])), Decimal(str(result["remaining_amount"]))) == (400, 600)
