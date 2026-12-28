"""The measure registry's contract (port of src/lib/measures/types.ts; registry.py serves the measures).

A measure is one figure an agent is asked about ("hur mycket moms ska jag betala?", "vad har jag i kundfordringar?")
defined once: a stable id, a definition in words, the dimension it is measured over, the report it must equal, a
computation that delegates to that report, and an explanation that lists what the figure adds, down to the journal lines
or documents. A measure that cannot be computed refuses with a typed code and a Swedish sentence (MeasureRefusal); it never
answers a zero it did not compute. Amounts are Decimal; ids and dates are strings, as the doors answer them."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, NamedTuple, NotRequired, TypedDict, TypeGuard, get_args
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

# Public ids: agents and integrations store them, so an id is never renamed, reused or given another meaning.
type MeasureId = Literal[
  "vat_payable",
  "accounts_receivable",
  "accounts_payable",
  "bank_balance",
  "liquid_funds",
  "result_to_date",
  "net_revenue",
  "operating_expenses",
  "unpaid_customer_invoices",
  "unpaid_supplier_invoices",
]
MEASURE_IDS: tuple[MeasureId, ...] = get_args(MeasureId.__value__)

# period: a date range inside one fiscal period; default the fiscal period that contains today.
# as_of: a balance date; default today.
# vat_period: a momsperiod. Required: there is no safe default for which declaration is meant.
type MeasureDimension = Literal["period", "as_of", "vat_period"]
type VatPeriodType = Literal["monthly", "quarterly", "yearly"]


def is_measure_id(value: object) -> TypeGuard[MeasureId]:
  return isinstance(value, str) and value in MEASURE_IDS


class MeasureParams(TypedDict, total=False):
  """Every parameter a door accepts. A measure takes the ones its dimension names."""

  period_id: str
  from_date: str
  to_date: str
  as_of_date: str
  period_type: VatPeriodType
  year: int
  period: int


MEASURE_PARAM_KEYS = ("period_id", "from_date", "to_date", "as_of_date", "period_type", "year", "period")

# The parameters each dimension accepts. Any other is refused, never ignored.
DIMENSION_PARAMS: Mapping[MeasureDimension, tuple[str, ...]] = {
  "period": ("period_id", "from_date", "to_date"),
  "as_of": ("as_of_date",),
  "vat_period": ("period_type", "year", "period", "period_id"),
}


class MeasureFiscalPeriod(TypedDict):
  id: str
  name: str
  period_start: str
  period_end: str


@dataclass(frozen=True, slots=True)
class PeriodScope:
  """A range inside one fiscal period. `from_date` and `to_date` are as the caller sent them (the report takes the same);
  None is the period's own bound."""

  fiscal_period: MeasureFiscalPeriod
  from_date: str | None
  to_date: str | None


@dataclass(frozen=True, slots=True)
class AsOfScope:
  """A balance date. `live` is today: the state the screens show without a date."""

  as_of: str
  live: bool


@dataclass(frozen=True, slots=True)
class VatPeriodScope:
  period_type: VatPeriodType
  year: int
  period: int
  fiscal_period_id: str | None


type ResolvedScope = PeriodScope | AsOfScope | VatPeriodScope


class MeasureEquals(TypedDict):
  """Which report the measure must equal, and where a person or agent reads it."""

  report: str
  figure: str
  """The figure in that report's answer the measure equals."""
  v1_path: str
  """The v1 report endpoint, relative to /api/v1/companies/{companyId}."""
  mcp_tool: str


class MeasureCaveat(TypedDict):
  code: str
  message_sv: str
  message_en: str


class MeasurePeriod(TypedDict):
  start: str
  end: str
  fiscal_period_id: str | None


class MeasureComputation(TypedDict):
  value: Decimal
  count: int | None
  """Number of documents behind the value, for the invoice measures."""
  as_of: str
  """The date the value holds at: the balance date or the range end."""
  period: MeasurePeriod
  caveats: list[MeasureCaveat]
  data_status: dict[str, Any] | None
  """The report's own trust signals over the same range; None where none applies."""


