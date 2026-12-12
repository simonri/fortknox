"""Port of tests/pg/fx-settlement-doors.pg.test.ts: one foreign settlement through the SQL doors, on real Postgres:
the row's currency, the SEK the ledger carries and the rounding of a foreign amount.

match_batch_allocate read no amount_sek: a EUR bank row booked its face figure as kronor on both legs, so 1000 EUR left
10 300 kr on 1510 of a paid invoice and the entry balanced. Its siblings bulk_book_transactions and
create_expense_payout_batch refuse a foreign row, and now it does too.

A full settlement clears what the registration left on 1510 or 2440, which is the sum of its per-line SEK and not the
remainder times the rate: 176.70 EUR at 11.123 is 1965.43, and a registration of 141.36 + 35.34 credits 1965.44. The
öre that was stranded on the ledger lands on 3960/7960 instead.

The doors are the Python ports of the RPCs (api.reconciliation.service.match_batch_allocate,
api.invoices.service.link_invoice_to_voucher, api.supplier_invoices.service.link_supplier_invoice_to_voucher). Their
head bodies (the foreign-row refusal, the carried-SEK clearing, the fx_deviation_too_large limit) are their owners'
delta chunks: the cases that need them are xfail until those land (FOLLOWUPS). fxDeviationTooLarge,
sekBookedSettlement and document_carried_sek are PortStubs of bookkeeping, invoicing and documents (needs_stub).
match_batch_allocate resolved its actor from auth.uid(), so it runs under `as_user`.
"""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.fx_settlement import fx_deviation_too_large
from api.currency.currency_utils import sek_of_foreign
from api.documents.carried_sek import document_carried_sek
from api.invoices.sek_booked_settlement import sek_booked_settlement
from api.invoices.service import build_batch_allocation_preview, link_invoice_to_voucher
from api.reconciliation.service import match_batch_allocate
from api.supplier_invoices.service import link_supplier_invoice_to_voucher
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_cash_account, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = Decimal

_arrival = count(700_001)

AWAITS_RECONCILIATION_DELTA = pytest.mark.xfail(
  strict=False, reason="match_batch_allocate's head body (foreign row refused, carried SEK cleared) is reconciliation's delta row; wave 7 makes it strict"
)
AWAITS_PREVIEW_DELTA = pytest.mark.xfail(
  strict=False, reason="buildBatchAllocationPreview at head (no transaction currency) is invoicing's delta row; wave 7 makes it strict"
)


def js(value: Any) -> str:
  """A number as JavaScript prints it: 0, 4.56, 18168.8, 1970."""
  normalized = D(str(value)).normalize()
  return "0" if normalized == 0 else format(normalized, "f")


async def insert_customer(session: AsyncSession, company: Seeded) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO customers (id, user_id, company_id, name, customer_type, country)
      VALUES (:id, :u, :c, 'Kund AB', 'swedish_business', 'SE')
    """),
    {"id": customer_id, "u": company.user_id, "c": company.company_id},
  )
  return customer_id


async def insert_supplier(session: AsyncSession, company: Seeded) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, 'SEK')
    """),
    {"id": supplier_id, "u": company.user_id, "c": company.company_id},
  )
  return supplier_id


async def posted(session: AsyncSession, company: Seeded, lines: list[Line], *, source_type: str = "manual", entry_date: str = "2026-06-01") -> UUID:

  return await insert_posted_journal_entry(session, company, voucher_number=0, lines=lines, source_type=source_type, entry_date=date.fromisoformat(entry_date))


async def registration_on(session: AsyncSession, company: Seeded, account: str, sek: D) -> UUID:
  if account == "1510":
    return await posted(session, company, [Line("1510", debit_amount=sek), Line("3001", credit_amount=sek)], source_type="invoice_created")
  return await posted(session, company, [Line("6540", debit_amount=sek), Line("2440", credit_amount=sek)], source_type="supplier_invoice_registered")


