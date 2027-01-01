"""What an executor answers, and the refusals several of them share (from src/lib/pending-operations/commit.ts)."""

from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NotRequired, TypedDict
from uuid import UUID

import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message
from api.agent.pending.errors import PartialCommitError
from api.bookkeeping.actor_context import CommitActor
from api.bookkeeping.service import is_bookkeeping_error
from api.common.js_error import error_message
from api.common.structured_errors import get_error_entry
from api.common.zod import safe_parse
from api.companies.accounting_method import AccountingMethod, SettingsRead, check_accounting_method
from api.companies.entity_type import EntityType, resolve_company_entity_type
from api.invoices.sale_first import SaleFirstRefusal
from api.reconciliation import db

log = structlog.get_logger("pending-operations/commit")

type Params = Mapping[str, Any]


class ExecutorResult(TypedDict, total=False):
  """ExecutorResult, with the TS's keys (the shape of the categorize core's result)."""

  data: NotRequired[Any]
  error: NotRequired[str]
  errorCode: NotRequired[str]
  """The structured error code of `error`, answered as `code` and persisted in result_data.error_code."""
  status: NotRequired[int]
  partialPostedIds: NotRequired[dict[str, str]]
  """What the executor already posted before the failure in `error`: the operation lands in 'failed_partial' instead of 'rejected' and keeps
  these ids in result_data.posted_ids (issue #842)."""
  returnToPending: NotRequired[bool]
  """The refusal came before any side effect and is about this moment only: the operation goes back to 'pending'."""


@dataclass(frozen=True, slots=True)
class Approval:
  """One approval as its executor sees it."""

  session: AsyncSession
  user_id: UUID
  """The approver."""
  company_id: UUID
  operation: Mapping[str, Any]
  """The pending_operations row."""
  actor: CommitActor | None = None
  """Who approved (the TS's opts.actor), with the key's own ceiling."""
  commit_method: str | None = None
  user_email: str | None = None
  acknowledged_warnings: Sequence[str] | None = None
  """The booking-time warnings of a staged voucher the person has read and confirmed."""
  duplicate_review: Mapping[str, str] | None = None
  attest_decisions: Any = None

  @property
  def id(self) -> str:
    return str(self.operation["id"])

  @property
  def params(self) -> dict[str, Any]:
    return self.operation.get("params") or {}


async def in_savepoint[T](approval: Approval, work: Awaitable[T]) -> T:
  """`work`, undone when it raises: an executor that answers a thrown error must leave a transaction that can still record it. A partial commit
  keeps what it posted."""
  async with approval.session.begin_nested():
    try:
      return await work
    except PartialCommitError as err:
      partial = err
  raise partial


def message_sv(code: str, fallback: str | None = None) -> str:
  """`getErrorEntry(code)?.message_sv ?? fallback`, the code itself when no other fallback is given."""
  entry = get_error_entry(code)
  return entry.message_sv if entry else code if fallback is None else fallback


def registry_refusal(code: str, *, status: int = 400, fallback: str | None = None, data: Any = None) -> ExecutorResult:
  """A registered refusal: its Swedish text, its code and its http status (`status` for an unregistered code)."""
  entry = get_error_entry(code)
  result: ExecutorResult = {"error": message_sv(code, fallback), "errorCode": code, "status": entry.http_status if entry else status}
  if data:
    result["data"] = data
  return result


def thrown_message(err: BaseException) -> str:
  """`err.message`: a database error's is the server's own."""
  return db_message(err) if isinstance(err, DBAPIError) else error_message(err)


def fail_unless_bookkeeping_error(err: BaseException, fallback: str, status: int) -> ExecutorResult:
  """failUnlessBookkeepingError: a BookkeepingError is raised again, so the dispatcher maps it to a structured code; anything else is a plain
  failure with the executor's fallback text and status."""
  if is_bookkeeping_error(err):
    raise err
  return {"error": thrown_message(err) or fallback, "status": status}


def sale_first_refusal_result(refusal: SaleFirstRefusal) -> ExecutorResult:
  """saleFirstRefusalResult: a refusal of the sale a settlement books first, with the Bokför step's own code and details.sale_first. A typed
  bookkeeping error propagates to the dispatcher."""
  if refusal.error:
    raise refusal.error
  return registry_refusal(refusal.code, data=refusal.details)


