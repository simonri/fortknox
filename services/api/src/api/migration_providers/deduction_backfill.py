"""The post-migration deduction step for invoices imported from Visma (port of
src/extensions/general/arcim-migration/lib/deduction-backfill.ts).

Visma invoices issued under fakturamodellen (ROT, RUT, grön teknik) were imported without their deduction, and part-paid
ones were left at sent (crm#1144). This runner finds the company's imported invoices through the migration's own source
records, fetches each one's detail from Visma (the list payload may leave out the buyers), plans it
(api.invoices.migrated_deduction_plan) and, in apply mode, writes it (api.invoices.migrated_deduction_apply).

Preview and apply run the same pass; preview writes nothing. Apply plans every invoice again from fresh provider data, and
the RPC refuses anything that moved since that plan, so what is booked is what was just checked. A run is stateless: applied
invoices plan as "already applied", and a voucher posted by a run that stopped is reused, so "Fortsätt" is simply the same
call again. Each invoice is committed as it is written, as each was in Accounted: a run that dies keeps what it finished,
and no lock is held while Visma is asked.

Refused up front: a running provider import (it is still writing the same invoices), no Visma connection or an expired one
(reconnect), and a connection to a different Visma company than the one migrated. Stops early, reporting progress: Visma's
rate limit (600 requests a minute), an expired token mid-run, a locked or closed period for today's voucher, and the time
budget.

The report is a dict under its TS keys, a field the TS left undefined absent, money as Decimal until the route answers.
"""

import asyncio
import re
import time
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, Literal
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import LedgerOperationContext, attempt
from api.bookkeeping.service import FiscalPeriodNotFoundError, TargetPeriodClosedError, TargetPeriodLockedError
from api.common.dates import today_iso_stockholm
from api.common.errors import is_period_lock_refusal
from api.invoices import migrated_deduction_apply
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES
from api.invoices.migrated_deduction_apply import DeductionApplied, DeductionRefused
from api.invoices.migrated_deduction_plan import (
  ApplyPlan,
  DoubleRequestPlan,
  MigratedDeductionPlan,
  PlanInvoice,
  PlanItem,
  ReviewPlan,
  SkipPlan,
  StatusOnlyPlan,
  plan_migrated_deduction,
)
from api.invoices.migrated_deduction_rpc import MigratedDeductionTrail
from api.logging import Logger
from api.migration_providers import consent_resolution, provider_data_fetcher
from api.migration_providers.consent_resolution import ResolvedConsent
from api.migration_providers.provider_errors import ProviderCallError, classify_provider_error
from api.migration_providers.visma_client import VismaApiError
from api.money import round_ore
from api.parties.collation import sv_numeric_key

type DeductionBackfillMode = Literal["preview", "apply"]
type DeductionBackfillRefusal = Literal["NOT_APPLICABLE", "IMPORT_RUNNING", "RECONNECT_REQUIRED", "DIFFERENT_COMPANY"]
type DeductionBackfillStopReason = Literal["rate_limited", "reconnect", "subscription", "period_locked", "accounts", "deadline"]
type DeductionBackfillBucket = Literal["apply_unpaid", "apply_partially_paid", "apply_paid", "status_only", "review", "double_request"]
"""The plan table's rows, counted and summed in kronor of deduction."""
type DeductionBackfillReport = dict[str, Any]

PROVIDER: Final = "visma"
ACTIVE_JOB_STATES: Final = ("queued", "running", "retry_wait")
FETCH_CONCURRENCY: Final = 4
"""Detail fetches in flight at once; the client's limiter keeps Visma's pace."""
_BUCKETS: Final[tuple[DeductionBackfillBucket, ...]] = ("apply_unpaid", "apply_partially_paid", "apply_paid", "status_only", "review", "double_request")
_NOT_ALPHANUMERIC = re.compile(r"[^a-z0-9]", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True, slots=True)
class DeductionBackfillContext:
  session: AsyncSession
  company_id: UUID
  user_id: UUID
  log: Logger