class MeasureContributor(TypedDict):
  """One item the figure adds: an account, a customer or a supplier. `amount` is signed, in the value's unit."""

  kind: Literal["account", "customer", "supplier"]
  account_number: NotRequired[str]
  customer_id: NotRequired[str]
  supplier_id: NotRequired[str]
  handle: NotRequired[str]
  name: str
  amount: Decimal
  ruta: NotRequired[str]
  """VAT: the ruta the account lands in."""
  role: NotRequired[str]
  """The account role the account answers for the company's jurisdiction."""
  cash_account_id: NotRequired[str]
  opening_balance: NotRequired[Decimal]
  """Balance measures: the part of `amount` carried in at the fiscal year's start (ingående balans)."""


class MeasureJournalLine(TypedDict):
  journal_entry_id: str
  handle: str | None
  voucher_series: str
  voucher_number: int
  date: str
  account_number: str
  description: str
  debit: Decimal
  credit: Decimal


class MeasureDocument(TypedDict):
  """One open invoice behind an invoice measure."""

  invoice_id: NotRequired[str]
  supplier_invoice_id: NotRequired[str]
  handle: str | None
  number: str | None
  customer_id: NotRequired[str]
  supplier_id: NotRequired[str]
  counterparty_name: str
  invoice_date: str
  due_date: str
  days_overdue: int
  currency: str
  outstanding: Decimal
  outstanding_sek: Decimal | None
  """None when a foreign-currency invoice has no rate: not in the value."""


class JournalLineDrilldown(TypedDict):
  kind: Literal["journal_lines"]
  items: list[MeasureJournalLine]


class DocumentDrilldown(TypedDict):
  kind: Literal["invoices", "supplier_invoices"]
  items: list[MeasureDocument]


class MeasureBreakdown(NamedTuple):
  """What a measure's explanation answers before paging. A `problem` says, in English for the agent, what did not add up:
  the figure stands (it is the report's), the breakdown names what it could not tie out."""

  contributors: list[MeasureContributor]
  drilldown: JournalLineDrilldown | DocumentDrilldown
  problems: list[str]


@dataclass(frozen=True, slots=True)
class MeasureContext:
  """Who asks, for which company."""

  session: AsyncSession
  company_id: UUID | str


class MeasureComputed[Source](NamedTuple):
  """A computation with the report it read, which the explanation reuses instead of reading it again."""

  result: MeasureComputation
  source: Source


@dataclass(frozen=True, slots=True)
class MeasureDefinition[Scope: ResolvedScope, Source]:
  """One measure. `Source` is the report the computation read (the trial balance rows, the momsdeklaration, the
  reskontra): explain() takes it, so an explanation describes the very figure that was answered."""

  id: MeasureId
  name_sv: str
  name_en: str
  definition: str
  """Precise definition in English: what is summed, over which accounts or documents, on what basis."""
  definition_sv: str
  dimension: MeasureDimension
  equals: MeasureEquals
  compute: Callable[[MeasureContext, Scope], Awaitable[MeasureComputed[Source]]]
  explain: Callable[[MeasureContext, Scope, MeasureComputed[Source]], Awaitable[MeasureBreakdown]]
  unit: Literal["SEK"] = "SEK"


type AnyMeasureDefinition = MeasureDefinition[Any, Any]

type MeasureRefusalCode = Literal[
  "MEASURE_NOT_FOUND",
  "MEASURE_PARAMETER_NOT_ACCEPTED",
  "MEASURE_PERIOD_REQUIRED",
  "MEASURE_PERIOD_NOT_FOUND",
  "MEASURE_RANGE_INVALID",
  "MEASURE_ACCOUNT_ROLE_UNAVAILABLE",
  "MEASURE_SOURCE_FAILED",
]


class MeasureRefusal(Exception):
  """A measure that cannot be computed. Raised inside the registry and turned into a coded failure at its edge."""

  def __init__(self, code: MeasureRefusalCode, message_sv: str, details: Mapping[str, Any] | None = None) -> None:
    super().__init__(message_sv)
    self.code: MeasureRefusalCode = code
    self.message_sv = message_sv
    self.details = dict(details or {})
