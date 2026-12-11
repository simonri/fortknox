"""Port of tests/pg/kontantmetod-cutoff-new-year-payment.pg.test.ts: kontantmetoden (bokslutsmetoden), an invoice unpaid
at year end must reach the momsdeklaration exactly ONCE (#3440).

Skatteverket: "I den deklaration som avser sista redovisningsperioden för beskattningsåret ska du även redovisa momsen på
obetalda fakturor. Betalningen styr alltså momsredovisningen förutom vid årsbokslutet. Tänk på att inte redovisa de
obetalda fakturorna dubbelt i nästa period."

The scenarios run the real ledger shapes through the VAT RPCs (get_vat_declaration_totals, get_vat_ruta_source_lines):

- year 1 (2026), final VAT period Q4 2026: customer invoice F, 1 000 + 250 moms, and supplier invoice L, 400 + 100
  moms, both unpaid on 2026-12-31;
- the year-end cut-off is årsomföring: one year_end verifikat per invoice built by build_kontantmetod_carry_lines (C:
  1510 / 3001 / 2611, C_s: 6110 + 2641 / 2440, ordinary moms accounts), dated 2026-12-31 and linked to its invoice
  through record_kontantmetod_cutoff_link (20261018131100). There is no vändning;
- because the invoice is linked, the year-2 payment is a clearing like any faktureringsmetod payment: Dr 1930 / Cr 1510
  (source invoice_paid) and build_supplier_invoice_payment_lines' Dr 2440 / Cr 1930. No revenue, cost or moms is booked
  again.

Before the fix the cut-off posted aggregate verifikat with a day-one vändning the VAT RPCs excluded, and the year-2
payment booked revenue and moms again, so ruta 05, 10 and 48 were declared in both years. That shape stays on
self-hosted installations that posted it; the last class pins that its posted figures are unchanged by the fix.

- run: 'reads every owed status of the supplier_invoices CHECK, leaving out only reversed', against the owner value
  KONTANTMETOD_CARRY_SUPPLIER_STATUSES (bookkeeping, pinned by parity).
- needs_stub, the other 17: every one reads the rutor through vat's get_vat_declaration_totals (and the drill-down
  through get_vat_ruta_source_lines), reports' rutor_from_totals and build_filed_amounts, and the carries through
  bookkeeping's build_kontantmetod_carry_lines, kontantmetod_carry_description and the carry link
  record_kontantmetod_cutoff_link; the cash correction through build_paid_before_posting_correction_lines, the
  reverse-charge carry through chart_vat_treatments_of, and the b0b481b9d build_supplier_invoice_cash_lines through
  vat's treatment_deducts_input_vat. The ported builders (build_invoice_cash_lines,
  build_credit_note_lines, build_supplier_invoice_cash_lines, build_supplier_invoice_payment_lines, build_cutoff_lines)
  are called as they are. The nightly update_overdue_supplier_invoices() is the supplier_invoices.update_overdue job's
  Python port. correctEntry's writes run in a savepoint of the test's session instead of a committed transaction.
"""

import calendar
import re
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.invoice_lines import build_credit_note_lines, build_invoice_cash_lines
from api.bookkeeping.kontantmetod_cutoff import (
  KONTANTMETOD_CARRY_SUPPLIER_STATUSES,
  KONTANTMETOD_CUTOFF_DESCRIPTIONS,
  CutoffPayable,
  CutoffReceivable,
  build_cutoff_lines,
  build_kontantmetod_carry_lines,
  build_paid_before_posting_correction_lines,
  kontantmetod_carry_description,
  reverse_lines,
)
from api.bookkeeping.supplier_invoice_entries import build_supplier_invoice_cash_lines, build_supplier_invoice_payment_lines
from api.bookkeeping.vat_entries import chart_vat_treatments_of
from api.money import js_round2
from api.reports.service import VAT_ACCOUNTS, VAT_INPUT_ACCOUNTS, VAT_OUTPUT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS, build_filed_amounts, rutor_from_totals
from api.supplier_invoices.jobs import update_overdue_supplier_invoices
from api.tests.fixtures.kontantmetod_carry import (
  PERIOD_END,
  CashCompany,
  insert_customer_invoice,
  insert_supplier_invoice,
  mark_reversed,
  next_seq,
  post_storno,
  record_link,
  seed_cash_company,
)
from api.tests.fixtures.pg import Line, insert_company, insert_fiscal_period, insert_lines, insert_posted_journal_entry, insert_user, post, scalar
from api.vat import service as vat_service
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

needs_vat = pytest.mark.needs_stub("api.vat.service.get_vat_declaration_totals, with the other stubs the module docstring lists")

# Exactly what fetchVatAccountTotals passes for a company without its own ruta 05 accounts.
P_ACCOUNTS = [*VAT_ACCOUNTS, *VAT_SETTLEMENT_NET_ACCOUNTS]
P_RUTA_ACCOUNTS = VAT_ACCOUNTS
P_NET_ACCOUNTS = VAT_SETTLEMENT_NET_ACCOUNTS

type Period = tuple[date, date]
type Box = Literal["ruta05", "ruta10", "ruta21", "ruta30", "ruta48"]
type Totals = dict[str, dict[str, Decimal]]

YEAR1_FINAL_PERIOD: Period = (date(2026, 10, 1), date(2026, 12, 31))


def last_day(year: int, month: int) -> date:
  return date(year, month, calendar.monthrange(year, month)[1])


def monthly(year: int) -> list[Period]:
  return [(date(year, month, 1), last_day(year, month)) for month in range(1, 13)]


def quarterly(year: int) -> list[Period]:
  return [(date(year, month, 1), last_day(year, month + 2)) for month in (1, 4, 7, 10)]


def annual(year: int) -> list[Period]:
  return [(date(year, 1, 1), date(year, 12, 31))]


YEAR2_QUARTERS = quarterly(2027)

CUSTOMER_NET = Decimal(1000)
CUSTOMER_VAT = Decimal(250)
CUSTOMER_TOTAL = CUSTOMER_NET + CUSTOMER_VAT
SUPPLIER_NET = Decimal(400)
SUPPLIER_VAT = Decimal(100)
SUPPLIER_TOTAL = SUPPLIER_NET + SUPPLIER_VAT

ENTITY = "aktiebolag"

IDS = ARRAY(PG_UUID(as_uuid=True))