@dataclass(frozen=True, slots=True)
class _Connection:
  connection: ResolvedConsent
  consent_id: str
  account_key: str


@dataclass(frozen=True, slots=True)
class _Candidate:
  invoice: PlanInvoice
  invoice_date: str
  source_id: str


def _now() -> datetime:
  return datetime.now(UTC)


async def _rows(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  found = await attempt(session, sql, params)
  if found.error is not None:
    raise found.error
  return found.rows


def _empty_report(mode: DeductionBackfillMode) -> DeductionBackfillReport:
  return {
    "mode": mode,
    "complete": True,
    "stopReason": None,
    # Invoices this run had to look at, and how many it got through.
    "candidates": 0,
    "processed": 0,
    "buckets": {bucket: {"count": 0, "amount": Decimal(0)} for bucket in _BUCKETS},
    "skipped": {},
    "review": [],
    "doubleRequests": [],
    # Apply mode: what was written, and what the database refused.
    "applied": {"invoices": 0, "amount": Decimal(0), "statusRepaired": 0},
    "failures": [],
  }


async def has_visma_invoice_source(session: AsyncSession, company_id: UUID | str) -> bool:
  """Whether the step applies to this company at all: it was migrated from Visma."""
  sql = "SELECT id FROM migration_source_records WHERE company_id = CAST(:c AS uuid) AND provider = :p AND resource = 'salesInvoices' LIMIT 1"
  return bool(await _rows(session, sql, {"c": str(company_id), "p": PROVIDER}))


async def is_provider_import_running(session: AsyncSession, company_id: UUID | str) -> bool:
  sql = "SELECT id FROM migration_jobs WHERE company_id = CAST(:c AS uuid) AND state = ANY(:states) LIMIT 1"
  return bool(await _rows(session, sql, {"c": str(company_id), "states": list(ACTIVE_JOB_STATES)}))


async def _connection_for(ctx: DeductionBackfillContext, account_keys: set[str]) -> _Connection | DeductionBackfillRefusal:
  """The Visma connection that reaches the migrated company, or why none does."""
  consents = await _rows(
    ctx.session,
    "SELECT id FROM provider_consents WHERE company_id = :c AND provider = :p AND status IN (0, 1) ORDER BY created_at DESC",
    {"c": ctx.company_id, "p": PROVIDER},
  )
  saw_other_company = False
  for consent in consents:
    consent_id = str(consent["id"])
    try:
      connection = await consent_resolution.resolve_consent(ctx.session, str(ctx.company_id), consent_id)
    except Exception as error:
      code = error.code if isinstance(error, ProviderCallError) else None
      ctx.log.warning("deduction backfill: Visma connection unusable", consentId=consent_id, code=code)
      continue
    org_number = _NOT_ALPHANUMERIC.sub("", str(connection["consent"].get("org_number") or ""))
    account_key = org_number or connection.get("providerCompanyId") or ""
    if account_key in account_keys:
      return _Connection(connection, consent_id, account_key)
    saw_other_company = True
  return "DIFFERENT_COMPANY" if saw_other_company else "RECONNECT_REQUIRED"


_INVOICE_COLUMNS: Final = "id, invoice_number, invoice_date::text AS invoice_date, status, currency, total, paid_amount, deduction_total"


async def _load_candidates(ctx: DeductionBackfillContext, sources: Mapping[UUID, str], mode: DeductionBackfillMode) -> list[_Candidate]:
  session, company = ctx.session, {"c": ctx.company_id}
  open_rows = await _rows(
    session,
    f"SELECT {_INVOICE_COLUMNS} FROM invoices WHERE company_id = :c AND document_type = 'invoice' AND status = ANY(:owed) ORDER BY id",
    {**company, "owed": list(OWED_INVOICE_STATUSES)},
  )
  vouchers = await _rows(
    session,
    "SELECT id, source_id FROM journal_entries WHERE company_id = :c AND source_type = 'rot_rut_reclassification' AND status = 'posted' ORDER BY id",
    company,
  )
  voucher_by_invoice = {voucher["source_id"]: str(voucher["id"]) for voucher in vouchers}

  rows = {row["id"]: row for row in open_rows if row["id"] in sources}
  # The preview also re-reads invoices applied earlier, for the provider's view of them (sent to Skatteverket from Visma
  # since: a double request).
  if mode == "preview":
    applied = [invoice_id for invoice_id in voucher_by_invoice if invoice_id in sources and invoice_id not in rows]
    if applied:
      earlier = await _rows(session, f"SELECT {_INVOICE_COLUMNS} FROM invoices WHERE company_id = :c AND id = ANY(:ids)", {**company, "ids": applied})
      rows |= {row["id"]: row for row in earlier}

  ids = {"ids": list(rows)}
  items: defaultdict[UUID, list[PlanItem]] = defaultdict(list)
  for item in await _rows(
    session,
    """SELECT id, invoice_id, sort_order, line_type, quantity, unit, line_total, vat_amount, deduction_type
         FROM invoice_items WHERE invoice_id = ANY(:ids) ORDER BY invoice_id, sort_order, id""",
    ids,
  ):
    items[item.pop("invoice_id")].append(PlanItem(**{**item, "id": str(item["id"])}))
  counted = await _rows(session, "SELECT invoice_id, count(*) AS payments FROM invoice_payments WHERE invoice_id = ANY(:ids) GROUP BY invoice_id", ids)
  payments = {row["invoice_id"]: row["payments"] for row in counted}

  def label(row: Mapping[str, Any]) -> str:
    return row["invoice_number"] if row["invoice_number"] is not None else str(row["id"])

  rank = await sv_numeric_key(map(label, rows.values()), session)
  return [
    _Candidate(
      invoice=PlanInvoice(
        id=str(row["id"]),
        invoice_number=row["invoice_number"],
        status=row["status"],
        currency=row["currency"],
        total=row["total"],
        paid_amount=row["paid_amount"],
        deduction_total=row["deduction_total"],
        items=tuple(items[row["id"]]),
        payment_count=payments.get(row["id"], 0),
        reclassification_voucher_id=voucher_by_invoice.get(row["id"]),
      ),
      invoice_date=row["invoice_date"],
      source_id=sources[row["id"]],
    )
    for row in sorted(rows.values(), key=lambda row: rank(label(row)))
  ]


async def _fetch_detail(connection: ResolvedConsent, candidate: _Candidate) -> dict[str, Any] | None:
  source = {
    "id": candidate.source_id,
    "detailId": candidate.source_id,
    "invoiceNumber": candidate.invoice.invoice_number or "",
    "issueDate": candidate.invoice_date,
    "creditNote": False,
  }
  return await provider_data_fetcher.fetch_invoice_completion_detail(PROVIDER, connection["accessToken"], connection.get("providerCompanyId"), source)


def _stop_reason_of(error: BaseException) -> DeductionBackfillStopReason | None:
  match classify_provider_error(error):
    case "PROVIDER_RATE_LIMITED":
      return "rate_limited"
    case "PROVIDER_AUTH_EXPIRED" | "PROVIDER_RESOURCE_FORBIDDEN":
      return "reconnect"
    # The connection works and the subscription does not cover it: reconnecting loops for ever.
    case "PROVIDER_LICENSE_MISSING" | "PROVIDER_API_MODULE_INACTIVE":
      return "subscription"
    case _:
      return None


def _is_period_refusal(error: Exception) -> bool:
  """Today's voucher cannot be booked: every invoice after this one would fail the same way."""
  return (
    is_period_lock_refusal(error)
    or isinstance(error, TargetPeriodLockedError | TargetPeriodClosedError | FiscalPeriodNotFoundError)
    or str(error).startswith("No open fiscal period found")
  )


def _bucket_of(plan: MigratedDeductionPlan) -> tuple[DeductionBackfillBucket, Decimal] | None:
  """The plan's bucket and its amount, None for a skip."""
  match plan:
    case ApplyPlan(resulting_status="paid"):
      return "apply_paid", plan.deduction_total
    case ApplyPlan(resulting_status="partially_paid"):
      return "apply_partially_paid", plan.deduction_total
    case ApplyPlan():
      return "apply_unpaid", plan.deduction_total
    case StatusOnlyPlan():
      return "status_only", Decimal(0)
    case ReviewPlan():
      return "review", plan.deduction_total or Decimal(0)
    case DoubleRequestPlan():
      return "double_request", plan.deduction_total
    case SkipPlan():
      return None


def _batches(candidates: Sequence[_Candidate]) -> Iterator[Sequence[_Candidate]]:
  for start in range(0, len(candidates), FETCH_CONCURRENCY):
    yield candidates[start : start + FETCH_CONCURRENCY]


class _Run:
  def __init__(self, ctx: DeductionBackfillContext, mode: DeductionBackfillMode, found: _Connection) -> None:
    self.ctx, self.mode, self.found = ctx, mode, found
    self.report = _empty_report(mode)
    self.now = _now()
    self.today = today_iso_stockholm(self.now)
    self.trail = MigratedDeductionTrail(provider=PROVIDER, consent_id=found.consent_id, correlation_id=str(uuid4()))
    self.accounts_ready = False

  def stop(self, reason: DeductionBackfillStopReason) -> bool:
    self.report |= {"complete": False, "stopReason": reason}
    return False

  def skip(self, reason: str, count: int = 1) -> None:
    self.report["skipped"][reason] = self.report["skipped"].get(reason, 0) + count

  async def batch(self, batch: Sequence[_Candidate]) -> bool:
    """One batch's invoices, in order. False: the run stops here."""
    # Apply mode leaves invoices already applied alone: nothing to fetch.
    work = [c for c in batch if self.mode == "preview" or not (c.invoice.deduction_total or 0) > 0]
    if already_applied := len(batch) - len(work):
      self.report["processed"] += already_applied
      self.skip("already_applied", already_applied)
    details = await asyncio.gather(*(_fetch_detail(self.found.connection, c) for c in work), return_exceptions=True)
    for candidate, detail in zip(work, details, strict=True):
      if not await self.invoice(candidate.invoice, detail):
        return False
      self.report["processed"] += 1
    return True

  async def invoice(self, invoice: PlanInvoice, detail: dict[str, Any] | BaseException | None) -> bool:
    ref = {"invoiceId": invoice.id, "invoiceNumber": invoice.invoice_number}
    if isinstance(detail, BaseException):
      if not isinstance(detail, Exception):
        raise detail
      if reason := _stop_reason_of(detail):
        return self.stop(reason)
      if not (isinstance(detail, VismaApiError) and detail.status_code == 404):
        self.ctx.log.warning("deduction backfill: invoice detail failed", invoiceId=invoice.id, error=str(detail))
        self.report["failures"].append({**ref, "code": "FETCH_FAILED"})
        return True
      detail = None
    if detail is None:
      self.report["review"].append({**ref, "reason": "not_found_at_provider"})
      self.report["buckets"]["review"]["count"] += 1
      return True

    plan = plan_migrated_deduction(invoice, detail, today=self.today, now=self.now)
    self.count(ref, plan)
    if self.mode == "apply" and isinstance(plan, ApplyPlan | StatusOnlyPlan):
      return await self.write(ref, invoice, plan)
    return True

  def count(self, ref: dict[str, Any], plan: MigratedDeductionPlan) -> None:
    if counted := _bucket_of(plan):
      name, amount = counted
      bucket = self.report["buckets"][name]
      bucket["count"] += 1
      bucket["amount"] = round_ore(bucket["amount"] + amount)
    match plan:
      case SkipPlan():
        self.skip(plan.reason)
      case ReviewPlan():
        known = {"deductionTotal": plan.deduction_total, "paidOn": plan.paid_on}
        self.report["review"].append({**ref, "reason": plan.reason, **{key: value for key, value in known.items() if value is not None}})
      case DoubleRequestPlan():
        self.report["doubleRequests"].append({**ref, "deductionTotal": plan.deduction_total})
      case _:
        pass

  async def write(self, ref: dict[str, Any], invoice: PlanInvoice, plan: ApplyPlan | StatusOnlyPlan) -> bool:
    ctx, applied, failures = self.ctx, self.report["applied"], self.report["failures"]
    if isinstance(plan, StatusOnlyPlan):
      outcome = await migrated_deduction_apply.repair_migrated_invoice_status(ctx.session, ctx.company_id, plan, self.trail)
    else:
      if not self.accounts_ready:
        operation = LedgerOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user_id, log=ctx.log)
        self.accounts_ready = await migrated_deduction_apply.ensure_deduction_accounts(operation)
        if not self.accounts_ready:
          failures.append({**ref, "code": "ACCOUNTS_UNAVAILABLE"})
          return self.stop("accounts")
      outcome = await migrated_deduction_apply.apply_migrated_deduction(
        ctx.session, ctx.company_id, ctx.user_id, plan, booking_date=self.today, invoice_number=invoice.invoice_number, trail=self.trail
      )
    # A failed outcome commits too: a voucher booked before the failure stands, and the next run completes it. After a
    # statement the database refused there is nothing to keep, and this ends the aborted transaction.
    await ctx.session.commit()

    if isinstance(outcome, DeductionApplied):
      if isinstance(plan, StatusOnlyPlan):
        applied["statusRepaired"] += 1
      else:
        applied["invoices"] += 1
        applied["amount"] = round_ore(applied["amount"] + plan.deduction_total)
      return True
    if isinstance(outcome, DeductionRefused):
      failures.append({**ref, "code": outcome.code})
      return True
    if outcome.stage == "book" and _is_period_refusal(outcome.error):
      failures.append({**ref, "code": "PERIOD_LOCKED"})
      return self.stop("period_locked")
    ctx.log.error(
      "deduction backfill: write failed", exc_info=outcome.error, invoiceId=invoice.id, stage=outcome.stage, journalEntryId=outcome.journal_entry_id
    )
    failures.append({**ref, "code": f"WRITE_FAILED_{outcome.stage.upper()}"})
    return True