async def insert_customer_invoice(
  session: AsyncSession, company: Seeded, *, currency: str, rate: D | None, total: D, journal_entry_id: UUID | None = None
) -> UUID:
  invoice_id = uuid4()
  customer_id = await insert_customer(session, company)
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency, exchange_rate,
         subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, journal_entry_id)
      VALUES (:id, :u, :c, :customer, :number, '2026-06-01', '2026-07-01', 'sent', :currency, :rate, :total, 0, :total, 0, :total, 'export', :je)
    """),
    {
      "id": invoice_id,
      "u": company.user_id,
      "c": company.company_id,
      "customer": customer_id,
      "number": f"F-{str(invoice_id)[:8]}",
      "currency": currency,
      "rate": rate,
      "total": total,
      "je": journal_entry_id,
    },
  )
  return invoice_id


async def insert_supplier_invoice(
  session: AsyncSession, company: Seeded, *, currency: str, rate: D | None, total: D, journal_entry_id: UUID | None = None
) -> UUID:
  invoice_id = uuid4()
  supplier_id = await insert_supplier(session, company)
  arrival = next(_arrival)
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number,
         invoice_date, due_date, received_date, status, currency, exchange_rate,
         subtotal, vat_amount, total, paid_amount, remaining_amount,
         vat_treatment, reverse_charge, is_credit_note, registration_journal_entry_id)
      VALUES (:id, :u, :c, :supplier, :arrival, :number, '2026-06-01', '2026-07-01', '2026-06-01', 'approved', :currency, :rate,
              :total, 0, :total, 0, :total, 'standard_25', false, false, :je)
    """),
    {
      "id": invoice_id,
      "u": company.user_id,
      "c": company.company_id,
      "supplier": supplier_id,
      "arrival": arrival,
      "number": f"LF-{arrival}",
      "currency": currency,
      "rate": rate,
      "total": total,
      "je": journal_entry_id,
    },
  )
  return invoice_id