def exchange_rate_retry_later() -> ExecutorResult:
  """exchangeRateRetryLater: a temporary Riksbanken refusal, before any write. Nothing is wrong with the operation, so the same approval works
  a minute later."""
  return {
    **registry_refusal(
      "FX_RATE_TEMPORARILY_UNAVAILABLE",
      status=503,
      fallback="Riksbanken svarar inte just nu, så växelkursen kunde inte hämtas. Inget har bokförts och åtgärden ligger kvar: godkänn den igen om en stund.",
    ),
    "returnToPending": True,
  }


def customer_missing_result() -> ExecutorResult:
  """customerMissingResult: a draft without a customer (crm#263), refused before anything changes."""
  return registry_refusal("INVOICE_CUSTOMER_MISSING", status=409, fallback="Fakturan saknar kund.")


def accounting_method_refusal(code: str) -> ExecutorResult:
  """accountingMethodRefusal: an unreadable accounting method; side-effect free, so the operation stays pending."""
  return {
    **registry_refusal(code, status=503, fallback="Företagets bokföringsmetod kunde inte läsas, så inget bokfördes."),
    "returnToPending": True,
  }


@dataclass(frozen=True, slots=True)
class BookingContext:
  accounting_method: AccountingMethod
  entity_type: EntityType


async def company_settings_read(session: AsyncSession, company_id: UUID, columns: str) -> SettingsRead:
  async def read() -> dict[str, Any] | None:
    return await db.one(session, f"SELECT {columns} FROM company_settings WHERE company_id = :c", {"c": company_id})

  row, error = await db.attempt(session, read)
  return SettingsRead(data=row, error=error)


async def load_booking_context(session: AsyncSession, company_id: UUID) -> BookingContext | ExecutorResult:
  """loadBookingContext: the company's accounting method and entity type. Fails closed (accounted#58): a missing row or a failed read hands the
  operation back to 'pending' instead of booking under a guessed faktureringsmetoden."""
  read = await company_settings_read(session, company_id, "accounting_method, entity_type")
  method = check_accounting_method(read)
  if not method.ok or method.accounting_method is None:
    return accounting_method_refusal(method.code or "ACCOUNTING_METHOD_UNREADABLE")
  hint = read.data.get("entity_type") if read.data else None
  return BookingContext(method.accounting_method, await resolve_company_entity_type(session, company_id, hint))


def first_issue_refusal(error: Any, *, code: str | None = "VALIDATION_ERROR", root: str = "params") -> ExecutorResult:
  """`Invalid <path>: <message>` of a schema's first issue. `root` names an issue with no path (an unknown key, a cross-field rule): "params"
  where the TS has `join('.') || 'params'`, "" where it has `join('.') ?? 'params'`, which never falls back on an empty path."""
  issue = error.issues[0] if error and error.issues else None
  path = (".".join(str(part) for part in issue.path) or root) if issue else "params"
  result: ExecutorResult = {"error": f"Invalid {path}: {issue.message if issue else 'validation failed'}", "status": 400}
  if code:
    result["errorCode"] = code
  return result


def parse_staged(schema: Any, params: Any, *, code: str | None = "VALIDATION_ERROR", root: str = "params") -> tuple[Any, ExecutorResult | None]:
  """The staged params through `schema` again at the commit boundary: a tampered row must not reach the books with fields the staging tool
  never accepted. The parsed value, or the refusal naming the first issue (first_issue_refusal)."""
  parsed = safe_parse(schema, params)
  return (parsed.data, None) if parsed.success else (None, first_issue_refusal(parsed.error, code=code, root=root))


def string_list(value: Any) -> list[str]:
  """`Array.isArray(value) ? value.filter((id) => typeof id === 'string') : []`."""
  return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


async def read_row(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> tuple[dict[str, Any] | None, DBAPIError | None]:
  """`const { data, error } = await supabase.from(...).maybeSingle()`."""
  return await db.attempt(session, lambda: db.one(session, sql, params))
