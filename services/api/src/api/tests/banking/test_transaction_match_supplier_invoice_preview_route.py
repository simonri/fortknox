"""Port of src/app/api/transactions/[id]/match-supplier-invoice/preview/__tests__/route.test.ts (23): GET
/transactions/{id}/match-supplier-invoice/preview.

The TS mocked nothing but Supabase: planSupplierBankMatch and the line builders ran for real. Here the transaction,
supplier invoice, items, settings and cash accounts are database rows, the plan and the builders the real ports. A
registered invoice's registration_journal_entry_id is a real posted verifikat. The registration-first planner is a seam, as
in the TS, and Riksbanken answers `riksbank.rate` (none unless a test sets one). A company books by faktureringsmetoden
unless the test says otherwise.
"""

import importlib
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import ledger_carried_sek
from api.bookkeeping.supplier_invoice_entries import build_supplier_invoice_payment_lines
from api.currency import riksbanken
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import insert_cash_account, insert_transaction, replica
from api.tests.banking.match_fakes import insert_supplier_invoice, insert_supplier_items, payment_day_rate
from api.tests.ledger.conftest import anonymous
from api.tests.port_manifest import behind_pin
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["payment_day_rate"]

BAG = {"6": "P1", "1": "KS1"}


@dataclass
class Riksbank:
  rate: Any = None
  calls: list[tuple[Any, ...]] = field(default_factory=list)


@pytest.fixture(autouse=True)
def riksbank(monkeypatch: pytest.MonkeyPatch) -> Riksbank:
  bank = Riksbank()

  async def fetch(*args: Any) -> Any:
    bank.calls.append(args)
    return {"currency": args[0], "rate": bank.rate, "date": args[1]} if bank.rate is not None else None

  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch)
  return bank


async def tx(
  session: AsyncSession,
  company: UUID,
  user: User,
  amount: Any,
  *,
  currency: str = "SEK",
  amount_sek: Any = None,
  cash_account_id: UUID | None = None,
  day: date = date(2026, 2, 1),
) -> UUID:
  async with replica(session):
    tx_id = await insert_transaction(session, company, user.id, amount=Decimal(str(amount)), tx_date=day, currency=currency, cash_account_id=cash_account_id)
    if amount_sek is not None:
      await session.execute(text("UPDATE transactions SET amount_sek = :s WHERE id = :id"), {"s": Decimal(str(amount_sek)), "id": tx_id})
  return tx_id


async def si(session: AsyncSession, company: UUID, user: User, *, registered: bool = True, items: list[dict[str, Any]] | None = None, **columns: Any) -> UUID:
  """A supplier invoice; registered (a registration verifikat on 2440) unless told otherwise."""
  await session.execute(
    text("INSERT INTO company_settings (company_id, accounting_method) VALUES (:c, 'accrual') ON CONFLICT (company_id) DO NOTHING"), {"c": company}
  )
  if registered:
    columns["registration_journal_entry_id"] = await posted_entry(session, company, user)
  invoice_id = await insert_supplier_invoice(session, company, user.id, due_date=date(2099, 1, 1), **columns)
  if items:
    await insert_supplier_items(session, invoice_id, items)
  return invoice_id


def preview(client: httpx.AsyncClient, tx_id: Any, invoice_id: Any) -> Any:
  return client.get(f"/transactions/{tx_id}/match-supplier-invoice/preview", params={"supplier_invoice_id": str(invoice_id)})


def shape(body: dict[str, Any]) -> list[list[Any]]:
  return [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in body["lines"]]


def line(body: dict[str, Any], account: str) -> dict[str, Any]:
  return next(row for row in body["lines"] if row["account_number"] == account)


def to_preview(booked: dict[str, Any]) -> dict[str, Any]:
  out = {
    "account_number": booked["account_number"],
    "debit_amount": float(booked["debit_amount"]),
    "credit_amount": float(booked["credit_amount"]),
    "description": booked.get("line_description") or "",
  }
  if booked.get("dimensions"):
    out["dimensions"] = booked["dimensions"]
  return out


