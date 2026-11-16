"""Corrections of a POSTED verifikat (port of src/lib/core/bookkeeping/journal-entry-corrections.ts, in part: the
commit paths of correctJournalEntryMetadata, strikeJournalEntryLines and redateJournalEntry, and
getJournalEntryRattelseLog, ported early by bookkeeping.api.02 for the dashboard routes; the dry-run previews
(previewMetadataCorrection, previewLineRattelse, previewRedate), which only the v1 operations and MCP tools use, stay
with bookkeeping.api.09).

BFL 5 kap 5 § permits exactly two correction tracks:
  - inline rättelse inside the same verifikat, only in an open, unlocked period: the correct_entry_metadata /
    correct_entry_lines_inline RPCs, which enforce every rule and write the immutable who/when row to
    journal_entry_rattelse_log;
  - storno + re-post (särskild rättelsepost): recordate_entry in storno_service, which moves a verifikat to another
    date or period.
"""

import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.accounts import account_backfill
from api.bookkeeping import engine, storno_service
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import is_bookkeeping_error
from api.common.error_messages import get_error_message
from api.common.port_stub import PortStub
from api.reports import service as reports

STORNO_HINT = "använd rättelseverifikat (storno)."
_LOCKED = re.compile(r"stängd eller låst|Bokföringen är låst")


def _refused(message_sv: str, details: dict[str, Any] | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code="JOURNAL_RATTELSE_REFUSED", message_sv=message_sv, details=details)


def rpc_failure(ctx: OperationContext, rpc: str, entry_id: str, error: Any) -> OperationOutcome:
  """The RPCs report every rule violation as a plain RAISE EXCEPTION (P0001) with a Swedish sentence and the tenant
  guard as 42501: mapped to the registry, the sentence riding along as messageSv."""
  code = getattr(error, "sqlstate", None) or getattr(error, "code", None)
  message = getattr(error, "message", None) or ""
  if code == "P0001":
    message_sv = get_error_message(error)
    # The RPC's own not-found (wrong company or no such entry): a 404, not a refused rule.
    if message.startswith("Verifikationen hittades inte"):
      return OperationOutcome(ok=False, code="JOURNAL_ENTRY_NOT_FOUND")
    if _LOCKED.search(message):
      return OperationOutcome(ok=False, code="JOURNAL_RATTELSE_PERIOD_LOCKED", message_sv=message_sv)  # type: ignore[arg-type]
    return _refused(message_sv)  # type: ignore[arg-type]
  if code == "42501":
    return OperationOutcome(ok=False, code="FORBIDDEN", message_sv=get_error_message(error))  # type: ignore[arg-type]
  # Defensive: a racing attachment can still fire the RESTRICT FK on a struck line.
  if code == "23503":
    return _refused(f"En rad som ska strykas har ett kopplat underlag: {STORNO_HINT}")
  ctx.log.error(f"{rpc} failed", error=message or rpc, entryId=entry_id)
  return OperationOutcome(ok=False, code="JOURNAL_RATTELSE_FAILED")


def _is_rpc_refusal(err: BaseException) -> bool:
  return isinstance(err, DBAPIError) or isinstance(getattr(err, "sqlstate", None), str) or isinstance(getattr(err, "code", None), str)


async def correct_journal_entry_metadata(ctx: OperationContext, entry_id: str, input_: dict[str, Any]) -> OperationOutcome:
  try:
    async with ctx.session.begin_nested():
      data = await engine.correct_entry_metadata(ctx.session, ctx.company_id, entry_id, input_.get("description"), input_.get("entry_date"), ctx.user_id)
  except Exception as err:
    if not _is_rpc_refusal(err):
      raise
    return rpc_failure(ctx, "correct_entry_metadata", entry_id, err)
  return OperationOutcome(ok=True, data=data or {})


