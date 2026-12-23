"""Corrections of a POSTED verifikat (port of src/lib/core/bookkeeping/journal-entry-corrections.ts: the commit paths of
correctJournalEntryMetadata, strikeJournalEntryLines and redateJournalEntry, and getJournalEntryRattelseLog, ported
early by bookkeeping.api.02 for the dashboard routes; the dry-run previews (previewMetadataCorrection,
previewLineRattelse, previewRedate and their pre-reads), which the v1 operations and MCP tools use, by
bookkeeping.api.09; at the f55bc8614 pin by bookkeeping.delta.26).

The dry run (the MCP staging preview and v1 ?dry_run=true) replays the RPCs' and recordate_entry's rules as reads and
answers the resulting lines. It never calls an RPC, the engine or the account backfill, so it spends no voucher number
and writes no row. The RPC stays authoritative: it re-checks everything at commit.

BFL 5 kap 5 § permits exactly two correction tracks:
  - inline rättelse inside the same verifikat, only in an open, unlocked period: the correct_entry_metadata /
    correct_entry_lines_inline RPCs, which enforce every rule and write the immutable who/when row to
    journal_entry_rattelse_log;
  - storno + re-post (särskild rättelsepost): recordate_entry in storno_service, which moves a verifikat to another
    date or period.
"""

import re
from collections.abc import Callable
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.accounts import account_backfill
from api.accounts import service as ledger
from api.bookkeeping import engine, period_service, posting_port
from api.bookkeeping.correction_bank_leg import is_bank_ledger_account
from api.bookkeeping.correction_chain import CORRECTION_CHAIN_GUARD_DEPTH, correction_chain_depth
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.import_vat_base import refuse_corrected_import_vat_without_base
from api.bookkeeping.ledger_business_events import correction_business_events
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.own_correction_flow import assert_no_own_correction_flow, salary_run_own_flow_refusal
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import (
  AccountsNotInChartError,
  CannotCorrectNonPostedError,
  CorrectionChainTooDeepError,
  JournalEntryNotFoundError,
  MeaninglessCorrectionError,
  NoOpenPeriodForDateError,
  SalaryRunCorrectionOwnFlowError,
  TargetPeriodClosedError,
  TargetPeriodLockedError,
  is_bookkeeping_error,
)
from api.bookkeeping.storno_target import DATE_FIXED_SOURCE_TYPES, StornoTarget, standing_storno_of
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.js_json import js_number, utf16_sort_key
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.money import round_ore_double
from api.public_v1 import service as public_v1
from api.reports import service as reports

STORNO_HINT = "använd rättelseverifikat (storno)."
_LOCKED = re.compile(r"stängd eller låst|Bokföringen är låst")


def _refused(message_sv: str, details: dict[str, Any] | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code="JOURNAL_RATTELSE_REFUSED", message_sv=message_sv, details=details)


def rpc_failure(ctx: OperationContext, rpc: str, entry_id: str, error: Any) -> OperationOutcome:
  """The RPCs report every rule violation as a plain RAISE EXCEPTION (P0001) with a Swedish sentence and the tenant
  guard as 42501: mapped to the registry, the sentence riding along as messageSv. The one P0001 with a HINT of ours, a
  booked salary run's verifikat, answers as the error correct_entry raises for it."""
  code = getattr(error, "sqlstate", None) or getattr(error, "code", None)
  message = getattr(error, "message", None) or ""
  if code == "P0001":
    salary_run = salary_run_own_flow_refusal(getattr(error, "hint", None), getattr(error, "details", None))
    if salary_run is not None:
      return OperationOutcome(ok=False, code=salary_run.code, error=salary_run)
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