def dec(value: Any) -> Decimal:
  """A builder's or the RPC's number (int, float or numeric string) as the Decimal it prints as."""
  return Decimal(str(value)) if value is not None else Decimal(0)


# ---------------------------------------------------------------------------
# Ledger writes
# ---------------------------------------------------------------------------


def to_fixture_lines(lines: list[dict[str, Any]]) -> tuple[Line, ...]:
  return tuple(
    Line(
      line["account_number"], debit_amount=dec(line["debit_amount"]), credit_amount=dec(line["credit_amount"]), line_description=line.get("line_description")
    )
    for line in lines
  )


def sig(lines: list[dict[str, Any]]) -> list[tuple[str, Decimal, Decimal]]:
  return sorted((line["account_number"], dec(line["debit_amount"]), dec(line["credit_amount"])) for line in lines)


def net_on(lines: list[dict[str, Any]], account: str) -> Decimal:
  total = Decimal(0)
  for line in lines:
    if line["account_number"] == account:
      total = js_round2(total + dec(line["debit_amount"]) - dec(line["credit_amount"]))
  return total


def line(account: str, debit: Decimal | int, credit: Decimal | int) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


async def post_entry(
  session: AsyncSession,
  company: CashCompany,
  *,
  fiscal_period_id: UUID,
  entry_date: date,
  description: str,
  source_type: str,
  source_id: UUID | None = None,
  lines: list[dict[str, Any]],
) -> UUID:
  return await insert_posted_journal_entry(
    session,
    company.seeded,
    fiscal_period_id=fiscal_period_id,
    voucher_number=next_seq() % 1_000_000_000,
    entry_date=entry_date,
    description=description,
    source_type=source_type,
    source_id=source_id,
    lines=to_fixture_lines(lines),
  )


async def insert_payment_row(
  session: AsyncSession,
  company: CashCompany,
  side: Literal["customer", "supplier"],
  invoice_id: UUID,
  payment_date: date,
  amount: Decimal,
  journal_entry_id: UUID,
) -> UUID:
  sql = (
    """INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
       VALUES (:u, :c, :invoice, :d, :amount, 'SEK', :je) RETURNING id"""
    if side == "customer"
    else """INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id)
       VALUES (:u, :c, :invoice, :d, :amount, 'SEK', :je) RETURNING id"""
  )
  return await scalar(session, sql, u=company.user_id, c=company.company_id, invoice=invoice_id, d=payment_date, amount=amount, je=journal_entry_id)


async def correct_like(
  session: AsyncSession, company: CashCompany, entry_id: UUID, corrected_lines: list[dict[str, Any]], on: date, fiscal_period_id: UUID
) -> tuple[UUID, UUID]:
  """correctEntry's writes on E, in its order: the storno of E (source_type storno, reverses_id), the rättelse K
  (source_type correction, correction_of_id), then the CAS that marks E reversed. All on `on`."""
  storno_id = await post_storno(session, company, entry_id, on=on, fiscal_period_id=fiscal_period_id)
  correction_id = uuid4()
  async with session.begin_nested():
    await session.execute(
      text("""
        INSERT INTO journal_entries
          (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series,
           entry_date, description, source_type, source_id, correction_of_id, status)
        SELECT :id, e.user_id, e.company_id, :fp, :n, 'A', :d,
               'Rättelse: betald efter bokslut, årsomföring kontantmetoden',
               'correction', e.source_id, e.id, 'draft'
        FROM journal_entries e WHERE e.id = :e
      """),
      {"id": correction_id, "fp": fiscal_period_id, "n": next_seq() % 1_000_000_000, "d": on, "e": entry_id},
    )
    await insert_lines(session, correction_id, to_fixture_lines(corrected_lines))
    await post(session, correction_id)
  await mark_reversed(session, entry_id, storno_id)
  return storno_id, correction_id


# ---------------------------------------------------------------------------
# Builder sources (the invoice rows as the carry builder reads them)
# ---------------------------------------------------------------------------


def customer_item(invoice_id: UUID | str, **over: Any) -> dict[str, Any]:
  return {
    "id": str(uuid4()),
    "invoice_id": str(invoice_id),
    "sort_order": 0,
    "description": "Konsulttjänst",
    "quantity": 1,
    "unit": "st",
    "unit_price": CUSTOMER_NET,
    "line_total": CUSTOMER_NET,
    "vat_rate": 25,
    "vat_amount": CUSTOMER_VAT,
    **over,
  }


def customer_source(invoice_id: UUID | str, **over: Any) -> dict[str, Any]:
  return {
    "id": str(invoice_id),
    "invoice_number": "F-1001",
    "invoice_date": "2026-11-15",
    "status": "sent",
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "delivery_country": None,
    "subtotal": CUSTOMER_NET,
    "subtotal_sek": CUSTOMER_NET,
    "vat_amount": CUSTOMER_VAT,
    "vat_amount_sek": CUSTOMER_VAT,
    "total": CUSTOMER_TOTAL,
    "total_sek": CUSTOMER_TOTAL,
    "items": [customer_item(invoice_id)],
    "default_dimensions": None,
    **over,
  }


def supplier_source(supplier_invoice_id: UUID | str, over: dict[str, Any] | None = None, items: list[dict[str, Any]] | None = None) -> dict[str, Any]:
  invoice = {
    "id": str(supplier_invoice_id),
    "supplier_invoice_number": "LF-2001",
    "arrival_number": 2001,
    "invoice_date": "2026-11-20",
    "currency": "SEK",
    "exchange_rate": None,
    "subtotal": SUPPLIER_NET,
    "subtotal_sek": SUPPLIER_NET,
    "vat_amount": SUPPLIER_VAT,
    "vat_amount_sek": SUPPLIER_VAT,
    "total": SUPPLIER_TOTAL,
    "total_sek": SUPPLIER_TOTAL,
    "vat_treatment": "standard_25",
    "reverse_charge": False,
    "ore_rounding": None,
    "paid_amount": 0,
    "remaining_amount": SUPPLIER_TOTAL,
    "is_credit_note": False,
    "default_dimensions": None,
    **(over or {}),
  }
  rows = items if items is not None else [{}]
  return {
    "invoice": invoice,
    "items": [
      {
        "id": str(uuid4()),
        "supplier_invoice_id": str(supplier_invoice_id),
        "sort_order": index,
        "description": "Kontorsmaterial",
        "quantity": 1,
        "unit": "st",
        "unit_price": SUPPLIER_NET,
        "line_total": SUPPLIER_NET,
        "account_number": "6110",
        "vat_code": None,
        "vat_rate": Decimal("0.25"),
        "vat_amount": SUPPLIER_VAT,
        "reverse_charge_rate": None,
        **row,
      }
      for index, row in enumerate(rows)
    ],
  }


