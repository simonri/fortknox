"""Port of src/lib/supplier-invoices/__tests__/register-booked.test.ts (34 cases, the parametrized ones counted once). The TS
queued a Supabase answer per read; here the supplier, the verifikat and the invoices already in the register are rows, and
what the registration writes is read back from its tables."""

import json
from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.bookkeeping.rows import pg_row
from api.bookkeeping.supplier_invoice_entries import build_supplier_invoice_payment_lines, create_supplier_credit_note_entry
from api.common.dates import today_iso_stockholm
from api.common.db_error import DatabaseError
from api.common.structured_errors import get_error_entry
from api.common.zod import parse, safe_parse, zod_output
from api.events.bus import event_bus
from api.invoices.register_booked_invoice_mode import REGISTER_BOOKED_INVOICE_MODE
from api.models.user import User
from api.reports import service as reports
from api.supplier_invoices import register_booked
from api.supplier_invoices.credit_note import build_supplier_credit_note_row
from api.supplier_invoices.register_booked import (
  BookedSupplierInvoicePlan,
  BookedSupplierInvoiceRefusal,
  BookedSupplierInvoiceRow,
  RegisterBookedSupplierInvoiceInputSchema,
  RegisterBookedSupplierInvoiceParamsSchema,
  RegisteredBookedSupplierInvoice,
  SupplierInvoiceRowsFromVoucher,
  UnsupportedSupplierVoucher,
  payable_dimensions,
  payable_net_credit,
  plan_booked_supplier_invoice_registration,
  register_booked_supplier_invoice,
  supplier_invoice_rows_from_voucher,
  to_register_booked_supplier_invoice_params,
)
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import replica
from api.tests.bookkeeping import year_end_fakes
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.purchasing.si_fakes import insert_si, insert_supplier
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Line = dict[str, Any]


def ln(account: str, debit: float, credit: float, **extra: Any) -> Line:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **extra}


# An SIE-imported leverantörsfaktura at 25 %.
PURCHASE_LINES = [ln("6110", 8000, 0), ln("2641", 2000, 0), ln("2440", 0, 10000)]
# Two cost accounts, one of them on two kostnadsställen, VAT at 12 and 25 % on one 2641 line and an öresavrundning upwards.
MIXED_LINES = [
  ln("4010", 1000, 0, line_description="Råvaror", dimensions={"1": "KS1"}),
  ln("4010", 500, 0),
  ln("6110", 800, 0, line_description="Kontorsmaterial"),
  ln("2641", 445, 0),
  ln("3740", 0.4, 0, line_description="Öresavrundning"),
  ln("2440", 0, 2745.4),
]
# PURCHASE_LINES on project P1 (SIE dimension 6) throughout, one row also on a kostnadsställe.
TAGGED_LINES = [
  ln("6110", 8000, 0, dimensions={"1": "KS1", "6": "P1"}),
  ln("2641", 2000, 0, dimensions={"6": "P1"}),
  ln("2440", 0, 10000, dimensions={"6": "P1"}),
]
UNTAGGED_MOMS_LINES = [TAGGED_LINES[0], ln("2641", 2000, 0), TAGGED_LINES[2]]
# An EU service under omvänd betalningsskyldighet with its basbelopp rows: rutor 21, 30 and 48.
EU_SERVICE_LINES = [ln("6540", 1000, 0), ln("4535", 1000, 0), ln("4598", 0, 1000), ln("2645", 250, 0), ln("2614", 0, 250), ln("2440", 0, 1000)]
# A byggtjänst under omvänd betalningsskyldighet in Sverige: rutor 24, 30 and 48 (2647).
BYGGTJANST_LINES = [ln("4425", 1000, 0), ln("2647", 250, 0), ln("2614", 0, 250), ln("2440", 0, 1000)]
# An import with its VAT in the momsdeklaration: rutor 50, 60 and 48.
IMPORT_LINES = [ln("4545", 1000, 0), ln("2641", 250, 0), ln("2615", 0, 250), ln("2440", 0, 1000)]
# An öresavrundning downwards: a row that nets to a credit.
ROUNDED_DOWN_LINES = [ln("6110", 799.6, 0), ln("2641", 199.9, 0), ln("3740", 0, 0.5), ln("2440", 0, 999)]
# A discount on an account of its own, on a project.
DISCOUNT_LINES = [ln("4010", 1000, 0, dimensions={"6": "P1"}), ln("4730", 0, 100, dimensions={"6": "P1"}), ln("2641", 225, 0), ln("2440", 0, 1125)]
SETTLEMENT_LINES = [ln("6110", 8000, 0), ln("2650", 2000, 0), ln("2440", 0, 10000)]

VOUCHER_TEXT = "Leverantörsfaktura 7781 Leverantören AB"
PARTLY_PAID = {"remaining_amount": 4000, "balance_as_of": "2026-03-31"}


def purchase(account: str, cost: float, vat: float, payable: str = "2440") -> list[Line]:
  """A purchase of `cost` on `account` with `vat` on 2641 and the skuld on `payable`."""
  return [ln(account, cost, 0), *([ln("2641", vat, 0)] if vat > 0 else []), ln(payable, 0, cost + vat)]


def rows_of(lines: Sequence[Line]) -> SupplierInvoiceRowsFromVoucher:
  shape = supplier_invoice_rows_from_voucher(lines)
  assert isinstance(shape, SupplierInvoiceRowsFromVoucher)
  return shape


def nets(rows: Sequence[BookedSupplierInvoiceRow]) -> list[tuple[str, float]]:
  return [(row.account_number, float(row.amount)) for row in rows]


