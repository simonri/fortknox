"""Plays the simulated company's events into a real database through the doors a customer's agent uses (doors.py;
tests/sim/build.ts). Where the answer key holds an amount the event needs (a tax payment, the year's bolagsskatt) the
build pays the key's figure, as a company pays what it worked out, so a report that disagrees shows up as a balance that
does not clear.

Two doors are not MCP tools. Registering a supplier invoice is create_supplier_invoice, the function behind the dashboard
and v1 routes. The stock count's tools are served only behind a company switch and a person signs the list, so the count
goes through the functions behind those routes.
"""

import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from decimal import Decimal
from uuid import UUID

from api.closing.stock_count.booking import book_stock_count
from api.closing.stock_count.register import create_stock_count
from api.closing.stock_count.signing import sign_stock_count_manually
from api.common.api_schemas.purchasing import CreateSupplierInvoiceSchema
from api.common.db import DBContext, set_session_context
from api.common.logger import create_logger
from api.common.zod import parse, zod_output
from api.companies.create_company import create_company_core, create_company_for_user
from api.companies.onboarding_input import CompanySetupSchema, plan_company_setup
from api.models.salary import SalaryPayrollConfig
from api.supplier_invoices.create import create_supplier_invoice
from api.tests.sim.answer_key import AnswerKey, month_key, vat_key
from api.tests.sim.clock import sim_clock
from api.tests.sim.doors import Answer, Args, SimDoors, SimRefusal
from api.tests.sim.generate import (
  SIM_COMPANY,
  AnnualReport,
  Asset,
  BankFee,
  CardCost,
  CorporateTax,
  CorporateTaxPaid,
  CreditNote,
  Depreciation,
  DepreciationByHand,
  OpenFiscalYear,
  Payroll,
  PayrollTaxesPaid,
  PensionPremium,
  PensionTax,
  Purchase,
  PurchasePayment,
  SalaryChange,
  Sale,
  SalePayment,
  ShareCapital,
  SimEmployee,
  SimPlan,
  SimScaleName,
  StockCount,
  VatPaid,
  VatSettlement,
  YearEnd,
)
from api.worker import JobQueueManager
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_log = create_logger("sim")

type Sessions = async_sessionmaker[AsyncSession]


@dataclass(frozen=True, slots=True)
class SimState:
  """What the tests need to find the company again."""

  seed: int
  scale: SimScaleName
  company_id: str
  user_id: str
  # Fiscal period id by year.
  fiscal_periods: dict[int, str]
  # Salary run id, keyed '2024-01'.
  salary_runs: dict[str, str]
  # Events played.
  events: int
  # The day the build was told to stop on, None for the whole company.
  until: str | None
  seconds: int


# Payroll figures ship as migrations from 2026, the first year customers run payroll here. The company's 2024 and 2025
# need their own rows: the year's prisbasbelopp and inkomstbasbelopp on 2026's otherwise unchanged statutory rates.
_EARLIER_PAYROLL_YEARS = (
  {"config_year": 2024, "prisbasbelopp": 57_300, "inkomstbasbelopp": 76_200},
  {"config_year": 2025, "prisbasbelopp": 58_800, "inkomstbasbelopp": 80_600},
)

# What the board writes and answers in the årsredovisning; the figures come from the books.
_ANNUAL_REPORT_TEXTS = {
  "description": "Bolaget bedriver konsultverksamhet inom IT och verksamhetsutveckling från Stockholm.",
  "important_events": "Inga väsentliga händelser har inträffat under räkenskapsåret.",
  "resultatdisposition": "Styrelsen föreslår att fritt eget kapital balanseras i ny räkning.",
  "long_term_debt_over_five_years_confirmed": True,
  "securities_pledged_confirmed": True,
  "contingent_liabilities_confirmed": True,
  "parent_company_confirmed": True,
}
_ANNUAL_REPORT_ANSWERS = {
  "is_public_limited_company": False,
  "is_in_liquidation": False,
  "securities_traded_on_regulated_market": False,
  "is_parent_company": False,
  "narrative_confirmed": True,
  "k2_assessment_confirmed": True,
}