# ---------------------------------------------------------------------------
# The cut-off and the year-2 doors, as the app books them
# ---------------------------------------------------------------------------


async def carry_customer(
  session: AsyncSession,
  company: CashCompany,
  invoice_id: UUID,
  source: dict[str, Any],
  *,
  outstanding: Decimal | None = None,
  customer_share: Decimal | None = None,
) -> tuple[UUID, list[dict[str, Any]]]:
  """One carry verifikat C for a customer invoice, posted and linked."""
  open_amount = outstanding if outstanding is not None else dec(source["total"])
  reference = source.get("invoice_number") or "F"
  built = build_kontantmetod_carry_lines(
    {
      "side": "customer",
      "invoice": source,
      "reference": reference,
      "creditNote": False,
      "outstandingOwn": open_amount,
      "customerShareOwn": customer_share if customer_share is not None else open_amount,
    },
    ENTITY,
  )
  assert built["mode"] == "full"
  carry_id = await post_entry(
    session,
    company,
    fiscal_period_id=company.fiscal_period_id,
    entry_date=PERIOD_END,
    description=kontantmetod_carry_description("customer", reference, False),
    source_type="year_end",
    source_id=company.fiscal_period_id,
    lines=built["lines"],
  )
  link = await record_link(session, company, journal_entry_id=carry_id, invoice_id=invoice_id)
  assert (link.get("ok"), link.get("kind")) == (True, "receivable_invoice")
  return carry_id, built["lines"]


async def carry_supplier(
  session: AsyncSession, company: CashCompany, supplier_invoice_id: UUID, source: dict[str, Any], supplier_type: str = "swedish_business"
) -> tuple[UUID, list[dict[str, Any]]]:
  """One carry verifikat C_s for a supplier invoice, posted and linked."""
  invoice = source["invoice"]
  reference = invoice.get("supplier_invoice_number") or "LF"
  # The company's momskoder, as the cut-off reads them (fetchChartVatTreatments) for a reverse-charge invoice.
  chart = None
  if invoice["reverse_charge"]:
    rows = (
      (
        await session.execute(
          text("""
            SELECT account_number, default_vat_treatment, default_vat_rate
              FROM chart_of_accounts
             WHERE company_id = :c AND account_class IN (4, 5, 6) AND default_vat_treatment IS NOT NULL
          """),
          {"c": company.company_id},
        )
      )
      .mappings()
      .all()
    )
    chart = chart_vat_treatments_of([dict(row) for row in rows])
  built = build_kontantmetod_carry_lines(
    {
      "side": "supplier",
      "invoice": invoice,
      "items": source["items"],
      "supplierType": supplier_type,
      "chart": chart,
      "reference": reference,
      "creditNote": False,
      "outstandingOwn": dec(invoice["total"]),
      "totalOwn": dec(invoice["total"]),
    },
    ENTITY,
  )
  assert built["mode"] == "full"
  carry_id = await post_entry(
    session,
    company,
    fiscal_period_id=company.fiscal_period_id,
    entry_date=PERIOD_END,
    description=kontantmetod_carry_description("supplier", reference, False),
    source_type="year_end",
    source_id=company.fiscal_period_id,
    lines=built["lines"],
  )
  link = await record_link(session, company, journal_entry_id=carry_id, supplier_invoice_id=supplier_invoice_id)
  assert (link.get("ok"), link.get("kind")) == (True, "payable_invoice")
  return carry_id, built["lines"]


async def pay_customer(session: AsyncSession, company: CashCompany, invoice_id: UUID, *, on: date, amount: Decimal, fiscal_period_id: UUID) -> UUID:
  """The year-2 customer payment on a linked invoice: a clearing of 1510."""
  entry_id = await post_entry(
    session,
    company,
    fiscal_period_id=fiscal_period_id,
    entry_date=on,
    description="Inbetalning kundfaktura F-1001",
    source_type="invoice_paid",
    source_id=invoice_id,
    lines=[line("1930", amount, 0), line("1510", 0, amount)],
  )
  await insert_payment_row(session, company, "customer", invoice_id, on, amount, entry_id)
  return entry_id


async def pay_supplier(session: AsyncSession, company: CashCompany, supplier_invoice_id: UUID, *, on: date, amount: Decimal, fiscal_period_id: UUID) -> UUID:
  """The year-2 supplier payment on a linked invoice: build_supplier_invoice_payment_lines."""
  payment = build_supplier_invoice_payment_lines(
    {"supplier_invoice_number": "LF-2001", "arrival_number": 2001},
    {"paymentAccount": "1930", "paymentAmount": amount, "supplierName": "Leverantör AB"},
  )
  assert sig(payment["lines"]) == [("1930", 0, amount), ("2440", amount, 0)]
  entry_id = await post_entry(
    session,
    company,
    fiscal_period_id=fiscal_period_id,
    entry_date=on,
    description=payment["description"],
    source_type="supplier_invoice_paid",
    source_id=supplier_invoice_id,
    lines=payment["lines"],
  )
  await insert_payment_row(session, company, "supplier", supplier_invoice_id, on, amount, entry_id)
  return entry_id


async def seed_carried_scenario(
  session: AsyncSession, *, customer_paid: date = date(2027, 2, 15), supplier_paid: date = date(2027, 2, 20)
) -> tuple[CashCompany, UUID, UUID]:
  """F and L carried at 2026-12-31, each paid in full in year 2 through the ordinary clearing door on the given dates."""
  company = await seed_cash_company(session)
  invoice_id = await insert_customer_invoice(session, company)
  supplier_invoice_id = await insert_supplier_invoice(session, company)

  _, c_lines = await carry_customer(session, company, invoice_id, customer_source(invoice_id))
  # Pin the shape: 1510 D 1250 / 3001 K 1000 / 2611 K 250 on the ORDINARY output moms account, no 2618, no 29xx.
  assert sig(c_lines) == [("1510", 1250, 0), ("2611", 0, 250), ("3001", 0, 1000)]
  _, cs_lines = await carry_supplier(session, company, supplier_invoice_id, supplier_source(supplier_invoice_id))
  assert sig(cs_lines) == [("2440", 0, 500), ("2641", 100, 0), ("6110", 400, 0)]

  await pay_customer(session, company, invoice_id, on=customer_paid, amount=CUSTOMER_TOTAL, fiscal_period_id=company.next_period_id)
  await pay_supplier(session, company, supplier_invoice_id, on=supplier_paid, amount=SUPPLIER_TOTAL, fiscal_period_id=company.next_period_id)
  return company, invoice_id, supplier_invoice_id


