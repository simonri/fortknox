"""The hourly pass that fetches rows for migrated customer invoices stored without them (port of
src/extensions/general/arcim-migration/lib/invoice-completion-worker.ts).

One company at a time under a lease (api.invoices.completion_work), until the run's deadline. An invoice with a stable
source identity is asked for at once; the rest wait until every page of the provider's register has been listed, since only
then is a match by number and date known to be unique. The lease, each page and each invoice's receipt are committed as they
land, as each was a transaction of its own in Accounted: no lock is held while the provider is asked.

Summaries are dicts under their TS keys. Times are epoch ms, as Date.now()."""

import math
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from typing import Any, Final, Literal, TypedDict
from uuid import UUID, uuid4

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.execution_budget import ExecutionBudgetExceeded, query_in_execution_budget, with_execution_deadline
from api.invoices import completion_work
from api.invoices.complete_invoice_rows import CompleteInvoiceRowsTrail, complete_invoice_rows, finish_invoice_completion
from api.migration_providers import provider_client, provider_data_fetcher
from api.migration_providers.complete_invoice_lines import COMPLETE_INVOICE_LINES_SOURCE, LeftAlone, plan_invoice_line_completion
from api.migration_providers.provider_errors import FortnoxApiError, ProviderCallError, is_provider_refusal
from api.migration_providers.provider_refusals import CompletionBlockReason, fortnox_completion_block, read_provider_refusal
from api.parties.rpc import RpcError

log = structlog.get_logger("invoice-completion-worker")

COMPANY_BUDGET_MS: Final = 120_000
REFUSED_RETRY_SECONDS: Final = 86_400
"""How long a provider refusal waits before the next try (B11)."""
WRITE_RESERVE_MS: Final = 15_000
QUERY_BUDGET_MS: Final = 8_000

type Summary = dict[str, Any]
type Receipt = dict[str, Any]
"""{status, headerUpdated?, eventId?, gaveUp?}: `gaveUp` on the invoice's last allowed try, which parks it for good with its
status as the reason (20261028042247)."""


class InvoiceCompletionWork(TypedDict):
  """The claimed invoice_completion_work row, as far as this reads it."""

  company_id: UUID
  consent_id: UUID
  provider: str
  account_key: str
  scan_id: UUID
  part: str
  next_page: int | None
  worker_id: UUID


def _now_ms() -> float:
  return time.time() * 1000


_COUNTS: Final = (
  "companies",
  "completed",
  "alreadyCompleted",
  "headersUpdated",
  "historyAppended",
  "unmatched",
  "ambiguous",
  "providerEmpty",
  "totalMismatch",
  "rowsMismatch",
  "failed",
  "deferred",
  "uncertain",
  "companiesFailed",
  "companiesBlocked",
  "pages",
  "gaveUp",
)
_RECEIPT_COUNT: Final = {
  "written": "completed",
  "already_filled": "alreadyCompleted",
  "unmatched": "unmatched",
  "ambiguous": "ambiguous",
  "provider_empty": "providerEmpty",
  "total_mismatch": "totalMismatch",
  "rows_mismatch": "rowsMismatch",
  "failed": "failed",
}
_LEFT_ALONE_OUTCOME: Final = {"noLinesAtProvider": "provider_empty", "totalMismatch": "total_mismatch", "rowsMismatch": "rows_mismatch"}


def empty_completion_summary() -> Summary:
  """The counts describe this invocation. Delayed retries and undiscovered work are not a measured backlog, so the backlog
  is never inferred complete from them."""
  return {**dict.fromkeys(_COUNTS, 0), "budgetReachedAt": None, "scope": "attempted_invoices", "backlogComplete": None}


def _add_receipt(summary: Summary, receipt: Receipt) -> None:
  count = _RECEIPT_COUNT.get(receipt["status"])
  if count:
    summary[count] += 1
  if receipt.get("gaveUp"):
    summary["gaveUp"] += 1
  if receipt["status"] == "written":
    summary["headersUpdated"] += bool(receipt.get("headerUpdated"))
    summary["historyAppended"] += bool(receipt.get("eventId"))


type _Refusal = Literal["aged", "refused"]