async def ensure_payroll_years(sessions: Sessions) -> None:
  table = SalaryPayrollConfig.__table__
  async with sessions() as session, session.begin():
    current = (await session.execute(select(table).where(table.c.config_year == 2026))).mappings().one_or_none()
    if current is None:
      raise SimRefusal("no 2026 payroll figures")
    figures = {key: value for key, value in current.items() if key not in ("id", "created_at", "updated_at")}
    statement = pg_insert(SalaryPayrollConfig).values([{**figures, **year} for year in _EARLIER_PAYROLL_YEARS])
    await session.execute(statement.on_conflict_do_update(index_elements=["config_year"], set_={key: statement.excluded[key] for key in figures}))


async def create_sim_company(sessions: Sessions, user_id: UUID) -> UUID:
  setup = parse(
    CompanySetupSchema,
    {
      "name": SIM_COMPANY.name,
      "entity_type": "aktiebolag",
      "org_number": SIM_COMPANY.org_number,
      "vat_registered": True,
      "moms_period": "quarterly",
      "accounting_method": "accrual",
      "f_skatt": True,
      "first_fiscal_year": {"start": "2024-01-01", "end": "2024-12-31"},
      "address_line1": SIM_COMPANY.address_line1,
      "postal_code": SIM_COMPANY.postal_code,
      "city": SIM_COMPANY.city,
    },
  )
  plan = plan_company_setup(setup)
  if plan.input is None:
    raise SimRefusal(f"company setup refused: {plan.error}")
  JobQueueManager.set()
  try:
    async with sessions() as session, session.begin():
      await set_session_context(session, DBContext(user_id=user_id, actor_type="api_key"))
      created = await create_company_core(session, plan.input, lambda: create_company_for_user(session, user_id, setup.name, setup.entity_type))
      if created.company_id is None:
        raise SimRefusal(f"creating the company failed: {created.error}")
      return created.company_id
  finally:
    JobQueueManager.close()


_DUPLICATE = re.compile(r"double booking|dubbelbok|dubblettbok|dubbelbetalning", re.IGNORECASE)


async def _confirming_duplicate(attempt: Callable[[], Awaitable[Answer]], confirmed: Callable[[str], Awaitable[Answer]]) -> Answer:
  """Two genuine payments can look alike, and the duplicate guards then ask a person. The event is the person's answer
  here: it happened, so it is confirmed."""
  try:
    return await attempt()
  except Exception as error:
    refusal = str(error)
    if not _DUPLICATE.search(refusal):
      raise
  return await confirmed(refusal)


@dataclass(frozen=True, slots=True)
class _Payable:
  id: str
  gross: Decimal


