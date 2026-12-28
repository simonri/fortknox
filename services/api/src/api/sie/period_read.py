"""Reading the books outside unfinished SIE imports (src/lib/import/sie-period-read.ts, and the database functions
acquire_sie_period_read and finish_sie_period_read it calls; db_objects: import_export, python_service, at f55bc8614).

An export, a report or a filing reads the ledger in many queries, and an import posts a year in many transactions. A lease on
the company keeps an import from starting while such a read runs, and a read from starting while a year is held."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Final, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.bookkeeping.journal_rpc import RpcError, as_rpc_error
from api.common.db import DBContext, current_db_context, set_session_context
from api.common.js_error import error_with
from api.sie.job_rpc import COMPANY_LOCK, STALE, Id, uid

log = structlog.get_logger("sie-period-read")

type ReadPurpose = Literal["sie_export", "vat_submission", "report_export"]

EXTERNAL_LEDGER_REPORTS: Final = frozenset(
  {
    *("gnubok_get_trial_balance", "gnubok_get_vat_report", "gnubok_vat_review_widget", "gnubok_vat_close_check"),
    *("gnubok_get_kpi_report", "gnubok_get_income_statement", "gnubok_get_balance_sheet", "gnubok_get_general_ledger"),
    *("gnubok_get_ar_ledger", "gnubok_get_supplier_ledger", "gnubok_get_dimension_pnl", "gnubok_get_salary_journal"),
    *("gnubok_query_journal", "gnubok_get_reconciliation_status", "gnubok_year_end_readiness"),
    *("gnubok_preview_arsredovisning", "gnubok_validate_arsredovisning", "gnubok_vat_declaration_validate"),
    # The filing reports of the operation registry; the v1 doors hold the lease by their reports.* id.
    *("gnubok_get_ink2_declaration", "gnubok_get_ink3_underlag", "gnubok_get_ne_bilaga", "gnubok_get_periodisk_sammanstallning"),
    *("gnubok_get_cash_flow_statement", "gnubok_get_bokslutsbilagor", "gnubok_get_behandlingshistorik"),
    *("gnubok_get_vat_settlement_proposal", "gnubok_get_forenklat_arsbokslut"),
    # Defined measures: the MCP tools by name, the v1 doors by operation id. Their list reads nothing.
    *("gnubok_get_measure", "gnubok_explain_measure", "measures.get", "measures.explain"),
    # The unexplained queue: every door runs the checks over the ledger, the list included.
    *("gnubok_list_unexplained", "gnubok_get_unexplained", "gnubok_explain_unexplained"),
    *("unexplained.list", "unexplained.get", "unexplained.explain"),
  }
)


async def _require_member(session: AsyncSession, company_id: UUID) -> None:
  allowed = await session.execute(text("SELECT app.current_user_id() IS NULL OR public.caller_is_company_member(:c)"), {"c": company_id})
  if not allowed.scalar_one():
    raise RpcError("Company access required", "42501")


@as_rpc_error
async def acquire_sie_period_read(session: AsyncSession, company_id: Id, purpose: str) -> UUID:
  """`acquire_sie_period_read(p_company_id, p_purpose)`: a five-minute lease's token. Refused with 55000 while an import holds
  one of the company's years. Under a lock_timeout it fails with 55P03 behind an uncommitted hold."""
  company = {"c": uid(company_id)}
  await _require_member(session, company["c"])
  await session.execute(text(f"SELECT pg_advisory_xact_lock({COMPANY_LOCK})"), company)
  await session.execute(text("SELECT 1 FROM fiscal_periods WHERE company_id = :c ORDER BY id FOR SHARE"), company)
  held = await session.execute(text("SELECT EXISTS (SELECT 1 FROM fiscal_periods WHERE company_id = :c AND import_hold IS NOT NULL)"), company)
  if held.scalar_one():
    raise RpcError("SIE_IMPORT_HOLD: importen pågår eller är oavslutad: fortsätt eller ångra den", STALE)
  await session.execute(text("DELETE FROM sie_period_read_leases WHERE company_id = :c AND expires_at < clock_timestamp()"), company)
  leased = await session.execute(
    text("""INSERT INTO sie_period_read_leases (company_id, expires_at, purpose)
              VALUES (:c, clock_timestamp() + interval '5 minutes', :p) RETURNING token"""),
    {**company, "p": purpose},
  )
  return UUID(str(leased.scalar_one()))