def _provider_refusal(error: Exception) -> _Refusal | None:
  """How the provider refused this company's connection, None when it did not. 'aged' is a bare 401 on a data call, the
  token ageing mid-run: the next run refreshes it. 'refused' answers the same until the customer acts: that is the
  customer's next step, not our fault."""
  if not is_provider_refusal(error):
    return None
  return "aged" if getattr(error, "status_code", None) == 401 else "refused"


def _retry_seconds(error: Exception, refusal: _Refusal | None) -> int:
  """One delay rule for every provider: a refusal waits a day, anything else an hour, and longer when the provider's
  Retry-After asks for it (B11, #51)."""
  floor = REFUSED_RETRY_SECONDS if refusal == "refused" else 3600
  retry_after: float | None = None
  if isinstance(error, ProviderCallError):
    retry_after = error.retry_after_seconds
  elif isinstance(error, FortnoxApiError) and error.retry_after_ms is not None:
    retry_after = error.retry_after_ms / 1000
  if retry_after is None or not math.isfinite(retry_after):
    return floor
  return max(floor, min(2_147_483_647, math.ceil(retry_after)))


async def _stage[T](session: AsyncSession, name: str, deadline: float, fields: Mapping[str, Any], operation: Callable[[], Awaitable[T]]) -> T:
  start = _now_ms()
  log.info("invoice completion stage started", stage=name, **fields, remainingMs=round(deadline - start))
  try:
    return await with_execution_deadline(deadline, name, operation)
  except Exception:
    # A cut-off or failed statement leaves its transaction unusable; what landed is committed already.
    await session.rollback()
    raise
  finally:
    log.info("invoice completion stage finished", stage=name, **fields, durationMs=round(_now_ms() - start))


async def _rpc[T](session: AsyncSession, name: str, call: Callable[[], Awaitable[T]], deadline: float) -> T:
  """One call of the work queue in a transaction of its own, inside the query budget."""

  async def committed() -> T:
    data = await call()
    await session.commit()
    return data

  async def query() -> T:
    try:
      return await query_in_execution_budget(committed())
    except RpcError as error:
      raise RuntimeError(f"{name}: {error.message}") from error

  return await with_execution_deadline(min(deadline, _now_ms() + QUERY_BUDGET_MS), name, query)