# ---------------------------------------------------------------------------
# Reading the declaration and the ledger
# ---------------------------------------------------------------------------


async def declaration_totals(session: AsyncSession, company_id: UUID, period: Period) -> Totals:
  payload = await vat_service.get_vat_declaration_totals(session, company_id, period[0], period[1], P_ACCOUNTS, P_RUTA_ACCOUNTS, P_NET_ACCOUNTS)
  return {row["account_number"]: {"debit": dec(row["debit"]), "credit": dec(row["credit"])} for row in payload["totals"]}


async def rutor(session: AsyncSession, company_id: UUID, period: Period) -> dict[str, Decimal]:
  return {box: dec(value) for box, value in rutor_from_totals(await declaration_totals(session, company_id, period)).items()}


async def sum_over(session: AsyncSession, company_id: UUID, periods: list[Period], box: Box) -> Decimal:
  total = Decimal(0)
  for period in periods:
    total = js_round2(total + (await rutor(session, company_id, period))[box])
  return total


async def drill_down_net(session: AsyncSession, company_id: UUID, period: Period, accounts: list[str]) -> Decimal:
  """Signed (credit - debit) sum of the drill-down lines on `accounts`."""
  rows = await vat_service.get_vat_ruta_source_lines(
    session, company_id, period[0], period[1], accounts, P_RUTA_ACCOUNTS, P_NET_ACCOUNTS, None, None, None, None, 501
  )
  return js_round2(sum((dec(row["credit_amount"]) - dec(row["debit_amount"]) for row in rows), Decimal(0)))


async def ledger_balance(session: AsyncSession, company_id: UUID, account: str, end: date) -> Decimal:
  """Signed debit - credit over every booked verifikat up to `end`. A reversed verifikat stays in the ledger next to its
  storno, so both count."""
  balance = await scalar(
    session,
    """
    SELECT sum(l.debit_amount - l.credit_amount)
      FROM journal_entry_lines l
      JOIN journal_entries e ON e.id = l.journal_entry_id
     WHERE e.company_id = :c AND e.status IN ('posted', 'reversed')
       AND e.entry_date <= :end AND l.account_number = :account
    """,
    c=company_id,
    end=end,
    account=account,
  )
  return js_round2(dec(balance))


async def post_settlement(session: AsyncSession, company: CashCompany, fiscal_period_id: UUID, period: Period) -> None:
  """The momsredovisning verifikat buildVatSettlementProposal() proposes for a period, mirrored line for line: every 26xx
  account the declaration reads is cleared by its RPC total, the filed net goes to 2650 / 1650. Amounts here are whole
  kronor, so no 3740 line arises."""
  totals = await declaration_totals(session, company.company_id, period)
  lines: list[dict[str, Any]] = []
  for account in sorted({*VAT_OUTPUT_ACCOUNTS, *VAT_INPUT_ACCOUNTS}):
    t = totals.get(account)
    if t is None:
      continue
    balance = js_round2(t["credit"] - t["debit"])
    if balance > 0:
      lines.append(line(account, balance, 0))
    elif balance < 0:
      lines.append(line(account, 0, -balance))
  if not lines:
    return
  net = dec(build_filed_amounts(rutor_from_totals(totals))["net"])
  if net > 0:
    lines.append(line("2650", 0, net))
  elif net < 0:
    lines.append(line("1650", -net, 0))
  await post_entry(
    session,
    company,
    fiscal_period_id=fiscal_period_id,
    entry_date=period[1],
    description=f"Momsredovisning {period[0].isoformat()}..{period[1].isoformat()}",
    source_type="vat_settlement",
    lines=lines,
  )


# ---------------------------------------------------------------------------
# Årsomföring: declared once
# ---------------------------------------------------------------------------