class Books:
  """The company's books: the supplier, the verifikat D45 and what the registration writes."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.supplier = str(uuid4())
    self.voucher = ""
    self.events: list[Any] = []

  async def setup(self) -> None:
    await insert_supplier(self.session, self.company, self.user.id, supplier_id=self.supplier, name="Leverantören AB")
    self.voucher = str(await posted_entry(self.session, self.company, self.user))
    await self.set_voucher(voucher_series="D", voucher_number=45, entry_date=date(2026, 3, 2), description=VOUCHER_TEXT, source_type="import")
    await self.set_lines(PURCHASE_LINES)
    await self.set_settings()

  async def set_settings(self, **overrides: Any) -> None:
    await set_settings(self.session, self.company, **{"accounting_method": "accrual", "next_arrival_number": 501, **overrides})

  async def set_voucher(self, **columns: Any) -> None:
    async with replica(self.session):
      sets = ", ".join(f"{name} = :{name}" for name in columns)
      await self.session.execute(text(f"UPDATE journal_entries SET {sets} WHERE id = CAST(:id AS uuid)"), {**columns, "id": self.voucher})

  async def set_lines(self, lines: Sequence[Line]) -> None:
    async with replica(self.session):
      await self.session.execute(text("DELETE FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid)"), {"id": self.voucher})
      for order, line in enumerate(lines):
        await self.session.execute(
          text("""INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency, line_description,
                                                   dimensions, sort_order)
                  VALUES (CAST(:je AS uuid), :account, :debit, :credit, :currency, :description, CAST(:dimensions AS jsonb), :order)"""),
          {
            "je": self.voucher,
            "account": line["account_number"],
            "debit": Decimal(str(line["debit_amount"])),
            "credit": Decimal(str(line["credit_amount"])),
            "currency": line.get("currency", "SEK"),
            "description": line.get("line_description"),
            "dimensions": json.dumps(line.get("dimensions") or {}),
            "order": order,
          },
        )

  async def other(self, **columns: Any) -> str:
    """Another invoice of the supplier already in the register."""
    invoice_id = str(uuid4())
    values = {"supplier_invoice_number": "7780", "arrival_number": 7, "invoice_date": date(2026, 2, 2), "due_date": date(2026, 3, 2), **columns}
    await insert_si(self.session, self.company, self.user.id, id=invoice_id, supplier_id=self.supplier, **values)
    return invoice_id

  def given(self, **overrides: Any) -> RegisterBookedSupplierInvoiceParamsSchema:
    return parse(
      RegisterBookedSupplierInvoiceParamsSchema,
      {
        "mode": REGISTER_BOOKED_INVOICE_MODE,
        "supplier_id": self.supplier,
        "supplier_invoice_number": "7781",
        "invoice_date": "2026-03-02",
        "due_date": "2026-04-01",
        "journal_entry_id": self.voucher,
        "total": 10000,
        "remaining_amount": 10000,
        **overrides,
      },
    )

  async def outcome(self, **overrides: Any) -> BookedSupplierInvoicePlan | BookedSupplierInvoiceRefusal:
    return await plan_booked_supplier_invoice_registration(self.session, self.company, self.given(**overrides))

  async def plan(self, **overrides: Any) -> BookedSupplierInvoicePlan:
    result = await self.outcome(**overrides)
    assert isinstance(result, BookedSupplierInvoicePlan), result
    return result

  async def refusal(self, **overrides: Any) -> BookedSupplierInvoiceRefusal:
    result = await self.outcome(**overrides)
    assert isinstance(result, BookedSupplierInvoiceRefusal), result
    return result

  async def attempt_register(self, **overrides: Any) -> RegisteredBookedSupplierInvoice | BookedSupplierInvoiceRefusal:
    return await register_booked_supplier_invoice(self.session, self.company, self.user.id, self.given(**overrides))

  async def register(self, **overrides: Any) -> RegisteredBookedSupplierInvoice:
    result = await self.attempt_register(**overrides)
    assert isinstance(result, RegisteredBookedSupplierInvoice), result
    return result

  async def rows(self, sql: str, **params: Any) -> list[dict[str, Any]]:
    return [pg_row(row) for row in (await self.session.execute(text(sql), params)).mappings()]

  async def invoices(self) -> list[dict[str, Any]]:
    return await self.rows("SELECT * FROM supplier_invoices WHERE company_id = :c", c=self.company)

  async def header(self, invoice_id: str) -> dict[str, Any]:
    return (await self.rows("SELECT * FROM supplier_invoices WHERE id = CAST(:id AS uuid)", id=invoice_id))[0]

  async def items(self, invoice_id: str) -> list[dict[str, Any]]:
    return await self.rows("SELECT * FROM supplier_invoice_items WHERE supplier_invoice_id = CAST(:id AS uuid) ORDER BY sort_order", id=invoice_id)

  async def payments(self) -> list[dict[str, Any]]:
    return await self.rows("SELECT * FROM supplier_invoice_payments WHERE company_id = :c", c=self.company)

  async def journal(self) -> list[dict[str, Any]]:
    return await self.rows(
      """SELECT e.id, e.status, e.voucher_number, l.account_number, l.debit_amount, l.credit_amount FROM journal_entries e
           JOIN journal_entry_lines l ON l.journal_entry_id = e.id WHERE e.company_id = :c ORDER BY e.id, l.sort_order""",
      c=self.company,
    )


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Books:
  books = Books(session, company, user)
  await books.setup()

  async def emit(emitted: Any, **_: Any) -> None:
    books.events.append(emitted)

  monkeypatch.setattr(event_bus, "emit", emit)
  return books


class TestSupplierInvoiceRowsFromVoucher:
  async def test_takes_every_line_but_the_skuld_as_a_row_and_reads_net_and_moms_from_them(self) -> None:
    assert supplier_invoice_rows_from_voucher(PURCHASE_LINES) == SupplierInvoiceRowsFromVoucher(
      rows=[BookedSupplierInvoiceRow("6110", {}, Decimal(8000), None), BookedSupplierInvoiceRow("2641", {}, Decimal(2000), None)],
      subtotal=Decimal(8000),
      vat_amount=Decimal(2000),
    )

  async def test_nets_per_account_and_dimensions_keeps_the_first_text_and_sums_moms_at_several_rates(self) -> None:
    assert supplier_invoice_rows_from_voucher(MIXED_LINES) == SupplierInvoiceRowsFromVoucher(
      rows=[
        BookedSupplierInvoiceRow("4010", {"1": "KS1"}, Decimal(1000), "Råvaror"),
        BookedSupplierInvoiceRow("4010", {}, Decimal(500), None),
        BookedSupplierInvoiceRow("6110", {}, Decimal(800), "Kontorsmaterial"),
        BookedSupplierInvoiceRow("2641", {}, Decimal(445), None),
        BookedSupplierInvoiceRow("3740", {}, Decimal("0.4"), "Öresavrundning"),
      ],
      subtotal=Decimal("2300.4"),
      vat_amount=Decimal(445),
    )

  async def test_nets_a_discount_on_the_cost_account_itself_into_its_row(self) -> None:
    lines = [ln("6110", 1000, 0), ln("6110", 0, 100), ln("2641", 225, 0), ln("2440", 0, 1125)]
    assert nets(rows_of(lines).rows) == [("6110", 900), ("2641", 225)]

  @pytest.mark.parametrize(
    ("lines", "rows", "subtotal", "vat_amount"),
    [
      pytest.param(ROUNDED_DOWN_LINES, [("6110", 799.6), ("2641", 199.9), ("3740", -0.5)], 799.1, 199.9, id="an öresavrundning downwards"),
      pytest.param(DISCOUNT_LINES, [("4010", 1000), ("4730", -100), ("2641", 225)], 900, 225, id="a discount on an account of its own"),
    ],
  )
  async def test_takes_a_row_that_nets_to_a_credit(self, lines: list[Line], rows: Any, subtotal: float, vat_amount: float) -> None:
    shape = rows_of(lines)
    assert nets(shape.rows) == rows
    assert (float(shape.subtotal), float(shape.vat_amount)) == (subtotal, vat_amount)

  @pytest.mark.parametrize(
    ("lines", "rows"),
    [
      pytest.param(EU_SERVICE_LINES, [("6540", 1000), ("4535", 1000), ("4598", -1000), ("2645", 250), ("2614", -250)], id="an EU service"),
      pytest.param(BYGGTJANST_LINES, [("4425", 1000), ("2647", 250), ("2614", -250)], id="a byggtjänst"),
      pytest.param(IMPORT_LINES, [("4545", 1000), ("2641", 250), ("2615", -250)], id="an import"),
      pytest.param(
        [ln("6540", 1125, 0), ln("2645", 125, 0), ln("2614", 0, 250), ln("2440", 0, 1000)],
        [("6540", 1125), ("2645", 125), ("2614", -250)],
        id="a partly deductible reverse charge",
      ),
    ],
  )
  async def test_does_not_count_the_buyers_own_vat_as_the_invoices_moms(self, lines: list[Line], rows: Any) -> None:
    shape = rows_of(lines)
    assert nets(shape.rows) == rows
    assert (shape.subtotal, shape.vat_amount) == (1000, 0)

  async def test_counts_the_moms_the_supplier_charged_beside_a_reverse_charge_on_one_verifikat(self) -> None:
    shape = rows_of([*EU_SERVICE_LINES[:-1], ln("4010", 400, 0), ln("2641", 100, 0), ln("2440", 0, 1500)])
    assert (shape.subtotal, shape.vat_amount) == (1400, 100)

  @pytest.mark.parametrize(
    ("lines", "account"),
    [
      pytest.param([ln("6110", 800, 0), ln("2650", 200, 0), ln("2440", 0, 1000)], "2650", id="the VAT settlement account"),
      pytest.param([ln("6110", 1250, 0), ln("2611", 0, 250), ln("2440", 0, 1000)], "2611", id="utgående moms on a sale"),
    ],
  )
  async def test_refuses_vat_other_than_ingaende_moms_and_the_buyers_own(self, lines: list[Line], account: str) -> None:
    assert supplier_invoice_rows_from_voucher(lines) == UnsupportedSupplierVoucher("other_vat", account)


async def test_payable_net_credit_nets_credits_and_debits_on_244x_only() -> None:
  assert payable_net_credit(PURCHASE_LINES) == 10000
  assert payable_net_credit([ln("2440", 500, 0), ln("1930", 0, 500)]) == -500


class TestPayableDimensions:
  async def test_is_the_skulds_bag_when_every_row_carries_its_keys(self) -> None:
    assert payable_dimensions(TAGGED_LINES, rows_of(TAGGED_LINES).rows) == {"6": "P1"}

  async def test_is_empty_for_a_skuld_booked_without_dimensions(self) -> None:
    assert payable_dimensions(MIXED_LINES, rows_of(MIXED_LINES).rows) == {}

  @pytest.mark.parametrize(
    "lines",
    [
      pytest.param(UNTAGGED_MOMS_LINES, id="a row without the skuld's dimension"),
      pytest.param(
        [*TAGGED_LINES[:2], ln("2440", 0, 6000, dimensions={"6": "P1"}), ln("2440", 0, 4000, dimensions={"6": "P2"})],
        id="a skuld split over two projects",
      ),
    ],
  )
  async def test_is_none_when_the_invoice_cannot_carry_it(self, lines: list[Line]) -> None:
    assert payable_dimensions(lines, rows_of(lines).rows) is None


class TestInputSchema:
  VALID: dict[str, Any] = {
    "supplier_id": "33333333-3333-4333-8333-333333333333",
    "supplier_invoice_number": " 7781 ",
    "invoice_date": "2026-03-02",
    "due_date": "2026-04-01",
    "journal_entry_id": "44444444-4444-4444-8444-444444444444",
    "total": 10000,
  }

  def issues(self, **overrides: Any) -> list[str]:
    parsed = safe_parse(RegisterBookedSupplierInvoiceInputSchema, {**self.VALID, **overrides})
    return [".".join(map(str, issue.path)) or issue.code for issue in parsed.error.issues] if parsed.error else []

  async def test_defaults_the_remaining_balance_to_the_total_trims_the_number_and_stages_in_register_mode(self) -> None:
    given = parse(RegisterBookedSupplierInvoiceInputSchema, {**self.VALID, "arrival_number": 412, "currency": " sek ", "payment_reference": " 4711 "})
    params = zod_output(to_register_booked_supplier_invoice_params(given))
    assert params == {
      **self.VALID,
      "mode": REGISTER_BOOKED_INVOICE_MODE,
      "supplier_invoice_number": "7781",
      "arrival_number": 412,
      "remaining_amount": 10000,
      "currency": "SEK",
      "payment_reference": "4711",
    }
    assert safe_parse(RegisterBookedSupplierInvoiceParamsSchema, {**params, "total": 10000, "remaining_amount": 10000}).success

  async def test_shares_the_date_and_amount_rules_of_the_kundreskontra_registration(self) -> None:
    next_year = f"{int(today_iso_stockholm()[:4]) + 1}-01-01"
    assert self.issues(due_date="2026-03-01") == ["due_date"]
    assert self.issues(remaining_amount=10000.01) == ["remaining_amount"]
    assert self.issues(total=100.005) == ["total"]
    assert self.issues(remaining_amount=5000) == ["balance_as_of"]
    assert self.issues(remaining_amount=5000, balance_as_of=next_year) == ["balance_as_of"]
    assert self.issues(remaining_amount=5000, balance_as_of="2026-03-31") == []

  async def test_refuses_an_ankomstnummer_that_is_not_a_positive_whole_number_and_unknown_keys(self) -> None:
    assert self.issues(arrival_number=0) == ["arrival_number"]
    assert self.issues(arrival_number=12.5) == ["arrival_number"]
    assert self.issues(items=[]) == ["unrecognized_keys"]


class TestPlan:
  async def test_plans_an_unpaid_invoice_from_the_verifikat_with_no_warnings_when_it_names_the_invoice(self, books: Books) -> None:
    plan = await books.plan()
    assert plan == BookedSupplierInvoicePlan(
      supplier_name="Leverantören AB",
      supplier_invoice_number="7781",
      payment_reference=None,
      voucher=register_booked.PlannedVoucher(books.voucher, "D45", "2026-03-02", VOUCHER_TEXT),
      arrival_number=None,
      status="registered",
      total=Decimal(10000),
      subtotal=Decimal(8000),
      vat_amount=Decimal(2000),
      vat_treatment="standard_25",
      rows=[BookedSupplierInvoiceRow("6110", {}, Decimal(8000), VOUCHER_TEXT), BookedSupplierInvoiceRow("2641", {}, Decimal(2000), VOUCHER_TEXT)],
      default_dimensions={},
      voucher_lines=[
        {"account_number": "6110", "debit_amount": Decimal(8000), "credit_amount": Decimal(0)},
        {"account_number": "2641", "debit_amount": Decimal(2000), "credit_amount": Decimal(0)},
        {"account_number": "2440", "debit_amount": Decimal(0), "credit_amount": Decimal(10000)},
      ],
      paid_amount=Decimal(0),
      remaining_amount=Decimal(10000),
      paid_as_of=None,
      warnings=[],
    )

  async def test_carries_the_reskontra_balance_of_a_partly_paid_invoice_as_paid_amount(self, books: Books) -> None:
    plan = await books.plan(**PARTLY_PAID)
    assert (plan.status, plan.paid_amount, plan.remaining_amount, plan.paid_as_of) == ("partially_paid", 6000, 4000, "2026-03-31")

  @pytest.mark.parametrize(
    ("lines", "total", "treatment"),
    [
      pytest.param(purchase("4010", 1000, 120), 1120, "reduced_12", id="moms at 12 %"),
      pytest.param(purchase("4010", 1000, 60), 1060, "reduced_6", id="moms at 6 %"),
      pytest.param(MIXED_LINES, 2745.4, "standard_25", id="moms at no one rate"),
      pytest.param(purchase("6310", 1000, 0), 1000, "exempt", id="no moms"),
      # reverse_charge is the label of an invoice Fortknox self-assesses (reverse_charge on).
      pytest.param(EU_SERVICE_LINES, 1000, "exempt", id="omvänd betalningsskyldighet"),
      pytest.param(IMPORT_LINES, 1000, "exempt", id="an import"),
    ],
  )
  async def test_labels_the_momsbehandling(self, books: Books, lines: list[Line], total: float, treatment: str) -> None:
    await books.set_lines(lines)
    assert (await books.plan(total=total, remaining_amount=total)).vat_treatment == treatment

  async def test_warns_when_the_verifikat_names_neither_number_and_sits_far_from_the_invoice_date(self, books: Books) -> None:
    await books.set_voucher(description="Inköp", entry_date=date(2025, 3, 2))
    assert [w["code"] for w in (await books.plan(arrival_number=412)).warnings] == ["REGISTER_VOUCHER_TEXT", "REGISTER_VOUCHER_DATE"]

  async def test_takes_a_verifikat_that_names_the_old_ankomstnummer_as_naming_the_invoice(self, books: Books) -> None:
    await books.set_voucher(description="Lev.faktura 412 Leverantören AB")
    plan = await books.plan(arrival_number=412)
    assert (plan.arrival_number, plan.warnings) == (412, [])

  async def test_warns_when_the_skuld_sits_on_another_244x_account_than_2440(self, books: Books) -> None:
    await books.set_lines(purchase("6110", 8000, 2000, "2441"))
    (warning,) = (await books.plan()).warnings
    assert warning["code"] == "REGISTER_PAYABLE_ACCOUNT"
    assert "2441" in warning["message_sv"]

  async def test_carries_the_skulds_dimensions_and_warns_when_the_invoice_cannot_carry_them(self, books: Books) -> None:
    await books.set_lines(TAGGED_LINES)
    tagged = await books.plan()
    assert (tagged.default_dimensions, tagged.warnings) == ({"6": "P1"}, [])
    await books.set_lines(UNTAGGED_MOMS_LINES)
    partly = await books.plan()
    assert partly.default_dimensions == {}
    (warning,) = partly.warnings
    assert warning["code"] == "REGISTER_PAYABLE_DIMENSIONS"
    assert "per dimension" in warning["message_sv"]

  async def test_plans_a_reverse_charge_from_its_rows(self, books: Books) -> None:
    await books.set_lines(EU_SERVICE_LINES)
    plan = await books.plan(total=1000, remaining_amount=1000)
    assert (plan.subtotal, plan.vat_amount, plan.vat_treatment) == (1000, 0, "exempt")
    assert nets(plan.rows) == [("6540", 1000), ("4535", 1000), ("4598", -1000), ("2645", 250), ("2614", -250)]

  async def test_says_which_account_books_vat_it_cannot_hold(self, books: Books) -> None:
    await books.set_lines(SETTLEMENT_LINES)
    refused = await books.refusal()
    assert (refused.code, refused.details) == ("SI_REGISTER_VOUCHER_UNSUPPORTED", {"reason": "other_vat", "account": "2650"})
    assert "D45 books 2650, VAT other than ingående moms (264x) and the buyer's own VAT" in refused.message
    entry = get_error_entry("SI_REGISTER_VOUCHER_UNSUPPORTED")
    assert entry is not None
    assert "köparens egen moms vid omvänd betalningsskyldighet eller import" in entry.message_sv

  async def test_stores_a_reverse_charge_with_reverse_charge_off_and_credit_rows_as_they_are(self, books: Books) -> None:
    await books.set_lines(EU_SERVICE_LINES)
    result = await books.register(total=1000, remaining_amount=1000)
    header = await books.header(result.supplier_invoice_id)
    # The rows carry the buyer's own VAT: the flag on would self-assess it once more on a kreditfaktura.
    assert (header["reverse_charge"], header["vat_treatment"]) == (False, "exempt")
    assert (header["subtotal"], header["vat_amount"], header["total"]) == (1000, 0, 1000)
    rows = [(row["account_number"], row["line_total"]) for row in await books.items(result.supplier_invoice_id)]
    assert rows == [("6540", 1000), ("4535", 1000), ("4598", -1000), ("2645", 250), ("2614", -250)]


class TestReusedNumber:
  """A number the supplier puts on every invoice (crm#1039)."""

  async def test_registers_it_on_another_invoice_date_as_another_invoice(self, books: Books) -> None:
    await books.other(supplier_invoice_number="7781")
    result = await books.register()
    assert (result.plan.supplier_invoice_number, result.plan.payment_reference) == (None, "7781")
    header = await books.header(result.supplier_invoice_id)
    assert (header["supplier_invoice_number"], header["payment_reference"]) == (None, "7781")
    (warning,) = result.plan.warnings
    assert warning["code"] == "REGISTER_NUMBER_AS_PAYMENT_REFERENCE"
    assert "2026-02-02" in warning["message_sv"]
    # The same-date check also reads the invoices stored that way.
    again = await books.refusal()
    assert (again.code, again.details) == ("SI_REGISTER_NUMBER_TAKEN", {"supplier_invoice_id": result.supplier_invoice_id})

  async def test_keeps_a_payment_reference_that_is_the_number_itself(self, books: Books) -> None:
    await books.other(supplier_invoice_number="7781")
    plan = await books.plan(payment_reference="7781")
    assert (plan.supplier_invoice_number, plan.payment_reference) == (None, "7781")

  async def test_refuses_an_invoice_with_a_payment_reference_of_its_own(self, books: Books) -> None:
    other = await books.other(supplier_invoice_number="7781")
    refused = await books.refusal(payment_reference="47110815")
    assert (refused.code, refused.details) == ("SI_REGISTER_NUMBER_REUSED", {"supplier_invoice_id": other, "invoice_date": "2026-02-02"})
    entry = get_error_entry("SI_REGISTER_NUMBER_REUSED")
    assert entry is not None
    assert "återanvänder" in entry.message_sv


class TestRefusals:
  async def test_a_company_on_kontantmetoden(self, books: Books) -> None:
    await books.set_settings(accounting_method="cash")
    assert (await books.refusal()).code == "SI_REGISTER_CASH_METHOD"

  async def test_an_invoice_the_reskontra_lists_in_euro(self, books: Books) -> None:
    assert (await books.refusal(currency="EUR")).code == "SI_REGISTER_FOREIGN_CURRENCY"

  async def test_an_unknown_supplier(self, books: Books) -> None:
    refused = await books.refusal(supplier_id=str(uuid4()))
    assert refused.code == "SUPPLIER_NOT_FOUND"
    assert "not found" in refused.message

  async def test_an_archived_supplier(self, books: Books) -> None:
    await books.session.execute(text("UPDATE suppliers SET archived_at = now() WHERE id = CAST(:id AS uuid)"), {"id": books.supplier})
    refused = await books.refusal()
    assert refused.code == "SUPPLIER_NOT_FOUND"
    assert "archived" in refused.message

  @pytest.mark.parametrize(
    "columns",
    [
      pytest.param({"supplier_invoice_number": "7781"}, id="a number already in the register on the same date"),
      pytest.param({"supplier_invoice_number": None, "payment_reference": "7781"}, id="the same invoice registered under a reused number"),
    ],
  )
  async def test_the_same_invoice_again(self, books: Books, columns: dict[str, Any]) -> None:
    await books.other(invoice_date=date(2026, 3, 2), **columns)
    assert (await books.refusal()).code == "SI_REGISTER_NUMBER_TAKEN"

  async def test_an_unknown_verifikat(self, books: Books) -> None:
    assert (await books.refusal(journal_entry_id=str(uuid4()))).code == "SI_REGISTER_VOUCHER_NOT_FOUND"

  @pytest.mark.parametrize(
    ("columns", "code"),
    [
      pytest.param({"status": "reversed"}, "SI_REGISTER_VOUCHER_NOT_POSTED", id="a reversed verifikat"),
      pytest.param({"source_type": "opening_balance"}, "SI_REGISTER_OPENING_BALANCE", id="the opening balance"),
      pytest.param({"source_type": "storno"}, "SI_REGISTER_VOUCHER_NOT_PURCHASE", id="a storno"),
      pytest.param({"source_type": "year_end"}, "SI_REGISTER_VOUCHER_NOT_PURCHASE", id="a year-end entry"),
    ],
  )
  async def test_a_verifikat_that_books_no_supplier_invoice(self, books: Books, columns: dict[str, Any], code: str) -> None:
    await books.set_voucher(**columns)
    assert (await books.refusal()).code == code

  async def test_a_verifikat_that_books_another_supplier_invoice(self, books: Books) -> None:
    other = await books.other(registration_journal_entry_id=books.voucher)
    refused = await books.refusal()
    assert (refused.code, refused.details) == ("SI_REGISTER_VOUCHER_TAKEN", {"supplier_invoice_id": other})

  @pytest.mark.parametrize(
    ("lines", "code"),
    [
      pytest.param([*PURCHASE_LINES[:2], ln("2440", 0, 10000, currency="EUR")], "SI_REGISTER_FOREIGN_CURRENCY", id="a skuld booked in euro"),
      pytest.param([ln("2440", 10000, 0), ln("1930", 0, 10000)], "SI_REGISTER_VOUCHER_NOT_PURCHASE", id="a payment verifikat"),
      pytest.param([*PURCHASE_LINES[:2], ln("1930", 0, 10000)], "SI_REGISTER_VOUCHER_NOT_PURCHASE", id="a kontantmetod purchase"),
      pytest.param([*PURCHASE_LINES, *purchase("6110", 500, 125)], "SI_REGISTER_AMOUNT_MISMATCH", id="a samlingsverifikat for several invoices"),
      pytest.param(SETTLEMENT_LINES, "SI_REGISTER_VOUCHER_UNSUPPORTED", id="a verifikat that books the VAT settlement account"),
    ],
  )
  async def test_a_verifikat_whose_lines_do_not_book_the_invoice(self, books: Books, lines: list[Line], code: str) -> None:
    await books.set_lines(lines)
    assert (await books.refusal()).code == code

  async def test_names_the_amounts_of_a_mismatch_as_the_reskontra_writes_them(self, books: Books) -> None:
    refused = await books.refusal(total=9999.5, remaining_amount=9999.5)
    assert refused.message == "Verifikat D45 credits 244x by 10000 but the invoice total is 9999.5 SEK."
    assert refused.details == {"booked_sek": 10000, "expected_sek": 9999.5}

  async def test_another_companys_verifikat_and_supplier(self, books: Books, session: AsyncSession, user: User) -> None:
    """Port-only: the reads are the company's own."""
    other = await make_company(session, user, name="Annat AB")
    result = await plan_booked_supplier_invoice_registration(session, other, books.given())
    assert isinstance(result, BookedSupplierInvoiceRefusal)
    assert result.code == "SUPPLIER_NOT_FOUND"
    own_supplier = str(uuid4())
    await insert_supplier(session, other, user.id, supplier_id=own_supplier, name="Leverantören AB")
    result = await plan_booked_supplier_invoice_registration(session, other, books.given(supplier_id=own_supplier))
    assert isinstance(result, BookedSupplierInvoiceRefusal)
    assert result.code == "SI_REGISTER_VOUCHER_NOT_FOUND"


class TestAnkomstnummer:
  async def test_keeps_an_old_number_below_next_arrival_number(self, books: Books) -> None:
    assert (await books.plan(arrival_number=412)).arrival_number == 412

  async def test_refuses_a_number_at_or_past_next_arrival_number(self, books: Books) -> None:
    await books.set_settings(next_arrival_number=1)
    refused = await books.refusal(arrival_number=412)
    assert (refused.code, refused.details) == ("SI_REGISTER_ARRIVAL_NUMBER_IN_SERIES", {"arrival_number": 412, "next_arrival_number": 1})
    assert "gnubok_update_company_settings" in refused.message
    assert "would sit in that series, which would continue after it" in refused.message
    entry = get_error_entry("SI_REGISTER_ARRIVAL_NUMBER_IN_SERIES")
    assert entry is not None
    assert "samma nummer" not in entry.message_sv
    await books.set_settings(next_arrival_number=412)
    assert (await books.refusal(arrival_number=412)).code == "SI_REGISTER_ARRIVAL_NUMBER_IN_SERIES"

  async def test_refuses_a_number_another_supplier_invoice_has(self, books: Books) -> None:
    other = await books.other(arrival_number=412)
    refused = await books.refusal(arrival_number=412)
    assert (refused.code, refused.details) == ("SI_REGISTER_ARRIVAL_NUMBER_TAKEN", {"arrival_number": 412, "supplier_invoice_id": other})

  async def test_does_not_look_one_up_when_the_input_names_none(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    attempt = register_booked.attempt

    async def recorded(session: AsyncSession, statement: Any, params: Any = None) -> Any:
      asked.append(str(statement))
      return await attempt(session, statement, params)

    monkeypatch.setattr(register_booked, "attempt", recorded)
    await books.plan()
    assert asked
    assert not any("arrival_number = " in sql for sql in asked)
    await books.plan(arrival_number=412)
    assert any("arrival_number = " in sql for sql in asked)


class TestRegister:
  async def test_writes_the_invoice_linked_to_the_verifikat_with_its_rows_and_posts_nothing(self, books: Books) -> None:
    before = await books.journal()
    result = await books.register(payment_reference="47110815")
    assert result.arrival_number == 501
    header = await books.header(result.supplier_invoice_id)
    expected = {
      "user_id": str(books.user.id),
      "company_id": str(books.company),
      "supplier_id": books.supplier,
      "arrival_number": 501,
      "supplier_invoice_number": "7781",
      "invoice_date": "2026-03-02",
      "due_date": "2026-04-01",
      "received_date": "2026-03-02",
      "status": "registered",
      "currency": "SEK",
      "exchange_rate": None,
      "exchange_rate_date": None,
      "vat_treatment": "standard_25",
      "reverse_charge": False,
      "payment_reference": "47110815",
      "default_dimensions": {},
      "subtotal": 8000,
      "subtotal_sek": 8000,
      "vat_amount": 2000,
      "vat_amount_sek": 2000,
      "total": 10000,
      "total_sek": 10000,
      "paid_amount": 0,
      "remaining_amount": 10000,
      "registration_journal_entry_id": books.voucher,
    }
    assert {name: header[name] for name in expected} == expected
    items = await books.items(result.supplier_invoice_id)
    fields = ("sort_order", "account_number", "line_total", "unit_price", "quantity", "unit", "vat_rate", "vat_amount", "dimensions", "description")
    assert [tuple(item[name] for name in fields) for item in items] == [
      (0, "6110", 8000, 8000, 1, "st", 0, 0, {}, VOUCHER_TEXT),
      (1, "2641", 2000, 2000, 1, "st", 0, 0, {}, VOUCHER_TEXT),
    ]
    assert await books.payments() == []
    assert await books.journal() == before
    (emitted,) = books.events
    assert emitted.type == "supplier_invoice.registered"
    assert emitted.payload.supplier_invoice["id"] == result.supplier_invoice_id
    assert (str(emitted.payload.company_id), str(emitted.payload.user_id)) == (str(books.company), str(books.user.id))

  async def test_keeps_an_old_ankomstnummer_instead_of_drawing_one(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    async def drawn(*_: Any) -> int:
      raise AssertionError("no number is drawn")

    monkeypatch.setattr(register_booked.purchasing, "get_next_arrival_number", drawn)
    result = await books.register(arrival_number=412)
    assert result.arrival_number == 412
    assert (await books.header(result.supplier_invoice_id))["arrival_number"] == 412

  async def test_dates_the_part_already_paid_with_one_payment_row_without_a_verifikat(self, books: Books) -> None:
    result = await books.register(**PARTLY_PAID)
    header = await books.header(result.supplier_invoice_id)
    assert (header["status"], header["paid_amount"], header["remaining_amount"]) == ("partially_paid", 6000, 4000)
    (payment,) = await books.payments()
    expected = {
      "user_id": str(books.user.id),
      "supplier_invoice_id": result.supplier_invoice_id,
      "payment_date": "2026-03-31",
      "amount": 6000,
      "currency": "SEK",
      "exchange_rate_difference": 0,
      "journal_entry_id": None,
      "transaction_id": None,
      "notes": "Betalt före registreringen enligt leverantörsreskontran per 2026-03-31",
      "link_basis": "import_carried_over",
      "link_evidence": None,
    }
    assert {name: payment[name] for name in expected} == expected
    assert len(await books.items(result.supplier_invoice_id)) == 2

  async def test_keeps_the_as_of_reskontra_right_once_the_rest_is_paid(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_if_stubbed(monkeypatch, reports, "resolve_outstanding_as_of", year_end_fakes.resolve_outstanding_as_of)
    result = await books.register(**PARTLY_PAID)
    (before,) = await books.payments()
    resolve: Any = reports.resolve_outstanding_as_of
    # The rest is paid later, as every payment path records it: a row of its own.
    rows = [(before["payment_date"], before["amount"]), ("2026-05-15", 4000)]
    invoice = {"id": result.supplier_invoice_id, "paid_at": "2026-05-15T12:00:00.000Z"}

    def outstanding_at(as_of: str) -> Any:
      paid = float(sum(amount for day, amount in rows if day <= as_of))
      payments: Any = {"paidThrough": {invoice["id"]: paid}, "hasRows": {invoice["id"]}}
      return resolve(invoice, 10000.0, 0.0, payments, as_of)["outstanding"]

    assert outstanding_at("2026-03-15") == 10000
    assert outstanding_at("2026-04-30") == 4000
    assert outstanding_at("2026-12-31") == 0

  @pytest.mark.parametrize("table", ["supplier_invoice_items", "supplier_invoice_payments"])
  async def test_undoes_the_registration_when_a_row_cannot_be_written(self, books: Books, table: str) -> None:
    await refuse_writes(books.session, table)
    with pytest.raises(DatabaseError) as refused:
      await books.register(**PARTLY_PAID)
    assert refused.value.code == "42501"
    assert await books.invoices() == []
    assert books.events == []

  async def test_writes_nothing_when_a_rule_refuses(self, books: Books) -> None:
    await books.set_voucher(status="reversed")
    result = await books.attempt_register()
    assert isinstance(result, BookedSupplierInvoiceRefusal)
    assert result.code == "SI_REGISTER_VOUCHER_NOT_POSTED"
    assert await books.invoices() == []
    assert books.events == []

  @pytest.mark.parametrize(
    ("taken", "overrides", "code"),
    [
      pytest.param({"supplier_invoice_number": "7781"}, {}, "SI_REGISTER_NUMBER_TAKEN", id="a number"),
      pytest.param({"arrival_number": 412}, {"arrival_number": 412}, "SI_REGISTER_ARRIVAL_NUMBER_TAKEN", id="an old ankomstnummer"),
    ],
  )
  async def test_answers_what_was_taken_between_the_plan_and_the_insert_as_taken(
    self, books: Books, monkeypatch: pytest.MonkeyPatch, taken: dict[str, Any], overrides: dict[str, Any], code: str
  ) -> None:
    plan = await books.plan(**overrides)

    async def planned(*_: Any) -> BookedSupplierInvoicePlan:
      return plan

    await books.other(**taken)
    monkeypatch.setattr(register_booked, "plan_booked_supplier_invoice_registration", planned)
    result = await books.attempt_register(**overrides)
    assert isinstance(result, BookedSupplierInvoiceRefusal)
    assert result.code == code
    assert len(await books.invoices()) == 1


def net_by_cell(lines: Sequence[Any]) -> dict[tuple[str, str], Decimal]:
  """Net debit per account and dimensions bag."""
  cells: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
  for line in lines:
    cell = (line["account_number"], json.dumps(line.get("dimensions") or {}, sort_keys=True))
    cells[cell] += Decimal(str(line["debit_amount"] or 0)) - Decimal(str(line["credit_amount"] or 0))
  return dict(cells)


class TestKreditfaktura:
  """A kreditfaktura of a registered invoice books each of its rows on the other side and debits 2440 by their sum under
  the invoice's default_dimensions: the verifikat turned around, a row that nets to a credit and the buyer's own VAT
  included."""

  @pytest.mark.parametrize(
    ("lines", "total"),
    [
      pytest.param(PURCHASE_LINES, 10000, id="a domestic 25 % purchase"),
      pytest.param(MIXED_LINES, 2745.4, id="rows on two kostnadsställen, moms at two rates and an öresavrundning upwards"),
      pytest.param(purchase("6310", 1000, 0), 1000, id="a purchase without moms"),
      pytest.param(TAGGED_LINES, 10000, id="a purchase on a project throughout"),
      pytest.param(ROUNDED_DOWN_LINES, 999, id="an öresavrundning downwards"),
      pytest.param(DISCOUNT_LINES, 1125, id="a discount on an account of its own"),
      pytest.param(EU_SERVICE_LINES, 1000, id="an EU service under omvänd betalningsskyldighet"),
      pytest.param(BYGGTJANST_LINES, 1000, id="a byggtjänst under omvänd betalningsskyldighet"),
      pytest.param(IMPORT_LINES, 1000, id="an import"),
    ],
  )
  async def test_reverses_the_verifikat_cell_by_cell(self, books: Books, monkeypatch: pytest.MonkeyPatch, lines: list[Line], total: float) -> None:
    await books.set_lines(lines)
    result = await books.register(total=total, remaining_amount=total)
    header = await books.header(result.supplier_invoice_id)
    created: list[Any] = []

    async def find_fiscal_period(*_: Any) -> str:
      return "period-1"

    async def create_journal_entry(_session: Any, _company: Any, _user: Any, entry: Any, *_: Any, **__: Any) -> dict[str, Any]:
      created.append(entry)
      return {**entry, "id": "credit-entry"}

    monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
    monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
    credit_note = {
      **build_supplier_credit_note_row(header, user_id=books.user.id, company_id=books.company, arrival_number=502, date="2026-04-10"),
      "id": "credit-note",
    }
    await create_supplier_credit_note_entry(
      books.session,
      books.company,
      books.user.id,
      credit_note,
      await books.items(result.supplier_invoice_id),
      "swedish_business",
      "Leverantören AB",
      # The payable credit_supplier_invoice holds the reversal to.
      header["total_sek"],
    )
    assert net_by_cell(created[0]["lines"]) == {cell: -net for cell, net in net_by_cell(lines).items()}

  async def test_lets_a_payment_clear_2440_in_the_cell_the_verifikat_credited(self, books: Books) -> None:
    await books.set_lines(TAGGED_LINES)
    header = await books.header((await books.register()).supplier_invoice_id)
    lines = build_supplier_invoice_payment_lines(header, {"paymentAccount": "1930", "paymentAmount": 10000})["lines"]
    (skuld,) = [line for line in lines if line["account_number"] == "2440"]
    assert (skuld["debit_amount"], skuld["dimensions"]) == (10000, {"6": "P1"})
