"""The reads of the liquidity forecast's adapters: rows as PostgREST's JSON objects, but the times a payment is compared on stay
datetimes."""

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Select, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.models.banking import CashAccount
from api.models.integrations_core import ExtensionData
from api.models.invoicing import RecurringInvoiceSchedule, RecurringInvoiceScheduleItem, RecurringInvoiceScheduleStatus
from api.models.parties import Customer
from api.models.platform import CashForecastRow, CashForecastRowStatus, PaymentOrder, PaymentOrderBatch, PaymentOrderStatus
from api.models.salary import Employee, SalaryRun, SalaryRunStatus
from api.models.tax import SkattekontoTransaction, SkattekontoTransactionStatus
from api.models.tenancy import CompanySettings
from api.reports.forecast_types import ForecastWindow

_ORDER_COLUMNS = (
  PaymentOrder.id,
  PaymentOrder.purpose,
  PaymentOrder.status,
  PaymentOrder.amount,
  PaymentOrder.currency,
  PaymentOrder.requested_execution_date,
  PaymentOrder.supplier_invoice_id,
  PaymentOrder.salary_run_id,
  PaymentOrder.cash_account_id,
  PaymentOrder.payee_name,
  PaymentOrder.reference,
)
_ORDER_LIMIT = 1000

_RUN_COLUMNS = (
  SalaryRun.id,
  SalaryRun.period_year,
  SalaryRun.period_month,
  SalaryRun.payment_date,
  SalaryRun.status,
  SalaryRun.total_net,
  SalaryRun.total_tax,
  SalaryRun.total_avgifter,
  SalaryRun.is_correction,
)
_COMPLETED_RUNS = (SalaryRunStatus.APPROVED, SalaryRunStatus.PAID, SalaryRunStatus.BOOKED)

_TAX_SETTINGS = (
  CompanySettings.vat_registered,
  CompanySettings.moms_period,
  CompanySettings.vat_taxable_base_over_40m,
  CompanySettings.preliminary_tax_monthly,
  CompanySettings.preliminary_tax_first_due_date,
)


def _day(iso: str) -> Any:
  return func.to_date(iso, "YYYY-MM-DD")