@needs_vat
class TestDeclaredExactlyOnce:
  """kontantmetoden cut-off (årsomföring): an unpaid invoice is declared exactly once"""

  async def test_year_1_final_period_declares_the_unpaid_invoices_ruta_05_10_48(self, session: AsyncSession) -> None:
    company, _, _ = await seed_carried_scenario(session)
    q4 = await rutor(session, company.company_id, YEAR1_FINAL_PERIOD)
    assert q4["ruta10"] == CUSTOMER_VAT
    assert q4["ruta05"] == CUSTOMER_NET
    assert q4["ruta48"] == SUPPLIER_VAT

  async def test_ruta_10_over_every_year_2_period_is_0_for_the_invoice_already_declared_at_year_end(self, session: AsyncSession) -> None:
    company, _, _ = await seed_carried_scenario(session)
    assert await sum_over(session, company.company_id, YEAR2_QUARTERS, "ruta10") == 0

  async def test_ruta_05_over_every_year_2_period_is_0_for_the_sale_already_declared_at_year_end(self, session: AsyncSession) -> None:
    company, _, _ = await seed_carried_scenario(session)
    assert await sum_over(session, company.company_id, YEAR2_QUARTERS, "ruta05") == 0

  async def test_ruta_48_over_every_year_2_period_is_0_for_the_purchase_already_deducted_at_year_end(self, session: AsyncSession) -> None:
    company, _, _ = await seed_carried_scenario(session)
    assert await sum_over(session, company.company_id, YEAR2_QUARTERS, "ruta48") == 0

  async def test_across_both_years_each_moms_amount_is_declared_exactly_once(self, session: AsyncSession) -> None:
    company, _, _ = await seed_carried_scenario(session)
    q4 = await rutor(session, company.company_id, YEAR1_FINAL_PERIOD)
    assert q4["ruta10"] + await sum_over(session, company.company_id, YEAR2_QUARTERS, "ruta10") == CUSTOMER_VAT
    assert q4["ruta48"] + await sum_over(session, company.company_id, YEAR2_QUARTERS, "ruta48") == SUPPLIER_VAT

  async def test_the_ruta_10_drill_down_over_year_2_nets_to_0_as_well(self, session: AsyncSession) -> None:
    company, _, _ = await seed_carried_scenario(session)
    net = Decimal(0)
    for period in YEAR2_QUARTERS:
      net += await drill_down_net(session, company.company_id, period, ["2611", "2618"])
    assert net == 0
    # And it substantiates the year-end figure in the period that declares it.
    assert await drill_down_net(session, company.company_id, YEAR1_FINAL_PERIOD, ["2611", "2618"]) == CUSTOMER_VAT

  async def test_after_each_period_is_swept_to_2650_2611_and_2641_are_back_at_zero_and_2650_owes_the_net_once(self, session: AsyncSession) -> None:
    company, _, _ = await seed_carried_scenario(session)
    await post_settlement(session, company, company.fiscal_period_id, YEAR1_FINAL_PERIOD)
    for period in YEAR2_QUARTERS:
      await post_settlement(session, company, company.next_period_id, period)

    end = date(2027, 12, 31)
    assert await ledger_balance(session, company.company_id, "2611", end) == 0
    assert await ledger_balance(session, company.company_id, "2641", end) == 0
    assert await ledger_balance(session, company.company_id, "2650", end) == -(CUSTOMER_VAT - SUPPLIER_VAT)
    # The reskontra accounts are cleared by the year-2 payments.
    assert await ledger_balance(session, company.company_id, "1510", end) == 0
    assert await ledger_balance(session, company.company_id, "2440", end) == 0

  async def test_an_invoice_unpaid_over_two_year_ends_is_declared_once_and_cleared_when_paid_in_year_3(self, session: AsyncSession) -> None:
    # Edge case 3: the invoice is linked from the first year end, so a later year end has nothing to carry (the
    # collector reads only unlinked invoices) and the kundfordran stays on 1510 until it is paid.
    company = await seed_cash_company(session)
    fy2028 = await insert_fiscal_period(session, company.user_id, company.company_id, name="2028", period_start=date(2028, 1, 1), period_end=date(2028, 12, 31))
    invoice_id = await insert_customer_invoice(session, company)
    carry_id, _ = await carry_customer(session, company, invoice_id, customer_source(invoice_id))

    # At the 2027 year end the invoice is still linked to C: nothing new.
    assert await scalar(session, "SELECT journal_entry_id FROM invoices WHERE id = :id", id=invoice_id) == carry_id
    assert await ledger_balance(session, company.company_id, "1510", date(2027, 12, 31)) == CUSTOMER_TOTAL

    await pay_customer(session, company, invoice_id, on=date(2028, 3, 1), amount=CUSTOMER_TOTAL, fiscal_period_id=fy2028)

    years = [*quarterly(2026), *quarterly(2027), *quarterly(2028)]
    assert await sum_over(session, company.company_id, years, "ruta10") == CUSTOMER_VAT
    assert await sum_over(session, company.company_id, years, "ruta05") == CUSTOMER_NET
    assert await sum_over(session, company.company_id, [*quarterly(2027), *quarterly(2028)], "ruta10") == 0
    assert await ledger_balance(session, company.company_id, "1510", date(2028, 12, 31)) == 0

  # Every cadence reads the same ledger through different date windows. A payment in the last month of year 2 must not
  # reach that month's, that quarter's or that year's declaration.
  @pytest.mark.parametrize(
    ("final_periods", "year2_periods"),
    [
      pytest.param(monthly(2026)[-1:], monthly(2027), id="monthly"),
      pytest.param(quarterly(2026)[-1:], quarterly(2027), id="quarterly"),
      pytest.param(annual(2026), annual(2027), id="annual"),
    ],
  )
  async def test_paid_in_december_of_year_2_declares_the_invoices_in_the_final_period_of_year_1_and_nothing_in_any_year_2_period(
    self, session: AsyncSession, final_periods: list[Period], year2_periods: list[Period]
  ) -> None:
    company, _, _ = await seed_carried_scenario(session, customer_paid=date(2027, 12, 10), supplier_paid=date(2027, 12, 15))
    final = await rutor(session, company.company_id, final_periods[0])
    assert [final["ruta05"], final["ruta10"], final["ruta48"]] == [CUSTOMER_NET, CUSTOMER_VAT, SUPPLIER_VAT]
    for period in year2_periods:
      r = await rutor(session, company.company_id, period)
      assert {"period": period[0], "ruta05": r["ruta05"], "ruta10": r["ruta10"], "ruta48": r["ruta48"]} == {
        "period": period[0],
        "ruta05": 0,
        "ruta10": 0,
        "ruta48": 0,
      }


# ---------------------------------------------------------------------------
# Edge case 1: paid after year end, before the cut-off was posted
# ---------------------------------------------------------------------------


