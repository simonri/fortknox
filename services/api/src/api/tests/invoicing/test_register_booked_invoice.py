"""Port of src/lib/invoices/__tests__/register-booked-invoice.test.ts (48 cases, the parametrized ones counted once). The TS
queued a Supabase answer per read; here the customer, the verifikat and the invoices already in the register are rows, and
what the registration writes is read back from its tables."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.invoice_lines import build_credit_note_lines
from api.bookkeeping.invoice_payment_lines import build_invoice_payment_clearing_lines
from api.bookkeeping.rows import pg_row
from api.common.dates import today_iso_stockholm
from api.common.db_error import DatabaseError
from api.common.structured_errors import get_error_entry
from api.common.zod import parse, safe_parse, zod_output
from api.invoices import register_booked_invoice as registration
from api.invoices.invoice_payment_row import record_invoice_payment_row
from api.invoices.register_booked_invoice import (
  BookedInvoicePlan,
  BookedInvoiceRefusal,
  DerivedInvoiceVat,
  PlannedInvoiceVoucher,
  ReceivableInCurrency,
  RegisterBookedInvoiceInputSchema,
  RegisterBookedInvoiceParamsSchema,
  RegisteredBookedInvoice,
  UnderivableVoucherVat,
  derive_invoice_vat_from_voucher,
  plan_booked_invoice_registration,
  receivable_in_currency,
  receivable_net_debit,
  register_booked_invoice,
  to_register_booked_invoice_params,
)
from api.invoices.register_booked_invoice_mode import REGISTER_BOOKED_INVOICE_MODE, is_register_booked_invoice_params, register_booked_ledger_of
from api.invoices.register_booked_rules import rate_giving_back
from api.invoices.vat_rules import DOMESTIC_REVERSE_CHARGE_NOTICE, EU_REVERSE_CHARGE_NOTICE, EXPORT_SERVICES_NOTICE_SV
from api.models.user import User
from api.money import from_double, round_ore
from api.reports import service as reports
from api.settings import settings as app_settings
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import replica
from api.tests.bookkeeping import year_end_fakes
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.invoicing.conftest import insert_customer, insert_invoice, upsert_settings
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Line = dict[str, Any]

D = Decimal
TODAY = "2026-03-10"


def ln(account: str, debit: float, credit: float, **extra: Any) -> Line:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **extra}


# An SIE-imported kundfaktura at 25 %.
SALE_LINES = [ln("1510", 12500, 0), ln("3001", 0, 10000), ln("2611", 0, 2500)]
# 25 % and 6 % on one invoice.
MIXED_RATE_LINES = [ln("1510", 1310, 0), ln("3001", 0, 800), ln("2611", 0, 200), ln("3003", 0, 292.45), ln("2631", 0, 17.55)]
# A taxed and a momsfri part on one invoice.
TAXED_AND_MOMSFRI_LINES = [ln("1510", 1750, 0), ln("3001", 0, 1000), ln("2611", 0, 250), ln("3004", 0, 500)]
# An EU service of 1 000 EUR at 11.4825, as the engine and create_voucher stamp it.
_EUR = {"currency": "EUR", "amount_in_currency": 1000, "exchange_rate": 11.4825}
EUR_SERVICE_LINES = [ln("1510", 11482.5, 0, **_EUR), ln("3308", 0, 11482.5, **_EUR)]
# 250 USD at 9.50895 with 25 % VAT, every line in dollars.
_USD = {"currency": "USD", "exchange_rate": 9.50895}
USD_TAXED_LINES = [
  ln("1510", 2377.24, 0, amount_in_currency=250, **_USD),
  ln("3001", 0, 1901.79, amount_in_currency=200, **_USD),
  ln("2611", 0, 475.45, amount_in_currency=50, **_USD),
]
PAYMENT_LINES = [ln("1930", 12500, 0), ln("1510", 0, 12500)]
CASH_SALE_LINES = [ln("1930", 12500, 0), ln("3001", 0, 10000), ln("2611", 0, 2500)]
ROT_RUT_LINES = [ln("1510", 8500, 0), ln("1513", 4000, 0), ln("3001", 0, 10000), ln("2611", 0, 2500)]
OPENING_BALANCE_LINES = [ln("1510", 12500, 0), ln("1930", 80000, 0), ln("2611", 0, 1800), ln("2081", 0, 25000), ln("2099", 0, 65700)]

PARTLY_PAID = {"remaining_amount": 5000, "balance_as_of": "2026-03-31"}
EUR_INVOICE = {"currency": "EUR", "total": 1000, "remaining_amount": 1000}
USD_INVOICE = {"currency": "USD", "total": 250, "remaining_amount": 250}


def zero_rated_sale(revenue_account: str) -> list[Line]:
  return [ln("1510", 12500, 0), ln(revenue_account, 0, 12500)]


def taxed_sale(revenue_account: str, vat_account: str, subtotal: float, vat: float) -> list[Line]:
  return [ln("1510", subtotal + vat, 0), ln(revenue_account, 0, subtotal), ln(vat_account, 0, vat)]


class Books:
  """The company's books: the customer, the verifikat B45 and what the registration writes."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.customer = ""
    self.voucher = ""

  async def setup(self) -> None:
    self.customer = str(await insert_customer(self.session, self.company, self.user.id, "Testkund AB"))
    self.voucher = str(await posted_entry(self.session, self.company, self.user))
    await self.set_voucher(voucher_series="B", voucher_number=45, entry_date=date(2026, 3, 2), description="Kundfaktura 1023 Testkund AB", source_type="import")
    await self.set_lines(SALE_LINES)
    await self.set_settings()

  async def set_settings(self, **overrides: Any) -> None:
    values = {"invoice_prefix": None, "next_invoice_number": 2001, "send_invoice_reminders": True, "accounting_method": "accrual", **overrides}
    await upsert_settings(self.session, self.company, self.user.id, **values)

  async def set_email(self, email: str | None) -> None:
    await self.session.execute(text("UPDATE customers SET email = :e WHERE id = CAST(:id AS uuid)"), {"e": email, "id": self.customer})

  async def set_voucher(self, **columns: Any) -> None:
    async with replica(self.session):
      sets = ", ".join(f"{name} = :{name}" for name in columns)
      await self.session.execute(text(f"UPDATE journal_entries SET {sets} WHERE id = CAST(:id AS uuid)"), {**columns, "id": self.voucher})

  async def set_lines(self, lines: Sequence[Line]) -> None:
    async with replica(self.session):
      await self.session.execute(text("DELETE FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid)"), {"id": self.voucher})
      for order, line in enumerate(lines):
        await self.session.execute(
          text("""INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency, amount_in_currency,
                                                   exchange_rate, sort_order)
                  VALUES (CAST(:je AS uuid), :account, :debit, :credit, :currency, :amount, :rate, :order)"""),
          {
            "je": self.voucher,
            "account": line["account_number"],
            "debit": D(str(line["debit_amount"])),
            "credit": D(str(line["credit_amount"])),
            "currency": line.get("currency", "SEK"),
            "amount": D(str(line["amount_in_currency"])) if "amount_in_currency" in line else None,
            "rate": D(str(line["exchange_rate"])) if "exchange_rate" in line else None,
            "order": order,
          },
        )

  async def other(self, **columns: Any) -> str:
    """Another invoice already in the register, written as a migration would (its links unchecked)."""
    async with replica(self.session):
      values = {"status": "sent", "invoice_number": "1022", "customer_id": UUID(self.customer), **columns}
      return str(await insert_invoice(self.session, self.company, self.user.id, **values))

  async def unlinked(self, **columns: Any) -> str:
    """The migrated row: same number, customer and total as the registration, no link to its verifikat (crm#1302)."""
    values: dict[str, Any] = {
      "invoice_number": "1023",
      "invoice_date": date(2026, 3, 1),
      "due_date": date(2026, 3, 31),
      "total_sek": 12500,
      "subtotal_sek": 10000,
      "vat_amount_sek": 2500,
      "moms_ruta": "05",
      "paid_amount": 0,
      "remaining_amount": 12500,
      **columns,
    }
    return await self.other(**values)

  def given(self, **overrides: Any) -> RegisterBookedInvoiceParamsSchema:
    return parse(
      RegisterBookedInvoiceParamsSchema,
      {
        "mode": REGISTER_BOOKED_INVOICE_MODE,
        "customer_id": self.customer,
        "invoice_number": "1023",
        "invoice_date": "2026-03-02",
        "due_date": "2026-04-01",
        "journal_entry_id": self.voucher,
        "total": 12500,
        "remaining_amount": 12500,
        **overrides,
      },
    )

  async def outcome(self, today: str = TODAY, **overrides: Any) -> BookedInvoicePlan | BookedInvoiceRefusal:
    return await plan_booked_invoice_registration(self.session, self.company, self.given(**overrides), today=today)

  async def plan(self, today: str = TODAY, **overrides: Any) -> BookedInvoicePlan:
    result = await self.outcome(today, **overrides)
    assert isinstance(result, BookedInvoicePlan), result
    return result

  async def refusal(self, **overrides: Any) -> BookedInvoiceRefusal:
    result = await self.outcome(**overrides)
    assert isinstance(result, BookedInvoiceRefusal), result
    return result

  async def attempt_register(self, **overrides: Any) -> RegisteredBookedInvoice | BookedInvoiceRefusal:
    return await register_booked_invoice(self.session, self.company, self.user.id, self.given(**overrides), today=TODAY)

  async def register(self, **overrides: Any) -> RegisteredBookedInvoice:
    result = await self.attempt_register(**overrides)
    assert isinstance(result, RegisteredBookedInvoice), result
    return result

  async def registered(self, **overrides: Any) -> dict[str, Any]:
    """The invoices row a registration wrote."""
    return await self.header((await self.register(**overrides)).invoice_id)

  async def rows(self, sql: str, **params: Any) -> list[dict[str, Any]]:
    return [pg_row(row) for row in (await self.session.execute(text(sql), params)).mappings()]

  async def invoices(self) -> list[dict[str, Any]]:
    return await self.rows("SELECT * FROM invoices WHERE company_id = :c", c=self.company)

  async def header(self, invoice_id: str) -> dict[str, Any]:
    return (await self.rows("SELECT * FROM invoices WHERE id = CAST(:id AS uuid)", id=invoice_id))[0]

  async def items(self) -> list[dict[str, Any]]:
    return await self.rows("SELECT it.* FROM invoice_items it JOIN invoices i ON i.id = it.invoice_id WHERE i.company_id = :c", c=self.company)

  async def payments(self) -> list[dict[str, Any]]:
    return await self.rows("SELECT * FROM invoice_payments WHERE company_id = :c ORDER BY payment_date", c=self.company)

  async def journal(self) -> list[dict[str, Any]]:
    return await self.rows(
      """SELECT e.id, e.status, e.voucher_number, l.account_number, l.debit_amount, l.credit_amount FROM journal_entries e
           JOIN journal_entry_lines l ON l.journal_entry_id = e.id WHERE e.company_id = :c ORDER BY e.id, l.sort_order""",
      c=self.company,
    )


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Books:
  # Reminder sending is off product-wide; the warning follows that switch, so the tests set it per case.
  monkeypatch.setattr(app_settings, "REMINDERS_SENDING_ENABLED", "false")
  books = Books(session, company, user)
  await books.setup()
  return books


