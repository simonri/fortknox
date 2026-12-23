"""The owner reopens a fiscal year closed with a bokslut (crm#1290; port of
src/lib/core/bookkeeping/fiscal-year-reopen.ts, ported early by bookkeeping.api.13). The self-service form of the
support script (api.bookkeeping.year_end_undo), in two halves:

1. api.common.fiscal_year_reopen.reopen_closed_fiscal_year (Accounted's RPC, migration 20261018120000) checks every
   gate under a row lock, supersedes an unsigned årsredovisning, opens and unlocks the year and writes the owner's
   confirmation to audit_log.
2. Here, through the bookkeeping engine: a storno of the next year's omföring and IB, of the revaluation's återföring in
   the next year, of the closing entry and of the year-end's currency revaluation, then closing_entry_id is detached.
   Nothing is edited or deleted (BFL 5 kap 5 §).

The year can then take the missing booking, and the owner runs the bokslut again. A run that stops between the halves
leaves the year open with its bokslut still attached; the next run resumes from there (the snapshot lists only what is
still posted). The TS committed each step on its own; here each step is a savepoint of the request's transaction, which
commits when the route answers, a stopped run's answer included.

Gates beyond the database's: the form must prepare an årsredovisning (the Bolagsverket check and the confirmation are
about one), and the TIC snapshot the database reads is refreshed first, so a stale or incomplete one is fetched again
instead of refusing. The refresh is the caller's (`refresh_registry`): the ledger kernel does not reach up into the TIC
feature.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.period_service import fetch_period
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import CannotReverseNonPostedError, EntryAlreadyReversedError
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.bookkeeping.year_end_undo import reverse_through_port
from api.common import fiscal_year_reopen as rpc
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.companies.entity_type import prepares_arsredovisning, resolve_company_entity_type
from api.events.bus import event_bus
from api.events.types import PeriodUnlocked, event

_log = create_logger("fiscal-year-reopen")

# Snapshot keys the database gate reads (fiscal_year_reopen_snapshot). The caller's refresh must re-fetch a cached
# snapshot that lacks one of them.
FISCAL_YEAR_REOPEN_REGISTRY_KEYS: tuple[str, ...] = ("financialReports", "financialReportsComplete")

_KNOWN_RPC_CODES = frozenset(
  {
    "FISCAL_YEAR_REOPEN_NOT_FOUND",
    "FISCAL_YEAR_REOPEN_FORBIDDEN",
    "FISCAL_YEAR_REOPEN_INELIGIBLE",
    "FISCAL_YEAR_REOPEN_CONFIRMATION_REQUIRED",
    "FISCAL_YEAR_REOPEN_CONFIRMATION_MISMATCH",
  }
)

# Re-fetches the company's TIC snapshot (companies.tic_snapshot) when it is stale or lacks
# FISCAL_YEAR_REOPEN_REGISTRY_KEYS. Called only when the gate reports the registry unusable. A raise keeps the gate
# closed.
type RefreshRegistry = Callable[[], Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class FiscalYearReopenEligibilityOutcome:
  ok: bool
  eligibility: dict[str, Any] | None = None
  code: str | None = None


@dataclass(frozen=True, slots=True)
class FiscalYearReopenOutcome:
  """`stopped_at` on FISCAL_YEAR_REOPEN_INCOMPLETE: the verifikat the run stopped on, for the log."""

  ok: bool
  period_name: str = ""
  resumed: bool = False
  reversed: list[dict[str, Any]] = field(default_factory=list)
  superseded_versions: int = 0
  code: str | None = None
  blockers: list[dict[str, Any]] | None = None
  stopped_at: str | None = None


def reopen_storno_business_event(*, period_id: str, occurred_on: str, link_basis: dict[str, Any] | None = None) -> dict[str, Any]:
  """The event of one storno the reopen makes (kind ledger.storno, linked with role reversal), dated the day it is made:
  the subject is the year reopened, as for the stornos the year-end close makes of its own verifikat. One event per
  storno, each verifikat posted on its own. Built only while POSTING_EVENTS is on, which waits for the posting port
  (bookkeeping.api.18)."""
  basis = link_basis or {}
  link_evidence = basis.get("link_evidence")
  return {
    "kind": "ledger.storno",
    "category": None,
    "occurredOn": occurred_on,
    "subject": {"type": "fiscal_period", "id": period_id},
    "evidence": {"link_basis": basis.get("link_basis"), "link_evidence": link_evidence},
    "pendingOperationId": (link_evidence or {}).get("pending_operation_id"),
    "mappingVersion": None,
    "jurisdiction": "SE",
  }


def _failure_code(code: str | None) -> str:
  return code if code in _KNOWN_RPC_CODES else "FISCAL_YEAR_REOPEN_FAILED"


def _to_eligibility(result: dict[str, Any]) -> dict[str, Any]:
  return {
    "eligible": result.get("eligible") is True,
    "blockers": result.get("blockers") or [],
    "resume": result.get("resume") is True,
    "period": result.get("period"),
    "next_period": result.get("next_period"),
    "entries": result.get("entries") or [],
    "annual_report": result.get("annual_report") or {"versions_to_supersede": 0, "pending_signatures": 0, "agm_date": None},
    "registry": result.get("registry") or {"fetched_at": None, "reports": None},
  }


async def _read_eligibility(session: AsyncSession, company_id: UUID, period_id: str, user_id: UUID) -> dict[str, Any] | None:
  try:
    async with session.begin_nested():
      return await rpc.get_fiscal_year_reopen_eligibility(session, company_id, UUID(period_id), user_id)
  except DBAPIError as err:
    _log.error("reopen eligibility RPC failed", err, {"companyId": str(company_id), "periodId": period_id})
    return None


async def _gate(session: AsyncSession, company_id: UUID, period_id: str, user_id: UUID, refresh_registry: RefreshRegistry) -> dict[str, Any] | None:
  """The gate as the database sees it, with the registry refreshed when that is what stands in the way. The snapshot is
  only fetched again when the gate reports it unusable (missing, older than 7 days, for another org number, or without a
  complete report list), so an owner opening the dialog twice does not spend the TIC budget twice. A fetch that fails
  leaves the old snapshot, and the gate refuses on it: fail closed."""
  first = await _read_eligibility(session, company_id, period_id, user_id)
  if not first or not first["ok"]:
    return first
  if not any(b["code"] == "registry_unavailable" for b in first.get("blockers") or []):
    return first
  try:
    async with session.begin_nested():
      await refresh_registry()
  except PortStub:
    raise
  except Exception as err:
    _log.warn("registry refresh for reopen failed; the gate stays closed", {"companyId": str(company_id), "error": str(err)})
    return first
  return await _read_eligibility(session, company_id, period_id, user_id)


async def _form_blocker(session: AsyncSession, company_id: UUID) -> dict[str, Any] | None:
  """The app's own gate: only a form that prepares an årsredovisning."""
  entity_type = await resolve_company_entity_type(session, company_id)
  return None if prepares_arsredovisning(entity_type) else {"code": "form_not_supported"}