class _CompanyRun:
  """One company's invoices, under the lease of `work`."""

  def __init__(self, session: AsyncSession, work: InvoiceCompletionWork, deadline: float) -> None:
    self.session = session
    self.work = work
    self.deadline = deadline
    self.provider_deadline = deadline - WRITE_RESERVE_MS
    self.company_id, self.worker_id = str(work["company_id"]), str(work["worker_id"])
    self.fields = {"companyId": self.company_id, "runId": self.worker_id}
    self.summary = empty_completion_summary() | {"companies": 1}
    self.confirmed: dict[str, Receipt] = {}
    self.uncertain: set[str] = set()
    """Written, as far as we know: the reply never came."""
    self.pending: list[str] = []
    self.connection: provider_client.ResolvedConsent | None = None
    self.stage = "candidate-selection"
    self.retry_seconds = 0
    self.block: tuple[CompletionBlockReason, str] | None = None

  async def _connected(self) -> provider_client.ResolvedConsent:
    if self.connection is None:
      self.stage = "credential-resolution"

      async def resolve() -> provider_client.ResolvedConsent:
        connection = await provider_client.resolve_consent(self.session, self.company_id, str(self.work["consent_id"]))
        # A refreshed token is stored before the provider is asked.
        await self.session.commit()
        return connection

      self.connection = connection = await _stage(self.session, self.stage, self.provider_deadline, self.fields, resolve)
      consent = connection["consent"]
      org_number = "".join(c for c in str(consent.get("org_number") or "") if c.isascii() and c.isalnum())
      account = org_number or connection.get("providerCompanyId") or str(self.work["consent_id"])
      if consent["provider"] != self.work["provider"] or account != self.work["account_key"]:
        raise RuntimeError("MIGRATION_SOURCE_IDENTITY_CHANGED")
    return self.connection

  async def _persist(self, row: Mapping[str, Any], deadline: float, write: Callable[[], Awaitable[Receipt]]) -> None:
    self.stage = "persistence"
    started = False

    async def operation() -> Receipt:
      nonlocal started
      started = True
      return await write()

    try:
      self.confirmed[row["id"]] = await _stage(self.session, self.stage, deadline, {**self.fields, "invoiceId": row["id"]}, operation)
    except Exception:
      if started:
        self.uncertain.add(row["id"])
      raise

  async def _record(self, row: Mapping[str, Any], outcome: str) -> None:
    deadline = self.deadline - 3000

    def finish() -> Awaitable[Receipt]:
      return finish_invoice_completion(self.session, self.company_id, self.worker_id, row["id"], outcome)

    await self._persist(row, deadline, lambda: _rpc(self.session, "finish_invoice_completion", finish, deadline))

  async def _candidates(self, *, mapped_only: bool) -> list[dict[str, Any]]:
    self.stage = "candidate-selection"

    def load() -> Awaitable[list[dict[str, Any]]]:
      return completion_work.load_invoice_completion_candidates(self.session, self.company_id, self.worker_id, mapped_only)

    return await _stage(
      self.session,
      self.stage,
      self.provider_deadline,
      self.fields,
      lambda: _rpc(self.session, "load_invoice_completion_candidates", load, self.provider_deadline),
    )

  async def _complete(self, *, mapped_only: bool) -> None:
    while True:
      batch = await self._candidates(mapped_only=mapped_only)
      # An empty batch too: what an earlier read listed may have been filled by someone else since.
      self.pending = [row["id"] for row in batch]
      if not batch:
        return
      for row in batch:
        if _now_ms() >= self.provider_deadline:
          raise ExecutionBudgetExceeded("invoice-detail")
        if row["ambiguous"]:
          await self._record(row, "ambiguous")
        elif not row["source_ref"]:
          await self._record(row, "unmatched")
        else:
          await self._complete_one(row)
        self.pending.remove(row["id"])

  async def _complete_one(self, row: dict[str, Any]) -> None:
    provider, source = self.work["provider"], row["source_ref"]
    connection = await self._connected()
    self.stage = "invoice-detail"
    try:
      dto = await _stage(
        self.session,
        self.stage,
        self.provider_deadline,
        {**self.fields, "invoiceId": row["id"]},
        lambda: provider_data_fetcher.fetch_invoice_completion_detail(provider, connection["accessToken"], connection.get("providerCompanyId"), source),
      )
    except ExecutionBudgetExceeded:
      raise
    except Exception as error:
      # What stops the whole company: a refusal, and Fortnox's own throttling.
      throttled = isinstance(error, ProviderCallError) or (isinstance(error, FortnoxApiError) and error.status_code == 429)
      if _provider_refusal(error) or (provider == "fortnox" and throttled):
        raise
      log.warning("invoice detail failed; retry scheduled", **self.fields, invoiceId=row["id"], error=str(error))
      await self._record(row, "failed")
      return
    if (
      not dto or dto["id"] != source["id"] or dto.get("invoiceNumber") != row["invoice_number"] or (dto.get("issueDate") or "")[:10] != row["invoice_date"][:10]
    ):
      await self._record(row, "unmatched")
      return
    prepared = plan_invoice_line_completion(row, dto, self.company_id)  # type: ignore[arg-type]
    if isinstance(prepared, LeftAlone):
      await self._record(row, _LEFT_ALONE_OUTCOME[prepared.reason])
      return

    trail = CompleteInvoiceRowsTrail(
      source=COMPLETE_INVOICE_LINES_SOURCE,
      provider=provider,
      consent_id=str(self.work["consent_id"]),
      correlation_id=self.worker_id,
      actor={"type": "cron", "id": COMPLETE_INVOICE_LINES_SOURCE},
    )

    async def write() -> Receipt:
      receipt = await complete_invoice_rows(
        self.session,
        company_id=self.company_id,
        invoice_id=row["id"],
        rows=prepared.items,
        header=prepared.header,
        header_before=row,  # type: ignore[arg-type]
        completion_worker_id=self.worker_id,
        trail=trail,
      )
      await query_in_execution_budget(self.session.commit())
      return receipt

    await self._persist(row, min(self.deadline - 3000, _now_ms() + QUERY_BUDGET_MS), write)

  async def _discover(self) -> None:
    """List the rest of the provider's register, from the saved page. No fallback match is acted on until all pages have
    established uniqueness."""
    connection = await self._connected()
    while (page := self.work["next_page"]) is not None:
      await self._list_page(connection, self.work["part"], page)

  async def _list_page(self, connection: provider_client.ResolvedConsent, part: str, page: int) -> None:
    work, deadline = self.work, self.deadline - 3000
    self.stage = "provider-listing"

    def fetch() -> Awaitable[dict[str, Any]]:
      return provider_data_fetcher.fetch_invoice_completion_page(work["provider"], connection["accessToken"], connection.get("providerCompanyId"), part, page)

    listed = await _stage(self.session, self.stage, self.provider_deadline, {**self.fields, "page": page, "part": part}, fetch)
    self.stage = "discovery-checkpoint"

    def save() -> Awaitable[None]:
      return completion_work.save_invoice_completion_page(
        self.session, self.company_id, self.worker_id, work["scan_id"], part, page, listed["sources"], listed["nextPage"], listed["nextPart"]
      )

    await _stage(self.session, self.stage, deadline, self.fields, lambda: _rpc(self.session, "save_invoice_completion_page", save, deadline))
    self.summary["pages"] += 1
    work["next_page"], work["part"] = listed["nextPage"], listed["nextPart"]

  async def _interrupted(self, error: Exception) -> None:
    self.summary["companiesFailed"] += 1
    refusal = _provider_refusal(error)
    self.retry_seconds = _retry_seconds(error, refusal)
    connection, provider = self.connection, self.work["provider"]
    # Only Fortnox work can be blocked, and only on evidence: a code Fortnox documents, or an opaque 403 on a token that
    # still answers, which refused the invoices and not the grant. The block shows the recovery card naming the missing
    # permission (#51).
    revision = (error.credential_revision if isinstance(error, ProviderCallError) else None) or (connection or {}).get("credentialRevision")
    reason: CompletionBlockReason | None = None
    if provider == "fortnox":
      reason = fortnox_completion_block(error)
      if reason is None and revision and refusal == "refused" and connection is not None:
        # The probe gets at most ten seconds. Out of time: no evidence this run, and the refusal waits a day.
        read: Exception = error
        with suppress(Exception):
          read = await read_provider_refusal(error, provider, connection, min(self.provider_deadline, _now_ms() + 10_000))
        if read is not error:
          reason = "PROVIDER_RESOURCE_FORBIDDEN"
    if reason and revision:
      self.block = (reason, revision)
    facts = {**self.fields, "provider": provider, "stage": self.stage, "error": str(error)}
    if refusal is not None:
      log.warning("invoice completion company refused by the provider", **facts, retrySeconds=self.retry_seconds)
    else:
      log.error("invoice completion company interrupted", **facts)

  async def _reconcile_receipts(self) -> None:
    """Read back the receipts whose reply never came. If the database is unavailable, the lease expires and the unknown
    writes replay."""
    if not self.uncertain or _now_ms() >= self.deadline - 1000:
      return
    deadline = self.deadline - 1000

    async def read() -> Any:
      return await query_in_execution_budget(
        self.session.execute(
          text(
            """SELECT CAST(invoice_id AS text) AS invoice_id, receipt ->> 'status' AS status, receipt ->> 'headerUpdated' = 'true' AS "headerUpdated",
                      receipt ->> 'eventId' AS "eventId", receipt ->> 'gaveUp' = 'true' AS "gaveUp"
                 FROM invoice_completion_entries
                WHERE company_id = CAST(:c AS uuid) AND run_id = CAST(:run AS uuid) AND CAST(invoice_id AS text) = ANY(:ids)"""
          ),
          {"c": self.company_id, "run": self.worker_id, "ids": list(self.uncertain)},
        )
      )

    try:
      found = await _stage(self.session, "receipt-reconciliation", deadline, self.fields, read)
      for row in found.mappings():
        self.confirmed[row["invoice_id"]] = dict(row)
        self.uncertain.discard(row["invoice_id"])
    except Exception:
      log.warning("invoice completion receipts remain uncertain", **self.fields, count=len(self.uncertain))

  def _report_parked(self) -> None:
    """An invoice's last allowed try: the database parked it for good and it stays without rows. One error per company and
    run, said once, since a parked invoice is never a candidate again."""
    parked = [(invoice_id, receipt) for invoice_id, receipt in self.confirmed.items() if receipt.get("gaveUp")]
    if parked:
      log.error(
        "invoice lines given up on: the invoices stay without rows",
        **self.fields,
        provider=self.work["provider"],
        count=len(parked),
        byReason=dict(Counter(receipt["status"] for _, receipt in parked)),
        invoiceIds=[invoice_id for invoice_id, _ in parked[:20]],
      )

  async def _release(self) -> None:
    session, company_id, worker_id, deadline = self.session, self.company_id, self.worker_id, self.deadline

    async def release(retry_seconds: int) -> None:
      await _rpc(
        session,
        "release_invoice_completion_work",
        lambda: completion_work.release_invoice_completion_work(session, company_id, worker_id, retry_seconds),
        deadline,
      )

    try:
      if self.block is None:
        await release(self.retry_seconds)
        return
      reason, revision = self.block
      blocked = await _rpc(
        session,
        "block_invoice_completion_work",
        lambda: completion_work.block_invoice_completion_work(session, company_id, worker_id, self.work["consent_id"], revision, reason),
        deadline,
      )
      if blocked:
        self.summary["companiesBlocked"] += 1
      else:
        # A newer revision or attempt won. Release only our lease, without imposing the obsolete failure's delay on
        # renewed credentials.
        await release(0)
    except Exception:
      log.warning("invoice completion lease will expire", **self.fields)

  async def run(self) -> Summary:
    try:
      # Stable source identities can avoid discovery entirely for newer imports.
      await self._complete(mapped_only=True)
      if remaining := await self._candidates(mapped_only=False):
        self.pending = [row["id"] for row in remaining]
        if self.work["next_page"] is not None:
          await self._discover()
        await self._complete(mapped_only=False)
    except ExecutionBudgetExceeded:
      self.summary["budgetReachedAt"] = self.stage
      log.info("invoice completion yielded at deadline", **self.fields, stage=self.stage)
    except Exception as error:
      await self._interrupted(error)
    await self._reconcile_receipts()
    self.summary["deferred"] = sum(1 for invoice_id in self.pending if invoice_id not in self.confirmed and invoice_id not in self.uncertain)
    self.summary["uncertain"] = len(self.uncertain)
    for receipt in self.confirmed.values():
      _add_receipt(self.summary, receipt)
    self._report_parked()
    await self._release()
    return self.summary