class ForecastRepository:
  def __init__(self, session: AsyncSession, company_id: UUID | str) -> None:
    self.session = session
    self.company_id = UUID(str(company_id))

  async def _rows(self, query: Select[Any]) -> list[dict[str, Any]]:
    return [pg_row(row) for row in (await self.session.execute(query)).mappings()]

  async def cash_accounts(self) -> list[dict[str, Any]]:
    columns = (CashAccount.id, CashAccount.name, CashAccount.ledger_account, CashAccount.currency)
    balance = (CashAccount.balance, CashAccount.balance_updated_at, CashAccount.enabled, CashAccount.kind)
    return await self._rows(select(*columns, *balance).where(CashAccount.company_id == self.company_id))

  async def open_forecast_rows(self, window: ForecastWindow) -> list[dict[str, Any]]:
    query = (
      select(
        CashForecastRow.id,
        CashForecastRow.expected_date,
        CashForecastRow.amount,
        CashForecastRow.direction,
        CashForecastRow.category,
        CashForecastRow.confidence,
        CashForecastRow.invoice_id,
        CashForecastRow.supplier_invoice_id,
        CashForecastRow.external_source,
        CashForecastRow.note,
      )
      .where(
        CashForecastRow.company_id == self.company_id,
        CashForecastRow.status == CashForecastRowStatus.OPEN,
        CashForecastRow.expected_date.between(_day(window["today"]), _day(window["end"])),
      )
      .order_by(CashForecastRow.expected_date, CashForecastRow.id)
    )
    return await self._rows(query)

  async def past_open_forecast_rows(self, today: str) -> int:
    """How many open rows lie before today. A row linked to an invoice yields to it whatever its date: nothing to cancel."""
    query = (
      select(func.count())
      .select_from(CashForecastRow)
      .where(
        CashForecastRow.company_id == self.company_id,
        CashForecastRow.status == CashForecastRowStatus.OPEN,
        CashForecastRow.invoice_id.is_(None),
        CashForecastRow.supplier_invoice_id.is_(None),
        CashForecastRow.expected_date < _day(today),
      )
    )
    return (await self.session.execute(query)).scalar_one()

  async def live_payment_orders(self, statuses: Sequence[PaymentOrderStatus]) -> list[dict[str, Any]]:
    """The orders on their way, each with its signing."""
    batch = and_(PaymentOrderBatch.id == PaymentOrder.batch_id, PaymentOrderBatch.company_id == PaymentOrder.company_id)
    query = (
      select(
        *_ORDER_COLUMNS, PaymentOrder.executed_at, PaymentOrder.matched_at, PaymentOrderBatch.id, PaymentOrderBatch.status, PaymentOrderBatch.signing_started_at
      )
      .outerjoin(PaymentOrderBatch, batch)
      .where(PaymentOrder.company_id == self.company_id, PaymentOrder.status.in_(statuses))
      .order_by(PaymentOrder.requested_execution_date)
      .limit(_ORDER_LIMIT)
    )
    orders = []
    for *columns, executed_at, matched_at, batch_id, batch_status, started_at in await self.session.execute(query):
      signing = {"status": batch_status, "signing_started_at": started_at} if batch_id else None
      orders.append(_order(columns, executed_at, matched_at, signing))
    return orders

  async def executed_payment_orders(self, since: datetime) -> list[dict[str, Any]]:
    """The orders the bank executed from `since` on. Their signing is over: only an order on its way reads it."""
    query = (
      select(*_ORDER_COLUMNS, PaymentOrder.executed_at, PaymentOrder.matched_at)
      .where(PaymentOrder.company_id == self.company_id, PaymentOrder.status == PaymentOrderStatus.EXECUTED, PaymentOrder.executed_at >= since)
      .order_by(PaymentOrder.requested_execution_date)
      .limit(_ORDER_LIMIT)
    )
    return [_order(columns, executed_at, matched_at, None) for *columns, executed_at, matched_at in await self.session.execute(query)]

  async def active_recurring_schedules(self) -> list[dict[str, Any]]:
    schedule = RecurringInvoiceSchedule
    query = (
      select(
        schedule.id,
        schedule.name,
        schedule.day_of_month,
        schedule.interval_months,
        schedule.payment_terms_days,
        schedule.currency,
        schedule.next_run_date,
        Customer.name.label("customer_name"),
        Customer.customer_type,
        Customer.vat_number_validated,
        Customer.country,
      )
      .join(Customer, Customer.id == schedule.customer_id)
      .where(schedule.company_id == self.company_id, schedule.status == RecurringInvoiceScheduleStatus.ACTIVE)
      .order_by(schedule.created_at, schedule.id)
    )
    item = RecurringInvoiceScheduleItem
    items: dict[UUID, list[dict[str, Any]]] = defaultdict(list)
    lines = (
      select(item.schedule_id, item.line_type, item.quantity, item.unit_price, item.vat_rate)
      .join(schedule, schedule.id == item.schedule_id)
      .where(schedule.company_id == self.company_id, schedule.status == RecurringInvoiceScheduleStatus.ACTIVE)
      .order_by(item.sort_order, item.id)
    )
    for row in await self._rows(lines):
      items[row.pop("schedule_id")].append(row)
    schedules = []
    for row in await self._rows(query):
      customer = {"name": row.pop("customer_name"), **{key: row.pop(key) for key in ("customer_type", "vat_number_validated", "country")}}
      schedules.append({**row, "customer": customer, "items": items[row["id"]]})
    return schedules

  async def vat_registered(self) -> bool | None:
    return await self.session.scalar(select(CompanySettings.vat_registered).where(CompanySettings.company_id == self.company_id))

  async def salary_runs_paid_from(self, since: str) -> list[dict[str, Any]]:
    query = select(*_RUN_COLUMNS).where(SalaryRun.company_id == self.company_id, SalaryRun.payment_date >= _day(since))
    return await self._rows(query.order_by(SalaryRun.payment_date, SalaryRun.id))

  async def latest_paying_salary_run(self) -> dict[str, Any] | None:
    """The latest approved, paid or booked run that paid anything, corrections aside."""
    query = select(*_RUN_COLUMNS).where(
      SalaryRun.company_id == self.company_id, SalaryRun.status.in_(_COMPLETED_RUNS), SalaryRun.is_correction.is_(False), SalaryRun.total_net > 0
    )
    rows = await self._rows(query.order_by(SalaryRun.payment_date.desc(), SalaryRun.id).limit(1))
    return rows[0] if rows else None

  async def active_employees(self) -> list[dict[str, Any]]:
    pay = (Employee.salary_type, Employee.monthly_salary, Employee.employment_degree)
    query = select(Employee.id, *pay, Employee.employment_start, Employee.employment_end)
    return await self._rows(query.where(Employee.company_id == self.company_id, Employee.is_active.is_(True)))

  async def salary_pay_day(self) -> int | None:
    return await self.session.scalar(select(CompanySettings.salary_pay_day).where(CompanySettings.company_id == self.company_id))

  async def tax_settings(self) -> dict[str, Any]:
    rows = await self._rows(select(*_TAX_SETTINGS).where(CompanySettings.company_id == self.company_id))
    return rows[0] if rows else {column.key: None for column in _TAX_SETTINGS}

  async def skattekonto_snapshot(self) -> Any:
    """What the last sync of the skattekonto stored: {saldo, fetchedAt}, or None for a company that does not sync it."""
    return await self.session.scalar(
      select(ExtensionData.value).where(
        ExtensionData.company_id == self.company_id, ExtensionData.extension_id == "skatteverket", ExtensionData.key == "skattekonto_balance_snapshot"
      )
    )

  async def upcoming_skattekonto_rows(self) -> list[Any]:
    """Skatteverket's own debits and credits to come: {due_date, amount, text}."""
    row = SkattekontoTransaction
    query = (
      select(
        func.coalesce(row.forfallodatum, row.transaktionsdatum).label("due_date"),
        row.belopp_skatteverket.label("amount"),
        row.transaktionstext.label("text"),
      )
      .where(row.company_id == self.company_id, row.status == SkattekontoTransactionStatus.UPCOMING)
      .order_by(row.transaktionsdatum, row.id)
    )
    return await self._rows(query)


def _order(columns: Sequence[Any], executed_at: datetime | None, matched_at: datetime | None, signing: dict[str, Any] | None) -> dict[str, Any]:
  row = pg_row({column.key: value for column, value in zip(_ORDER_COLUMNS, columns, strict=True)})
  return {**row, "executed_at": executed_at, "matched_at": matched_at, "signing": signing}