@as_rpc_error
async def finish_sie_period_read(session: AsyncSession, company_id: Id, token: Id, require_valid: bool = True) -> None:
  """`finish_sie_period_read(p_company_id, p_token, p_require_valid)`: release the lease. With `require_valid` a lease that
  has run out or is gone refuses with 55000: an import may have written while the caller read. The refusal rolls the
  release back too, as the RAISE did."""
  company = uid(company_id)
  await _require_member(session, company)
  await session.execute(text(f"SELECT pg_advisory_xact_lock({COMPANY_LOCK})"), {"c": company})
  released = await session.execute(
    text("DELETE FROM sie_period_read_leases WHERE company_id = :c AND token = :t RETURNING expires_at > clock_timestamp()"),
    {"c": company, "t": uid(token)},
  )
  if require_valid and not released.scalar_one_or_none():
    raise RpcError("SIE export or filing snapshot expired; retry", STALE)


@asynccontextmanager
async def _beside(session: AsyncSession) -> AsyncIterator[AsyncSession]:
  """A transaction of its own beside the caller's, in its context: the lease must be committed before the read starts, or no
  import would see it, and the company's lock must not be held through a report. On a test's connection, a savepoint."""
  maker = async_sessionmaker(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")
  async with maker() as own:
    await set_session_context(own, current_db_context(session) or DBContext())
    yield own
    await own.commit()


async def with_sie_period_read[T](session: AsyncSession, company_id: Id, purpose: ReadPurpose, read: Callable[[], Awaitable[T]]) -> T:
  """withSIEPeriodRead: `read` under a lease. An unfinished import refuses it before it starts, as a CONFLICT; a lease that
  ran out meanwhile discards its result."""
  try:
    async with _beside(session) as own:
      token = await acquire_sie_period_read(own, company_id, purpose)
  except RpcError as refused:
    # Without a cause: the error mappers would answer the cause's SQLSTATE for the CONFLICT.
    raise error_with(refused.message, code="CONFLICT" if refused.code == STALE else refused.code) from None
  try:
    result = await read()
    try:
      async with _beside(session) as own:
        await finish_sie_period_read(own, company_id, token)
    except RpcError as expired:
      raise Exception(expired.message) from None
    return result
  except Exception:
    await _release(session, company_id, token)
    raise


async def _release(session: AsyncSession, company_id: Id, token: UUID) -> None:
  """Best effort beside the failure being raised: a lease left behind runs out by itself."""
  try:
    async with _beside(session) as own:
      await finish_sie_period_read(own, company_id, token, False)
  except (RpcError, SQLAlchemyError) as error:
    log.warning("sie period read lease not released", companyId=str(company_id), error=str(error))


async def with_sie_external_report[T](session: AsyncSession, company_id: Id | None, operation: str, read: Callable[[], Awaitable[T]]) -> T:
  """withSIEExternalReport: an external report (a v1 operation id or an MCP tool name) has no dashboard banner to say that an
  import is unfinished, so the whole response, a PDF's rendering too, is read under a lease. Status polling and reference
  data stay available while an import is recovered."""
  if company_id and (operation.startswith("reports.") or operation in EXTERNAL_LEDGER_REPORTS):
    return await with_sie_period_read(session, company_id, "report_export", read)
  return await read()


async def read_sie_undo_lock_refusal(session: AsyncSession, company_id: Id, import_id: Id) -> str | None:
  """readSIEUndoLockRefusal (crm#1022): why a lock stops an import's undo now, for previews. Each storno is dated like the
  verifikat it reverses, so a closed or locked year, or a lock date on or after the first of them, refuses. The Swedish
  sentence names what to unlock; the undo asks the same question itself."""
  from api.sie.job_admission import sie_undo_lock_refusal

  return await sie_undo_lock_refusal(session, company_id, import_id) or None