class _Player:
  """Plays one event at a time, and remembers the ids the later ones need."""

  def __init__(self, doors: SimDoors, key: AnswerKey) -> None:
    self.doors = doors
    self.key = key
    self.customers: dict[str, str] = {}
    self.suppliers: dict[str, str] = {}
    self.employees: dict[str, str] = {}
    self.invoices: dict[str, str] = {}
    self.supplier_invoices: dict[str, _Payable] = {}
    self.fiscal_periods: dict[int, str] = {}
    self.salary_runs: dict[str, str] = {}

  async def set_up(self, plan: SimPlan) -> None:
    await self.doors.write(
      "gnubok_update_company_settings",
      {
        "bankgiro": SIM_COMPANY.bankgiro,
        "registered_office": SIM_COMPANY.city,
        "contact_person": SIM_COMPANY.contact_name,
        "email": SIM_COMPANY.contact_email,
        "phone": SIM_COMPANY.contact_phone,
      },
    )
    for customer in plan.customers:
      created = await self.doors.write(
        "gnubok_create_customer",
        {
          "name": customer.name,
          "customer_type": customer.type,
          "country": customer.country,
          **({"vat_number": customer.vat_number} if customer.vat_number else {}),
          "email": f"{customer.key}@kund.example",
          "address": "Simuleringsvägen 2",
          "postal_code": "11122",
          "city": "Simuleringsstad",
        },
      )
      self.customers[customer.key] = created["customer_id"]
    for supplier in plan.suppliers:
      created = await self.doors.write(
        "gnubok_create_supplier",
        {
          "name": supplier.name,
          "supplier_type": supplier.type,
          "country": supplier.country,
          **({"vat_number": supplier.vat_number} if supplier.vat_number else {}),
        },
      )
      self.suppliers[supplier.key] = created["supplier_id"]
    for employee in plan.employees:
      self.employees[employee.key] = await self._hire(employee)
    periods = (await self.doors.call("gnubok_list_fiscal_periods"))["periods"]
    self.fiscal_periods[2024] = periods[0]["id"]

  async def _hire(self, employee: SimEmployee) -> str:
    created = await self.doors.write(
      "gnubok_create_employee",
      {
        "first_name": employee.first_name,
        "last_name": employee.last_name,
        "personnummer": employee.personnummer,
        "employment_type": "company_owner" if employee.owner else "employee",
        "employment_start": employee.start,
        "salary_type": "monthly",
        "monthly_salary": employee.salary[int(employee.start[:4])],
        "tax_table_number": employee.tax_table,
        "tax_column": 1,
        "tax_municipality": "Stockholm" if employee.tax_table == 30 else "Uppsala",
        "f_skatt_status": "a_skatt",
        "vacation_rule": "none" if employee.owner else "procentregeln",
      },
    )
    employee_id: str = created["employee_id"]
    return employee_id

  async def _bank_row(self, day: str, amount: Decimal | int, description: str) -> str:
    staged = await self.doors.call(
      "gnubok_create_transactions", {"transactions": [{"date": day, "amount": amount, "description": description, "ledger_account": "1930"}]}
    )
    committed = await self.doors.approve("gnubok_create_transactions", staged["operations"][0]["operation_id"])
    transaction_id: str = committed["transaction_id"]
    return transaction_id

  async def _voucher(self, day: str, description: str, lines: list[Args]) -> Answer:
    return await self.doors.write("gnubok_create_voucher", {"entry_date": day, "description": description, "lines": lines})

  async def _bank_voucher(self, day: str, description: str, amount: Decimal | int, other_lines: list[Args]) -> Answer:
    """Every krona on 1930 has its bank row, so the bank and the ledger can be compared to the öre."""
    bank_line = {"debit_amount": amount} if amount > 0 else {"credit_amount": -amount}
    posted = await self._voucher(day, description, [*other_lines, {"account_number": "1930", **bank_line}])
    await self._link_bank_row(day, amount, description, posted["journal_entry_id"])
    return posted

  async def _link_bank_row(self, day: str, amount: Decimal | int, description: str, journal_entry_id: str) -> None:
    transaction_id = await self._bank_row(day, amount, description)
    link = {"tx_ids": [transaction_id], "existing_journal_entry_id": journal_entry_id}
    await _confirming_duplicate(
      lambda: self.doors.write("gnubok_bulk_book_transactions", link),
      lambda _: self.doors.write("gnubok_bulk_book_transactions", {**link, "force": True}),
    )

  async def _categorize(self, categorized: Args) -> None:
    await _confirming_duplicate(
      lambda: self.doors.write("gnubok_categorize_transaction", categorized),
      lambda _: self.doors.write("gnubok_categorize_transaction", {**categorized, "allow_duplicate": True}),
    )

  async def _sell(self, sale: Sale) -> None:
    invoice = await self.doors.write(
      "gnubok_create_invoice",
      {
        "customer_id": self.customers[sale.customer],
        "invoice_date": sale.date,
        "due_date": sale.due_date,
        "items": [
          {
            "description": line.description,
            "quantity": line.quantity,
            "unit": line.unit,
            "unit_price": line.unit_price,
            "vat_rate": line.vat_rate,
          }
          for line in sale.lines
        ],
      },
    )
    await self.doors.write("gnubok_mark_invoice_as_sent", {"invoice_id": invoice["invoice_id"]})
    self.invoices[sale.id] = invoice["invoice_id"]

  async def _receive_payment(self, payment: SalePayment) -> None:
    invoice_id = self.invoices[payment.sale_id]
    async with self.doors.session() as session:
      row = await session.execute(
        text("SELECT total, invoice_number FROM invoices WHERE id = :id AND company_id = :company"),
        {"id": UUID(invoice_id), "company": self.doors.company_id},
      )
      total, number = row.one()
    description = f"Inbetalning faktura {number}"
    if payment.via_bank_row:
      match = {"transaction_id": await self._bank_row(payment.date, total, description), "invoice_id": invoice_id}

      async def confirm_match(refusal: str) -> Answer:
        entry = re.search(r'journal_entry_id="([^"]+)"', refusal)
        return await self.doors.write(
          "gnubok_match_transaction_to_invoice", {**match, "force": True, **({"expected_journal_entry_id": entry[1]} if entry else {})}
        )

      await _confirming_duplicate(lambda: self.doors.write("gnubok_match_transaction_to_invoice", match), confirm_match)
      return
    paid_on = {"invoice_id": invoice_id, "payment_date": payment.date}
    paid = await _confirming_duplicate(
      lambda: self.doors.write("gnubok_mark_invoice_as_paid", paid_on),
      lambda _: self.doors.write("gnubok_mark_invoice_as_paid", {**paid_on, "allow_duplicate": True}),
    )
    await self._link_bank_row(payment.date, total, description, paid["journal_entry_id"])

  async def _buy(self, purchase: Purchase) -> None:
    body = parse(
      CreateSupplierInvoiceSchema,
      {
        "supplier_id": self.suppliers[purchase.supplier],
        "supplier_invoice_number": purchase.number,
        "invoice_date": purchase.date,
        "due_date": purchase.due_date,
        **({"reverse_charge": True, "vat_treatment": "reverse_charge"} if purchase.supplier == "cloud-ie" else {}),
        "items": [
          {
            "description": line.description,
            "quantity": 1,
            "unit_price": line.net,
            "account_number": line.account,
            "vat_rate": Decimal(line.vat_rate) / 100,
          }
          for line in purchase.lines
        ],
      },
    )
    async with self.doors.session() as session:
      created = await create_supplier_invoice(session, self.doors.company_id, self.doors.user_id, _log, zod_output(body))
      if created.invoice is None:
        raise SimRefusal(f"supplier invoice {purchase.id} refused: {json.dumps(asdict(created), default=str)[:500]}")
    self.supplier_invoices[purchase.id] = _Payable(id=str(created.invoice["id"]), gross=Decimal(created.invoice["total"]))

  async def _pay_supplier(self, payment: PurchasePayment) -> None:
    invoice = self.supplier_invoices[payment.purchase_id]
    posted = await self._bank_voucher(
      payment.date,
      f"Betalning leverantörsfaktura {payment.purchase_id}",
      -invoice.gross,
      [{"account_number": "2440", "debit_amount": invoice.gross}],
    )
    await self.doors.write("gnubok_link_supplier_invoice_to_voucher", {"supplier_invoice_id": invoice.id, "journal_entry_id": posted["journal_entry_id"]})

  async def _register_asset(self, asset: Asset) -> None:
    opening = {"opening_accumulated_depreciation": asset.opening_amount, "opening_depreciation_date": asset.opening_date} if asset.opening_amount else {}
    await self.doors.write(
      "gnubok_create_asset",
      {
        "name": asset.name,
        "category": "equipment",
        "acquisition_date": asset.acquisition_date or asset.date,
        "acquisition_cost": asset.cost,
        "useful_life_months": asset.useful_life_months,
        **opening,
      },
    )

  async def _pay_by_card(self, cost: CardCost) -> None:
    gross = cost.net + Decimal(cost.net * cost.vat_rate) / 100
    await self._categorize(
      {
        "transaction_id": await self._bank_row(cost.date, -gross, cost.text),
        "category": cost.category,
        **({"account_override": cost.account} if cost.account else {}),
        "vat_treatment": "reduced_12" if cost.vat_rate == 12 else "standard_25",
        "notes": cost.text,
      }
    )

  async def _run_payroll(self, payroll: Payroll) -> None:
    period = month_key(payroll.year, payroll.month)
    run = await self.doors.write("gnubok_create_salary_run", {"period_year": payroll.year, "period_month": payroll.month, "payment_date": payroll.date})
    run_id = run.get("salary_run_id") or run["id"]
    await self.doors.call("gnubok_calculate_salary_run", {"salary_run_id": run_id})
    booked = await self.doors.write("gnubok_book_salary_run", {"salary_run_id": run_id})
    await self.doors.write("gnubok_generate_agi", {"salary_run_id": run_id})
    await self._link_bank_row(payroll.date, -self.key.payroll[period].total_net, f"Löner {period}", booked["journal_entry_ids"][0])
    self.salary_runs[period] = run_id

  async def _count_stock(self, count: StockCount) -> None:
    company_id, user_id = self.doors.company_id, self.doors.user_id
    async with self.doors.session() as session:
      created = await create_stock_count(
        session,
        company_id,
        user_id,
        {
          "fiscal_period_id": self.fiscal_periods[count.year],
          "count_date": count.date,
          "rows": [{"description": "Handelsvaror", "quantity": 1, "unit_cost": count.value}],
        },
      )
      await sign_stock_count_manually(session, company_id, user_id, created["id"], {"signer_name": SIM_COMPANY.contact_name, "signed_on": count.date})
      await book_stock_count(session, company_id, user_id, created["id"])

  async def play(self, event: object) -> None:
    match event:
      case ShareCapital(date=day, amount=amount):
        await self._bank_voucher(day, "Inbetalt aktiekapital", amount, [{"account_number": "2081", "credit_amount": amount}])
      case OpenFiscalYear(year=year):
        created = await self.doors.write(
          "gnubok_create_fiscal_period", {"name": f"Räkenskapsår {year}", "period_start": f"{year}-01-01", "period_end": f"{year}-12-31"}
        )
        self.fiscal_periods[year] = created["fiscal_period"]["id"]
      case Sale():
        await self._sell(event)
      case SalePayment():
        await self._receive_payment(event)
      case CreditNote(sale_id=sale_id):
        await self.doors.write("gnubok_credit_invoice", {"invoice_id": self.invoices[sale_id], "reason": "Felaktig fakturering"})
      case Purchase():
        await self._buy(event)
      case PurchasePayment():
        await self._pay_supplier(event)
      case Asset():
        await self._register_asset(event)
      case DepreciationByHand(date=day, amount=amount):
        await self._voucher(
          day,
          f"Avskrivning {event.asset_name}",
          [{"account_number": "7832", "debit_amount": amount}, {"account_number": "1229", "credit_amount": amount}],
        )
      case CardCost():
        await self._pay_by_card(event)
      case BankFee(date=day, amount=amount):
        await self._categorize({"transaction_id": await self._bank_row(day, -amount, "Bankavgift"), "category": "expense_bank_fees"})
      case PensionPremium(date=day, amount=amount):
        await self._bank_voucher(day, "Tjänstepensionspremie", -amount, [{"account_number": "7411", "debit_amount": amount}])
      case PensionTax(date=day, year=year):
        tax = self.key.pension_tax[year]
        await self._voucher(
          day,
          f"Särskild löneskatt på pensionskostnader {year}",
          [{"account_number": "7533", "debit_amount": tax}, {"account_number": "2514", "credit_amount": tax}],
        )
      case SalaryChange(employee=employee, monthly_salary=monthly_salary):
        await self.doors.write("gnubok_update_employee", {"employee_id": self.employees[employee], "monthly_salary": monthly_salary})
      case Payroll():
        await self._run_payroll(event)
      case PayrollTaxesPaid(date=day, year=year, month=month):
        payroll = self.key.payroll[month_key(year, month)]
        await self._bank_voucher(
          day,
          f"Skatt och avgifter {year}-{month}",
          -payroll.payable,
          [{"account_number": "2710", "debit_amount": payroll.total_tax}, {"account_number": "2731", "debit_amount": payroll.filed_avgifter}],
        )
      case VatSettlement(year=year, quarter=quarter):
        await self.doors.write("gnubok_book_vat_settlement", {"period_type": "quarterly", "year": year, "period": quarter})
      case VatPaid(date=day, year=year, quarter=quarter):
        filed_net = self.key.vat[vat_key(year, quarter)].filed_net
        await self._bank_voucher(day, f"Moms {year} kvartal {quarter}", -filed_net, [{"account_number": "2650", "debit_amount": filed_net}])
      case StockCount():
        await self._count_stock(event)
      case Depreciation(year=year):
        await self.doors.write("gnubok_post_annual_depreciation", {"fiscal_period_id": self.fiscal_periods[year]})
      case CorporateTax(date=day, year=year):
        tax = self.key.corporate_tax[year]
        await self._voucher(day, f"Bolagsskatt {year}", [{"account_number": "8910", "debit_amount": tax}, {"account_number": "2512", "credit_amount": tax}])
      case YearEnd(year=year):
        await self.doors.write("gnubok_run_year_end", {"fiscal_period_id": self.fiscal_periods[year]})
      case AnnualReport(year=year):
        period = {"fiscal_period_id": self.fiscal_periods[year]}
        await self.doors.write("gnubok_update_arsredovisning_narrative", {**period, **_ANNUAL_REPORT_TEXTS})
        await self.doors.write("gnubok_update_arsredovisning_compliance", {**period, **_ANNUAL_REPORT_ANSWERS})
      case CorporateTaxPaid(date=day, year=year):
        tax, pension = self.key.corporate_tax[year], self.key.pension_tax.get(year, 0)
        lines: list[Args] = [{"account_number": "2512", "debit_amount": tax}]
        if pension > 0:
          lines.append({"account_number": "2514", "debit_amount": pension})
        await self._bank_voucher(day, f"Slutlig skatt {year}", -(tax + pension), lines)
      case _:
        raise TypeError(f"no such event: {event!r}")


