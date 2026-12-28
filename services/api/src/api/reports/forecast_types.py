"""The liquidity forecast's vocabulary (port of src/lib/forecast/types.ts): one flow per krona that is expected to move through the
company's bank accounts, tagged with where it comes from and how sure it is, and the projection the flows add up to.

Every amount is SEK, positive, rounded with round_ore; the direction says which way it moves. Nothing here writes: a forecast never
touches the books."""

from decimal import Decimal
from typing import Literal, TypedDict

type CashFlowKind = Literal["known", "derived", "forecast"]
"""How the forecast knows a flow. known: a document or register says the money moves (an open invoice, a payment order, an approved
salary run, a filed declaration, Skatteverket's own debit). derived: computed by rule from the books (VAT so far in an unfiled period,
salary for a month without a run, a recurring invoice not yet created). forecast: a forecast row someone wrote."""

type CashFlowSource = Literal[
  "customer_invoice",
  "supplier_invoice",
  "payment_order",
  "salary_run",
  "salary_estimate",
  "skattekonto",
  "vat",
  "agi",
  "f_skatt",
  "recurring_invoice",
  "forecast_row",
]
type CashFlowDirection = Literal["in", "out"]
type ForecastConfidence = Literal["firm", "likely", "possible"]
type CashFlowRefType = Literal[
  "invoice",
  "supplier_invoice",
  "payment_order",
  "salary_run",
  "recurring_invoice_schedule",
  "cash_forecast_row",
  "skattekonto",
  "vat_period",
  "agi_period",
]


class CashFlowRef(TypedDict):
  type: CashFlowRefType
  id: str
  """The row id, or the period label (YYYY-MM, YYYY-QN) for a tax period."""


class CashFlow(TypedDict):
  date: str
  """YYYY-MM-DD the money is expected to move."""
  direction: CashFlowDirection
  amount: Decimal
  kind: CashFlowKind
  source: CashFlowSource
  estimate: bool
  """True for a figure the engine estimated rather than read."""
  counterparty: str | None
  reference: str | None
  """Invoice number, tax period, salary period or the row's note."""
  ref: CashFlowRef | None
  confidence: ForecastConfidence | None
  """Forecast rows only."""


class ForecastCaveat(TypedDict):
  """A non-blocking note about what the forecast could not see or had to assume, in both languages."""

  code: str
  message_sv: str
  message_en: str


class ForecastOpeningAccount(TypedDict):
  cash_account_id: str | None
  ledger_account: str
  name: str | None
  balance: Decimal
  balance_updated_at: str | None
  """When the bank reported it; None for a booked balance."""


class ForecastOpening(TypedDict):
  """The balance the projection starts from. bank: what the banks reported last (cash_accounts.balance), with its age. booked: the
  booked balance of the bank accounts (the bank_balance measure), used only when no bank account has a reported balance; bank rows
  without a verifikat are not in it."""

  amount: Decimal
  source: Literal["bank", "booked", "unknown"]
  as_of: str | None
  """The oldest moment a summed bank balance is from (ISO timestamp), or the booked balance's date."""
  age_days: int | None
  """Whole days between as_of and today; None when unknown."""
  accounts: list[ForecastOpeningAccount]


class ForecastDay(TypedDict):
  date: str
  opening: Decimal
  inflow: Decimal
  outflow: Decimal
  closing: Decimal
  lowest: bool
  """The day the projection reaches its lowest closing balance."""


class ForecastWeek(TypedDict):
  iso_week: str
  """ISO 8601 week, e.g. 2026-W44."""
  start: str
  """Monday."""
  end: str
  """Sunday."""
  opening: Decimal
  inflow: Decimal
  outflow: Decimal
  closing: Decimal
  min_closing: Decimal
  """The lowest closing balance of a day in the week (from today on)."""
  lowest: bool
  """The week holds the projection's lowest point."""


class OverdueReceivable(TypedDict):
  invoice_id: str
  invoice_number: str
  customer_name: str
  due_date: str
  days_overdue: int | float
  amount: Decimal


class OverduePayable(TypedDict):
  supplier_invoice_id: str
  supplier_invoice_number: str | None
  supplier_name: str
  due_date: str
  days_overdue: int | float
  amount: Decimal


class ForecastHorizon(TypedDict):
  start: str
  end: str
  weeks: int


class ForecastLowest(TypedDict):
  date: str
  closing: Decimal
  iso_week: str


class OverdueReceivables(TypedDict):
  total: Decimal
  invoices: list[OverdueReceivable]


class OverduePayables(TypedDict):
  total: Decimal
  invoices: list[OverduePayable]


class ForecastOverdue(TypedDict):
  receivables: OverdueReceivables
  payables: OverduePayables


class CashForecast(TypedDict):
  currency: Literal["SEK"]
  today: str
  """Today in Stockholm: the first day of the projection."""
  horizon: ForecastHorizon
  opening: ForecastOpening
  days: list[ForecastDay]
  """The first 30 days, one row each (fewer when the horizon is shorter)."""
  weeks: list[ForecastWeek]
  """One row per ISO week, the current week first."""
  lowest: ForecastLowest
  """The lowest closing balance over the horizon, the earliest day on a tie."""
  closing: Decimal
  """Closing balance on the last day of the horizon."""
  flows: list[CashFlow]
  """Every flow inside the horizon, by date."""
  overdue: ForecastOverdue
  """Past their due date and not paid: listed apart, not in the projection, since nothing says when they move."""
  complete: bool
  """False when a source could not be read; its caveat says which."""
  caveats: list[ForecastCaveat]


class ForecastWindow(TypedDict):
  """The window every adapter reads: today through the last day of the last week."""

  today: str
  end: str