def subset(row: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
  return {key: row[key] for key in expected}


def fields(plan: BookedInvoicePlan, **expected: Any) -> None:
  assert {key: getattr(plan, key) for key in expected} == expected


class TestDeriveInvoiceVatFromVoucher:
  async def test_reads_subtotal_vat_rate_and_treatment_from_a_single_rate_sale(self) -> None:
    assert derive_invoice_vat_from_voucher(SALE_LINES, D(12500)) == DerivedInvoiceVat(D(10000), D(2500), 25, "standard_25", "05", None)

  @pytest.mark.parametrize(
    ("rate", "revenue_account", "vat_account", "vat", "treatment"), [(12, "3002", "2621", 1200, "reduced_12"), (6, "3003", "2631", 600, "reduced_6")]
  )
  async def test_reads_a_reduced_rate_sale_the_same_way(self, rate: Any, revenue_account: str, vat_account: str, vat: int, treatment: Any) -> None:
    derived = derive_invoice_vat_from_voucher(taxed_sale(revenue_account, vat_account, 10000, vat), D(10000 + vat))
    assert derived == DerivedInvoiceVat(D(10000), D(vat), rate, treatment, "05", None)

  async def test_accepts_vat_up_to_1_kr_off_its_rate_and_refuses_it_beyond(self) -> None:
    # Öresavrundning on 3740: the subtotal read from the header is 1 000.05, whose 25 % is 250.01.
    rounded_total = [ln("1510", 1250, 0), ln("3001", 0, 999.8), ln("2611", 0, 249.95), ln("3740", 0, 0.25)]
    assert derive_invoice_vat_from_voucher(rounded_total, D(1250)) == DerivedInvoiceVat(D("1000.05"), D("249.95"), 25, "standard_25", "05", None)
    assert isinstance(derive_invoice_vat_from_voucher(taxed_sale("3001", "2611", 1000, 251), D(1251)), DerivedInvoiceVat)
    beyond = derive_invoice_vat_from_voucher(taxed_sale("3001", "2611", 1000, 251.01), D("1251.01"))
    assert beyond == UnderivableVoucherVat("vat_not_rate_of_subtotal")

  @pytest.mark.parametrize(
    ("account", "treatment", "ruta", "notice"),
    [
      ("3308", "reverse_charge", "39", EU_REVERSE_CHARGE_NOTICE),
      ("3305", "export", "40", EXPORT_SERVICES_NOTICE_SV),
      ("3231", "reverse_charge_domestic", "41", DOMESTIC_REVERSE_CHARGE_NOTICE),
      ("3004", "exempt", None, None),
    ],
  )
  async def test_reads_a_sale_without_output_vat(self, account: str, treatment: Any, ruta: str | None, notice: str | None) -> None:
    assert derive_invoice_vat_from_voucher(zero_rated_sale(account), D(12500)) == DerivedInvoiceVat(D(12500), D(0), 0, treatment, ruta, notice)

  async def test_never_counts_reverse_charge_or_import_output_vat_as_the_sales(self) -> None:
    lines = [ln("1510", 1000, 0), ln("3308", 0, 1000), ln("2614", 0, 250), ln("2645", 250, 0), ln("2615", 0, 40)]
    derived = derive_invoice_vat_from_voucher(lines, D(1000))
    assert isinstance(derived, DerivedInvoiceVat)
    assert (derived.subtotal, derived.vat_amount, derived.vat_treatment) == (1000, 0, "reverse_charge")

  @pytest.mark.parametrize(
    ("lines", "total", "reason"),
    [
      pytest.param(MIXED_RATE_LINES, 1310, "mixed_vat_rates", id="VAT at two rates"),
      # Registered as standard_25 with subtotal 1 500, its kreditfaktura would take 1 500 out of ruta 05 and leave ruta 42.
      pytest.param(TAXED_AND_MOMSFRI_LINES, 1750, "mixed_exempt", id="taxed and momsfri revenue"),
      # Registered as reverse_charge, its kreditfaktura would put the momsfri 500 into ruta 39.
      pytest.param([ln("1510", 1500, 0), ln("3308", 0, 1000), ln("3004", 0, 500)], 1500, "mixed_exempt", id="EU services and momsfri revenue"),
      pytest.param(taxed_sale("3001", "2611", 1500, 250), 1750, "vat_not_rate_of_subtotal", id="an untaxed part on the taxed account"),
      # Begagnad vara sold for 10 000 bought for 6 000: VAT is 20 % of the 4 000 margin, not 25 % of the price.
      pytest.param([ln("1510", 10000, 0), ln("3211", 0, 9200), ln("2616", 0, 800)], 10000, "margin_scheme_vat", id="VMB (2616)"),
      pytest.param(
        [ln("1510", 2250, 0), ln("3001", 0, 1000), ln("2611", 0, 250), ln("3308", 0, 1000)], 2250, "zero_rated_with_vat", id="zero-rated next to output VAT"
      ),
      pytest.param([ln("1510", 2000, 0), ln("3308", 0, 1000), ln("3305", 0, 1000)], 2000, "mixed_zero_rated", id="two zero-rated treatments"),
      pytest.param(zero_rated_sale("3108"), 12500, "goods_abroad", id="EU goods (3108)"),
      pytest.param(zero_rated_sale("3105"), 12500, "goods_abroad", id="exported goods (3105)"),
      pytest.param(zero_rated_sale("3107"), 12500, "goods_abroad", id="trepartshandel (3107)"),
      pytest.param([ln("1510", 12500, 0), ln("3001", 0, 10000), ln("2618", 0, 2500)], 12500, "vilande_vat", id="vilande utgående moms"),
      pytest.param([ln("1510", 1000, 0), ln("2611", 100, 0), ln("3001", 0, 1100)], 1000, "implausible_vat", id="negative output VAT"),
    ],
  )
  async def test_refuses(self, lines: list[Line], total: int, reason: Any) -> None:
    assert derive_invoice_vat_from_voucher(lines, D(total)) == UnderivableVoucherVat(reason)


class TestReceivableNetDebit:
  async def test_nets_debits_and_credits_on_151x_only(self) -> None:
    assert receivable_net_debit(SALE_LINES) == 12500
    assert receivable_net_debit([ln("1930", 500, 0), ln("1510", 0, 500)]) == -500


class TestRegisterBookedInvoiceInputSchema:
  VALID = {
    "customer_id": str(uuid4()),
    "invoice_number": " 1023 ",
    "invoice_date": "2026-03-02",
    "due_date": "2026-04-01",
    "journal_entry_id": str(uuid4()),
    "total": 12500,
  }

  def issues(self, **overrides: Any) -> list[str]:
    parsed = safe_parse(RegisterBookedInvoiceInputSchema, {**self.VALID, **overrides})
    return [".".join(str(part) for part in issue.path) or issue.code for issue in parsed.error.issues] if parsed.error is not None else []

  async def test_defaults_the_remaining_balance_to_the_total_and_trims_the_number(self) -> None:
    params = to_register_booked_invoice_params(parse(RegisterBookedInvoiceInputSchema, {**self.VALID, "currency": " sek "}))
    assert (params.mode, params.invoice_number, params.remaining_amount, params.currency) == (REGISTER_BOOKED_INVOICE_MODE, "1023", 12500, "SEK")
    staged = {key: float(value) if isinstance(value, Decimal) else value for key, value in zod_output(params).items()}
    assert safe_parse(RegisterBookedInvoiceParamsSchema, staged).error is None
    assert is_register_booked_invoice_params(staged)
    assert not is_register_booked_invoice_params({"customer_id": self.VALID["customer_id"], "items": []})
    assert not is_register_booked_invoice_params(None)
    assert [register_booked_ledger_of(t, staged) for t in ("create_invoice", "create_supplier_invoice_from_inbox", "send_invoice")] == [
      "customer",
      "supplier",
      None,
    ]
    assert register_booked_ledger_of("create_invoice", {"items": []}) is None

  async def test_refuses_wrong_dates_balances_ore_fractions_and_unknown_keys(self) -> None:
    assert self.issues(due_date="2026-03-01") == ["due_date"]
    assert self.issues(remaining_amount=12500.01) == ["remaining_amount"]
    assert self.issues(total=100.005) == ["total"]
    assert self.issues(remaining_amount=0) == ["remaining_amount"]
    assert self.issues(items=[]) == ["unrecognized_keys"]
    assert self.issues(currency="euro") == ["currency"]

  async def test_needs_the_reskontra_date_for_a_partly_paid_invoice(self) -> None:
    next_year = f"{int(today_iso_stockholm()[:4]) + 1}-01-01"
    assert self.issues(remaining_amount=5000) == ["balance_as_of"]
    assert self.issues(remaining_amount=5000, balance_as_of="2026-03-01") == ["balance_as_of"]
    assert self.issues(remaining_amount=5000, balance_as_of=next_year) == ["balance_as_of"]
    assert self.issues(remaining_amount=5000, balance_as_of="2026-03-31") == []
    # Unpaid: nothing to date.
    assert self.issues() == []


class TestPlanBookedInvoiceRegistration:
  async def test_plans_an_unpaid_invoice_from_the_verifikat_with_no_warnings_when_it_names_the_invoice(self, books: Books) -> None:
    assert await books.plan() == BookedInvoicePlan(
      customer_name="Testkund AB",
      voucher=PlannedInvoiceVoucher(books.voucher, "B45", "2026-03-02", "Kundfaktura 1023 Testkund AB"),
      links_invoice_id=None,
      invoice_date="2026-03-02",
      due_date="2026-04-01",
      status="sent",
      # SEK: no rate, and the kronor are the invoice's own amounts.
      currency="SEK",
      exchange_rate=None,
      total_sek=D(12500),
      subtotal_sek=D(10000),
      vat_amount_sek=D(2500),
      total=D(12500),
      subtotal=D(10000),
      vat_amount=D(2500),
      vat_rate=D(25),
      vat_treatment="standard_25",
      moms_ruta="05",
      reverse_charge_text=None,
      paid_amount=D(0),
      remaining_amount=D(12500),
      paid_as_of=None,
      warnings=[],
    )

  async def test_carries_the_reskontra_balance_of_a_partly_paid_invoice_as_paid_amount(self, books: Books) -> None:
    fields(await books.plan(**PARTLY_PAID), status="partially_paid", paid_amount=7500, remaining_amount=5000, paid_as_of="2026-03-31")

  async def test_says_an_overdue_registered_invoice_is_not_reminded_by_itself_only_while_reminders_are_on(
    self, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    overdue = "2026-05-01"
    await books.set_email("faktura@example.test")
    # Product-wide switch off: no reminder goes out for any invoice, so there is nothing to tell apart.
    assert (await books.plan(overdue)).warnings == []

    monkeypatch.setattr(app_settings, "REMINDERS_SENDING_ENABLED", "true")
    (warned,) = (await books.plan(overdue)).warnings
    assert warned["code"] == "REGISTER_OVERDUE_NOT_REMINDED"
    assert "får inga påminnelser av sig själv" in warned["message_sv"]
    assert "Stäng av" not in warned["message_sv"]
    # Due today is on time: nothing to say yet.
    assert (await books.plan(overdue, due_date=overdue)).warnings == []
    # Partly paid is owed too.
    partly = await books.plan(overdue, remaining_amount=100, balance_as_of="2026-03-31")
    assert [w["code"] for w in partly.warnings] == ["REGISTER_OVERDUE_NOT_REMINDED"]
    await books.set_settings(send_invoice_reminders=False)
    assert (await books.plan(overdue)).warnings == []
    await books.set_settings()
    await books.set_email(None)
    assert (await books.plan(overdue)).warnings == []

  async def test_warns_when_the_verifikat_neither_names_the_invoice_nor_sits_near_its_date(self, books: Books) -> None:
    await books.set_voucher(description="Försäljning", entry_date=date(2025, 3, 2))
    assert [w["code"] for w in (await books.plan()).warnings] == ["REGISTER_VOUCHER_TEXT", "REGISTER_VOUCHER_DATE"]

  async def test_refuses_a_company_on_kontantmetoden(self, books: Books) -> None:
    await books.set_settings(accounting_method="cash")
    assert (await books.refusal()).code == "INVOICE_REGISTER_CASH_METHOD"

  async def test_refuses_an_unknown_customer(self, books: Books) -> None:
    assert (await books.refusal(customer_id=str(uuid4()))).code == "CUSTOMER_NOT_FOUND"

  async def test_refuses_an_unknown_verifikat(self, books: Books) -> None:
    assert (await books.refusal(journal_entry_id=str(uuid4()))).code == "INVOICE_REGISTER_VOUCHER_NOT_FOUND"

  async def test_refuses_a_number_already_in_the_register(self, books: Books) -> None:
    draft = await books.other(invoice_number="1023", status="draft")
    refusal = await books.refusal()
    assert (refusal.code, refusal.details) == ("INVOICE_REGISTER_NUMBER_TAKEN", {"invoice_id": draft})

  async def test_refuses_a_verifikat_that_books_another_invoice(self, books: Books) -> None:
    other = await books.other(journal_entry_id=UUID(books.voucher))
    refusal = await books.refusal()
    assert (refusal.code, refusal.message) == ("INVOICE_REGISTER_VOUCHER_TAKEN", f"Verifikat B45 already books invoice 1022 (invoice_id {other}).")

  @pytest.mark.parametrize(
    ("columns", "code"),
    [
      ({"status": "reversed"}, "INVOICE_REGISTER_VOUCHER_NOT_POSTED"),
      ({"source_type": "storno"}, "INVOICE_REGISTER_VOUCHER_NOT_SALE"),
      ({"source_type": "year_end"}, "INVOICE_REGISTER_VOUCHER_NOT_SALE"),
    ],
  )
  async def test_refuses_a_verifikat_that_is_no_sale(self, books: Books, columns: dict[str, Any], code: str) -> None:
    await books.set_voucher(**columns)
    assert (await books.refusal()).code == code

  @pytest.mark.parametrize(
    ("lines", "overrides", "code"),
    [
      pytest.param(SALE_LINES, {"currency": "EUR"}, "INVOICE_REGISTER_FOREIGN_CURRENCY", id="an invoice the reskontra lists in euro"),
      pytest.param([{**SALE_LINES[0], "currency": "EUR"}, *SALE_LINES[1:]], {}, "INVOICE_REGISTER_FOREIGN_CURRENCY", id="a receivable booked in euro"),
      pytest.param(PAYMENT_LINES, {}, "INVOICE_REGISTER_VOUCHER_NOT_SALE", id="a payment verifikat"),
      pytest.param(CASH_SALE_LINES, {}, "INVOICE_REGISTER_VOUCHER_NOT_SALE", id="a kontantmetod sale"),
      pytest.param([*SALE_LINES, ln("1510", 625, 0), ln("3001", 0, 625)], {}, "INVOICE_REGISTER_AMOUNT_MISMATCH", id="a samlingsverifikat"),
      pytest.param(ROT_RUT_LINES, {"total": 8500, "remaining_amount": 8500}, "INVOICE_REGISTER_AMOUNT_MISMATCH", id="a ROT/RUT invoice at the customer's part"),
      pytest.param(ROT_RUT_LINES, {}, "INVOICE_REGISTER_VOUCHER_UNSUPPORTED", id="a ROT/RUT invoice (Skatteverket share on 1513)"),
      pytest.param(zero_rated_sale("3108"), {}, "INVOICE_REGISTER_VOUCHER_UNSUPPORTED", id="an EU goods sale"),
    ],
  )
  async def test_refuses_what_the_lines_do_not_support(self, books: Books, lines: list[Line], overrides: dict[str, Any], code: str) -> None:
    await books.set_lines(lines)
    assert (await books.refusal(**overrides)).code == code

  async def test_refuses_a_mixed_rate_invoice(self, books: Books) -> None:
    await books.set_lines(MIXED_RATE_LINES)
    refusal = await books.refusal(total=1310, remaining_amount=1310)
    assert (refusal.code, refusal.details) == ("INVOICE_REGISTER_VOUCHER_UNSUPPORTED", {"reason": "mixed_vat_rates"})
    assert "B45 books output VAT at more than one rate" in refusal.message

  async def test_refuses_taxed_and_momsfri_revenue_on_one_verifikat_naming_the_ruta_42_accounts(self, books: Books) -> None:
    await books.set_lines(TAXED_AND_MOMSFRI_LINES)
    refusal = await books.refusal(total=1750, remaining_amount=1750)
    assert (refusal.code, refusal.details) == ("INVOICE_REGISTER_VOUCHER_UNSUPPORTED", {"reason": "mixed_exempt"})
    assert "B45 books momsfri revenue (ruta 42: 3004, 3100, 3404, 3980 or 3994) next to output VAT" in refusal.message

  async def test_names_the_untaxed_part_momsfri_revenue_and_vmb_in_the_registry_sentence(self) -> None:
    entry = get_error_entry("INVOICE_REGISTER_VOUCHER_UNSUPPORTED")
    assert entry is not None
    assert "en del utan moms, momsfri försäljning" in entry.message_sv
    assert "vinstmarginalbeskattning" in entry.message_sv
    assert "an untaxed part, momsfri or zero-rated sales next to VAT" in entry.message_en
    assert "vinstmarginalbeskattning (VMB)" in entry.message_en

  async def test_refuses_the_opening_balance(self, books: Books) -> None:
    await books.set_voucher(source_type="opening_balance", entry_date=date(2026, 1, 1))
    await books.set_lines(OPENING_BALANCE_LINES)
    refusal = await books.refusal(invoice_date="2025-12-20", due_date="2026-01-19")
    assert refusal.code == "INVOICE_REGISTER_OPENING_BALANCE"
    assert "Import the SIE file of the year the invoice was booked in" in refusal.message

  async def test_refuses_a_number_in_fortknoxs_own_series_that_the_counter_has_not_passed(self, books: Books) -> None:
    await books.set_settings(next_invoice_number=1)
    refusal = await books.refusal()
    assert refusal.code == "INVOICE_REGISTER_NUMBER_IN_SERIES"
    assert refusal.details == {"invoice_number": "1023", "next_invoice_number": 1, "invoice_prefix": None}

  async def test_lets_a_number_outside_the_series_through_whatever_the_counter_says(self, books: Books) -> None:
    await books.set_settings(invoice_prefix="F", next_invoice_number=1)
    await books.plan()

  async def test_treats_12_as_the_lopnummer_fortknox_already_issued_as_012(self, books: Books) -> None:
    await books.set_settings(next_invoice_number=58)
    issued = await books.other(invoice_number="012")
    refusal = await books.refusal(invoice_number="12")
    assert (refusal.code, refusal.details) == ("INVOICE_REGISTER_NUMBER_TAKEN", {"invoice_id": issued})


class TestRegisterBookedInvoice:
  async def test_writes_one_invoices_row_linked_to_the_verifikat_and_nothing_to_the_journal(self, books: Books) -> None:
    before = await books.journal()
    result = await books.register()
    (row,) = await books.invoices()
    # SEK: no rate (null, the columns' default), and the kronor columns are the amounts themselves.
    expected = {
      "id": result.invoice_id,
      "user_id": str(books.user.id),
      "customer_id": books.customer,
      "invoice_number": "1023",
      "invoice_date": "2026-03-02",
      "due_date": "2026-04-01",
      "status": "sent",
      "document_type": "invoice",
      "currency": "SEK",
      "exchange_rate": None,
      "exchange_rate_date": None,
      "subtotal": 10000,
      "subtotal_sek": 10000,
      "vat_amount": 2500,
      "vat_amount_sek": 2500,
      "total": 12500,
      "total_sek": 12500,
      "vat_rate": 25,
      "vat_treatment": "standard_25",
      "moms_ruta": "05",
      "reverse_charge_text": None,
      "paid_amount": 0,
      "remaining_amount": 12500,
      "journal_entry_id": books.voucher,
    }
    assert subset(row, expected) == expected
    assert (await books.items(), await books.payments()) == ([], [])
    assert await books.journal() == before

  async def test_dates_the_part_already_paid_with_one_payment_row_without_a_verifikat(self, books: Books) -> None:
    before = await books.journal()
    row = await books.registered(**PARTLY_PAID)
    assert (row["status"], row["paid_amount"], row["remaining_amount"]) == ("partially_paid", 7500, 5000)
    (payment,) = await books.payments()
    expected = {
      "user_id": str(books.user.id),
      "invoice_id": row["id"],
      "payment_date": "2026-03-31",
      "amount": 7500,
      "currency": "SEK",
      "exchange_rate": None,
      "journal_entry_id": None,
      "transaction_id": None,
      "notes": "Betalt före registreringen enligt kundreskontran per 2026-03-31",
      # Payment provenance: not from the collections provider.
      "source": None,
      "external_ref": None,
      # Carried over from the old system's kundreskontra.
      "link_basis": "import_carried_over",
      "link_evidence": None,
    }
    assert subset(payment, expected) == expected
    assert await books.journal() == before

  async def test_undoes_the_registration_when_the_payment_row_cannot_be_written(self, books: Books) -> None:
    await refuse_writes(books.session, "invoice_payments")
    with pytest.raises(DatabaseError) as refused:
      await books.register(**PARTLY_PAID)
    assert refused.value.code == "42501"
    assert await books.invoices() == []

  async def test_keeps_the_as_of_reskontra_right_once_the_rest_is_paid(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_if_stubbed(monkeypatch, reports, "resolve_outstanding_as_of", year_end_fakes.resolve_outstanding_as_of)
    result = await books.register(**PARTLY_PAID)
    # The rest arrives later and is recorded by the one payment-row writer.
    recorded = await record_invoice_payment_row(
      books.session,
      {
        "userId": str(books.user.id),
        "companyId": str(books.company),
        "invoice": {"id": result.invoice_id, "currency": "SEK", "exchange_rate": None, "paid_amount": 7500},
        "paymentDate": "2026-05-15",
        "newPaidAmount": 12500,
        "journalEntryId": None,
        "linkBasis": {"basis": "user_confirmed"},
      },
    )
    assert recorded["ok"], recorded
    rows = await books.payments()
    invoice = {"id": result.invoice_id, "paid_at": "2026-05-15T00:00:00Z"}
    resolve: Any = reports.resolve_outstanding_as_of

    def outstanding_at(as_of: str) -> Any:
      paid = float(sum(row["amount"] for row in rows if row["payment_date"] <= as_of))
      return resolve(invoice, 12500.0, 0.0, {"paidThrough": {invoice["id"]: paid}, "hasRows": {invoice["id"]}}, as_of)["outstanding"]

    assert outstanding_at("2026-12-31") == 0
    assert outstanding_at("2026-04-30") == 5000

  async def test_writes_nothing_when_a_rule_refuses(self, books: Books) -> None:
    await books.set_voucher(status="reversed")
    result = await books.attempt_register()
    assert isinstance(result, BookedInvoiceRefusal)
    assert result.code == "INVOICE_REGISTER_VOUCHER_NOT_POSTED"
    assert await books.invoices() == []

  async def test_answers_a_number_taken_between_the_plan_and_the_insert_as_taken(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    assert await raced(books, monkeypatch, invoice_number="1023") == "INVOICE_REGISTER_NUMBER_TAKEN"

  async def test_answers_a_sale_verifikat_claimed_between_the_plan_and_the_insert_as_taken(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    assert await raced(books, monkeypatch, journal_entry_id=UUID(books.voucher)) == "INVOICE_REGISTER_VOUCHER_TAKEN"


async def raced(books: Books, monkeypatch: pytest.MonkeyPatch, **taken: Any) -> str:
  """The refusal code of a registration when another invoice with `taken` lands after the plan was made."""
  plan = await books.plan()

  async def planned(*_: Any, **__: Any) -> BookedInvoicePlan:
    return plan

  await books.other(**taken)
  monkeypatch.setattr(registration, "plan_booked_invoice_registration", planned)
  result = await books.attempt_register()
  assert isinstance(result, BookedInvoiceRefusal), result
  return result.code


class TestAnInvoiceInTheRegisterWithoutItsVerifikat:
  """crm#1302: a migrated company's register held the invoice already, under its own number, but without the verifikat that
  booked it. The registration links that row, after the same corroboration, and writes nothing else."""

  async def test_plans_a_link_to_the_row_the_register_already_holds_read_from_that_row(self, books: Books) -> None:
    existing = await books.unlinked(status="partially_paid", paid_amount=2000, remaining_amount=10500)
    plan = await books.plan()
    assert (plan.voucher.journal_entry_id, plan.voucher.label) == (books.voucher, "B45")
    fields(
      plan,
      links_invoice_id=existing,
      # The row's own dates and payment state, never the caller's.
      invoice_date="2026-03-01",
      due_date="2026-03-31",
      status="partially_paid",
      paid_amount=2000,
      remaining_amount=10500,
      paid_as_of=None,
      total=12500,
      total_sek=12500,
    )

  async def test_writes_only_the_link_and_nothing_to_the_journal_or_the_payments(self, books: Books) -> None:
    existing = await books.unlinked()
    before, journal = await books.header(existing), await books.journal()
    assert (await books.register()).invoice_id == existing
    (after,) = await books.invoices()
    assert {key for key in after if after[key] != before[key]} - {"updated_at"} == {"journal_entry_id"}
    assert after["journal_entry_id"] == books.voucher
    assert await books.payments() == []
    assert await books.journal() == journal

  async def test_links_a_momsfri_b_verifikat_and_the_migrated_open_invoice_it_booked(self, books: Books) -> None:
    momsfri = {"total": 2800, "total_sek": 2800, "subtotal": 2800, "subtotal_sek": 2800, "vat_amount": 0, "vat_amount_sek": 0, "vat_rate": 0}
    existing = await books.unlinked(invoice_number="2995", vat_treatment="exempt", moms_ruta=None, remaining_amount=2800, **momsfri)
    await books.set_voucher(voucher_number=234, description="Kundfaktura 2995")
    await books.set_lines([ln("3004", 0, 2800), ln("1510", 2800, 0)])
    result = await books.register(invoice_number="2995", total=2800, remaining_amount=2800)
    assert (result.invoice_id, result.plan.voucher.label, result.plan.vat_treatment) == (existing, "B234", "exempt")
    assert (await books.header(existing))["journal_entry_id"] == books.voucher

  async def test_links_a_paid_row_too(self, books: Books) -> None:
    existing = await books.unlinked(status="paid", paid_amount=12500, remaining_amount=0)
    fields((await books.register()).plan, links_invoice_id=existing, status="paid", remaining_amount=0)

  async def test_answers_a_row_linked_between_the_plan_and_the_write_as_taken(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    existing = await books.unlinked()
    other_entry = uuid4()

    plan = await books.plan()

    async def planned(*_: Any, **__: Any) -> BookedInvoicePlan:
      return plan

    async with replica(books.session):
      await books.session.execute(text("UPDATE invoices SET journal_entry_id = :je WHERE id = CAST(:id AS uuid)"), {"je": other_entry, "id": existing})
    monkeypatch.setattr(registration, "plan_booked_invoice_registration", planned)
    result = await books.attempt_register()
    assert isinstance(result, BookedInvoiceRefusal)
    assert result.code == "INVOICE_REGISTER_NUMBER_TAKEN"
    assert (await books.header(existing))["journal_entry_id"] == str(other_entry)

  async def test_answers_another_invoice_claiming_the_verifikat_during_the_link_write_as_voucher_taken(
    self, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books.unlinked()
    assert await raced(books, monkeypatch, journal_entry_id=UUID(books.voucher)) == "INVOICE_REGISTER_VOUCHER_TAKEN"

  @pytest.mark.parametrize(
    "overrides",
    [
      pytest.param({"journal_entry_id": uuid4()}, id="a row that already has its verifikat"),
      pytest.param({"status": "draft"}, id="a draft"),
      pytest.param({"status": "cancelled"}, id="a cancelled row"),
      pytest.param({"status": None}, id="a row with no status (the column default, draft)"),
      pytest.param({"document_type": "quote", "quote_status": "open", "valid_until": date(2026, 3, 31)}, id="a quote under the number"),
      pytest.param({"customer_id": uuid4()}, id="another customer"),
      pytest.param({"total": -12500, "total_sek": -12500}, id="another total (an old-shape kreditfaktura)"),
      pytest.param({"currency": "EUR"}, id="another currency"),
    ],
  )
  async def test_keeps_the_number_taken_for(self, books: Books, overrides: dict[str, Any]) -> None:
    existing = await books.unlinked(**overrides)
    refusal = await books.refusal()
    assert (refusal.code, refusal.details) == ("INVOICE_REGISTER_NUMBER_TAKEN", {"invoice_id": existing})

  async def test_runs_every_verifikat_rule_on_the_link(self, books: Books) -> None:
    await books.unlinked()
    await books.set_voucher(status="reversed")
    assert (await books.refusal()).code == "INVOICE_REGISTER_VOUCHER_NOT_POSTED"
    await books.set_voucher(status="posted", source_type="opening_balance")
    assert (await books.refusal()).code == "INVOICE_REGISTER_OPENING_BALANCE"
    await books.set_voucher(source_type="import")
    await books.set_lines(taxed_sale("3001", "2611", 8000, 2000))
    assert (await books.refusal()).code == "INVOICE_REGISTER_AMOUNT_MISMATCH"
    await books.set_lines(SALE_LINES)
    await books.other(journal_entry_id=UUID(books.voucher))
    assert (await books.refusal()).code == "INVOICE_REGISTER_VOUCHER_TAKEN"

  async def test_refuses_a_row_whose_kronor_differ_from_what_the_verifikat_books(self, books: Books) -> None:
    await books.unlinked(total_sek=12000)
    assert (await books.refusal()).code == "INVOICE_REGISTER_AMOUNT_MISMATCH"


class TestAForeignCurrencyInvoice:
  """#90 (crm#1336): an invoice in another currency registers against a verifikat that books it in that currency; the rate is
  the one that gives the booked kronor back, never one the caller supplies."""

  async def test_reads_the_rate_and_the_kronor_from_the_verifikat_and_keeps_the_invoices_own_amounts(self, books: Books) -> None:
    await books.set_lines(EUR_SERVICE_LINES)
    fields(
      await books.plan(**EUR_INVOICE),
      currency="EUR",
      exchange_rate=11.4825,
      total=1000,
      subtotal=1000,
      vat_amount=0,
      total_sek=D("11482.5"),
      subtotal_sek=D("11482.5"),
      vat_amount_sek=0,
      vat_treatment="reverse_charge",
      moms_ruta="39",
      reverse_charge_text=EU_REVERSE_CHARGE_NOTICE,
      status="sent",
      remaining_amount=1000,
    )

  async def test_writes_the_row_a_native_foreign_invoice_has(self, books: Books) -> None:
    await books.set_lines(EUR_SERVICE_LINES)
    before = await books.journal()
    row = await books.registered(**EUR_INVOICE)
    expected = {
      "customer_id": books.customer,
      "invoice_number": "1023",
      "invoice_date": "2026-03-02",
      "due_date": "2026-04-01",
      "status": "sent",
      "document_type": "invoice",
      "currency": "EUR",
      "exchange_rate": 11.4825,
      # Dated the day the verifikat booked that rate.
      "exchange_rate_date": "2026-03-02",
      "subtotal": 1000,
      "subtotal_sek": 11482.5,
      "vat_amount": 0,
      "vat_amount_sek": 0,
      "total": 1000,
      "total_sek": 11482.5,
      "vat_rate": 0,
      "vat_treatment": "reverse_charge",
      "moms_ruta": "39",
      "reverse_charge_text": EU_REVERSE_CHARGE_NOTICE,
      "paid_amount": 0,
      "remaining_amount": 1000,
      "journal_entry_id": books.voucher,
    }
    assert subset(row, expected) == expected
    assert len(await books.invoices()) == 1
    assert await books.payments() == []
    assert await books.journal() == before

  async def test_keeps_the_rate_the_verifikat_names_and_the_vat_its_lines_carry_in_dollars(self, books: Books) -> None:
    await books.set_lines(USD_TAXED_LINES)
    fields(
      await books.plan(**USD_INVOICE),
      currency="USD",
      exchange_rate=9.50895,
      total=250,
      subtotal=200,
      vat_amount=50,
      total_sek=D("2377.24"),
      subtotal_sek=D("1901.79"),
      vat_amount_sek=D("475.45"),
      vat_rate=25,
      vat_treatment="standard_25",
    )

  async def test_converts_the_vat_at_the_rate_when_only_151x_carries_the_currency(self, books: Books) -> None:
    receivable = ln("1510", 1425, 0, currency="EUR", amount_in_currency=125, exchange_rate=11.4)
    await books.set_lines([receivable, ln("3001", 0, 1140), ln("2611", 0, 285)])
    plan = await books.plan(currency="EUR", total=125, remaining_amount=125)
    fields(plan, exchange_rate=11.4, total=125, subtotal=100, vat_amount=25, subtotal_sek=1140, vat_amount_sek=285)

  async def test_refuses_a_total_the_verifikat_does_not_carry_in_that_currency_naming_both_amounts(self, books: Books) -> None:
    await books.set_lines(EUR_SERVICE_LINES)
    refusal = await books.refusal(currency="EUR", total=1100, remaining_amount=1100)
    assert refusal.code == "INVOICE_REGISTER_AMOUNT_MISMATCH"
    assert refusal.details == {"currency": "EUR", "booked_in_currency": 1000, "expected_in_currency": 1100, "booked_sek": 11482.5}
    assert refusal.message == "Verifikat B45 debits 151x by 1000 EUR (11482.5 SEK) but the invoice total is 1100 EUR."

  @pytest.mark.parametrize(
    ("lines", "overrides", "details"),
    [
      pytest.param(SALE_LINES, {"currency": "EUR"}, {"currency": "EUR", "voucher_currency": "SEK"}, id="euro against kronor only"),
      pytest.param(EUR_SERVICE_LINES, {**EUR_INVOICE, "currency": "USD"}, {"currency": "USD", "voucher_currency": "EUR"}, id="dollars against euro"),
      pytest.param(EUR_SERVICE_LINES, {"total": 11482.5, "remaining_amount": 11482.5}, {"currency": "EUR"}, id="kronor against euro"),
      pytest.param(EUR_SERVICE_LINES, {**EUR_INVOICE, "currency": "PLN"}, {"currency": "PLN"}, id="a currency Fortknox does not invoice in"),
    ],
  )
  async def test_refuses(self, books: Books, lines: list[Line], overrides: dict[str, Any], details: dict[str, Any]) -> None:
    await books.set_lines(lines)
    refusal = await books.refusal(**overrides)
    assert (refusal.code, refusal.details) == ("INVOICE_REGISTER_FOREIGN_CURRENCY", details)

  async def test_tells_the_agent_which_currency_to_pass_when_it_left_the_currency_out(self, books: Books) -> None:
    await books.set_lines(EUR_SERVICE_LINES)
    refusal = await books.refusal(total=11482.5, remaining_amount=11482.5)
    assert "register it with currency EUR, total and remaining_amount in EUR" in refusal.message

  async def test_dates_the_part_already_paid_in_euro_at_the_invoices_rate(self, books: Books) -> None:
    await books.set_lines(EUR_SERVICE_LINES)
    row = await books.registered(**{**EUR_INVOICE, "remaining_amount": 400, "balance_as_of": "2026-03-31"})
    assert (row["status"], row["paid_amount"], row["remaining_amount"], row["total_sek"]) == ("partially_paid", 600, 400, 11482.5)
    (payment,) = await books.payments()
    expected = {"amount": 600, "currency": "EUR", "exchange_rate": 11.4825, "payment_date": "2026-03-31", "journal_entry_id": None}
    assert subset(payment, expected) == expected

  async def test_a_payment_clears_1510_by_what_the_verifikat_booked_and_the_rest_is_kursdifferens(self, books: Books) -> None:
    await books.set_lines(USD_TAXED_LINES)
    row = await books.registered(**USD_INVOICE)
    # The revaluation and the reskontra value the open amount at the stored rate: the booked kronor.
    assert round_ore(row["total"] * row["exchange_rate"]) == D("2377.24")
    clearing = build_invoice_payment_clearing_lines(
      {"amount": D(250), "amount_sek": None, "currency": "USD", "exchange_rate": D("9.6")},
      {"currency": row["currency"], "exchange_rate": from_double(row["exchange_rate"]), "remaining_amount": D(250), "total": D(250), "paid_amount": D(0)},
      "Betalning faktura 1023",
      None,
      "1930",
    )
    assert (clearing["arSek"], clearing["bankSek"], clearing["fxDiffSek"]) == (D("2377.24"), 2400, D("-22.76"))

  async def test_reverses_the_booked_kronor_on_its_treatments_accounts_in_a_kreditfaktura(self, books: Books) -> None:
    await books.set_lines(EUR_SERVICE_LINES)
    assert credit_lines_of(await books.registered(**EUR_INVOICE)) == [("3308", D("11482.5"), 0), ("1510", 0, D("11482.5"))]

  async def test_reads_the_receivable_in_the_currency_from_the_line_amounts_with_their_side_from_debit_and_credit(self) -> None:
    assert receivable_in_currency(EUR_SERVICE_LINES, "EUR") == ReceivableInCurrency(D(1000), 11.4825)
    # A stored negative figure: the side comes from the debit column.
    assert receivable_in_currency([{**EUR_SERVICE_LINES[0], "amount_in_currency": -1000}], "EUR") == ReceivableInCurrency(D(1000), 11.4825)
    assert receivable_in_currency(EUR_SERVICE_LINES, "USD") is None
    assert receivable_in_currency(SALE_LINES, "EUR") is None


class TestRateGivingBack:
  async def test_keeps_a_stated_rate_that_gives_the_booked_kronor_back(self) -> None:
    assert rate_giving_back(250, 2377.24, 9.50895) == 9.50895

  async def test_takes_the_shortest_rate_that_gives_the_kronor_back(self) -> None:
    assert rate_giving_back(1000, 11482.5) == 11.4825
    assert rate_giving_back(250, 2377.24) == 9.50896
    assert rate_giving_back(250, 2377.24, 9.6) == 9.50896

  async def test_has_no_rate_for_kronor_that_no_rate_below_the_column_ceiling_gives(self) -> None:
    assert rate_giving_back(0.01, 5000) is None
    assert rate_giving_back(100, 0) is None


def credit_lines_of(row: dict[str, Any]) -> list[tuple[str, Any, Any]]:
  """The verifikat of a kreditfaktura of a registered invoice: what it copies from the original is the currency, the rate and
  the negated header, no items."""
  negated = {name: -from_double(row[name]) for name in ("subtotal", "subtotal_sek", "vat_amount", "vat_amount_sek", "total", "total_sek")}
  note = {
    "id": str(uuid4()),
    "invoice_number": f"KR-{row['invoice_number']}",
    "currency": row["currency"],
    "exchange_rate": from_double(row["exchange_rate"]) if row["exchange_rate"] is not None else None,
    "vat_treatment": row["vat_treatment"],
    "delivery_country": None,
    "items": [],
    **negated,
  }
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in build_credit_note_lines(note, "aktiebolag", "B45")]


class TestAKreditfakturaOfARegisteredInvoice:
  """A registration has no lines, so a kreditfaktura of it takes build_credit_note_lines' header fallback. The treatment read
  from the verifikat must send that reversal to the boxes the sale was declared in."""

  async def credit_lines(self, books: Books, lines: list[Line], total: int = 12500) -> list[tuple[str, Any, Any]]:
    await books.set_lines(lines)
    return credit_lines_of(await books.registered(total=total, remaining_amount=total))

  async def test_reverses_a_domestic_25_percent_sale_on_3001_and_2611(self, books: Books) -> None:
    assert await self.credit_lines(books, SALE_LINES) == [("3001", 10000, 0), ("2611", 2500, 0), ("1510", 0, 12500)]

  @pytest.mark.parametrize(("revenue_account", "vat_account", "vat"), [("3002", "2621", 1200), ("3003", "2631", 600)])
  async def test_reverses_a_reduced_rate_sale_on_its_own_rates_accounts(self, books: Books, revenue_account: str, vat_account: str, vat: int) -> None:
    lines = await self.credit_lines(books, taxed_sale(revenue_account, vat_account, 10000, vat), 10000 + vat)
    assert lines == [(revenue_account, 10000, 0), (vat_account, vat, 0), ("1510", 0, 10000 + vat)]

  @pytest.mark.parametrize("account", ["3308", "3305", "3231", "3004"])
  async def test_reverses_a_sale_without_vat_on_its_own_account(self, books: Books, account: str) -> None:
    assert await self.credit_lines(books, zero_rated_sale(account)) == [(account, 12500, 0), ("1510", 0, 12500)]