async def correct_journal_entry_metadata(ctx: OperationContext, entry_id: str, input_: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  if dry_run:
    return await _preview_metadata_correction(ctx, entry_id, input_)
  stornoed = await _stornoed_refusal(ctx, entry_id)
  if stornoed is not None:
    return stornoed
  try:
    async with ctx.session.begin_nested():
      data = await engine.correct_entry_metadata(ctx.session, ctx.company_id, entry_id, input_.get("description"), input_.get("entry_date"), ctx.user_id)
  except Exception as err:
    if not _is_rpc_refusal(err):
      raise
    return rpc_failure(ctx, "correct_entry_metadata", entry_id, err)
  return OperationOutcome(ok=True, data=data or {})


def rattelse_moved_date(data: dict[str, Any]) -> bool:
  """rattelseMovedDate (ported early by bookkeeping.delta.03 for the correct-metadata route): the metadata rättelse
  changed the verifikat's date."""
  return data.get("changed") is True and data.get("new_entry_date") != data.get("old_entry_date")


async def strike_journal_entry_lines(ctx: OperationContext, entry_id: str, input_: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  if dry_run:
    return await _preview_line_rattelse(ctx, entry_id, input_)
  stornoed = await _stornoed_refusal(ctx, entry_id)
  if stornoed is not None:
    return stornoed

  # The RPC knows no momsrutor: the importmoms rule (#94) runs here, on the verifikat as the rättelse leaves it. An
  # entry this read cannot see is the RPC's to refuse (not found, other company).
  current = await _rows_or_empty(
    ctx,
    "SELECT e.source_type, l.id AS line_id, l.account_number, l.debit_amount, l.credit_amount FROM journal_entries e"
    + " LEFT JOIN journal_entry_lines l ON l.journal_entry_id = e.id WHERE e.id = CAST(CAST(:id AS text) AS uuid) AND e.company_id = :c",
    {"id": entry_id, "c": ctx.company_id},
  )
  if current:
    struck = set(input_["strike_line_ids"])
    kept = [row for row in current if row["line_id"] is not None and row["line_id"] not in struck]
    import_vat = await _import_vat_refusal(ctx, current[0]["source_type"], [*kept, *input_["lines"]])
    if import_vat is not None:
      return import_vat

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


async def _import_vat_refusal(ctx: OperationContext, source_type: str, resulting: list[dict[str, Any]]) -> OperationOutcome | None:
  """Importmoms (rutor 60-62) with no ruta 50 line in the verifikat the rättelse leaves, kept and added lines together
  (#94): refused as the booking doors refuse it (#83)."""
  refusal = await refuse_corrected_import_vat_without_base(ctx.session, ctx.company_id, source_type, resulting)
  if refusal is None:
    return None
  return OperationOutcome(ok=False, code=refusal.code, details=dict(refusal.details), message_sv=refusal.message_sv)


def _bookkeeping_failure(err: BaseException) -> OperationOutcome:
  code = getattr(err, "code", None)
  return OperationOutcome(ok=False, code=code if isinstance(code, str) else "BOOKKEEPING_DATABASE_ERROR", error=err)


async def redate_journal_entry(
  ctx: OperationContext, entry_id: str, input_: dict[str, Any], *, dry_run: bool = False, posting: Callable[[], dict[str, Any]] | None = None
) -> OperationOutcome:
  """redateJournalEntry: move a posted verifikat to another date (recordate_entry) through the posting port. `posting` is
  what the door saw (its link basis), read only while POSTING_EVENTS is on."""
  if dry_run:
    return await _preview_redate(ctx, entry_id, input_)
  try:
    result = await posting_port.correct_journal_entry(
      ctx.session,
      ctx.company_id,
      ctx.user_id,
      entry_id=entry_id,
      **correction_business_events(
        entry_id=entry_id, occurred_on=today_iso_stockholm, link_basis=lambda: posting().get("linkBasis") if posting is not None else None
      ),
      correction={"new_date": input_["new_entry_date"], "options": {"allow_deep_chain": input_.get("allow_deep_chain")}},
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
        labels = await reports.resolve_user_labels_from_profiles(ctx.session, actor_ids, ctx.company_id)
    except PortStub:
      # Another module's missing port is not a failed best-effort lookup: surface it.
      raise
    except Exception:
      labels = {}
  return OperationOutcome(ok=True, data=[{**row, "actor_label": labels.get(row["actor"]) if row["actor"] else None} for row in rows])


# ---------------------------------------------------------------------------------------------------------------------
# Dry-run previews (bookkeeping.api.09)
# ---------------------------------------------------------------------------------------------------------------------

# Entry types whose lines keep their dedicated flows (same list as the RPC).
LINE_RATTELSE_EXCLUDED_SOURCES = ("storno", "year_end", "vat_settlement")


def _voucher_label(entry: dict[str, Any]) -> str | None:
  return format_voucher(entry) if entry.get("voucher_number") else None


async def _rows(ctx: OperationContext, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  """A read in a savepoint, as PostgREST JSON rows; a failed read raises DBAPIError with the session intact."""
  async with ctx.session.begin_nested():
    return [pg_row(r) for r in (await ctx.session.execute(text(sql), params)).mappings()]


async def _rows_or_empty(ctx: OperationContext, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  """A read whose error the TS ignored (`data ?? []`)."""
  try:
    return await _rows(ctx, sql, params)
  except DBAPIError:
    return []


async def _load_posted_entry(ctx: OperationContext, entry_id: str) -> dict[str, Any] | OperationOutcome:
  try:
    rows = await _rows(
      ctx,
      "SELECT id, status, description, entry_date, source_type, source_id, fiscal_period_id, voucher_series, voucher_number FROM journal_entries"
      + " WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
      {"id": entry_id, "c": ctx.company_id},
    )
  except DBAPIError as e:
    ctx.log.error("failed to load journal entry for rättelse preview", error=str(e.orig), entryId=entry_id)  # noqa: TRY400 - the TS log.error
    return OperationOutcome(ok=False, code="JOURNAL_RATTELSE_FAILED")
  if not rows:
    return OperationOutcome(ok=False, code="JOURNAL_ENTRY_NOT_FOUND")
  entry = rows[0]
  if entry["status"] != "posted":
    return OperationOutcome(ok=False, code="CANNOT_CORRECT_NON_POSTED", details={"current_status": entry["status"]})
  return await _stornoed_refusal(ctx, entry_id) or entry


async def _stornoed_refusal(ctx: OperationContext, entry_id: str) -> OperationOutcome | None:
  """A verifikat corrected by a storno in a later open period stays 'posted' in its own year (storno_target), so its
  status alone lets an inline rättelse through once that year is unlocked: its lines would change under the storno that
  already reverses them. Refused on the preview and the commit alike, and by both RPCs with the same sentence. Fails
  closed when the read fails."""
  try:
    storno = await standing_storno_of(ctx.session, ctx.company_id, entry_id)
  except Exception as err:
    ctx.log.error("failed to read the stornos of a verifikat for rättelse", error=repr(err), entryId=entry_id)  # noqa: TRY400 - the TS log.error
    return OperationOutcome(ok=False, code="JOURNAL_RATTELSE_FAILED")
  if storno is None:
    return None
  return _refused(
    "Verifikationen är redan rättad med storno i en senare period. Rätta det rättade verifikatet i stället.",
    {"rule": "stornoed_in_later_period", "storno_id": storno["id"]},
  )


async def _load_open_period(ctx: OperationContext, entry: dict[str, Any], dates_to_check: list[str]) -> dict[str, Any] | OperationOutcome:
  """Open, unlocked period and entry date after the company lock date (the RPCs' envelope)."""
  try:
    periods = await _rows(
      ctx,
      "SELECT is_closed, locked_at, period_start, period_end, opening_balance_entry_id FROM fiscal_periods WHERE id = CAST(:id AS uuid) AND company_id = :c",
      {"id": entry["fiscal_period_id"], "c": ctx.company_id},
    )
  except DBAPIError:
    periods = []
  if not periods:
    ctx.log.error("failed to load fiscal period for rättelse preview", entryId=entry["id"])
    return OperationOutcome(ok=False, code="JOURNAL_RATTELSE_FAILED")
  period = periods[0]
  if period["is_closed"] or period["locked_at"]:
    return OperationOutcome(
      ok=False,
      code="JOURNAL_RATTELSE_PERIOD_LOCKED",
      details={"fiscal_period_id": entry["fiscal_period_id"], "reason": "period_is_closed" if period["is_closed"] else "period_locked_at_set"},
    )
  try:
    settings = await _rows(ctx, "SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c", {"c": ctx.company_id})
  except DBAPIError as e:
    # Unknown lock date: the entry could be behind it. Fail closed.
    ctx.log.error("failed to read the company lock date for rättelse preview", error=str(e.orig))  # noqa: TRY400 - the TS log.error
    return OperationOutcome(ok=False, code="JOURNAL_RATTELSE_FAILED")
  lock_through = settings[0]["bookkeeping_locked_through"] if settings else None
  if lock_through and any(d <= lock_through for d in dates_to_check):
    return OperationOutcome(
      ok=False,
      code="JOURNAL_RATTELSE_PERIOD_LOCKED",
      message_sv=f"Bokföringen är låst t.o.m. {lock_through}: {STORNO_HINT}",
      details={"reason": "company_lock_date_covers", "bookkeeping_locked_through": lock_through},
    )
  return period


async def _preview_metadata_correction(ctx: OperationContext, entry_id: str, input_: dict[str, Any]) -> OperationOutcome:
  loaded = await _load_posted_entry(ctx, entry_id)
  if isinstance(loaded, OperationOutcome):
    return loaded
  entry = loaded

  description = input_.get("description")
  trimmed = js_trim(description) if isinstance(description, str) else None
  new_description = trimmed if trimmed else entry["description"]
  new_date = input_["entry_date"] if input_.get("entry_date") is not None else entry["entry_date"]
  date_moves = new_date != entry["entry_date"]

  if entry["source_type"] == "storno":
    return _refused("Stornoverifikat kan inte rättas: rätta eller återför originalverifikatet i stället.")
  if date_moves and entry["source_type"] in DATE_FIXED_SOURCE_TYPES:
    return _refused("Datumet på den här verifikationstypen kan inte ändras.", {"source_type": entry["source_type"]})

  open_ = await _load_open_period(ctx, entry, [entry["entry_date"], new_date])
  if isinstance(open_, OperationOutcome):
    return open_
  period = open_
  if date_moves and (new_date < period["period_start"] or new_date > period["period_end"]):
    return _refused(
      f"Nytt datum måste ligga inom samma bokföringsperiod ({period['period_start']} till {period['period_end']}). "
      + 'Använd "Flytta till annat datum" för att byta period.',
      {"period_start": period["period_start"], "period_end": period["period_end"], "use": "POST /journal-entries/{id}/redate"},
    )

  # A booked salary run's verifikat keeps its date, as correct_entry_metadata refuses it; its text alone is corrected.
  if date_moves:
    salary_run = await _salary_run_refusal(ctx, entry)
    if salary_run is not None:
      return salary_run

  changed = new_description != entry["description"] or date_moves
  return OperationOutcome(
    ok=True,
    dry_run=True,
    preview={
      "journal_entry_id": entry["id"],
      "voucher": _voucher_label(entry),
      "changed": changed,
      "old_description": entry["description"],
      "new_description": new_description,
      "old_entry_date": entry["entry_date"],
      "new_entry_date": new_date,
      "fiscal_period_id": entry["fiscal_period_id"],
      "will": (
        "correct the text/date inside the same verifikat and log the old and new values with who and when (BFL 5 kap 5 § and 9 §);"
        + " no new verifikat, no voucher number"
        if changed
        else "change nothing: the values equal the current ones"
      ),
    },
  )


def _num(value: Any) -> float:
  """`Number(x) || 0`."""
  try:
    f = float(value)
  except (TypeError, ValueError):
    return 0.0
  return 0.0 if f != f else f


def _line_key(line: dict[str, Any]) -> str:
  """Canonical key of a line, the same fields the RPC compares for "changes nothing"."""
  dims = line["dimensions"]
  dims_key = ",".join(f"{k}={dims[k]}" for k in sorted(dims, key=utf16_sort_key))
  return "|".join(
    [
      line["account_number"],
      js_number(round_ore_double(line["debit_amount"])),
      js_number(round_ore_double(line["credit_amount"])),
      line["line_description"] if line["line_description"] is not None else "",
      dims_key,
    ]
  )


def _to_preview_line(row: dict[str, Any]) -> dict[str, Any]:
  return {
    "id": row["id"],
    "account_number": row["account_number"],
    "debit_amount": round_ore_double(_num(row["debit_amount"])),
    "credit_amount": round_ore_double(_num(row["credit_amount"])),
    "line_description": row["line_description"],
    "dimensions": row["dimensions"] if row["dimensions"] is not None else {},
  }


def _sum_side(lines: list[dict[str, Any]], side: str) -> float:
  total: float = 0
  for line in lines:
    total = total + line[side]
  return round_ore_double(total)


async def _salary_run_refusal(ctx: OperationContext, entry: dict[str, Any]) -> OperationOutcome | None:
  """A booked salary run's verifikat, while Korrigera lönekörning can correct the run: refused by the rule correct_entry
  runs, as the RPCs refuse it at commit. Its own period is open here, so the rättelse is not moved. Asked for
  salary_payment only: an opening balance is corrected inline (its own flow uses this RPC), and the excluded types never
  reach here. Fails closed when the run cannot be read."""
  if entry["source_type"] != "salary_payment":
    return None
  try:
    await assert_no_own_correction_flow(ctx.session, ctx.company_id, entry, StornoTarget(entry["entry_date"], entry["fiscal_period_id"], moved=False))
  except SalaryRunCorrectionOwnFlowError as err:
    return OperationOutcome(ok=False, code=err.code, error=err)
  except Exception as err:
    ctx.log.error("failed to read the salary run for rättelse preview", error=repr(err), entryId=entry["id"])  # noqa: TRY400 - the TS log.error
    return OperationOutcome(ok=False, code="JOURNAL_RATTELSE_FAILED")
  return None


async def _load_anchors(ctx: OperationContext, entry_id: str) -> dict[str, Any]:
  params = {"c": ctx.company_id, "je": entry_id}
  tx = await _rows_or_empty(ctx, "SELECT id FROM transactions WHERE company_id = :c AND journal_entry_id = CAST(:je AS uuid) LIMIT 1", params)
  links = await _rows_or_empty(ctx, "SELECT id FROM transaction_voucher_links WHERE company_id = :c AND journal_entry_id = CAST(:je AS uuid) LIMIT 1", params)
  invoice_payments = await _rows_or_empty(ctx, "SELECT id FROM invoice_payments WHERE journal_entry_id = CAST(:je AS uuid) LIMIT 1", {"je": entry_id})
  supplier_payments = await _rows_or_empty(ctx, "SELECT id FROM supplier_invoice_payments WHERE journal_entry_id = CAST(:je AS uuid) LIMIT 1", {"je": entry_id})
  bank = len(tx) > 0 or len(links) > 0
  cash_ledger_accounts: list[str] = []
  if bank:
    cash = await _rows_or_empty(ctx, "SELECT ledger_account FROM cash_accounts WHERE company_id = :c", {"c": ctx.company_id})
    cash_ledger_accounts = [r["ledger_account"] for r in cash if r["ledger_account"]]
  return {
    "bank": bank,
    "customer_payment": len(invoice_payments) > 0,
    "supplier_payment": len(supplier_payments) > 0,
    "cash_ledger_accounts": cash_ledger_accounts,
  }


async def _preview_line_rattelse(ctx: OperationContext, entry_id: str, input_: dict[str, Any]) -> OperationOutcome:
  loaded = await _load_posted_entry(ctx, entry_id)
  if isinstance(loaded, OperationOutcome):
    return loaded
  entry = loaded

  if entry["source_type"] in LINE_RATTELSE_EXCLUDED_SOURCES:
    return _refused("Den här verifikationstypen kan inte rättas radvis: använd dess egen rättelsefunktion.", {"source_type": entry["source_type"]})
  is_opening_balance = entry["source_type"] == "opening_balance"

  open_ = await _load_open_period(ctx, entry, [entry["entry_date"]])
  if isinstance(open_, OperationOutcome):
    return open_

  salary_run = await _salary_run_refusal(ctx, entry)
  if salary_run is not None:
    return salary_run

  if is_opening_balance:
    if open_["opening_balance_entry_id"] != entry["id"]:
      return _refused("Verifikationen är inte periodens aktuella ingående balans.")
    year_end = await _rows_or_empty(
      ctx,
      "SELECT id FROM journal_entries WHERE company_id = :c AND fiscal_period_id = CAST(:fp AS uuid)"
      + " AND source_type = 'year_end' AND status = 'posted' LIMIT 1",
      {"c": ctx.company_id, "fp": entry["fiscal_period_id"]},
    )
    if year_end:
      return _refused("Perioden har ett bokslut. Återför bokslutet innan ingående balanser kan rättas.")

  try:
    lines = await _rows(
      ctx,
      "SELECT id, account_number, debit_amount, credit_amount, line_description, currency, dimensions, sort_order FROM journal_entry_lines"
      + " WHERE journal_entry_id = CAST(:je AS uuid) ORDER BY sort_order",
      {"je": entry["id"]},
    )
  except DBAPIError as e:
    ctx.log.error("failed to load journal lines for rättelse preview", error=str(e.orig), entryId=entry_id)  # noqa: TRY400 - the TS log.error
    return OperationOutcome(ok=False, code="JOURNAL_RATTELSE_FAILED")

  strike_ids = list(dict.fromkeys(input_.get("strike_line_ids") or []))
  by_id = {line["id"]: line for line in lines}
  if any(i not in by_id for i in strike_ids):
    return _refused("En eller flera rader som ska strykas hör inte till verifikationen.")
  struck_rows = [by_id[i] for i in strike_ids]
  if any(line["currency"] and line["currency"] != "SEK" for line in struck_rows):
    return _refused(f"Rader i utländsk valuta kan inte strykas: {STORNO_HINT}")
  if strike_ids:
    linked = await _rows_or_empty(
      ctx,
      "SELECT id FROM document_attachments WHERE company_id = :c AND journal_entry_line_id = ANY(CAST(:ids AS uuid[])) LIMIT 1",
      {"c": ctx.company_id, "ids": strike_ids},
    )
    if linked:
      return _refused(f"En rad som ska strykas har ett kopplat underlag: {STORNO_HINT}")

  # Replacement lines: the same shape rules the RPC applies, SEK only.
  added: list[dict[str, Any]] = []
  for line in input_.get("lines") or []:
    debit = round_ore_double(float(line.get("debit_amount") or 0))
    credit = round_ore_double(float(line.get("credit_amount") or 0))
    if is_opening_balance and line["account_number"][:1] not in ("1", "2"):
      return _refused(f"Resultatkonton (klass 3-8) kan inte användas i ingående balanser (konto {line['account_number']}).")
    if debit == 0 and credit == 0:
      return _refused(f"En rad måste ha ett belopp (konto {line['account_number']}).")
    description = line.get("line_description")
    added.append(
      {
        "account_number": line["account_number"],
        "debit_amount": debit,
        "credit_amount": credit,
        "line_description": js_trim(description) if isinstance(description, str) and js_trim(description) else None,
        "dimensions": line.get("dimensions") or {},
      }
    )

  # Chart check: the RPC requires the account to exist (active or not); a standard BAS account with no row is seeded
  # at commit, anything else fails.
  new_accounts = list(dict.fromkeys(line["account_number"] for line in added))
  would_seed: list[str] = []
  if new_accounts:
    try:
      chart_rows = await _rows(
        ctx,
        "SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(CAST(:nums AS text[]))",
        {"c": ctx.company_id, "nums": new_accounts},
      )
    except DBAPIError as e:
      ctx.log.error("failed to read the chart for rättelse preview", error=str(e.orig), entryId=entry_id)  # noqa: TRY400 - the TS log.error
      return OperationOutcome(ok=False, code="JOURNAL_RATTELSE_FAILED")
    in_chart = {r["account_number"] for r in chart_rows}
    missing = [n for n in new_accounts if n not in in_chart]
    unknown = [n for n in missing if not ledger.get_bas_reference(n)]
    if unknown:
      return OperationOutcome(ok=False, code="ACCOUNTS_NOT_IN_CHART", error=AccountsNotInChartError(unknown))
    would_seed = missing

  # Effective post-state: remaining lines plus the added ones.
  struck_set = set(strike_ids)
  remaining = [_to_preview_line(line) for line in lines if line["id"] not in struck_set]
  struck = [_to_preview_line(line) for line in struck_rows]
  resulting = [*remaining, *added]
  balance = line_balance(resulting)
  total_debit, total_credit = balance.total_debit, balance.total_credit

  if len(resulting) < 2:
    return _refused('Verifikationen måste ha minst två rader efter rättelsen. Använd "Återför (storno)" för att makulera hela verifikationen.')
  if balance.difference != 0:
    return OperationOutcome(ok=False, code="JOURNAL_ENTRY_NOT_BALANCED", details={"total_debit": total_debit, "total_credit": total_credit})
  if total_debit == 0:
    return _refused('Rättelsen skulle nollställa verifikationen. Använd "Återför (storno)" i stället.')
  struck_keys = sorted((_line_key(line) for line in struck), key=utf16_sort_key)
  added_keys = sorted((_line_key(line) for line in added), key=utf16_sort_key)
  if struck_keys == added_keys:
    return OperationOutcome(ok=False, code="MEANINGLESS_CORRECTION", error=MeaninglessCorrectionError("identical_to_original"))
  import_vat = await _import_vat_refusal(ctx, entry["source_type"], resulting)
  if import_vat is not None:
    return import_vat

  # Reconciliation anchors. A reskontra side (15xx under a customer payment, 24xx under a supplier payment) must keep
  # its net; a bank side may only change to the exact linked bank amount, which the RPC computes at commit: the
  # preview flags it instead of guessing.
  net_delta: dict[str, float] = {}
  for line in struck:
    net_delta[line["account_number"]] = net_delta.get(line["account_number"], 0) - (line["debit_amount"] - line["credit_amount"])
  for line in added:
    net_delta[line["account_number"]] = net_delta.get(line["account_number"], 0) + (line["debit_amount"] - line["credit_amount"])
  changed_accounts = [acc for acc, d in net_delta.items() if abs(round_ore_double(d)) >= 0.005]

  anchors = await _load_anchors(ctx, entry["id"])
  for acc in changed_accounts:
    if (anchors["customer_payment"] and acc.startswith("15")) or (anchors["supplier_payment"] and acc.startswith("24")):
      return _refused(
        f"Raden mot konto {acc} kan inte ändras: verifikationen är kopplad till en banktransaktion eller betalning. Använd rättelseverifikat (storno)."
      )
  bank_accounts_changed = [acc for acc in changed_accounts if is_bank_ledger_account(acc, anchors["cash_ledger_accounts"])] if anchors["bank"] else []

  struck_debit = _sum_side(struck, "debit_amount")
  added_debit = _sum_side(added, "debit_amount")
  preview: dict[str, Any] = {
    "journal_entry_id": entry["id"],
    "voucher": _voucher_label(entry),
    "entry_date": entry["entry_date"],
    "description": entry["description"],
    "struck_lines": struck,
    "added_lines": added,
    "resulting_lines": resulting,
    "total_debit": total_debit,
    "total_credit": total_credit,
    "struck_total_debit": struck_debit,
    "added_total_debit": added_debit,
    # The amount this rättelse moves: the larger of what is struck and what is added (the unattended-commit ceiling).
    "changed_amount_sek": max(struck_debit, added_debit),
    "would_seed_accounts": would_seed,
    "anchored_to": {
      "bank_transaction": anchors["bank"],
      "customer_payment": anchors["customer_payment"],
      "supplier_payment": anchors["supplier_payment"],
    },
  }
  if bank_accounts_changed:
    preview["bank_anchor_check"] = {
      "accounts": bank_accounts_changed,
      "note": "The verifikat is linked to a bank transaction: at commit the net on these accounts must equal the linked bank amount,"
      + " or the rättelse is refused and storno is the path.",
    }
  preview["will"] = (
    f"strike {len(struck)} line(s) and add {len(added)} line(s) inside the same verifikat, logging the struck originals with who and when"
    + " (BFL 5 kap 5 §); no new verifikat, no voucher number"
  )
  return OperationOutcome(ok=True, dry_run=True, preview=preview)


async def _preview_redate(ctx: OperationContext, entry_id: str, input_: dict[str, Any]) -> OperationOutcome:
  try:
    rows = await _rows(
      ctx,
      "SELECT id, status, entry_date, description, fiscal_period_id, voucher_series, voucher_number, correction_of_id, reverses_id"
      + " FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
      {"id": entry_id, "c": ctx.company_id},
    )
  except DBAPIError as e:
    ctx.log.error("failed to load journal entry for redate preview", error=str(e.orig), entryId=entry_id)  # noqa: TRY400 - the TS log.error
    rows = []
  if not rows:
    return _bookkeeping_failure(JournalEntryNotFoundError())
  original = rows[0]
  # The TS read the lines in the same select (`lines:journal_entry_lines(...)`), so a failed line read is the same
  # not-found refusal as a failed entry read, before any status check.
  try:
    lines = await _rows(
      ctx,
      "SELECT account_number, debit_amount, credit_amount, line_description, currency, amount_in_currency, dimensions, sort_order"
      + " FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid) ORDER BY sort_order",
      {"je": original["id"]},
    )
  except DBAPIError as e:
    ctx.log.error("failed to load journal entry for redate preview", error=str(e.orig), entryId=entry_id)  # noqa: TRY400 - the TS log.error
    return _bookkeeping_failure(JournalEntryNotFoundError())
  new_entry_date = input_["new_entry_date"]
  if original["status"] != "posted":
    return _bookkeeping_failure(CannotCorrectNonPostedError(original["status"]))
  # Its storno in a later open period already took it out: the redate's own storno would be refused at commit.
  stornoed = await _stornoed_refusal(ctx, entry_id)
  if stornoed is not None:
    return stornoed
  if new_entry_date == original["entry_date"]:
    return _bookkeeping_failure(MeaninglessCorrectionError("no_date_change"))

  # Target: the same two-layer classification recordate_entry runs.
  target = await period_service.resolve_period_status_for_date(ctx.session, ctx.company_id, new_entry_date)
  if target.status == "closed":
    return _bookkeeping_failure(TargetPeriodClosedError(new_entry_date))
  if target.status == "locked":
    return _bookkeeping_failure(TargetPeriodLockedError(new_entry_date, target.lock_date))
  if not target.period_id:
    return _bookkeeping_failure(NoOpenPeriodForDateError(new_entry_date))

  # Source: the storno lands on the ORIGINAL date and period, so that period must still be writable.
  source_lock = await public_v1.check_period_lock(ctx.session, ctx.company_id, original["entry_date"])
  if source_lock.get("locked"):
    return OperationOutcome(
      ok=False,
      code="PERIOD_LOCKED",
      details={
        "reason": source_lock.get("reason"),
        "fiscal_period_id": source_lock["fiscal_period_id"] if source_lock.get("fiscal_period_id") is not None else original["fiscal_period_id"],
        "entry_date": original["entry_date"],
      },
    )

  chain_depth = 0
  if not input_.get("allow_deep_chain"):
    chain = await correction_chain_depth(ctx.session, ctx.company_id, original)
    chain_depth = chain.depth
    if chain.depth >= CORRECTION_CHAIN_GUARD_DEPTH:
      return _bookkeeping_failure(CorrectionChainTooDeepError(chain.depth, chain.root_voucher))

  unresolvable = await ledger.find_unresolvable_accounts(ctx.session, ctx.company_id, [line["account_number"] for line in lines])
  if unresolvable:
    return _bookkeeping_failure(AccountsNotInChartError(unresolvable))

  copied = [
    {
      "account_number": line["account_number"],
      "debit_amount": round_ore_double(_num(line["debit_amount"])),
      "credit_amount": round_ore_double(_num(line["credit_amount"])),
      "line_description": line["line_description"],
      "currency": line["currency"] if line["currency"] is not None else "SEK",
      "dimensions": line["dimensions"] if line["dimensions"] is not None else {},
    }
    for line in lines
  ]
  storno = [
    {
      **line,
      "debit_amount": line["credit_amount"],
      "credit_amount": line["debit_amount"],
      "line_description": f"Storno: {line['line_description'] if line['line_description'] is not None else ''}",
    }
    for line in copied
  ]
  total_debit = _sum_side(copied, "debit_amount")
  series = original["voucher_series"] or "A"
  label = _voucher_label(original)
  return OperationOutcome(
    ok=True,
    dry_run=True,
    preview={
      "journal_entry_id": original["id"],
      "voucher": label,
      "old_entry_date": original["entry_date"],
      "new_entry_date": new_entry_date,
      "source_fiscal_period_id": original["fiscal_period_id"],
      "target_fiscal_period_id": target.period_id,
      "voucher_series": series,
      # What the approval posts: the whole verifikat twice (storno and the re-posted copy).
      "total_debit": total_debit,
      "chain_depth": chain_depth,
      "storno": {
        "entry_date": original["entry_date"],
        "fiscal_period_id": original["fiscal_period_id"],
        "description": f"Storno: {original['description']}",
        "lines": storno,
      },
      "corrected": {
        "entry_date": new_entry_date,
        "fiscal_period_id": target.period_id,
        "description": f"Rättelse: {original['description']}",
        "lines": copied,
      },
      "will": (
        f"post a storno of {label if label is not None else 'the verifikat'} on {original['entry_date']} and a copy with the same lines on"
        + f" {new_entry_date}, mark the original reversed and move its underlag and bank links to the copy (BFL 5 kap 5 §); two new voucher"
        + f" numbers in series {series}"
      ),
    },
  )