async def insert_row(
  session: AsyncSession,
  company: Seeded,
  *,
  amount: D,
  currency: str = "SEK",
  amount_sek: D | None = None,
  rate: D | None = None,
  cash_account_id: UUID | None = None,
) -> UUID:
  tx_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency, amount_sek, exchange_rate, cash_account_id, category)
      VALUES (:id, :u, :c, '2026-06-05', 'Bank', :amount, :currency, :amount_sek, :rate, :cash, 'uncategorized')
    """),
    {
      "id": tx_id,
      "u": company.user_id,
      "c": company.company_id,
      "amount": amount,
      "currency": currency,
      "amount_sek": amount_sek,
      "rate": rate,
      "cash": cash_account_id,
    },
  )
  return tx_id


async def allocate(session: AsyncSession, company: Seeded, tx_id: UUID, allocation: dict[str, Any]) -> dict[str, Any]:
  async with as_user(session, company.user_id, company.company_id):
    return await match_batch_allocate(session, tx_id, [allocation], company.company_id)


async def lines_of(session: AsyncSession, entry_id: Any) -> list[str]:
  rows = (
    await session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order"),
      {"id": entry_id},
    )
  ).all()
  return [f"{r.account_number} D{js(r.debit_amount)} K{js(r.credit_amount)}" for r in rows]


async def account_balance(session: AsyncSession, entry_ids: list[Any], account: str) -> D:
  return (
    await session.execute(
      text("""
        SELECT COALESCE(SUM(debit_amount - credit_amount), 0) FROM journal_entry_lines
         WHERE journal_entry_id = ANY(CAST(:ids AS uuid[])) AND account_number = :a
      """),
      {"ids": [str(i) for i in entry_ids], "a": account},
    )
  ).scalar_one()


def matches(result: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
  """toMatchObject: every expected key, nested mappings by their own keys."""
  for key, want in expected.items():
    got = result.get(key)
    if isinstance(want, Mapping):
      if not isinstance(got, Mapping) or not matches(got, want):
        return False
    elif got != want:
      return False
  return True


def preview_lines(preview: Mapping[str, Any]) -> list[str]:
  return sorted(f"{line['account_number']} D{js(line['debit'])} K{js(line['credit'])}" for line in preview["lines"])


class TestAForeignBankRow:
  @AWAITS_RECONCILIATION_DELTA
  async def test_is_refused_its_figure_never_lands_in_the_kronor_columns(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    cash_account_id = await insert_cash_account(session, company.company_id, "1932", currency="EUR")
    invoice_id = await insert_customer_invoice(session, company, currency="EUR", rate=D("11.3"), total=D(1000))
    tx_id = await insert_row(session, company, amount=D(1000), currency="EUR", amount_sek=D(11500), rate=D("11.5"), cash_account_id=cash_account_id)

    result = await allocate(session, company, tx_id, {"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": 1000})

    assert matches(result, {"ok": False, "code": "BATCH_FOREIGN_CURRENCY", "details": {"currency": "EUR"}}), result
    status = (await session.execute(text("SELECT status FROM invoices WHERE id = :id"), {"id": invoice_id})).scalar_one()
    assert status == "sent"

  @AWAITS_RECONCILIATION_DELTA
  async def test_is_refused_on_a_supplier_invoice_too_in_a_third_currency_as_well(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    cash_account_id = await insert_cash_account(session, company.company_id, "1932", currency="EUR")
    invoice_id = await insert_supplier_invoice(session, company, currency="USD", rate=D("9.5"), total=D(100))
    tx_id = await insert_row(session, company, amount=D(-90), currency="EUR", amount_sek=D(-1035), rate=D("11.5"), cash_account_id=cash_account_id)

    result = await allocate(session, company, tx_id, {"kind": "supplier_invoice", "supplier_invoice_id": str(invoice_id), "amount": 90})

    assert matches(result, {"ok": False, "code": "BATCH_FOREIGN_CURRENCY", "details": {"currency": "EUR"}}), result

  @AWAITS_RECONCILIATION_DELTA
  async def test_takes_no_oresavrundning_99_50_eur_on_a_100_eur_invoice_books_no_3740(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    cash_account_id = await insert_cash_account(session, company.company_id, "1932", currency="EUR")
    invoice_id = await insert_customer_invoice(session, company, currency="EUR", rate=D("11.3"), total=D(100))
    tx_id = await insert_row(session, company, amount=D("99.5"), currency="EUR", amount_sek=D("1144.25"), rate=D("11.5"), cash_account_id=cash_account_id)

    result = await allocate(session, company, tx_id, {"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": 99.5})

    assert matches(result, {"ok": False, "code": "BATCH_FOREIGN_CURRENCY"}), result


class TestAFullSettlementClearsWhatTheRegistrationLeft:
  # 141.36 + 35.34 EUR at 11.123: the registration credits 1572.35 + 393.09 = 1965.44, the invoice total at the rate
  # is 1965.43.
  total = D("176.7")
  rate = D("11.123")
  registered = D("1965.44")

  @AWAITS_RECONCILIATION_DELTA
  async def test_on_1510_nothing_stays_on_the_ledger_of_a_paid_invoice(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    registration = await registration_on(session, company, "1510", self.registered)
    invoice_id = await insert_customer_invoice(session, company, currency="EUR", rate=self.rate, total=self.total, journal_entry_id=registration)
    tx_id = await insert_row(session, company, amount=D(1970))

    result = await allocate(session, company, tx_id, {"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": 1970})

    assert matches(result, {"ok": True}), result
    assert await account_balance(session, [registration, result["journal_entry_id"]], "1510") == 0
    assert await lines_of(session, result["journal_entry_id"]) == ["1510 D0 K1965.44", "3960 D0 K4.56", "1930 D1970 K0"]

  @AWAITS_RECONCILIATION_DELTA
  async def test_on_2440_nothing_stays_on_the_ledger_of_a_paid_invoice(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    registration = await registration_on(session, company, "2440", self.registered)
    invoice_id = await insert_supplier_invoice(session, company, currency="EUR", rate=self.rate, total=self.total, journal_entry_id=registration)
    tx_id = await insert_row(session, company, amount=D(-1970))

    result = await allocate(session, company, tx_id, {"kind": "supplier_invoice", "supplier_invoice_id": str(invoice_id), "amount": 1970})

    assert matches(result, {"ok": True}), result
    assert await account_balance(session, [registration, result["journal_entry_id"]], "2440") == 0
    assert await lines_of(session, result["journal_entry_id"]) == ["2440 D1965.44 K0", "7960 D4.56 K0", "1930 D0 K1970"]


# Exact half öre: 30 x 10.9455 = 328.365, a prod pair. The float product is 328.36499..., and numeric rounds the
# written decimals to 328.37.
@AWAITS_PREVIEW_DELTA
@pytest.mark.parametrize(("total", "rate", "sek"), [("30", "10.9455", "328.37"), ("1630", "11.1465", "18168.8"), ("33.33", "11.5", "383.3")])
async def test_the_preview_shows_the_booking_the_rpc_posts_the_1510_the_preview_shows(session: AsyncSession, total: str, rate: str, sek: str) -> None:
  company = await seed_company(session)
  invoice_id = await insert_customer_invoice(session, company, currency="EUR", rate=D(rate), total=D(total))
  bank = round(float(sek))
  tx_id = await insert_row(session, company, amount=D(bank))

  allocation = {"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": bank}
  preview = build_batch_allocation_preview(
    {
      "transaction": {"amount": bank, "date": "2026-06-05"},
      "bankAccount": "1930",
      "allocations": [allocation],
      "invoices": {str(invoice_id): {"currency": "EUR", "exchange_rate": float(rate), "remaining_amount": float(total), "total": float(total)}},
    }
  )
  result = await allocate(session, company, tx_id, allocation)

  assert matches(result, {"ok": True}), result
  posted_lines = await lines_of(session, result["journal_entry_id"])
  assert posted_lines[0] == f"1510 D0 K{js(sek)}"
  assert preview_lines(preview) == sorted(posted_lines)


@pytest.mark.needs_stub("api.documents.carried_sek.document_carried_sek")
async def test_the_preview_of_a_foreign_invoice_that_has_a_ledger_shows_what_the_rpc_posts(session: AsyncSession) -> None:
  company = await seed_company(session)
  registration = await registration_on(session, company, "2440", D("1965.44"))
  invoice_id = await insert_supplier_invoice(session, company, currency="EUR", rate=D("11.123"), total=D("176.7"), journal_entry_id=registration)
  tx_id = await insert_row(session, company, amount=D(-1970))
  allocation = {"kind": "supplier_invoice", "supplier_invoice_id": str(invoice_id), "amount": 1970}

  carried = await document_carried_sek(session, company.company_id, "supplier", invoice_id)
  preview = build_batch_allocation_preview(
    {
      "transaction": {"amount": -1970, "date": "2026-06-05"},
      "bankAccount": "1930",
      "allocations": [allocation],
      "invoices": {str(invoice_id): {"currency": "EUR", "exchange_rate": 11.123, "remaining_amount": 176.7, "total": 176.7, "carried_sek": carried["sek"]}},
    }
  )
  result = await allocate(session, company, tx_id, allocation)

  assert preview_lines(preview) == sorted(await lines_of(session, result["journal_entry_id"]))


# 1000 EUR booked at 11: 11 000 kr. fxDeviationTooLarge says 10 %, 1 100 kr.
EDGES = [("12100", True), ("12100.01", False), ("9900", True), ("9899.99", False)]


@pytest.mark.needs_stub("api.invoices.sek_booked_settlement.sek_booked_settlement")
@pytest.mark.parametrize(("sek", "inside"), EDGES)
async def test_the_typescript_gate_of_the_link_doors_at_the_edge(sek: str, inside: bool) -> None:
  gate = sek_booked_settlement([{"currency": "SEK", "amount_in_currency": None, "sideSek": float(sek)}], "EUR", 11, 1000)
  assert gate["eligible"] is inside
  assert fx_deviation_too_large(float(sek), 11000) is (not inside)


@pytest.mark.parametrize(("sek", "inside"), EDGES)
async def test_match_batch_allocate_at_the_edge(session: AsyncSession, sek: str, inside: bool) -> None:
  company = await seed_company(session)
  invoice_id = await insert_customer_invoice(session, company, currency="EUR", rate=D(11), total=D(1000))
  tx_id = await insert_row(session, company, amount=D(sek))
  result = await allocate(session, company, tx_id, {"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": float(sek)})
  assert matches(result, {"ok": True} if inside else {"ok": False, "code": "BATCH_FX_DEVIATION_TOO_LARGE"}), result


async def payment_voucher(session: AsyncSession, company: Seeded, debit: str, credit: str, sek: str) -> UUID:
  return await posted(session, company, [Line(debit, debit_amount=D(sek)), Line(credit, credit_amount=D(sek))], entry_date="2026-06-05")


@pytest.mark.parametrize(("sek", "inside"), EDGES)
async def test_link_invoice_to_voucher_at_the_edge(session: AsyncSession, sek: str, inside: bool) -> None:
  company = await seed_company(session)
  registration = await registration_on(session, company, "1510", D(11000))
  invoice_id = await insert_customer_invoice(session, company, currency="EUR", rate=D(11), total=D(1000), journal_entry_id=registration)
  voucher = await payment_voucher(session, company, "1930", "1510", sek)
  result = await link_invoice_to_voucher(session, invoice_id, voucher, company.user_id, company.company_id)
  expected = {"ok": True} if inside else {"ok": False, "code": "LINK_VOUCHER_CURRENCY_MISMATCH", "details": {"reason": "fx_deviation_too_large"}}
  assert matches(result, expected), result


@pytest.mark.parametrize(("sek", "inside"), EDGES)
async def test_link_supplier_invoice_to_voucher_at_the_edge(session: AsyncSession, sek: str, inside: bool) -> None:
  company = await seed_company(session)
  registration = await registration_on(session, company, "2440", D(11000))
  invoice_id = await insert_supplier_invoice(session, company, currency="EUR", rate=D(11), total=D(1000), journal_entry_id=registration)
  voucher = await payment_voucher(session, company, "2440", "1930", sek)
  result = await link_supplier_invoice_to_voucher(session, invoice_id, voucher, company.user_id, company.company_id)
  expected = {"ok": True} if inside else {"ok": False, "code": "LINK_SI_VOUCHER_CURRENCY_MISMATCH", "details": {"reason": "fx_deviation_too_large"}}
  assert matches(result, expected), result


@pytest.mark.parametrize(
  ("amount", "rate"),
  [
    ("1630", "11.1465"),
    ("56650", "11.1465"),
    ("-56650", "11.1465"),
    ("30", "10.9455"),
    ("-30", "10.9455"),
    ("33.33", "11.5"),
    ("150", "11.7285"),
    ("1", "1.005"),
    ("176.7", "11.123"),
    ("0.01", "10.5"),
    ("-0.01", "0.1"),
  ],
)
async def test_sek_of_foreign_is_round_amount_times_rate_2_on_numeric(session: AsyncSession, amount: str, rate: str) -> None:
  sek = (await session.execute(text("SELECT round(CAST(:a AS numeric) * CAST(:r AS numeric), 2)"), {"a": amount, "r": rate})).scalar_one()
  assert D(str(sek_of_foreign(float(amount), float(rate)))) == sek