def as_numbers(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{**row, "debit_amount": float(row["debit_amount"]), "credit_amount": float(row["credit_amount"])} for row in lines]


class TestSettlementAccountResolution:
  async def test_previews_a_credit_to_the_transactions_linked_cash_account_ignoring_a_stale_last_supplier_payment_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    ca = await insert_cash_account(session, company, ledger_account="1930")
    t = await tx(session, company, user, -1001, cash_account_id=ca)
    invoice = await si(session, company, user, total=1001)
    await set_settings(session, company, accounting_method="accrual", last_supplier_payment_account="2893")
    body = (await preview(client, t, invoice)).json()
    assert line(body, "1930")["credit_amount"] == 1001
    assert not any(row["account_number"] == "2893" for row in body["lines"])

  async def test_defaults_to_1930_when_the_transaction_has_no_linked_cash_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, -750)
    invoice = await si(session, company, user, total=750)
    await set_settings(session, company, accounting_method="accrual")
    assert line((await preview(client, t, invoice)).json(), "1930")["credit_amount"] == 750

  async def test_kontantmetod_the_cash_preview_includes_the_slp_pair_the_post_will_book_for_a_flagged_741x_line(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, -10000)
    items = [{"description": "Tjänstepension", "line_total": 10000, "vat_rate": 0, "vat_amount": 0, "account_number": "7412", "apply_slp": True}]
    invoice = await si(session, company, user, registered=False, total=10000, items=items)
    await set_settings(session, company, accounting_method="cash")
    body = (await preview(client, t, invoice)).json()
    assert body["entry_type"] == "cash"
    # 10 000 x 0.2426 = 2 426: mirrors generateSlpLines in the engine.
    assert line(body, "7533")["debit_amount"] == 2426
    assert line(body, "2514")["credit_amount"] == 2426
    # The pair nets to zero: the bank credit stays at the invoice total.
    assert line(body, "1930")["credit_amount"] == 10000

  @pytest.mark.parametrize(
    ("bank", "line_total", "vat", "total", "ore"),
    [
      pytest.param(1235, 987.65, 246.91, 1234.56, ["3740", 0.44, 0], id="rounded UP"),
      pytest.param(1234, 987.55, 246.89, 1234.44, ["3740", 0, 0.44], id="rounded DOWN"),
    ],
  )
  async def test_kontantmetod_a_whole_krona_bank_row_previews_the_bank_amount_and_the_3740_residual(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, bank: int, line_total: float, vat: float, total: float, ore: list[Any]
  ) -> None:
    t = await tx(session, company, user, -bank)
    items = [{"description": "Kontorsmaterial", "line_total": line_total, "vat_rate": 0.25, "vat_amount": vat, "account_number": "6110"}]
    invoice = await si(
      session,
      company,
      user,
      registered=False,
      supplier_invoice_number="LF-1",
      total=total,
      ore_rounding=False,
      vat_treatment="standard_25",
      reverse_charge=False,
      items=items,
    )
    await set_settings(session, company, accounting_method="cash")
    res = await preview(client, t, invoice)
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["entry_type"], body["is_fully_paid"], body["ore_rounding"]) == ("cash", True, True)
    # Expense on the item's own account at the ex-VAT amount, VAT on 2641.
    assert shape(body) == [["6110", line_total, 0], ["2641", vat, 0], ["1930", 0, bank], ore]

  async def test_kontantmetod_a_shortfall_of_a_krona_or_more_is_still_refused_as_a_partial(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, -1233)
    items = [{"description": "x", "line_total": 987.55, "vat_rate": 0.25, "vat_amount": 246.89, "account_number": "6110"}]
    invoice = await si(session, company, user, registered=False, total=1234.44, items=items)
    await set_settings(session, company, accounting_method="cash")
    res = await preview(client, t, invoice)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "SI_CASH_PARTIAL_UNSUPPORTED"

  async def test_previews_a_credit_to_the_linked_cash_account_when_it_is_not_the_primary_1930(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    ca = await insert_cash_account(session, company, ledger_account="1940")
    t = await tx(session, company, user, -500, cash_account_id=ca)
    invoice = await si(session, company, user, total=500)
    await set_settings(session, company, accounting_method="accrual")
    assert line((await preview(client, t, invoice)).json(), "1940")["credit_amount"] == 500


class TestBankFeeOnTop:
  async def test_previews_a_eur_card_overpayment_as_a_full_settlement_with_the_fee_on_6570(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # 1 749,70 EUR (19 382,30 kr) drawn for a 1 739,43 EUR invoice booked at 11,055.
    t = await tx(session, company, user, -1749.7, currency="EUR", amount_sek=-19382.3, day=date(2026, 7, 22))
    invoice = await si(session, company, user, currency="EUR", exchange_rate=Decimal("11.055"), total=1739.43)
    await set_settings(session, company, accounting_method="accrual")
    res = await preview(client, t, invoice)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["is_fully_paid"] is True
    assert body["bank_fee_sek"] == 113.77
    assert [(row["account_number"], row["debit_amount"] or row["credit_amount"]) for row in body["lines"]] == [
      ("2440", 19229.4),
      ("1930", 19382.3),
      ("7960", 39.13),
      ("6570", 113.77),
    ]


class TestThePreviewIsTheBooking:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "GET", f"/transactions/{uuid4()}/match-supplier-invoice/preview", params={"supplier_invoice_id": str(uuid4())})
    assert res.status_code == 401

  async def test_returns_400_for_a_supplier_invoice_id_that_is_not_a_uuid(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await preview(client, uuid4(), "nope")).status_code == 400

  async def test_returns_404_when_the_transaction_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await preview(client, uuid4(), uuid4())).status_code == 404

  async def test_previews_a_pure_sek_settlement_with_the_bank_fee_exactly_as_the_post_books_it_every_leg_tagged(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, -1050, day=date(2026, 5, 12))
    invoice = await si(session, company, user, total=1000, supplier_invoice_number="LF-9", arrival_number=9, default_dimensions=BAG)
    res = await preview(client, t, invoice)
    assert res.status_code == 200, res.text
    body = res.json()
    row = {
      "currency": "SEK",
      "exchange_rate": None,
      "total": 1000,
      "remaining_amount": 1000,
      "paid_amount": 0,
      "supplier_invoice_number": "LF-9",
      "arrival_number": 9,
      "default_dimensions": BAG,
    }
    booked = build_supplier_invoice_payment_lines(row, {"paymentAmount": 1000, "paymentAccount": "1930", "bankFeeSek": 50, "sekClearingDebt": 1000})
    assert as_numbers(body["lines"]) == [to_preview(b) for b in booked["lines"]]
    assert [(row["account_number"], row.get("dimensions")) for row in body["lines"]] == [("2440", BAG), ("1930", BAG), ("6570", BAG)]
    assert body["document_dimensions"] == BAG

  async def test_previews_a_foreign_settlement_with_the_post_line_texts_and_the_kursdifferens_tagged(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # 100 EUR booked at 11.00 (1 100 kr on 2440); the bank paid 1 080 kr.
    t = await tx(session, company, user, -1080, day=date(2026, 5, 12))
    invoice = await si(
      session, company, user, currency="EUR", exchange_rate=11, total=100, supplier_invoice_number="LF-10", arrival_number=10, default_dimensions=BAG
    )
    body = (await preview(client, t, invoice)).json()
    row = {
      "currency": "EUR",
      "exchange_rate": 11,
      "total": 100,
      "remaining_amount": 100,
      "paid_amount": 0,
      "supplier_invoice_number": "LF-10",
      "arrival_number": 10,
      "default_dimensions": BAG,
    }
    booked = build_supplier_invoice_payment_lines(row, {"paymentAmount": 1100, "exchangeRateDifference": 20, "paymentAccount": "1930", "bankFeeSek": 0})
    assert as_numbers(body["lines"]) == [to_preview(b) for b in booked["lines"]]
    assert [[r["account_number"], r["debit_amount"], r["credit_amount"], r.get("dimensions")] for r in body["lines"]] == [
      ["2440", 1100, 0, BAG],
      ["1930", 0, 1080, BAG],
      ["3960", 0, 20, BAG],
    ]

  async def test_tags_the_kontantmetod_cash_preview_from_the_cash_builder_fee_included(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, -1025, day=date(2026, 5, 12))
    items = [{"description": "x", "line_total": 800, "vat_rate": 0.25, "vat_amount": 200, "account_number": "6110"}]
    invoice = await si(session, company, user, registered=False, subtotal=800, vat_amount=200, total=1000, default_dimensions=BAG, items=items)
    await set_settings(session, company, accounting_method="cash")
    res = await preview(client, t, invoice)
    assert res.status_code == 200, res.text
    body = res.json()
    assert [r["account_number"] for r in body["lines"]] == ["6110", "2641", "1930", "6570"]
    for r in body["lines"]:
      assert r["dimensions"] == BAG
    assert body["document_dimensions"] == BAG

  @pytest.mark.parametrize(
    ("momskod", "basis_pair"),
    [
      pytest.param(None, [["4535", 1000, 0], ["4598", 0, 1000]], id="6540 without a momskod"),
      # The account reports its own ruta 21 basis, so no basis pair is booked beside it.
      pytest.param("reverse_charge_eu_services", [], id="6540 with the company's momskod"),
    ],
  )
  async def test_kontantmetod_a_reverse_charge_invoice_previews_with_the_companys_momskoder(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, momskod: str | None, basis_pair: list[list[Any]]
  ) -> None:
    async with replica(session):
      await session.execute(
        text("""
          INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, default_vat_treatment)
          VALUES (:u, :c, '6540', 'IT-tjänster', 6, 'expense', 'debit', :m)
          ON CONFLICT (company_id, account_number) DO UPDATE SET default_vat_treatment = EXCLUDED.default_vat_treatment
        """),
        {"u": user.id, "c": company, "m": momskod},
      )
    t = await tx(session, company, user, -1000, day=date(2026, 5, 12))
    items = [{"description": "SaaS", "line_total": 1000, "vat_rate": 0, "vat_amount": 0, "account_number": "6540"}]
    invoice = await si(
      session, company, user, registered=False, supplier_type="eu_business", reverse_charge=True, subtotal=1000, vat_amount=0, total=1000, items=items
    )
    await set_settings(session, company, accounting_method="cash")
    res = await preview(client, t, invoice)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["entry_type"] == "cash"
    assert shape(body) == [["6540", 1000, 0], ["2645", 250, 0], ["2614", 0, 250], *basis_pair, ["1930", 0, 1000]]

  async def test_leaves_an_untagged_invoice_untagged_no_bag_on_the_lines_none_for_added_rows(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, -1000, day=date(2026, 5, 12))
    invoice = await si(session, company, user, total=1000, supplier_invoice_number="LF-11")
    body = (await preview(client, t, invoice)).json()
    assert len(body["lines"]) == 2
    for r in body["lines"]:
      assert "dimensions" not in r
    assert "document_dimensions" not in body


class TestRefusesWhatThePostRefuses:
  async def test_refuses_an_overshoot_past_the_fee_cap_with_the_post_code(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, -50000, day=date(2026, 5, 12))
    invoice = await si(session, company, user, total=5000)
    res = await preview(client, t, invoice)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_SI_AMOUNT_EXCEEDS_REMAINING"

  async def test_previews_an_excess_of_exactly_one_krona_as_a_6570_fee_1930_equal_to_the_bank_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, -1001, day=date(2026, 5, 12))
    invoice = await si(session, company, user, total=1000)
    res = await preview(client, t, invoice)
    assert res.status_code == 200, res.text
    body = res.json()
    assert shape(body) == [["2440", 1000, 0], ["1930", 0, 1001], ["6570", 1, 0]]
    assert (body["is_fully_paid"], body["ore_rounding"], body["bank_fee_sek"]) == (True, False, 1)

  async def test_refuses_a_rate_less_foreign_kontantmetoden_invoice_with_the_post_code(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, -1100, day=date(2026, 5, 12))
    invoice = await si(session, company, user, registered=False, currency="EUR", total=100)
    await set_settings(session, company, accounting_method="cash")
    res = await preview(client, t, invoice)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "SI_FX_RATE_MISSING"

  async def test_refuses_a_partial_kontantmetoden_payment_across_rates_with_the_post_code(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, -50, currency="EUR", amount_sek=-560, day=date(2026, 5, 12))
    invoice = await si(session, company, user, registered=False, currency="EUR", exchange_rate=11, total=100)
    await set_settings(session, company, accounting_method="cash")
    res = await preview(client, t, invoice)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_SI_CASH_FX_UNSUPPORTED"


