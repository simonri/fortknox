"""The unexplained queue's contract (port of src/lib/unexplained/types.ts, reconciliation.api.06, ported early by
reconciliation.api.05).

A check is a difference that should be zero (or a list that should be empty) defined once: a stable id, a definition in
words and the rule it rests on, the two figures it compares and the report each is read from, a tolerance, and an
explanation that names the items behind the difference with typed handles. Every check answers one result per subject
(the company, one bank account, one momsperiod):

  ok           the figures agree within the tolerance;
  unexplained  they do not, and the difference is in the queue;
  cannot_check the check could not be run, with a typed reason. A check that cannot run never answers ok.

Read-only: nothing here writes. The operation registry (lib/operations/unexplained.ts) serves it over v1 REST and MCP,
and the agent briefing carries a compact count. The dicts carry the TS objects' keys: an optional key (NotRequired) is
left out where the TS left it undefined.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict, get_args

from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
  from api.reconciliation.unexplained.shared import CompanyFacts

# Stable check ids. Neutral English snake_case, public: agents and integrations store them, so an id is never renamed,
# reused or given another meaning. Add a check with a new id.
type CheckId = Literal[
  "receivables_vs_ledger",
  "payables_vs_ledger",
  "bank_balance_vs_bank",
  "skattekonto_vs_skatteverket",
  "vat_declared_not_settled",
  "unbooked_bank_lines_overdue",
]

CHECK_IDS: tuple[CheckId, ...] = get_args(CheckId.__value__)


def is_check_id(value: object) -> bool:
  return isinstance(value, str) and value in CHECK_IDS


type CheckStatus = Literal["ok", "unexplained", "cannot_check"]
type PeriodType = Literal["monthly", "quarterly", "yearly"]


class CheckSubject(TypedDict):
  """What a result is about: the company (kind only), a bank account or a VAT period."""

  kind: Literal["company", "bank_account", "vat_period"]
  # bank_account
  cash_account_id: NotRequired[str]
  handle: NotRequired[str | None]
  account_number: NotRequired[str]
  name: NotRequired[str]
  # vat_period
  period_type: NotRequired[PeriodType]
  year: NotRequired[int]
  period: NotRequired[int]
  start: NotRequired[str]
  end: NotRequired[str]
  label: NotRequired[str]


# Why a check could not run. Not an error: an answer, listed beside the queue.
type CheckRefusalCode = Literal[
  # Kontantmetoden: open invoices are not on the receivables or payables account until the bokslut.
  "CASH_METHOD",
  # No fiscal period in the books covers the date the check is read at.
  "NO_FISCAL_PERIOD",
  # The company's jurisdiction pack has no account for a role the check needs.
  "ACCOUNT_ROLE_UNAVAILABLE",
  # Foreign-currency invoices without an exchange rate: the register total is incomplete.
  "FX_RATE_MISSING",
  # The bank has reported no balance for the account (manual or file-fed account, or never synced).
  "NO_BANK_BALANCE",
  # The account is kept in another currency than the ledger: the two balances are not comparable.
  "FOREIGN_CURRENCY_ACCOUNT",
  # Several bank accounts book on one ledger account: no single balance to compare with.
  "SHARED_LEDGER_ACCOUNT",
  # No Skatteverket connection and no skattekonto rows.
  "SKATTEKONTO_NOT_CONNECTED",
  # Skattekonto rows exist but Skatteverket's saldo has never been fetched.
  "NO_SKATTEVERKET_BALANCE",
  # The company is not registered for VAT.
  "NOT_VAT_REGISTERED",
  # No momsperiod is recorded as declared, so there is nothing known to be settled.
  "NO_DECLARED_PERIODS",
  # A source could not be read. `retryable` says whether trying again may help.
  "SOURCE_FAILED",
]


class CheckRefusal(TypedDict):
  code: CheckRefusalCode
  message_sv: str
  message_en: str
  # SOURCE_FAILED only: a transient failure (timeout, dropped connection) worth one retry.
  retryable: NotRequired[bool]
  details: NotRequired[dict[str, Any]]


class CheckSource(TypedDict):
  """Where a compared figure is read, so a person can see the same number."""

  # The report or register, as the product names it.
  report: str
  # The v1 endpoint, relative to /api/v1/companies/{companyId}; None when there is none.
  v1_path: str | None
  # The MCP tool that answers the same figure.
  mcp_tool: str
  # The screen in the app.
  screen: str | None


class CheckSide(TypedDict):
  """One of the two figures a check compares."""

  key: str
  label_sv: str
  label_en: str
  # In the check's unit; None when it could not be read.
  amount: Decimal | None
  source: CheckSource


class CheckNextAction(TypedDict):
  """What fixes it: the tool or screen that resolves this kind of difference."""

  message_sv: str
  tool: str
  # Arguments for `tool` when they follow from the subject.
  arguments: NotRequired[dict[str, Any]]
  screen: str


class CheckRun[S](TypedDict):
  """One run of a check over one subject. `source` is what the run read (the report object, the reconciliation status),
  which the explanation reuses so it describes the very difference that was answered."""

  subject: CheckSubject
  status: CheckStatus
  # Signed, in the check's unit (the definition says which side is subtracted); None when not computed.
  difference: Decimal | None
  # The date the comparison holds at.
  as_of: str
  # One Swedish sentence for the queue.
  summary_sv: str
  sides: list[CheckSide]
  refusal: CheckRefusal | None
  # Extra facts worth one glance (cutoff dates, counts); small.
  facts: NotRequired[dict[str, Any]]
  source: S | None


class CheckPart(TypedDict):
  """One line of the bridge from the difference to its parts."""

  key: str
  label_sv: str
  label_en: str
  # Signed contribution to the difference.
  amount: Decimal
  count: int


class CheckItem(TypedDict):
  """One item behind a part, with the typed handle of its record."""

  part: str
  item_type: Literal["invoice", "supplier_invoice", "journal_line", "transaction", "skattekonto_transaction", "vat_account"]
  invoice_id: NotRequired[str]
  supplier_invoice_id: NotRequired[str]
  journal_entry_id: NotRequired[str]
  transaction_id: NotRequired[str]
  skattekonto_transaction_id: NotRequired[str]
  account_number: NotRequired[str]
  # Typed handle (inv_, sinv_, je_, txn_), accepted wherever the id is; None for records without one.
  handle: str | None
  date: str | None
  # Invoice number, voucher number or text: what a person recognises.
  label: str
  # Signed contribution to the difference, in the check's unit.
  amount: Decimal
  currency: NotRequired[str]
  # Count checks: the record's own amount, in `currency` (a bank transaction's amount, positive = in).
  record_amount: NotRequired[Decimal]
  # unbooked_bank_lines_overdue: days since the last day the row could have been booked.
  days_past_deadline: NotRequired[int]


class CheckBreakdown(TypedDict):
  """What an explanation answers before paging."""

  parts: list[CheckPart]
  items: list[CheckItem]
  # Difference minus the parts: what the items do not name. None when there is no difference to explain.
  residual: Decimal | None
  # True when the parts account for the difference within the tolerance.
  reconciles: bool
  # Why not, or what else bears on it, in English, for the agent.
  note: NotRequired[str]
  # The fix when the parts show the check's own next_action does not apply (it names the usual cause). Taken as is,
  # arguments complete for its tool.
  next_action: NotRequired[CheckNextAction]


@dataclass(slots=True)
class CheckContext:
  """Who asks, for which company, and on which day. Every door builds one."""

  session: AsyncSession
  company_id: str
  # The Stockholm calendar date the queue is read on.
  today: str
  # shared.company_facts' memo (the TS keyed a WeakMap by the context).
  facts: "CompanyFacts | None" = field(default=None, repr=False)


class CheckSubjectParams(TypedDict, total=False):
  """The subject parameters an explanation takes for a check with several subjects."""

  cash_account_id: str
  period_type: PeriodType
  year: int
  period: int


SUBJECT_PARAM_KEYS = ("cash_account_id", "period_type", "year", "period")


@dataclass(frozen=True, slots=True, kw_only=True)
class CheckDefinition[S]:
  """One check. `S` is the source object its run read, handed to explain() so an explanation describes the difference
  that was answered."""

  id: CheckId
  name_sv: str
  name_en: str
  # Precise definition in English: which figure minus which, read how, and what zero means.
  definition: str
  # The same in Swedish, for a person.
  definition_sv: str
  # Why it should be zero: the rule it rests on (law, BFNAR, the closing routine).
  basis: str
  unit: Literal["SEK", "count"]
  # The largest difference that is still ok, in the unit.
  tolerance: Decimal
  subject_kind: Literal["company", "bank_account", "vat_period"]
  # The figures compared, in the order of the subtraction.
  compares: tuple[CheckSource, ...]
  next_action: CheckNextAction
  run: Callable[[CheckContext], Awaitable[list[CheckRun[S]]]]
  explain: Callable[[CheckContext, CheckRun[S]], Awaitable[CheckBreakdown]]


type AnyCheckDefinition = CheckDefinition[Any]

type UnexplainedErrorCode = Literal[
  "UNEXPLAINED_CHECK_NOT_FOUND",
  "UNEXPLAINED_PARAMETER_NOT_ACCEPTED",
  "UNEXPLAINED_SUBJECT_REQUIRED",
  "UNEXPLAINED_SUBJECT_NOT_FOUND",
]

type Row = Mapping[str, Any]