class TestEveryOwedSupplierInvoiceIsCarried:
  """kontantmetoden cut-off: every supplier invoice still owed is carried

  Review of #3440: the nightly update_overdue_supplier_invoices() turns every unpaid supplier invoice past its due date
  'overdue', and the collector read only registered/approved/..., so by the bokslut most open supplier invoices were
  silently left out: the skuld, the cost and the ingående moms missing from the closed year (BFL 5 kap 2 §)."""

  async def test_reads_every_owed_status_of_the_supplier_invoices_check_leaving_out_only_reversed(self, session: AsyncSession) -> None:
    definition = await scalar(
      session,
      """
      SELECT pg_get_constraintdef(c.oid)
        FROM pg_constraint c
       WHERE c.conrelid = 'public.supplier_invoices'::regclass
         AND c.conname = 'supplier_invoices_status_check'
      """,
    )
    statuses = sorted(re.findall(r"'([a-z_]+)'", definition))
    carried = set(KONTANTMETOD_CARRY_SUPPLIER_STATUSES)
    assert [status for status in statuses if status not in carried] == ["reversed"]

  @needs_vat
  async def test_carries_an_invoice_the_overdue_job_flipped_and_deducts_its_moms_once(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    # Past due on the real clock, so the nightly job flips it.
    await session.execute(
      text("""
        UPDATE supplier_invoices
           SET invoice_date = LEAST(DATE '2026-11-20', CURRENT_DATE - 30),
               due_date = LEAST(DATE '2026-12-20', CURRENT_DATE - 1)
         WHERE id = :id
      """),
      {"id": supplier_invoice_id},
    )
    await update_overdue_supplier_invoices(session)
    status = await scalar(session, "SELECT status FROM supplier_invoices WHERE id = :id", id=supplier_invoice_id)
    assert status == "overdue"
    assert status in KONTANTMETOD_CARRY_SUPPLIER_STATUSES

    await carry_supplier(session, company, supplier_invoice_id, supplier_source(supplier_invoice_id))
    await pay_supplier(session, company, supplier_invoice_id, on=date(2027, 2, 20), amount=SUPPLIER_TOTAL, fiscal_period_id=company.next_period_id)
    assert (await rutor(session, company.company_id, YEAR1_FINAL_PERIOD))["ruta48"] == SUPPLIER_VAT
    assert await sum_over(session, company.company_id, YEAR2_QUARTERS, "ruta48") == 0


@needs_vat
class TestCashBookedBeforeTheCutoffIsCorrected:
  """kontantmetoden cut-off: a payment booked as cash before the cut-off is corrected"""

  async def test_stornoes_the_cash_verifikat_and_re_books_it_as_a_clearing_on_its_own_date_so_year_2_declares_nothing(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    source = customer_source(invoice_id)
    supplier = supplier_source(supplier_invoice_id)
    paid_on = date(2027, 1, 14)

    # E and E_s: the generated kontantmetod cash verifikat, booked on 2027-01-14 while the cut-off was not yet posted.
    cash = build_invoice_cash_lines(source, ENTITY, "Kund AB", "1930")
    assert sig(cash["lines"]) == [("1930", 1250, 0), ("2611", 0, 250), ("3001", 0, 1000)]
    e_id = await post_entry(
      session,
      company,
      fiscal_period_id=company.next_period_id,
      entry_date=paid_on,
      description=cash["description"],
      source_type="invoice_cash_payment",
      source_id=invoice_id,
      lines=cash["lines"],
    )
    row_id = await insert_payment_row(session, company, "customer", invoice_id, paid_on, CUSTOMER_TOTAL, e_id)

    supplier_cash = build_supplier_invoice_cash_lines(
      supplier["invoice"], supplier["items"], "swedish_business", {"paymentAccount": "1930", "supplierName": "Leverantör AB"}
    )
    assert sig(supplier_cash["lines"]) == [("1930", 0, 500), ("2641", 100, 0), ("6110", 400, 0)]
    es_id = await post_entry(
      session,
      company,
      fiscal_period_id=company.next_period_id,
      entry_date=paid_on,
      description=supplier_cash["description"],
      source_type="supplier_invoice_cash_payment",
      source_id=supplier_invoice_id,
      lines=supplier_cash["lines"],
    )
    supplier_row_id = await insert_payment_row(session, company, "supplier", supplier_invoice_id, paid_on, SUPPLIER_TOTAL, es_id)

    # Before the cut-off, the moms sits in Q1 2027.
    assert (await rutor(session, company.company_id, YEAR2_QUARTERS[0]))["ruta10"] == CUSTOMER_VAT

    # The cut-off posts C and C_s on 2026-12-31 ...
    _, c_lines = await carry_customer(session, company, invoice_id, source)
    _, cs_lines = await carry_supplier(session, company, supplier_invoice_id, supplier)

    # ... then corrects E and E_s with correctEntry, dated E's own date: the bank leg stays, the revenue or cost and the
    # moms become a clearing of 1510 / 2440 at the carried amount.
    k = build_paid_before_posting_correction_lines(
      {"side": "customer", "reference": "F-1001", "cashLines": cash["lines"], "carryLines": c_lines, "paymentAmount": CUSTOMER_TOTAL}
    )
    assert sig(k) == [("1510", 0, 1250), ("1930", 1250, 0)]
    ks = build_paid_before_posting_correction_lines(
      {"side": "supplier", "reference": "LF-2001", "cashLines": supplier_cash["lines"], "carryLines": cs_lines, "paymentAmount": SUPPLIER_TOTAL}
    )
    assert sig(ks) == [("1930", 0, 500), ("2440", 500, 0)]
    _, customer_correction_id = await correct_like(session, company, e_id, k, paid_on, company.next_period_id)
    await correct_like(session, company, es_id, ks, paid_on, company.next_period_id)

    q4 = await rutor(session, company.company_id, YEAR1_FINAL_PERIOD)
    assert [q4["ruta05"], q4["ruta10"], q4["ruta48"]] == [CUSTOMER_NET, CUSTOMER_VAT, SUPPLIER_VAT]
    q1 = await rutor(session, company.company_id, YEAR2_QUARTERS[0])
    assert [q1["ruta05"], q1["ruta10"], q1["ruta48"]] == [0, 0, 0]
    assert await sum_over(session, company.company_id, YEAR2_QUARTERS, "ruta10") == 0

    end = date(2027, 12, 31)
    assert await ledger_balance(session, company.company_id, "1510", end) == 0
    assert await ledger_balance(session, company.company_id, "2440", end) == 0
    assert await ledger_balance(session, company.company_id, "1930", end) == CUSTOMER_TOTAL - SUPPLIER_TOTAL

    # E is reversed by its storno, K is the rättelse of E, and the one payment row per invoice stays, settling the
    # invoice in full.
    entries = {
      row.id: row
      for row in (
        await session.execute(
          text("SELECT id, status, correction_of_id FROM journal_entries WHERE id = ANY(:ids)").bindparams(bindparam("ids", type_=IDS)),
          {"ids": [e_id, customer_correction_id]},
        )
      ).all()
    }
    assert entries[e_id].status == "reversed"
    assert entries[customer_correction_id].correction_of_id == e_id
    payments = (await session.execute(text("SELECT id, amount FROM invoice_payments WHERE invoice_id = :id"), {"id": invoice_id})).all()
    assert [(p.id, p.amount) for p in payments] == [(row_id, CUSTOMER_TOTAL)]
    supplier_payments = (
      (await session.execute(text("SELECT id FROM supplier_invoice_payments WHERE supplier_invoice_id = :id"), {"id": supplier_invoice_id})).scalars().all()
    )
    assert list(supplier_payments) == [supplier_row_id]


# ---------------------------------------------------------------------------
# ROT/RUT, reverse charge and a year-2 credit note
# ---------------------------------------------------------------------------


@needs_vat
class TestSpecialInvoicesKeepTheirMomsInTheClosedYear:
  """kontantmetoden cut-off: special invoices keep their moms in the closed year"""

  async def test_a_rot_invoice_is_carried_in_full_customer_share_on_1510_skatteverket_share_on_1513_moms_once(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company, subtotal=10000, vat=2500)
    source = customer_source(
      invoice_id,
      subtotal=Decimal(10000),
      subtotal_sek=Decimal(10000),
      vat_amount=Decimal(2500),
      vat_amount_sek=Decimal(2500),
      total=Decimal(12500),
      total_sek=Decimal(12500),
      items=[customer_item(invoice_id, unit_price=Decimal(10000), line_total=Decimal(10000), vat_amount=Decimal(2500), deduction_type="rot")],
    )
    # The registration shape decides the split; read the deduction from it.
    probe = build_kontantmetod_carry_lines(
      {"side": "customer", "invoice": source, "reference": "F-1001", "creditNote": False, "outstandingOwn": 0, "customerShareOwn": 0},
      ENTITY,
    )
    deduction = net_on(probe["lines"], "1513")
    assert deduction > 0
    share = js_round2(Decimal(12500) - deduction)

    _, c_lines = await carry_customer(session, company, invoice_id, source, outstanding=share, customer_share=share)
    assert net_on(c_lines, "1510") == share
    assert net_on(c_lines, "1513") == deduction

    # Year 2: the customer pays their share, Skatteverket pays the deduction.
    await pay_customer(session, company, invoice_id, on=date(2027, 2, 15), amount=share, fiscal_period_id=company.next_period_id)
    await post_entry(
      session,
      company,
      fiscal_period_id=company.next_period_id,
      entry_date=date(2027, 3, 20),
      description="Utbetalning ROT-avdrag F-1001",
      source_type="rot_rut_payout",
      source_id=invoice_id,
      lines=[line("1930", deduction, 0), line("1513", 0, deduction)],
    )

    q4 = await rutor(session, company.company_id, YEAR1_FINAL_PERIOD)
    assert q4["ruta05"] == 10000
    assert q4["ruta10"] == 2500
    assert await sum_over(session, company.company_id, YEAR2_QUARTERS, "ruta05") == 0
    assert await sum_over(session, company.company_id, YEAR2_QUARTERS, "ruta10") == 0
    assert await ledger_balance(session, company.company_id, "1510", date(2027, 12, 31)) == 0
    assert await ledger_balance(session, company.company_id, "1513", date(2027, 12, 31)) == 0

  async def test_a_reverse_charge_purchase_declares_its_basis_and_both_moms_legs_at_year_end_nothing_at_payment(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    supplier_invoice_id = await insert_supplier_invoice(session, company, subtotal=1000, vat=0)
    source = supplier_source(
      supplier_invoice_id,
      {
        "subtotal": Decimal(1000),
        "subtotal_sek": Decimal(1000),
        "vat_amount": Decimal(0),
        "vat_amount_sek": Decimal(0),
        "total": Decimal(1000),
        "total_sek": Decimal(1000),
        "reverse_charge": True,
        "vat_treatment": "reverse_charge",
        "remaining_amount": Decimal(1000),
      },
      [
        {
          "account_number": "6540",
          "unit_price": Decimal(1000),
          "line_total": Decimal(1000),
          "vat_rate": Decimal(0),
          "vat_amount": Decimal(0),
          "reverse_charge_rate": Decimal("0.25"),
        }
      ],
    )
    _, cs_lines = await carry_supplier(session, company, supplier_invoice_id, source, "eu_business")
    assert net_on(cs_lines, "2440") == -1000
    assert net_on(cs_lines, "2614") == -250
    assert net_on(cs_lines, "2645") == 250

    await pay_supplier(session, company, supplier_invoice_id, on=date(2027, 2, 20), amount=Decimal(1000), fiscal_period_id=company.next_period_id)

    # EU service purchase: the basis in ruta 21, the computed output moms in ruta 30 and the deduction in ruta 48, all
    # in the closed year.
    q4 = await rutor(session, company.company_id, YEAR1_FINAL_PERIOD)
    assert q4["ruta21"] == 1000
    assert q4["ruta30"] == 250
    assert q4["ruta48"] == 250
    boxes: tuple[Box, ...] = ("ruta21", "ruta30", "ruta48")
    for box in boxes:
      assert await sum_over(session, company.company_id, YEAR2_QUARTERS, box) == 0
    assert await ledger_balance(session, company.company_id, "2440", date(2027, 12, 31)) == 0

  async def test_a_year_2_credit_note_on_a_carried_invoice_reduces_ruta_05_and_10_in_its_own_period(self, session: AsyncSession) -> None:
    # Edge case 4: a kreditfaktura issued in year 2 against a carried invoice books the accrual credit-note shape (the
    # link makes the invoice an accrual one), so it reduces ruta 05 and 10 in its own period.
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    await carry_customer(session, company, invoice_id, customer_source(invoice_id))

    credit_note_id = await insert_customer_invoice(
      session, company, subtotal=-CUSTOMER_NET, vat=-CUSTOMER_VAT, invoice_date=date(2027, 3, 10), credited_invoice_id=invoice_id
    )
    credit_lines = build_credit_note_lines(
      customer_source(
        credit_note_id,
        invoice_number="K-1001",
        invoice_date="2027-03-10",
        subtotal=-CUSTOMER_NET,
        subtotal_sek=-CUSTOMER_NET,
        vat_amount=-CUSTOMER_VAT,
        vat_amount_sek=-CUSTOMER_VAT,
        total=-CUSTOMER_TOTAL,
        total_sek=-CUSTOMER_TOTAL,
        credited_invoice_id=str(invoice_id),
        items=[customer_item(credit_note_id, unit_price=-CUSTOMER_NET, line_total=-CUSTOMER_NET, vat_amount=-CUSTOMER_VAT)],
      ),
      ENTITY,
    )
    assert sig(credit_lines) == [("1510", 0, 1250), ("2611", 250, 0), ("3001", 1000, 0)]
    await post_entry(
      session,
      company,
      fiscal_period_id=company.next_period_id,
      entry_date=date(2027, 3, 10),
      description="Kreditfaktura K-1001",
      source_type="credit_note",
      source_id=credit_note_id,
      lines=credit_lines,
    )

    q1 = await rutor(session, company.company_id, YEAR2_QUARTERS[0])
    assert q1["ruta05"] == -CUSTOMER_NET
    assert q1["ruta10"] == -CUSTOMER_VAT
    both = [YEAR1_FINAL_PERIOD, *YEAR2_QUARTERS]
    assert await sum_over(session, company.company_id, both, "ruta10") == 0
    assert await sum_over(session, company.company_id, both, "ruta05") == 0
    assert await ledger_balance(session, company.company_id, "1510", date(2027, 12, 31)) == 0


# ---------------------------------------------------------------------------
# Legacy: the aggregate cut-off with vändning (self-hosted only)
# ---------------------------------------------------------------------------


async def mark_legacy(
  session: AsyncSession, company: CashCompany, kind: Literal["receivable", "receivable_reversal", "payable", "payable_reversal"], journal_entry_id: UUID
) -> None:
  """The row the old postKontantmetodCutoff() recorded: fiscal_period_id is the year being CLOSED for all four kinds, the
  vändningar included. Written as the trusted writer: an installation that posted these before the fix keeps them."""
  await session.execute(
    text("INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id) VALUES (:c, :fp, :kind, :je)"),
    {"c": company.company_id, "fp": company.fiscal_period_id, "kind": kind, "je": journal_entry_id},
  )


async def seed_legacy_scenario(session: AsyncSession) -> CashCompany:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type="aktiebolag")
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id, accounting_method) VALUES (:u, :c, 'cash')"),
    {"u": user_id, "c": company_id},
  )
  fy2026 = await insert_fiscal_period(session, user_id, company_id, name="2026", period_start=date(2026, 1, 1), period_end=date(2026, 12, 31))
  fy2027 = await insert_fiscal_period(session, user_id, company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))
  company = CashCompany(user_id, company_id, fy2026, fy2027)

  cutoff = build_cutoff_lines(
    [CutoffReceivable(id="cust-inv-1", reference="F-1001", vat_treatment="standard_25", outstanding=1250, vat=250)],
    [CutoffPayable(id="supp-inv-1", reference="LF-2001", outstanding=500, vat=100, net_by_account=[{"account": "6110", "amount": 400}])],
    ENTITY,
  )
  # The legacy shape on the vilande accounts: 1510 D 1250 / 3001 K 1000 / 2618 K 250, 6110 D 400 + 2648 D 100 / 2440 K 500.
  assert sig(cutoff.receivable_lines) == [("1510", 1250, 0), ("2618", 0, 250), ("3001", 0, 1000)]
  assert sig(cutoff.payable_lines) == [("2440", 0, 500), ("2648", 100, 0), ("6110", 400, 0)]

  legacy: list[tuple[Literal["receivable", "receivable_reversal", "payable", "payable_reversal"], date, UUID, str, list[dict[str, Any]]]] = [
    ("receivable", date(2026, 12, 31), fy2026, KONTANTMETOD_CUTOFF_DESCRIPTIONS["receivable"], cutoff.receivable_lines),
    ("receivable_reversal", date(2027, 1, 1), fy2027, KONTANTMETOD_CUTOFF_DESCRIPTIONS["receivableReversal"], reverse_lines(cutoff.receivable_lines)),
    ("payable", date(2026, 12, 31), fy2026, KONTANTMETOD_CUTOFF_DESCRIPTIONS["payable"], cutoff.payable_lines),
    ("payable_reversal", date(2027, 1, 1), fy2027, KONTANTMETOD_CUTOFF_DESCRIPTIONS["payableReversal"], reverse_lines(cutoff.payable_lines)),
  ]
  for kind, entry_date, fiscal_period_id, description, lines in legacy:
    entry_id = await post_entry(
      session,
      company,
      fiscal_period_id=fiscal_period_id,
      entry_date=entry_date,
      description=description,
      source_type="year_end",
      source_id=fy2026,
      lines=lines,
    )
    await mark_legacy(session, company, kind, entry_id)

  # The year-2 payments as the old routing booked them for unlinked invoices: kontantmetod cash verifikat with revenue,
  # cost and moms.
  customer_cash = build_invoice_cash_lines(customer_source("00000000-0000-4000-8000-000000001001"), ENTITY, "Kund AB", "1930")
  await post_entry(
    session,
    company,
    fiscal_period_id=fy2027,
    entry_date=date(2027, 2, 15),
    description=customer_cash["description"],
    source_type="invoice_cash_payment",
    lines=customer_cash["lines"],
  )
  supplier = supplier_source("00000000-0000-4000-8000-000000002001")
  supplier_cash = build_supplier_invoice_cash_lines(
    supplier["invoice"], supplier["items"], "swedish_business", {"paymentAccount": "1930", "supplierName": "Leverantör AB"}
  )
  await post_entry(
    session,
    company,
    fiscal_period_id=fy2027,
    entry_date=date(2027, 2, 20),
    description=supplier_cash["description"],
    source_type="supplier_invoice_cash_payment",
    lines=supplier_cash["lines"],
  )
  return company