async def get_fiscal_year_reopen_eligibility(
  session: AsyncSession, company_id: UUID, period_id: str, user_id: UUID, refresh_registry: RefreshRegistry
) -> FiscalYearReopenEligibilityOutcome:
  """Owner-only preview for the dialog: every gate, what the reopen reverses, and the årsredovisning it supersedes. The
  reopen checks it all again."""
  result = await _gate(session, company_id, period_id, user_id, refresh_registry)
  if not result:
    return FiscalYearReopenEligibilityOutcome(ok=False, code="FISCAL_YEAR_REOPEN_FAILED")
  if not result["ok"]:
    return FiscalYearReopenEligibilityOutcome(ok=False, code=_failure_code(result.get("code")))

  eligibility = _to_eligibility(result)
  form = await _form_blocker(session, company_id)
  if form:
    eligibility["blockers"] = [*eligibility["blockers"], form]
    eligibility["eligible"] = False
  entries = await _with_revaluation_reversals(session, company_id, period_id, eligibility["entries"])
  if entries is None:
    return FiscalYearReopenEligibilityOutcome(ok=False, code="FISCAL_YEAR_REOPEN_FAILED")
  eligibility["entries"] = entries
  return FiscalYearReopenEligibilityOutcome(ok=True, eligibility=eligibility)


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  async with session.begin_nested():
    return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings().all()]