def _silent(_: str) -> None:
  pass


async def build_sim_company(
  plan: SimPlan, key: AnswerKey, *, sessions: Sessions, user_id: UUID, until: str | None = None, on_progress: Callable[[str], None] = _silent
) -> SimState:
  """`until`: stop after this date, to look at a company partway through its life."""
  started = time.monotonic()
  with sim_clock(SIM_COMPANY.first_day) as set_sim_day:
    await ensure_payroll_years(sessions)
    company_id = await create_sim_company(sessions, user_id)
    player = _Player(SimDoors(sessions, company_id, user_id), key)
    await player.set_up(plan)
    played = 0
    for event in plan.events:
      if until and event.date > until:
        break
      set_sim_day(event.date)
      try:
        await player.play(event)
      except Exception as error:
        raise SimRefusal(f"{event.date} {event.type}: {error}\n{json.dumps(asdict(event), ensure_ascii=False)}") from error
      played += 1
      if played % 100 == 0:
        on_progress(f"{played} of {len(plan.events)} events, at {event.date}")

  return SimState(
    seed=plan.seed,
    scale=plan.scale,
    company_id=str(company_id),
    user_id=str(user_id),
    fiscal_periods=player.fiscal_periods,
    salary_runs=player.salary_runs,
    events=played,
    until=until,
    seconds=round(time.monotonic() - started),
  )