async def run_deduction_backfill(
  ctx: DeductionBackfillContext, *, mode: DeductionBackfillMode, budget_ms: int
) -> DeductionBackfillReport | DeductionBackfillRefusal:
  """The run's report, or the code of the refusal that kept it from starting."""
  started_at = time.monotonic()
  source_rows = await _rows(
    ctx.session,
    """SELECT source_id, target_id, account_key FROM migration_source_records
        WHERE company_id = :c AND provider = :p AND resource = 'salesInvoices' ORDER BY id""",
    {"c": ctx.company_id, "p": PROVIDER},
  )
  if not source_rows:
    return "NOT_APPLICABLE"
  if await is_provider_import_running(ctx.session, ctx.company_id):
    return "IMPORT_RUNNING"
  found = await _connection_for(ctx, {row["account_key"] for row in source_rows})
  if not isinstance(found, _Connection):
    return found

  sources = {row["target_id"]: row["source_id"] for row in source_rows if row["account_key"] == found.account_key}
  candidates = await _load_candidates(ctx, sources, mode)
  # No transaction is held open while Visma is asked.
  await ctx.session.commit()

  run = _Run(ctx, mode, found)
  report = run.report
  report["candidates"] = len(candidates)
  for batch in _batches(candidates):
    if time.monotonic() - started_at >= budget_ms / 1000:
      run.stop("deadline")
      break
    if not await run.batch(batch):
      break

  ctx.log.info(
    "deduction backfill run",
    mode=mode,
    candidates=report["candidates"],
    processed=report["processed"],
    complete=report["complete"],
    stopReason=report["stopReason"],
    applied=report["applied"]["invoices"],
    statusRepaired=report["applied"]["statusRepaired"],
    review=len(report["review"]),
    failures=len(report["failures"]),
    durationMs=round((time.monotonic() - started_at) * 1000),
  )
  return report