@needs_vat
class TestLegacyVandningShape:
  """legacy vändning shape: the posted verifikat are unchanged by the fix

  The fix does not touch the VAT RPCs or the posted verifikat. #3440 measured the double declaration on main; the byrå
  decides on an ändringsdeklaration, and readiness and the VAT check warn LEGACY_KONTANTMETOD_VANDNING ("never storno
  the vändningar"). Since crm#1562 no ruta reads a vilande account, so the legacy cut-off's moms on 2618/2648 leaves the
  year-1 rutor: the moms is declared once, by the year-2 payment, and the vilande accounts are never swept to 2650."""

  async def test_keeps_the_legacy_sale_in_year_1_and_declares_its_moms_once_in_year_2(self, session: AsyncSession) -> None:
    company = await seed_legacy_scenario(session)
    q4 = await rutor(session, company.company_id, YEAR1_FINAL_PERIOD)
    assert [q4["ruta05"], q4["ruta10"], q4["ruta48"]] == [CUSTOMER_NET, 0, 0]
    assert await sum_over(session, company.company_id, YEAR2_QUARTERS, "ruta10") == CUSTOMER_VAT
    assert await sum_over(session, company.company_id, YEAR2_QUARTERS, "ruta05") == CUSTOMER_NET
    assert await sum_over(session, company.company_id, YEAR2_QUARTERS, "ruta48") == SUPPLIER_VAT

    await post_settlement(session, company, company.fiscal_period_id, YEAR1_FINAL_PERIOD)
    for period in YEAR2_QUARTERS:
      await post_settlement(session, company, company.next_period_id, period)
    # The cut-off and its vändning net the vilande accounts to zero.
    end = date(2027, 12, 31)
    assert await ledger_balance(session, company.company_id, "2618", end) == 0
    assert await ledger_balance(session, company.company_id, "2648", end) == 0
    assert await ledger_balance(session, company.company_id, "2650", end) == -(CUSTOMER_VAT - SUPPLIER_VAT)