async def strike_journal_entry_lines(ctx: OperationContext, entry_id: str, input_: dict[str, Any]) -> OperationOutcome:
  # Seed the standard BAS accounts the replacement lines reference but the chart lacks; unknown numbers stay missing
  # and fail the RPC's chart check with a clear error.
  account_numbers = list(dict.fromkeys(line["account_number"] for line in input_["lines"]))
  if account_numbers:
    await account_backfill.backfill_standard_bas_accounts(ctx.session, ctx.company_id, ctx.user_id, account_numbers)
  new_lines = [
    {
      "account_number": line["account_number"],
      "debit_amount": line["debit_amount"],
      "credit_amount": line["credit_amount"],
      "line_description": line.get("line_description"),
      "dimensions": line.get("dimensions") or {},
    }
    for line in input_["lines"]
  ]
  try:
    async with ctx.session.begin_nested():
      data = await engine.correct_entry_lines_inline(ctx.session, ctx.company_id, entry_id, input_["strike_line_ids"], new_lines, ctx.user_id)
  except Exception as err:
    if not _is_rpc_refusal(err):
      raise
    return rpc_failure(ctx, "correct_entry_lines_inline", entry_id, err)
  return OperationOutcome(ok=True, data=data or {})


def _bookkeeping_failure(err: BaseException) -> OperationOutcome:
  code = getattr(err, "code", None)
  return OperationOutcome(ok=False, code=code if isinstance(code, str) else "BOOKKEEPING_DATABASE_ERROR", error=err)


async def redate_journal_entry(ctx: OperationContext, entry_id: str, input_: dict[str, Any]) -> OperationOutcome:
  try:
    result = await storno_service.recordate_entry(
      ctx.session, ctx.company_id, ctx.user_id, entry_id, input_["new_entry_date"], allow_deep_chain=input_.get("allow_deep_chain")
    )
  except PortStub:
    # Another module's missing port is not a failed recordate: surface it.
    raise
  except Exception as err:
    if not is_bookkeeping_error(err):
      ctx.log.error("recordate failed", error=repr(err), entryId=entry_id)  # noqa: TRY400 - the TS log.error
    return _bookkeeping_failure(err)
  return OperationOutcome(ok=True, data=result)


async def get_journal_entry_rattelse_log(ctx: OperationContext, entry_id: str) -> OperationOutcome:
  """The entry's inline rättelse history, newest first, each row with the actor's label. Best-effort labels: a
  failed lookup leaves them null. 404 for an entry outside the company, so the empty log cannot probe existence."""
  try:
    async with ctx.session.begin_nested():
      found = (
        await ctx.session.execute(
          text("SELECT id FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"), {"id": entry_id, "c": ctx.company_id}
        )
      ).all()
  except DBAPIError:
    return OperationOutcome(ok=False, code="JOURNAL_RATTELSE_LOG_FAILED")
  if not found:
    return OperationOutcome(ok=False, code="JOURNAL_ENTRY_NOT_FOUND")
  try:
    async with ctx.session.begin_nested():
      rows = [
        pg_row(r)
        for r in (
          await ctx.session.execute(
            text("""
              SELECT id, rattelse_type, old_description, new_description, old_entry_date, new_entry_date, struck_lines, added_lines, actor,
                     created_at, source, external_signature
                FROM journal_entry_rattelse_log WHERE company_id = :c AND journal_entry_id = CAST(:id AS uuid) ORDER BY created_at DESC
            """),
            {"c": ctx.company_id, "id": entry_id},
          )
        ).mappings()
      ]
  except DBAPIError:
    return OperationOutcome(ok=False, code="JOURNAL_RATTELSE_LOG_FAILED")

  actor_ids = list(dict.fromkeys(r["actor"] for r in rows if r["actor"]))
  labels: dict[str, str] = {}
  if actor_ids:
    try:
      async with ctx.session.begin_nested():
        labels = await reports.resolve_user_labels_from_profiles(ctx.session, actor_ids)
    except PortStub:
      # Another module's missing port is not a failed best-effort lookup: surface it.
      raise
    except Exception:
      labels = {}
  return OperationOutcome(ok=True, data=[{**row, "actor_label": labels.get(row["actor"]) if row["actor"] else None} for row in rows])