class TestReadsWhatThePostReads:
  """Beyond the TS suite: the inputs the route itself fetches."""

  async def test_reads_a_part_payment_at_the_payment_day_rate_off_the_shared_rate_cache(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, riksbank: Riksbank
  ) -> None:
    riksbank.rate = Decimal("11.4")
    t = await tx(session, company, user, -570, day=date(2026, 5, 12))
    invoice = await si(session, company, user, currency="EUR", exchange_rate=11, total=100)
    body = (await preview(client, t, invoice)).json()
    assert riksbank.calls == [("EUR", "2026-05-12", None)]
    assert body["is_fully_paid"] is False
    assert (line(body, "2440")["debit_amount"], line(body, "1930")["credit_amount"], line(body, "7960")["debit_amount"]) == (550, 570, 20)

  async def test_an_unreadable_accounting_method_refuses_rather_than_show_a_shape_it_may_not_book(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, -1000)
    invoice = await si(session, company, user)
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    res = await preview(client, t, invoice)
    assert (res.status_code, res.json()["error"]["code"]) == (409, "SETTINGS_ACCOUNTING_METHOD_MISSING")

  @behind_pin(
    "files",
    "src/lib/bookkeeping/supplier-invoice-entries.ts",
    "the cash builder takes the momskoder (chartVatTreatments); bookkeeping.delta.22 passes them here and in the POST",
  )
  async def test_kontantmetod_a_reverse_charge_cost_account_with_a_momskod_carries_its_own_basis_no_second_pair(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await session.execute(
      text("""INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance,
                                             default_vat_treatment, default_vat_rate)
              VALUES (:u, :c, '5420', 'Programvaror', 5, 'expense', 'debit', 'reverse_charge_eu_services', 0.25)"""),
      {"u": user.id, "c": company},
    )
    t = await tx(session, company, user, -1000)
    items = [{"description": "SaaS", "line_total": 1000, "vat_rate": 0, "vat_amount": 0, "account_number": "5420", "reverse_charge_rate": 0.25}]
    invoice = await si(session, company, user, registered=False, total=1000, reverse_charge=True, supplier_type="eu_business", items=items)
    await set_settings(session, company, accounting_method="cash")
    body = (await preview(client, t, invoice)).json()
    assert line(body, "5420")["debit_amount"] == 1000
    assert not [row for row in body["lines"] if row["account_number"].startswith("45")]


REGISTRATION_ENTRY = {
  "entry_date": "2026-01-20",
  "description": "Leverantörsfaktura",
  "lines": [
    {"account_number": "6110", "debit_amount": 600, "credit_amount": 0, "line_description": None},
    {"account_number": "2641", "debit_amount": 150, "credit_amount": 0, "line_description": None},
    {"account_number": "2440", "debit_amount": 0, "credit_amount": 750, "line_description": None},
  ],
  "total_debit": 750,
  "total_credit": 750,
  "balanced": True,
  "note": "",
}


def plan_answers(monkeypatch: pytest.MonkeyPatch, plan: dict[str, Any]) -> list[tuple[Any, Any]]:
  """planRegistrationBeforeSettlement (lib/supplier-invoices/registration-first.ts, purchasing.api.10) answering `plan`."""
  calls: list[tuple[Any, Any]] = []

  async def plan_registration(_ctx: Any, invoice: dict[str, Any], *, settlement_date: Any) -> Any:
    calls.append((str(invoice["id"]), settlement_date))
    return plan

  module = importlib.import_module("api.supplier_invoices.registration_first")
  monkeypatch.setattr(module, "plan_registration_before_settlement", plan_registration)
  return calls


class TestADeferredInvoicePaidBeforeBokfor:
  async def unbooked(self, session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID]:
    t = await tx(session, company, user, -750)
    invoice = await si(session, company, user, registered=False, total=750)
    await set_settings(session, company, accounting_method="accrual", defer_invoice_booking=True)
    return t, invoice

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "GET", f"/transactions/{uuid4()}/match-supplier-invoice/preview", params={"supplier_invoice_id": str(uuid4())})
    assert res.status_code == 401

  async def test_shows_the_registration_bokfor_books_first_above_the_2440_clearing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    t, invoice = await self.unbooked(session, company, user)
    plan = {
      "ok": True,
      "required": True,
      "supplierInvoiceId": str(invoice),
      "entry": REGISTRATION_ENTRY,
      "payableSek": 750,
      "createsAccrualSchedules": False,
    }
    calls = plan_answers(monkeypatch, plan)
    res = await preview(client, t, invoice)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["books_registration_first"] is True
    assert body["registration_entry"] == REGISTRATION_ENTRY
    assert line(body, "2440")["debit_amount"] == 750
    assert calls == [(str(invoice), "2026-02-01")]

  async def test_clears_what_the_registration_will_leave_on_2440_off_its_dry_run_as_the_post_does(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # 141.36 + 35.34 EUR at 11.123: the registration credits 1965.44, the rate says 1965.43.
    t = await tx(session, company, user, -176.7, currency="EUR", amount_sek=-1979.04)
    invoice = await si(session, company, user, registered=False, currency="EUR", exchange_rate=Decimal("11.123"), total=176.7)
    await set_settings(session, company, accounting_method="accrual", defer_invoice_booking=True)
    plan = {
      "ok": True,
      "required": True,
      "supplierInvoiceId": str(invoice),
      "entry": REGISTRATION_ENTRY,
      "payableSek": 1965.44,
      "createsAccrualSchedules": False,
    }
    plan_answers(monkeypatch, plan)

    async def no_ledger_read(*_args: Any) -> Any:
      raise AssertionError("the dry run says what 2440 will carry")

    monkeypatch.setattr(ledger_carried_sek, "carried_sek_of", no_ledger_read)
    res = await preview(client, t, invoice)
    assert res.status_code == 200, res.text
    assert line(res.json(), "2440")["debit_amount"] == 1965.44

  async def test_answers_the_bokfor_refusal_the_post_would_give(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    t, invoice = await self.unbooked(session, company, user)
    details = {"invoice_date": "2025-12-20", "registration_first": True, "supplier_invoice_id": str(invoice)}
    plan_answers(monkeypatch, {"ok": False, "code": "PERIOD_LOCKED", "details": details})
    res = await preview(client, t, invoice)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "PERIOD_LOCKED"

  async def test_an_invoice_that_needs_nothing_booked_first_previews_one_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    t, invoice = await self.unbooked(session, company, user)
    plan_answers(monkeypatch, {"ok": True, "required": False})
    body = (await preview(client, t, invoice)).json()
    assert (body["books_registration_first"], body["registration_entry"]) == (False, None)