async def complete_invoice_completion_work(session: AsyncSession, work: InvoiceCompletionWork, deadline: float) -> Summary:
  """completeInvoiceCompletionWork: one claimed company. Its provider deadline leaves room to recover receipts and release
  the lease."""
  return await _CompanyRun(session, work, deadline).run()


async def _claim(session: AsyncSession, visited: list[UUID], deadline: float) -> Any:
  def claim() -> Awaitable[dict[str, Any] | None]:
    return completion_work.claim_invoice_completion_work(session, uuid4(), visited)

  return await _stage(session, "company-selection", deadline, {}, lambda: _rpc(session, "claim_invoice_completion_work", claim, deadline))


async def run_invoice_completion(session: AsyncSession, deadline: float) -> Summary:
  """runInvoiceCompletion: the due companies, longest due first, until `deadline`."""
  summary = empty_completion_summary()
  visited: list[UUID] = []
  try:
    await _stage(
      session,
      "company-discovery",
      deadline,
      {},
      lambda: _rpc(session, "enqueue_invoice_completion_work", lambda: completion_work.enqueue_invoice_completion_work(session), deadline),
    )
    while _now_ms() < deadline - WRITE_RESERVE_MS - 5000:
      work = await _claim(session, visited, deadline - 5000)
      if not work:
        break
      visited.append(work["company_id"])
      completed = await complete_invoice_completion_work(session, work, min(deadline - 2000, _now_ms() + COMPANY_BUDGET_MS))
      for count in _COUNTS:
        summary[count] += completed[count]
      summary["budgetReachedAt"] = completed["budgetReachedAt"] or summary["budgetReachedAt"]
    if _now_ms() >= deadline - WRITE_RESERVE_MS - 5000 and summary["budgetReachedAt"] is None:
      summary["budgetReachedAt"] = "company-selection"
  except ExecutionBudgetExceeded as error:
    summary["budgetReachedAt"] = error.stage
  return summary