async def _with_revaluation_reversals(session: AsyncSession, company_id: UUID, period_id: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
  """The verifikat the reopen reverses, with the currency revaluation's återföring in step (accounted#58). The close
  turns its revaluation back on the next year's first day with a currency_revaluation verifikat that names the
  revaluation in source_id. The database snapshot lists every currency_revaluation of the year reopened and none of the
  next year's, so here: the återföring of this year's revaluation, in the next year, is reversed with it (before the
  closing entry), and an återföring this year holds is left standing, since it turns back the previous year's
  revaluation, which that year still holds. Reads only when the snapshot lists a revaluation; None when a read fails, so
  the caller fails closed."""
  listed = [e["id"] for e in entries if e["kind"] == "currency_revaluation" and e["fiscal_period_id"] == period_id]
  if not listed:
    return entries

  ids = {"companyId": str(company_id), "periodId": period_id}
  try:
    sources = await _rows(
      session, "SELECT id, source_id FROM journal_entries WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))", {"c": company_id, "ids": listed}
    )
  except DBAPIError as err:
    _log.error("reopen could not read the revaluations it reverses", err, ids)
    return None
  previous_years = {row["id"] for row in sources if row["source_id"] is not None}
  own = [entry_id for entry_id in listed if entry_id not in previous_years]

  reversals: list[dict[str, Any]] = []
  if own:
    try:
      found = await _rows(
        session,
        """
          SELECT id, voucher_series, voucher_number, entry_date, fiscal_period_id FROM journal_entries
          WHERE company_id = :c AND source_type = 'currency_revaluation' AND status = 'posted' AND source_id = ANY(CAST(:ids AS uuid[]))
        """,
        {"c": company_id, "ids": own},
      )
    except DBAPIError as err:
      _log.error("reopen could not read the revaluation återföring", err, ids)
      return None
    reversals = [{**row, "kind": "currency_revaluation"} for row in found]

  kept = [e for e in entries if e["id"] not in previous_years]
  in_next_year = ("result_appropriation", "opening_balance")
  return [*(e for e in kept if e["kind"] in in_next_year), *reversals, *(e for e in kept if e["kind"] not in in_next_year)]


async def _reverse_if_posted(session: AsyncSession, company_id: UUID, user_id: UUID, entry: dict[str, Any]) -> bool:
  """Post the storno of one verifikat unless it is already reversed, through the posting port (its off path until
  bookkeeping.api.18: the engine gets the call it always did)."""
  try:
    async with session.begin_nested():
      await reverse_through_port(session, str(company_id), str(user_id), entry["id"])
  except (CannotReverseNonPostedError, EntryAlreadyReversedError):
    # A concurrent run (or the previous one) got there first: the storno stands, which is what this step wants.
    return False
  return True


async def _detach_closing_entry(session: AsyncSession, company_id: UUID, period_id: str, closing_entry_id: str) -> None:
  async with session.begin_nested():
    await session.execute(
      text("UPDATE fiscal_periods SET closing_entry_id = NULL WHERE id = :p AND company_id = :c AND closing_entry_id = :e"),
      {"p": UUID(period_id), "c": company_id, "e": UUID(closing_entry_id)},
    )


def _incomplete(stopped_at: str) -> FiscalYearReopenOutcome:
  return FiscalYearReopenOutcome(ok=False, code="FISCAL_YEAR_REOPEN_INCOMPLETE", stopped_at=stopped_at)


async def reopen_closed_fiscal_year(
  session: AsyncSession,
  company_id: UUID,
  period_id: str,
  user_id: UUID,
  *,
  confirm_name: str,
  confirm_not_adopted: bool,
  refresh_registry: RefreshRegistry,
) -> FiscalYearReopenOutcome:
  """Reopen the year. `confirm_name` must restate the year's name and `confirm_not_adopted` is the owner's statement
  that the årsredovisning was not signed, adopted at a stämma or filed outside Fortknox; both are checked in the
  database again and recorded in audit_log."""
  form = await _form_blocker(session, company_id)
  if form:
    return FiscalYearReopenOutcome(ok=False, code="FISCAL_YEAR_REOPEN_INELIGIBLE", blockers=[form])

  # Refresh the registry first when the gate needs it; the reopen re-reads it.
  precheck = await _gate(session, company_id, period_id, user_id, refresh_registry)
  if not precheck:
    return FiscalYearReopenOutcome(ok=False, code="FISCAL_YEAR_REOPEN_FAILED")
  if not precheck["ok"]:
    return FiscalYearReopenOutcome(ok=False, code=_failure_code(precheck.get("code")))

  ids = {"companyId": str(company_id), "periodId": period_id}
  try:
    async with session.begin_nested():
      result = await rpc.reopen_closed_fiscal_year(session, company_id, UUID(period_id), confirm_name, confirm_not_adopted, user_id)
  except DBAPIError as err:
    _log.error("reopen RPC failed", err, ids)
    return FiscalYearReopenOutcome(ok=False, code="FISCAL_YEAR_REOPEN_FAILED")
  if not result["ok"]:
    return FiscalYearReopenOutcome(ok=False, code=_failure_code(result.get("code")), blockers=result.get("blockers"))

  # The engine's half. Each step is idempotent, so a stop anywhere resumes.
  entries = await _with_revaluation_reversals(session, company_id, period_id, result.get("entries") or [])
  if entries is None:
    return _incomplete("currency_revaluation")
  reversed_entries: list[dict[str, Any]] = []
  for entry in entries:
    try:
      if await _reverse_if_posted(session, company_id, user_id, entry):
        reversed_entries.append(entry)
    except PortStub:
      raise
    except Exception as err:
      _log.error("reopen stopped on a storno; the year is open and resumable", err, {**ids, "entryId": entry["id"], "kind": entry["kind"]})
      return _incomplete(format_voucher(entry))

  # The closing entry is reversed by a posted storno now, the one state in which enforce_opening_balance_immutability
  # lets the period drop it.
  if closing_entry_id := result.get("closing_entry_id"):
    try:
      await _detach_closing_entry(session, company_id, period_id, closing_entry_id)
    except DBAPIError as err:
      _log.error("reopen could not detach the closing entry; resumable", err, ids)
      return _incomplete("closing_entry_id")

  period = await fetch_period(session, company_id, period_id)
  if period is None or period["is_closed"] or period["closing_entry_id"]:
    _log.error("reopen finished but the year does not read as open", None, ids)
    return _incomplete("verify")

  # Same transition listeners see for a plain unlock or a klarmarkera undo.
  await event_bus.emit(event(PeriodUnlocked(period=period, company_id=str(company_id), user_id=str(user_id))), session=session)

  return FiscalYearReopenOutcome(
    ok=True,
    period_name=result.get("period_name") or period["name"],
    resumed=result.get("resumed") is True,
    reversed=reversed_entries,
    superseded_versions=len(result.get("superseded_version_ids") or []),
  )
