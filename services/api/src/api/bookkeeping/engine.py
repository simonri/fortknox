"""The bookkeeping engine (lib/bookkeeping/engine.ts), the only writer of journal_entries and journal_entry_lines
(PLAN 4.3).

Ported early by bookkeeping.api.01: validateBalance, assertLinesWellFormed, getNextVoucherNumber, findFiscalPeriod,
createDraftEntry, commitEntry, createJournalEntry, cancelOrphanedEntry, reverseEntry and getSwedishLocalDate;
updateDraftEntry by bookkeeping.api.02 (the draft PATCH), with the note write and the storno/rättelse writes
storno_service's correctEntry makes. bookkeeping.api.05 ported the rest: cancelDraftEntry, commitAssetDisposal (its
commit_asset_disposal RPC in journal_rpc), createAssetDepreciationEntry, replaceOpeningBalanceEntry and the SIE chunk
wrappers (their RPCs are assets' and import_export's services).

Entries are the journal_entries row as PostgREST's JSON carried it (api.bookkeeping.rows), with its `lines`. Input
lines are CreateJournalEntryLineInput dicts (account_number, debit_amount, credit_amount, line_description?,
currency?, amount_in_currency?, exchange_rate?, tax_code?, dimensions?, cost_center?, project?). Each Supabase call
runs in a savepoint, so a refused write is the BookkeepingDatabaseError the TS threw and the request's transaction
goes on (each PostgREST call was a transaction of its own).
"""

# ruff: noqa: TRY400 - log.error is the TS log.error, logged without a traceback

import json
from collections.abc import Awaitable, Mapping
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import account_backfill
from api.assets import service as assets
from api.bookkeeping import journal_rpc, payment_sync, support_sie_removal
from api.bookkeeping.actor_context import default_commit_method, get_actor
from api.bookkeeping.correction_chain import CORRECTION_CHAIN_GUARD_DEPTH, correction_chain_depth
from api.bookkeeping.line_side import credit_natural
from api.bookkeeping.rows import SINGLE_ROW_MESSAGE, pg_error_code, pg_error_message, pg_row
from api.bookkeeping.service import (
  AccountsNotInChartError,
  AssetDepreciationRefusedError,
  AssetOpeningChangedError,
  BookkeepingDatabaseError,
  CannotCancelNonDraftError,
  CannotEditNonDraftError,
  CannotReverseNonPostedError,
  CannotReverseStornoError,
  CorrectionChainTooDeepError,
  EntryAlreadyReversedError,
  EntryDateOutsideFiscalPeriodError,
  FiscalPeriodNotFoundError,
  JournalEntryNotBalancedError,
  JournalEntryNotFoundError,
  JournalLineBothSidesNonZeroError,
  JournalLineNegativeAmountError,
  UnusedVoucherAllocation,
  with_unused_voucher_allocation,
)
from api.bookkeeping.voucher_series_resolver import resolve_default_series_for_source
from api.common.dates import today_iso_stockholm
from api.dimensions import service as dimensions
from api.events.bus import event_bus
from api.events.types import JournalEntryCancelled, JournalEntryCommitted, JournalEntryDrafted, JournalEntryReversed, event
from api.invoices import service as invoicing
from api.money import from_double, js_round2, to_double
from api.sie import service as sie
from api.transactions import service as banking

log = structlog.get_logger("bookkeeping.engine")

type Entry = dict[str, Any]
type LineInput = dict[str, Any]


def _amount(value: Any) -> float:
  """`line.debit_amount || 0` as the double the TS summed."""
  return to_double(value) if value else 0.0


def _reduce_sum(values: Any) -> float:
  """`values.reduce((sum, v) => sum + v, 0)`: doubles added left to right. Python's sum() of floats compensates
  (Neumaier, since 3.12), which lands on another double than the TS for some inputs."""
  total = 0.0
  for value in values:
    total += value
  return total


def validate_balance(lines: list[LineInput]) -> tuple[bool, Any, Any]:
  """(valid, total_debit, total_credit): the sums in doubles, öre-rounded (Math.round(x*100)/100); valid when equal
  and above zero."""
  total_debit = js_round2(_reduce_sum(_amount(line.get("debit_amount")) for line in lines))
  total_credit = js_round2(_reduce_sum(_amount(line.get("credit_amount")) for line in lines))
  return total_debit == total_credit and total_debit > 0, total_debit, total_credit


def assert_lines_well_formed(lines: list[LineInput]) -> None:
  """Exactly one of debit_amount / credit_amount above zero, neither below (the DB CHECKs mirror the two halves)."""
  for line in lines:
    debit = line.get("debit_amount") or 0
    credit = line.get("credit_amount") or 0
    if debit < 0 or credit < 0:
      raise JournalLineNegativeAmountError(line["account_number"], debit, credit)
    if debit > 0 and credit > 0:
      raise JournalLineBothSidesNonZeroError(line["account_number"], debit, credit)


def _database_error(operation: str, e: DBAPIError | journal_rpc.RpcError) -> BookkeepingDatabaseError:
  if isinstance(e, journal_rpc.RpcError):
    return BookkeepingDatabaseError(operation, e.message, e.code)
  return BookkeepingDatabaseError(operation, pg_error_message(e), pg_error_code(e))


async def get_next_voucher_number(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, series: str = "A") -> int:
  """The series' next number from voucher_sequences (concurrent-safe INSERT ... ON CONFLICT)."""
  try:
    return await journal_rpc.next_voucher_number(session, company_id, fiscal_period_id, series)
  except journal_rpc.RpcError as e:
    # The TS threw with the message only (no pgCode), and without a cause: a chained RpcError would be read as the
    # error itself by get_structured_error (as_js follows one __cause__ hop to the driver fields).
    raise BookkeepingDatabaseError("get_next_voucher_number", e.message) from None


async def _resolve_account_ids(session: AsyncSession, company_id: UUID | str, lines: list[LineInput], *, include_inactive: bool = False) -> dict[str, str]:
  """account_number → chart_of_accounts.id for the company. Only active accounts unless include_inactive (a storno
  must go through even when an account was deactivated since the original was posted, BFL 5 kap 5§)."""
  numbers = list(dict.fromkeys(line["account_number"] for line in lines))
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text(
            "SELECT id::text, account_number FROM chart_of_accounts WHERE company_id = :c AND account_number IN :numbers"
            + ("" if include_inactive else " AND is_active = true")
          ).bindparams(bindparam("numbers", expanding=True)),
          {"c": str(company_id), "numbers": numbers or [""]},
        )
      ).all()
  except DBAPIError as e:
    raise BookkeepingDatabaseError("resolve_account_ids", pg_error_message(e)) from e
  return {number: account_id for account_id, number in rows}


async def _resolve_series_from_settings(session: AsyncSession, company_id: UUID | str, source_type: str) -> str:
  """company_settings.default_voucher_series_per_source_type for the source type; 'A' on any failure."""
  try:
    async with session.begin_nested():
      row = (
        (await session.execute(text("SELECT default_voucher_series_per_source_type FROM company_settings WHERE company_id = :c"), {"c": str(company_id)}))
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    return "A"
  return resolve_default_series_for_source(dict(row) if row is not None else None, source_type)


async def find_fiscal_period(session: AsyncSession, company_id: UUID | str, date: str) -> str | None:
  """The open fiscal period covering `date` (overlaps are excluded by a constraint), or None."""
  try:
    async with session.begin_nested():
      return (
        await session.execute(
          text("""
            SELECT id::text FROM fiscal_periods
             WHERE company_id = :c AND period_start <= CAST(:d AS text)::date AND period_end >= CAST(:d AS text)::date AND is_closed = false
             ORDER BY period_start DESC LIMIT 1
          """),
          {"c": str(company_id), "d": date},
        )
      ).scalar_one_or_none()
  except DBAPIError:
    return None


def _build_line_values(lines: list[LineInput], account_ids: dict[str, str]) -> list[dict[str, Any]]:
  """The journal_entry_lines values; `dimensions` is the single source of truth (cost_center/project are generated
  from it)."""
  out = []
  for index, line in enumerate(lines):
    amount_in_currency = line.get("amount_in_currency")
    out.append(
      {
        "account_number": line["account_number"],
        "account_id": account_ids.get(line["account_number"]),
        "debit_amount": js_round2(line.get("debit_amount") or 0),
        "credit_amount": js_round2(line.get("credit_amount") or 0),
        "currency": line.get("currency") or "SEK",
        "amount_in_currency": js_round2(amount_in_currency) if amount_in_currency else None,
        "exchange_rate": line.get("exchange_rate") or None,
        "line_description": line.get("line_description") or None,
        "tax_code": line.get("tax_code") or None,
        "dimensions": json.dumps(dimensions.normalize_line_dimensions(line)),
        "sort_order": index,
      }
    )
  return out


_INSERT_LINE = text("""
  INSERT INTO journal_entry_lines (journal_entry_id, account_number, account_id, debit_amount, credit_amount, currency, amount_in_currency,
                                   exchange_rate, line_description, tax_code, dimensions, sort_order)
  VALUES (CAST(:je AS uuid), :account_number, CAST(:account_id AS uuid), :debit_amount, :credit_amount, :currency, :amount_in_currency,
          :exchange_rate, :line_description, :tax_code, CAST(:dimensions AS jsonb), :sort_order)
""")


async def _insert_lines(session: AsyncSession, entry_id: str, values: list[dict[str, Any]]) -> None:
  """One `.insert(lineInserts)` call: every line or none."""
  async with session.begin_nested():
    for value in values:
      await session.execute(_INSERT_LINE, {"je": entry_id, **value})


async def _entry_with_lines(session: AsyncSession, entry_id: str) -> Entry | None:
  """`select('*, lines:journal_entry_lines(*)').eq('id', id).single()`, its error unread (None)."""
  try:
    async with session.begin_nested():
      header = (await session.execute(text("SELECT * FROM journal_entries WHERE id = CAST(:id AS uuid)"), {"id": entry_id})).mappings().one_or_none()
      if header is None:
        return None
      lines = (
        (await session.execute(text("SELECT * FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid) ORDER BY sort_order"), {"id": entry_id}))
        .mappings()
        .all()
      )
  except DBAPIError:
    return None
  return {**pg_row(header), "lines": [pg_row(line) for line in lines]}


async def _set_status(session: AsyncSession, entry_id: str, status: str, where: str = "") -> DBAPIError | None:
  """`.update({ status }).eq('id', id)`: the error, if any (the caller decides whether to read it)."""
  try:
    async with session.begin_nested():
      await session.execute(text(f"UPDATE journal_entries SET status = :s WHERE id = CAST(:id AS uuid){where}"), {"s": status, "id": entry_id})
  except DBAPIError as e:
    return e
  return None


async def create_draft_entry(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: dict[str, Any], *, replay_dimensions: bool = False
) -> Entry:
  """createDraftEntry: validate the lines, the period and the accounts, then insert the header (voucher_number 0) and
  its lines as a draft. `replay_dimensions` skips the soft registry validation for line bags copied from posted history
  (the year-end IB carry)."""
  assert_lines_well_formed(input_["lines"])
  valid, total_debit, total_credit = validate_balance(input_["lines"])
  if not valid:
    raise JournalEntryNotBalancedError(total_debit, total_credit, "draft")

  # Account dimension rules: 'default'/'fixed' values onto the bags; exempt sources and a failed fetch skip them.
  rule_exempt = dimensions.is_dimension_rule_exempt_source(input_["source_type"])
  rules = [] if rule_exempt else await dimensions.fetch_active_dimension_rules(session, company_id)
  if rules is None:
    log.warning("dimension rule fetch failed — defaults/fixed skipped (fail-open)", companyId=str(company_id))
  lines = dimensions.apply_dimension_rules(input_["lines"], rules) if rules else input_["lines"]

  if not replay_dimensions and not dimensions.is_dimension_validation_exempt_source(input_["source_type"]):
    await dimensions.validate_entry_dimensions(session, company_id, lines)

  try:
    async with session.begin_nested():
      period = (
        (
          await session.execute(
            text(
              "SELECT name, to_char(period_start, 'YYYY-MM-DD') AS period_start, to_char(period_end, 'YYYY-MM-DD') AS period_end"
              + " FROM fiscal_periods WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"
            ),
            {"id": str(input_["fiscal_period_id"]), "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    period = None
  if period is None:
    raise FiscalPeriodNotFoundError()
  entry_date = str(input_["entry_date"])
  if entry_date < period["period_start"] or entry_date > period["period_end"]:
    raise EntryDateOutsideFiscalPeriodError(entry_date, period["name"], period["period_start"], period["period_end"])

  account_ids = await _resolve_account_ids(session, company_id, input_["lines"])
  # Standard BAS accounts a minimal chart lacks are seeded on demand before failing; non-BAS numbers and deliberately
  # deactivated accounts still throw.
  all_numbers = list(dict.fromkeys(line["account_number"] for line in input_["lines"]))
  missing = [n for n in all_numbers if n not in account_ids]
  if missing:
    seeded = await account_backfill.backfill_standard_bas_accounts(session, company_id, user_id, missing)
    if seeded:
      account_ids.update(await _resolve_account_ids(session, company_id, input_["lines"]))
      missing = [n for n in all_numbers if n not in account_ids]
    if missing:
      raise AccountsNotInChartError(missing)

  series = input_.get("voucher_series") or await _resolve_series_from_settings(session, company_id, input_["source_type"])

  bank_booking_context = input_.get("bank_booking_context")
  try:
    async with session.begin_nested():
      entry_id = (
        await session.execute(
          text(f"""
            INSERT INTO journal_entries (company_id, user_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                                         source_type, source_id, notes, status{", bank_booking_context" if bank_booking_context else ""})
            VALUES (:c, :u, CAST(CAST(:fp AS text) AS uuid), 0, :series, CAST(:d AS text)::date, :description, :source_type,
                    CAST(:source_id AS uuid), :notes, 'draft'{", CAST(:bbc AS jsonb)" if bank_booking_context else ""})
            RETURNING id::text
          """),
          {
            "c": str(company_id),
            "u": str(user_id),
            "fp": str(input_["fiscal_period_id"]),
            "series": series,
            "d": entry_date,
            "description": input_["description"],
            "source_type": input_["source_type"],
            "source_id": str(input_["source_id"]) if input_.get("source_id") else None,
            "notes": input_.get("notes") or None,
            "bbc": json.dumps(bank_booking_context, default=str) if bank_booking_context else None,
          },
        )
      ).scalar_one()
  except DBAPIError as e:
    log.error(
      "insert journal_entries draft failed",
      error=pg_error_message(e),
      operation="create_draft_entry",
      companyId=str(company_id),
      userId=str(user_id),
      entityType="journal_entry",
      fiscalPeriodId=str(input_["fiscal_period_id"]),
      sourceType=input_["source_type"],
      pgCode=pg_error_code(e),
    )
    raise _database_error("create_draft_entry", e) from e

  try:
    await _insert_lines(session, entry_id, _build_line_values(lines, account_ids))
  except DBAPIError as e:
    log.error("insert journal_entry_lines failed", error=pg_error_message(e), operation="create_entry_lines", companyId=str(company_id), entityId=entry_id)
    cancel_error = await _set_status(session, entry_id, "cancelled")
    if cancel_error is not None:
      log.error(
        "orphan draft cleanup failed (phantom draft remains)", error=pg_error_message(cancel_error), operation="create_entry_lines.cleanup", entityId=entry_id
      )
    raise _database_error("create_entry_lines", e) from e

  result = await _entry_with_lines(session, entry_id)
  await event_bus.emit(event(JournalEntryDrafted(entry=result, user_id=str(user_id), company_id=str(company_id))), session=session)
  return result  # type: ignore[return-value]


async def update_draft_entry(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, entry_id: str, input_: dict[str, Any]) -> Entry:
  """updateDraftEntry (ported early by bookkeeping.api.02): edit a DRAFT in place, header and lines. Only drafts are
  editable (a posted entry is corrected with storno or inline rättelse); the same balance, dimension, period and
  account gates as createDraftEntry run before any write, so a refusal leaves the draft untouched. source_type,
  source_id and status are preserved, and the dimension policy reads the STORED source_type."""
  try:
    async with session.begin_nested():
      existing = (
        (
          await session.execute(
            text("SELECT id, status, voucher_series, source_type FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"),
            {"id": entry_id, "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    existing = None
  if existing is None:
    raise JournalEntryNotFoundError()
  if existing["status"] != "draft":
    raise CannotEditNonDraftError(existing["status"])

  assert_lines_well_formed(input_["lines"])
  valid, total_debit, total_credit = validate_balance(input_["lines"])
  if not valid:
    raise JournalEntryNotBalancedError(total_debit, total_credit, "draft")

  stored_source_type = existing["source_type"]
  rule_exempt = dimensions.is_dimension_rule_exempt_source(stored_source_type)
  rules = [] if rule_exempt else await dimensions.fetch_active_dimension_rules(session, company_id)
  if rules is None:
    log.warning("dimension rule fetch failed: defaults/fixed skipped (fail-open)", companyId=str(company_id))
  lines = dimensions.apply_dimension_rules(input_["lines"], rules) if rules else input_["lines"]
  if not dimensions.is_dimension_validation_exempt_source(stored_source_type):
    await dimensions.validate_entry_dimensions(session, company_id, lines)

  try:
    async with session.begin_nested():
      period = (
        (
          await session.execute(
            text(
              "SELECT name, to_char(period_start, 'YYYY-MM-DD') AS period_start, to_char(period_end, 'YYYY-MM-DD') AS period_end"
              + " FROM fiscal_periods WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"
            ),
            {"id": str(input_["fiscal_period_id"]), "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    period = None
  if period is None:
    raise FiscalPeriodNotFoundError()
  entry_date = str(input_["entry_date"])
  if entry_date < period["period_start"] or entry_date > period["period_end"]:
    raise EntryDateOutsideFiscalPeriodError(entry_date, period["name"], period["period_start"], period["period_end"])

  account_ids = await _resolve_account_ids(session, company_id, input_["lines"])
  all_numbers = list(dict.fromkeys(line["account_number"] for line in input_["lines"]))
  missing = [n for n in all_numbers if n not in account_ids]
  if missing:
    seeded = await account_backfill.backfill_standard_bas_accounts(session, company_id, user_id, missing)
    if seeded:
      account_ids.update(await _resolve_account_ids(session, company_id, input_["lines"]))
      missing = [n for n in all_numbers if n not in account_ids]
    if missing:
      raise AccountsNotInChartError(missing)

  series = input_.get("voucher_series") or existing["voucher_series"] or "A"

  # The header first: a locked/closed period refuses this write (enforce_period_lock) before any line is touched.
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          UPDATE journal_entries
             SET fiscal_period_id = CAST(CAST(:fp AS text) AS uuid), entry_date = CAST(:d AS text)::date, description = :description,
                 voucher_series = :series, notes = :notes
           WHERE id = CAST(:id AS uuid) AND company_id = :c
        """),
        {
          "fp": str(input_["fiscal_period_id"]),
          "d": entry_date,
          "description": input_["description"],
          "series": series,
          "notes": input_.get("notes") or None,
          "id": entry_id,
          "c": str(company_id),
        },
      )
  except DBAPIError as e:
    raise _database_error("create_draft_entry", e) from e

  # Replace the lines: delete the old set, insert the new one.
  try:
    async with session.begin_nested():
      await session.execute(text("DELETE FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid)"), {"id": entry_id})
  except DBAPIError as e:
    raise _database_error("create_entry_lines", e) from e
  values = _build_line_values(lines, account_ids)
  try:
    await _insert_lines(session, entry_id, values)
  except DBAPIError as e:
    log.error(
      "update draft: insert journal_entry_lines failed",
      error=pg_error_message(e),
      operation="create_entry_lines",
      companyId=str(company_id),
      userId=str(user_id),
      entityType="journal_entry",
      entityId=entry_id,
      lineCount=len(values),
      pgCode=pg_error_code(e),
    )
    raise _database_error("create_entry_lines", e) from e

  return await _entry_with_lines(session, entry_id)  # type: ignore[return-value]


async def _rule_lines(session: AsyncSession, company_id: UUID | str, entry_id: str) -> list[dict[str, Any]]:
  """fetchEntryLines for the mandatory-dimension check: the entry's lines (account_number, dimensions) with the header's
  source_type reattached under `journal_entries`. Raises on a read error (the caller fails open)."""
  async with session.begin_nested():
    rows = (
      (
        await session.execute(
          text("""
            SELECT l.account_number, l.dimensions, e.source_type FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
             WHERE e.id = CAST(:id AS uuid) AND e.company_id = :c
          """),
          {"id": entry_id, "c": str(company_id)},
        )
      )
      .mappings()
      .all()
    )
  return [{"account_number": r["account_number"], "dimensions": r["dimensions"], "journal_entries": {"source_type": r["source_type"]}} for r in rows]


async def commit_entry(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, entry_id: str, commit_method: str | None = None, rubric_version: str | None = None
) -> Entry:
  """commitEntry: the mandatory dimension rules, then the atomic commit (voucher number + posted) and the posted entry."""
  rules = await dimensions.fetch_active_dimension_rules(session, company_id)
  if rules is None:
    # Deliberate fail-open, but loud: a transient policy-table error must not block bookings company-wide.
    log.warning("dimension rule fetch failed — mandatory enforcement skipped (fail-open)", companyId=str(company_id), entityId=entry_id)
  elif any(rule.get("rule_type") == "required" for rule in rules):
    try:
      typed_lines: list[dict[str, Any]] | None = await _rule_lines(session, company_id, entry_id)
    except DBAPIError:
      typed_lines = None
    if typed_lines is None:
      log.warning("line fetch for mandatory dimension check failed — enforcement skipped (fail-open)", companyId=str(company_id), entityId=entry_id)
    elif not dimensions.is_dimension_rule_exempt_source(typed_lines[0]["journal_entries"]["source_type"] if typed_lines else None):
      dimensions.assert_mandatory_dimensions(typed_lines, rules)

  try:
    await journal_rpc.commit_journal_entry(session, company_id, entry_id, commit_method, rubric_version)
  except journal_rpc.RpcError as e:
    log.error(
      "commit_journal_entry RPC failed",
      error=e.message,
      operation="commit_entry",
      companyId=str(company_id),
      userId=str(user_id),
      entityType="journal_entry",
      entityId=entry_id,
      commitMethod=commit_method,
      pgCode=e.code,
    )
    raise _database_error("commit_entry", e) from None  # no cause, as in the TS (see get_next_voucher_number)

  result = await _entry_with_lines(session, entry_id)
  await event_bus.emit(event(JournalEntryCommitted(entry=result, user_id=str(user_id), company_id=str(company_id))), session=session)
  return result  # type: ignore[return-value]


async def create_journal_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  input_: dict[str, Any],
  commit_method: str | None = None,
  rubric_version: str | None = None,
  *,
  replay_dimensions: bool = False,
) -> Entry:
  """createJournalEntry: draft then commit one verifikat. A failed commit cancels the draft (CAS: only while still a
  draft) and raises the commit's error."""
  draft = await create_draft_entry(session, company_id, user_id, input_, replay_dimensions=replay_dimensions)
  try:
    return await commit_entry(session, company_id, user_id, draft["id"], commit_method, rubric_version)
  except Exception:
    # CAS guard: only cancel while still a draft. A cleanup that throws is logged and the commit error surfaces.
    try:
      cancel_error = await _set_status(session, draft["id"], "cancelled", " AND status = 'draft'")
      if cancel_error is not None:
        log.error(
          "orphan draft cleanup failed (phantom draft remains)",
          error=pg_error_message(cancel_error),
          operation="create_journal_entry.cleanup",
          companyId=str(company_id),
          entityType="journal_entry",
          entityId=draft["id"],
          pgCode=pg_error_code(cancel_error),
        )
    except Exception as cleanup_error:
      log.error(
        "orphan draft cleanup threw (phantom draft remains)",
        error=repr(cleanup_error),
        operation="create_journal_entry.cleanup",
        companyId=str(company_id),
        entityType="journal_entry",
        entityId=draft["id"],
      )
    raise


def get_swedish_local_date() -> str:
  """Today's date in Europe/Stockholm, YYYY-MM-DD."""
  return today_iso_stockholm()


async def cancel_orphaned_entry(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, entry_id: str, *, gap_explanation: str | None = None
) -> dict[str, Any] | None:
  """cancelOrphanedEntry: cancel the verifikat a failed multi-step workflow created moments ago in this request,
  through the gated cancel_orphaned_entry door. Never raises: returns the error ({message, code}) or None."""
  try:
    await journal_rpc.cancel_orphaned_entry(session, company_id, entry_id, user_id, gap_explanation)
  except journal_rpc.RpcError as e:
    log.error(
      "orphan cleanup refused or failed (entry left as it is)", error=e.message, operation="cancel_orphaned_entry", entityId=str(entry_id), pgCode=e.code
    )
    return {"message": e.message, "code": e.code}
  except Exception as e:
    log.error("orphan cleanup failed unexpectedly (entry left as it is)", error=repr(e), operation="cancel_orphaned_entry", entityId=str(entry_id))
    return {"message": str(e)}
  return None


async def _best_effort(session: AsyncSession, message: str, statement: Any, params: dict[str, Any], **log_fields: Any) -> Any:
  """One Supabase call whose error the TS logged and moved past: the result, or None after logging the error."""
  try:
    async with session.begin_nested():
      return await session.execute(statement, params)
  except DBAPIError as e:
    log.error(message, error=pg_error_message(e), **log_fields)
    return None


async def reverse_entry(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, entry_id: str, reversal_date: str | None = None, *, allow_deep_chain: bool = False
) -> Entry:
  """reverseEntry: post the storno (mirror) of a posted verifikat, mark the original reversed (CAS), and release what
  hung on it: bank rows and voucher links, an opening-balance pointer, a register depreciation link, the paid state
  of a payment's invoice and a ROT/RUT reclaim. Returns the storno entry."""
  company = str(company_id)
  original = await _entry_with_lines(session, entry_id) if _is_uuid(entry_id) else None
  if original is None or original["company_id"] != company:
    raise JournalEntryNotFoundError()
  if original["status"] != "posted":
    raise CannotReverseNonPostedError(original["status"])
  # A storno is never itself reversed (BFL 5 kap 5§); a correction entry stays reversible.
  if original["source_type"] == "storno":
    raise CannotReverseStornoError(original["source_type"])
  if not allow_deep_chain:
    chain = await correction_chain_depth(session, company_id, original)
    if chain.depth >= CORRECTION_CHAIN_GUARD_DEPTH:
      raise CorrectionChainTooDeepError(chain.depth, chain.root_voucher)

  # Swap sides on each line's NET, so a legacy negative-side line reverses to a well-formed line.
  reversed_lines: list[LineInput] = [
    {
      "account_number": line["account_number"],
      **credit_natural(to_double(line["debit_amount"] or 0) - to_double(line["credit_amount"] or 0)),
      "line_description": f"Reversal: {line.get('line_description') or ''}",
      "currency": line.get("currency"),
      "amount_in_currency": -line["amount_in_currency"] if line.get("amount_in_currency") else None,
      "exchange_rate": line.get("exchange_rate") or None,
      "tax_code": line.get("tax_code") or None,
      "dimensions": line.get("dimensions") or None,
      "cost_center": line.get("cost_center") or None,
      "project": line.get("project") or None,
    }
    for line in original["lines"]
  ]
  entry_date = reversal_date if reversal_date is not None else original["entry_date"]
  series = original.get("voucher_series") or "A"

  voucher_number = await get_next_voucher_number(session, company_id, original["fiscal_period_id"], series)
  unused = UnusedVoucherAllocation(fiscalPeriodId=original["fiscal_period_id"], voucherSeries=series, voucherNumber=voucher_number)

  # Inactive accounts included: they were active when the original was committed (BFL 5 kap 5§).
  try:
    account_ids = await _resolve_account_ids(session, company_id, reversed_lines, include_inactive=True)
  except BookkeepingDatabaseError as resolve_error:
    raise with_unused_voucher_allocation(resolve_error, unused) from resolve_error
  missing = [n for n in dict.fromkeys(line["account_number"] for line in reversed_lines) if n not in account_ids]
  if missing:
    raise with_unused_voucher_allocation(AccountsNotInChartError(missing), unused)

  try:
    async with session.begin_nested():
      reversal_id = (
        await session.execute(
          text("""
            INSERT INTO journal_entries (company_id, user_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                                         source_type, source_id, reverses_id, status)
            VALUES (:c, :u, CAST(:fp AS uuid), :n, :series, CAST(:d AS text)::date, :description, 'storno', CAST(:source_id AS uuid),
                    CAST(:reverses AS uuid), 'draft')
            RETURNING id::text
          """),
          {
            "c": company,
            "u": str(user_id),
            "fp": original["fiscal_period_id"],
            "n": voucher_number,
            "series": series,
            "d": entry_date,
            "description": f"Makulering: {original['description']}",
            "source_id": original.get("source_id") or None,
            "reverses": entry_id,
          },
        )
      ).scalar_one()
  except DBAPIError as e:
    # Postgres refused the insert, so the allocated number is confirmed unused.
    raise with_unused_voucher_allocation(_database_error("create_reversal_entry", e), unused) from e

  try:
    await _insert_lines(session, reversal_id, _build_line_values(reversed_lines, account_ids))
  except DBAPIError as e:
    # The reversal header stays as cancelled evidence: it occupies its number, so no gap opens.
    await _set_status(session, reversal_id, "cancelled")
    await _best_effort(
      session, "reversal line cleanup failed", text("DELETE FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid)"), {"id": reversal_id}
    )
    raise _database_error("create_reversal_lines", e) from e

  post_error = await _set_status(session, reversal_id, "posted")
  if post_error is not None:
    # The post may still have landed (ambiguous): the gated cleanup door cancels a draft or a fresh posted orphan.
    await cancel_orphaned_entry(session, company_id, user_id, reversal_id)
    raise _database_error("post_reversal_entry", post_error)

  # The original → reversed, CAS on 'posted'.
  try:
    async with session.begin_nested():
      updated = (
        await session.execute(
          text(
            "UPDATE journal_entries SET status = 'reversed', reversed_by_id = CAST(:r AS uuid)"
            + " WHERE id = CAST(:id AS uuid) AND status = 'posted' RETURNING id"
          ),
          {"r": reversal_id, "id": entry_id},
        )
      ).all()
  except DBAPIError:
    updated = []
  if not updated:
    # A concurrent reversal won: cancel this orphan through the gated door (it stays traceable).
    await cancel_orphaned_entry(session, company_id, user_id, reversal_id)
    raise EntryAlreadyReversedError()

  await _release_bank_rows(session, company, entry_id)

  if original["source_type"] == "opening_balance":
    # Two statements around enforce_opening_balance_immutability: the flag falls first.
    flag = await _best_effort(
      session,
      "failed to clear opening_balances_set on reversed IB period",
      text("UPDATE fiscal_periods SET opening_balances_set = false WHERE company_id = :c AND opening_balance_entry_id = CAST(:id AS uuid)"),
      {"c": company, "id": entry_id},
      entryId=entry_id,
    )
    if flag is not None:
      await _best_effort(
        session,
        "failed to unlink reversed opening balance entry from period",
        text("UPDATE fiscal_periods SET opening_balance_entry_id = NULL WHERE company_id = :c AND opening_balance_entry_id = CAST(:id AS uuid)"),
        {"c": company, "id": entry_id},
        entryId=entry_id,
      )

  if original["source_type"] == "year_end":
    # A register-posted planenlig avskrivning becomes an unposted proposal again.
    await _best_effort(
      session,
      "failed to release depreciation schedule from reversed entry",
      text("UPDATE depreciation_schedules SET journal_entry_id = NULL, posted_at = NULL WHERE company_id = :c AND journal_entry_id = CAST(:id AS uuid)"),
      {"c": company, "id": entry_id},
      entryId=entry_id,
    )

  if payment_sync.is_payment_source_type(original["source_type"]):
    await payment_sync.sync_invoice_status_from_payment_entry(session, company_id, original)

  if original["source_type"] == "rot_rut_reclaim":
    await invoicing.sync_rot_rut_reclaim_after_reversal(session, company_id, original["id"])

  result = await _entry_with_lines(session, reversal_id)
  await event_bus.emit(event(JournalEntryCommitted(entry=result, user_id=str(user_id), company_id=company)), session=session)
  await event_bus.emit(event(JournalEntryReversed(original_entry=original, reversal_entry=result, user_id=str(user_id), company_id=company)), session=session)
  return result  # type: ignore[return-value]


def _is_uuid(value: Any) -> bool:
  try:
    UUID(str(value))
  except ValueError:
    return False
  return True


def is_uuid(value: Any) -> bool:
  """An id PostgREST could have compared with a uuid column (anything else matched no row)."""
  return _is_uuid(value)


async def resolve_active_account_ids(session: AsyncSession, company_id: UUID | str, account_numbers: list[str]) -> dict[str, str]:
  """account_number → id of the company's ACTIVE chart rows for the given numbers."""
  return await _resolve_account_ids(session, company_id, [{"account_number": n} for n in account_numbers])


async def _release_bank_rows(session: AsyncSession, company: str, entry_id: str) -> None:
  """Bank rows booked by the reversed entry go back to Att bokföra: the pointer rows through
  release_reversed_entry_transactions, the junction-linked rows (bulk-booked, residual, 1:N splits) here."""
  try:
    async with session.begin_nested():
      counts = await banking.release_reversed_entry_transactions(session, company, entry_id)
  except DBAPIError as e:
    log.error("failed to unlink transactions from reversed entry", error=pg_error_message(e), entryId=entry_id)
  else:
    counts = counts or {}
    if (counts.get("dropped") or 0) > 0:
      log.info(
        "dropped supplementary voucher links of released transactions", entryId=entry_id, released=counts.get("released") or 0, dropped=counts["dropped"]
      )

  read = await _best_effort(
    session,
    "failed to read voucher links of reversed entry",
    text("SELECT transaction_id::text FROM transaction_voucher_links WHERE company_id = :c AND journal_entry_id = CAST(:id AS uuid)"),
    {"c": company, "id": entry_id},
    entryId=entry_id,
  )
  if read is None:
    return
  junction_tx_ids = list(dict.fromkeys(read.scalars()))
  if not junction_tx_ids:
    return
  deleted = await _best_effort(
    session,
    "failed to delete voucher links of reversed entry",
    text("DELETE FROM transaction_voucher_links WHERE company_id = :c AND journal_entry_id = CAST(:id AS uuid)"),
    {"c": company, "id": entry_id},
    entryId=entry_id,
  )
  if deleted is None:
    return
  remaining = await _best_effort(
    session,
    "failed to read remaining voucher links after storno",
    text(
      "SELECT transaction_id::text AS transaction_id, role, allocated_amount FROM transaction_voucher_links"
      + " WHERE company_id = :c AND transaction_id::text IN :ids"
    ).bindparams(bindparam("ids", expanding=True)),
    {"c": company, "ids": junction_tx_ids},
    entryId=entry_id,
  )
  if remaining is None:
    return
  remaining_by_tx: dict[str, list[dict[str, Any]]] = {}
  for row in remaining.mappings():
    remaining_by_tx.setdefault(row["transaction_id"], []).append(
      {"role": row["role"] or "bank_line", "allocated_amount": to_double(row["allocated_amount"] or 0)}
    )

  # A row split over several verifikat (1:N) left with a partial bank_line anchor goes back whole: its surviving
  # slices are dropped. Rows whose anchors still sum to the amount, or include a non-bank_line anchor, are untouched.
  partial_split: list[str] = []
  candidates = [i for i in junction_tx_ids if remaining_by_tx.get(i)]
  if candidates:
    tx_rows = await _best_effort(
      session,
      "failed to read split transactions after storno",
      text("SELECT id::text AS id, amount, journal_entry_id FROM transactions WHERE company_id = :c AND id::text IN :ids").bindparams(
        bindparam("ids", expanding=True)
      ),
      {"c": company, "ids": candidates},
      entryId=entry_id,
    )
    if tx_rows is not None:
      for tx in tx_rows.mappings():
        if tx["journal_entry_id"]:
          continue
        rows = remaining_by_tx.get(tx["id"], [])
        if not all(r["role"] == "bank_line" for r in rows):
          continue
        anchored = _reduce_sum(r["allocated_amount"] for r in rows)
        if abs(js_round2(anchored - to_double(tx["amount"] or 0))) > 0.005:
          partial_split.append(tx["id"])
  if partial_split:
    await _best_effort(
      session,
      "failed to drop the surviving slices of a split transaction after storno",
      text("DELETE FROM transaction_voucher_links WHERE company_id = :c AND transaction_id::text IN :ids").bindparams(bindparam("ids", expanding=True)),
      {"c": company, "ids": partial_split},
      entryId=entry_id,
    )
  still_anchored = {i for i in remaining_by_tx if i not in partial_split}
  release_ids = [i for i in junction_tx_ids if i not in still_anchored]
  if release_ids:
    await _best_effort(
      session,
      "failed to release junction-linked transactions of reversed entry",
      text(
        "UPDATE transactions SET is_business = NULL, category = NULL, reconciliation_method = NULL"
        + " WHERE company_id = :c AND id::text IN :ids AND journal_entry_id IS NULL"
      ).bindparams(bindparam("ids", expanding=True)),
      {"c": company, "ids": release_ids},
      entryId=entry_id,
    )


async def set_entry_notes(session: AsyncSession, company_id: UUID | str, entry_id: str, notes: str | None) -> list[dict[str, Any]]:
  """`.update({ notes }).eq('id', id).eq('company_id', company).select('id, voucher_series, voucher_number')`: the
  internal note (anteckning), annotation metadata the journal_entries immutability trigger allows on posted entries
  too. Returns the updated rows (none when the entry is not the company's); a refused UPDATE raises DBAPIError."""
  async with session.begin_nested():
    return [
      dict(row)
      for row in (
        await session.execute(
          text("""
            UPDATE journal_entries SET notes = :notes WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
            RETURNING id, voucher_series, voucher_number
          """),
          {"id": entry_id, "c": str(company_id), "notes": notes},
        )
      )
      .mappings()
      .all()
    ]


async def delete_last_voucher(session: AsyncSession, company_id: UUID | str, entry_id: str) -> dict[str, Any]:
  """The delete_last_voucher RPC (api.bookkeeping.journal_rpc), the engine's door for removing a draft or the last
  verifikat of a series. Raises journal_rpc.RpcError with the SQL's message on a refusal."""
  return await journal_rpc.delete_last_voucher(session, company_id, entry_id)


async def support_remove_undone_sie_import(
  session: AsyncSession, company_id: UUID | str, import_id: UUID | str, reason: str | None, actor_label: str | None, dry_run: bool | None = True
) -> dict[str, Any]:
  """The support removal of an undone SIE import (api.bookkeeping.support_sie_removal; Accounted's founder exception
  to Hard Rules 1 and 4, RULINGS 16): the engine's door for deleting its verifikat and stornos and renumbering the
  replacement import. A dry run unless dry_run is False. Raises SieRemovalError (SIE_REMOVAL_*) on a refusal."""
  return await support_sie_removal.support_remove_undone_sie_import(session, company_id, import_id, reason, actor_label, dry_run)


async def correct_entry_metadata(
  session: AsyncSession, company_id: UUID | str, entry_id: str, description: str | None, entry_date: str | None, user_id: UUID | str
) -> dict[str, Any]:
  """The correct_entry_metadata RPC (api.bookkeeping.journal_rpc): metadata rättelse of a posted verifikat. Raises
  journal_rpc.RpcError with the SQL's message and SQLSTATE on a refusal."""
  return await journal_rpc.correct_entry_metadata(session, company_id, entry_id, description, entry_date, user_id)


async def correct_entry_lines_inline(
  session: AsyncSession, company_id: UUID | str, entry_id: str, strike_line_ids: list[str], new_lines: list[dict[str, Any]], user_id: UUID | str | None
) -> dict[str, Any]:
  """The correct_entry_lines_inline RPC (api.bookkeeping.journal_rpc): the engine's door for an inline line rättelse.
  Raises journal_rpc.RpcError with the SQL's message and SQLSTATE on a refusal."""
  return await journal_rpc.correct_entry_lines_inline(session, company_id, entry_id, strike_line_ids, new_lines, user_id)


# ── The storno + rättelse writes (storno-service.ts correctEntry; bookkeeping.api.02) ─────────────────────────────
# api.bookkeeping.storno_service orchestrates the correction; every journal write it makes goes through these.


async def entry_with_lines(session: AsyncSession, entry_id: str) -> Entry | None:
  """A journal_entries row with its `lines` (sort order), or None when it does not exist or the read failed."""
  return await _entry_with_lines(session, entry_id)


def build_line_values(lines: list[LineInput], account_ids: dict[str, str]) -> list[dict[str, Any]]:
  """The journal_entry_lines values for input lines (createDraftEntry's and correctEntry's line inserts)."""
  return _build_line_values(lines, account_ids)


def storno_line_values(original_lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """correctEntry's reversal lines: each original line with debit and credit swapped (öre-rounded), its account_id,
  currency facts (amount_in_currency negated), tax code and dimensions bag kept, text prefixed 'Storno: '."""
  out = []
  for index, line in enumerate(original_lines):
    amount_in_currency = line.get("amount_in_currency")
    out.append(
      {
        "account_number": line["account_number"],
        "account_id": line.get("account_id") or None,
        "debit_amount": js_round2(to_double(line.get("credit_amount")) if line.get("credit_amount") else 0),
        "credit_amount": js_round2(to_double(line.get("debit_amount")) if line.get("debit_amount") else 0),
        "currency": line.get("currency") or "SEK",
        # A Decimal end to end (PLAN 4.3): the lines arrive as PostgREST JSON (pg_row: a numeric as a double), and
        # the TS wrote String(-x) of that double, which is from_double's digits.
        "amount_in_currency": -from_double(to_double(amount_in_currency)) if amount_in_currency else None,
        "exchange_rate": line.get("exchange_rate") or None,
        "line_description": f"Storno: {line.get('line_description') or ''}",
        "tax_code": line.get("tax_code") or None,
        "dimensions": json.dumps(dimensions.normalize_line_dimensions(line)),
        "sort_order": index,
      }
    )
  return out


async def insert_correction_entry_header(session: AsyncSession, values: dict[str, Any]) -> str:
  """Insert a storno ('storno', reverses_id) or rättelse ('correction', correction_of_id) header as a draft; returns
  its id. A refused insert raises DBAPIError."""
  async with session.begin_nested():
    return (
      await session.execute(
        text("""
          INSERT INTO journal_entries (company_id, user_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                                       source_type, reverses_id, correction_of_id, status)
          VALUES (:company_id, :user_id, CAST(:fiscal_period_id AS uuid), :voucher_number, :voucher_series, CAST(:entry_date AS text)::date,
                  :description, :source_type, CAST(:reverses_id AS uuid), CAST(:correction_of_id AS uuid), 'draft')
          RETURNING id::text
        """),
        {"reverses_id": None, "correction_of_id": None, **values},
      )
    ).scalar_one()


async def insert_entry_lines(session: AsyncSession, entry_id: str, values: list[dict[str, Any]]) -> DBAPIError | None:
  """One `.insert(lineInserts)`: every line or none. Returns the error, if any."""
  try:
    await _insert_lines(session, entry_id, values)
  except DBAPIError as e:
    return e
  return None


async def post_entry(session: AsyncSession, entry_id: str) -> DBAPIError | None:
  """`.update({ status: 'posted' }).eq('id', id)`: the error, if any."""
  return await _set_status(session, entry_id, "posted")


async def mark_entry_reversed(session: AsyncSession, entry_id: str, reversal_id: str) -> bool:
  """The original → reversed with reversed_by_id, CAS on 'posted'. False when the update failed or matched no row."""
  try:
    async with session.begin_nested():
      updated = (
        await session.execute(
          text(
            "UPDATE journal_entries SET status = 'reversed', reversed_by_id = CAST(:r AS uuid)"
            + " WHERE id = CAST(:id AS uuid) AND status = 'posted' RETURNING id"
          ),
          {"r": reversal_id, "id": entry_id},
        )
      ).all()
  except DBAPIError:
    return False
  return bool(updated)


# ── bookkeeping.api.05: the rest of engine.ts ───────────────────────────────────────────────────────────────────────


def _rpc_failure(e: journal_rpc.RpcError | DBAPIError) -> tuple[str, str | None]:
  """(message, SQLSTATE) of a refused RPC, as PostgREST's error.message / error.code carried them."""
  if isinstance(e, journal_rpc.RpcError):
    return e.message, e.code
  return pg_error_message(e), pg_error_code(e)


async def commit_sie_import_chunk(session: AsyncSession, job: dict[str, Any], chunk: int, phase: Literal["vouchers", "finalize"]) -> dict[str, Any]:
  """commitSIEImportChunk: the only application entry point for a durable SIE voucher commit (import_sie_chunk under
  the job's execution lease). Returns its completion receipt (SIEChunkResult)."""
  try:
    data = await sie.import_sie_chunk(session, job["company_id"], job["id"], job["worker_id"], job["job_attempt"], phase, chunk)
  except (journal_rpc.RpcError, DBAPIError) as e:
    raise BookkeepingDatabaseError("import_sie_chunk", _rpc_failure(e)[0]) from None  # no cause, as in the TS
  if not data:
    raise BookkeepingDatabaseError("import_sie_chunk", "Missing completion receipt")
  return data


async def reverse_sie_import_chunk(session: AsyncSession, job: dict[str, Any]) -> dict[str, Any]:
  """reverseSIEImportChunk: reversals and their receipt commit together under the execution lease. A duplicate-repair
  job undoes through undo_sie_duplicate_repair_chunk, every other job through undo_sie_import_chunk."""
  duplicate_repair = job.get("job_kind") == "duplicate_repair"
  rpc_name = "undo_sie_duplicate_repair_chunk" if duplicate_repair else "undo_sie_import_chunk"
  rpc = sie.undo_sie_duplicate_repair_chunk if duplicate_repair else sie.undo_sie_import_chunk
  try:
    data = await rpc(session, job["company_id"], job["id"], job["worker_id"], job["job_attempt"])
  except (journal_rpc.RpcError, DBAPIError) as e:
    raise BookkeepingDatabaseError(rpc_name, _rpc_failure(e)[0]) from None  # no cause, as in the TS
  return data  # type: ignore[return-value]


async def _with_lines(session: AsyncSession, header: Any) -> Entry:
  lines = (
    (await session.execute(text("SELECT * FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid) ORDER BY sort_order"), {"id": str(header["id"])}))
    .mappings()
    .all()
  )
  return {**pg_row(header), "lines": [pg_row(line) for line in lines]}


_SCOPED_HEADER = text("SELECT * FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c")


async def _load_entry_for_cancel(session: AsyncSession, company_id: UUID | str, entry_id: str) -> Entry | None:
  """`select('*, lines:journal_entry_lines(*)').eq('id', id).eq('company_id', company).maybeSingle()`. A refused read
  (an id that is not a uuid) raises DBAPIError."""
  async with session.begin_nested():
    header = (await session.execute(_SCOPED_HEADER, {"id": entry_id, "c": str(company_id)})).mappings().one_or_none()
    return None if header is None else await _with_lines(session, header)


async def cancel_draft_entry(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, entry_id: str) -> Entry:
  """cancelDraftEntry: the engine's single writer for leaving the draft state without committing. A draft becomes
  cancelled (journal_entry.cancelled, once); an already-cancelled entry comes back unchanged with no write and no
  event; any other status is refused (storno is the only way out of posted). The write CASes on status = 'draft', so a
  commit that lands between the read and the write wins and is reported."""
  company = str(company_id)
  try:
    existing = await _load_entry_for_cancel(session, company, entry_id)
  except DBAPIError as e:
    log.error(
      "load journal entry for cancel failed",
      error=pg_error_message(e),
      operation="cancel_draft_entry",
      companyId=company,
      userId=str(user_id),
      entityType="journal_entry",
      entityId=entry_id,
      pgCode=pg_error_code(e),
    )
    raise BookkeepingDatabaseError("cancel_draft_entry", pg_error_message(e)) from e
  if existing is None:
    raise JournalEntryNotFoundError()

  # Idempotent: a repeated cancel is the caller reaching the state it asked for, not a conflict (no second event).
  if existing["status"] == "cancelled":
    return existing
  if existing["status"] != "draft":
    raise CannotCancelNonDraftError(existing["status"])

  # CAS on status: a concurrent commit between the read and this write must lose, not silently un-post a verifikat.
  try:
    async with session.begin_nested():
      header = (
        (
          await session.execute(
            text(
              "UPDATE journal_entries SET status = 'cancelled'"
              + " WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND status = 'draft' RETURNING *"
            ),
            {"id": entry_id, "c": company},
          )
        )
        .mappings()
        .one_or_none()
      )
      cancelled = None if header is None else await _with_lines(session, header)
  except DBAPIError as e:
    log.error(
      "cancel draft journal entry failed",
      error=pg_error_message(e),
      operation="cancel_draft_entry",
      companyId=company,
      userId=str(user_id),
      entityType="journal_entry",
      entityId=entry_id,
      pgCode=pg_error_code(e),
    )
    raise BookkeepingDatabaseError("cancel_draft_entry", pg_error_message(e)) from e

  if cancelled is None:
    # Zero rows matched: the entry left 'draft' between the read and the write. Re-read what it became.
    try:
      async with session.begin_nested():
        status = (
          await session.execute(
            text("SELECT status FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"), {"id": entry_id, "c": company}
          )
        ).scalar_one_or_none()
    except DBAPIError:
      status = None
    if status == "cancelled":
      return {**existing, "status": "cancelled"}
    raise CannotCancelNonDraftError(status if status is not None else "unknown")

  await event_bus.emit(event(JournalEntryCancelled(entry=cancelled, user_id=str(user_id), company_id=company)), session=session)
  return cancelled


async def _reload_posted_entry(session: AsyncSession, company_id: UUID | str, entry_id: str) -> tuple[Entry | None, str | None]:
  """`select('*, lines:journal_entry_lines(*)').eq('id', id).eq('company_id', company).single()`: (entry, None) or
  (None, the error's message; PGRST116's when no row matched)."""
  try:
    async with session.begin_nested():
      header = (await session.execute(_SCOPED_HEADER, {"id": entry_id, "c": str(company_id)})).mappings().one_or_none()
      if header is None:
        return None, SINGLE_ROW_MESSAGE
      return await _with_lines(session, header), None
  except DBAPIError as e:
    return None, pg_error_message(e)


async def _reload_twice(session: AsyncSession, company_id: UUID | str, entry_id: str) -> tuple[Entry | None, str | None]:
  """The committed voucher, retried once: a transient reload failure must not masquerade as a failed posting."""
  last_error: str | None = None
  for _attempt in range(2):
    entry, error = await _reload_posted_entry(session, company_id, entry_id)
    if entry is not None:
      return entry, None
    last_error = error or "posted entry not found"
  return None, last_error


async def commit_asset_disposal(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, entry_id: str | None, input_: dict[str, Any]
) -> Entry | None:
  """commitAssetDisposal: commit a prepared asset-disposal draft and update the asset register in the same
  transaction (commit_asset_disposal delegates numbering to commit_journal_entry), so a disposal never leaves a posted
  voucher without its immutable register state. Without a draft only the register is updated and None is returned.
  `input_` is CommitAssetDisposalInput."""
  try:
    await journal_rpc.commit_asset_disposal(session, company_id, entry_id, input_)
  except journal_rpc.RpcError as e:
    log.error(
      "commit_asset_disposal RPC failed",
      error=e.message,
      operation="commit_asset_disposal",
      companyId=str(company_id),
      userId=str(user_id),
      entityType="asset",
      entityId=input_["asset_id"],
      journalEntryId=entry_id,
      pgCode=e.code,
    )
    raise BookkeepingDatabaseError("commit_asset_disposal", e.message, e.code) from None  # no cause, as in the TS

  if not entry_id:
    return None

  # The RPC has committed the voucher and the register update: a failed reload is reported, never undone.
  entry, last_error = await _reload_twice(session, company_id, entry_id)
  if entry is None:
    log.error(
      "asset disposal committed but posted entry reload failed",
      error=last_error,
      operation="commit_asset_disposal",
      companyId=str(company_id),
      userId=str(user_id),
      entityType="asset",
      entityId=input_["asset_id"],
      journalEntryId=entry_id,
    )
    raise BookkeepingDatabaseError(
      "fetch_asset_disposal_entry", f"disposal voucher is committed but could not be reloaded: {last_error or 'posted entry not found'}"
    )

  await event_bus.emit(event(JournalEntryCommitted(entry=entry, user_id=str(user_id), company_id=str(company_id))), session=session)
  return entry


async def create_asset_depreciation_entry(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: dict[str, Any], link: dict[str, Any]
) -> dict[str, Any]:
  """createAssetDepreciationEntry: post one planenlig avskrivning. The draft is created here, then the voucher AND its
  depreciation_schedules link commit in one transaction (commit_asset_depreciation, which delegates numbering to
  commit_journal_entry and holds the asset row lock). Returns {entry, scheduleId}. Raises
  AssetDepreciationRefusedError for the two outcomes a batch should skip (already posted, asset gone) and
  AssetOpeningChangedError when the opening snapshot moved; no voucher is posted then, and the draft is cancelled
  (CAS on draft) on every RPC failure. `link` is AssetDepreciationLink."""
  draft = await create_draft_entry(session, company_id, user_id, input_)

  try:
    data = await assets.commit_asset_depreciation(
      session,
      company_id,
      link["asset_id"],
      draft["id"],
      draft["fiscal_period_id"],
      link["planned_depreciation"],
      link["opening_accumulated_depreciation"],
      link.get("opening_depreciation_date"),
    )
  except (journal_rpc.RpcError, DBAPIError) as e:
    message, pg_code = _rpc_failure(e)
    # The RPC is one transaction, so on any error the draft is still a draft: never strand an undeletable one.
    cancel_error = await _set_status(session, draft["id"], "cancelled", " AND status = 'draft'")
    if cancel_error is not None:
      log.error(
        "orphan depreciation draft cleanup failed (phantom draft remains)",
        error=pg_error_message(cancel_error),
        operation="commit_asset_depreciation.cleanup",
        companyId=str(company_id),
        entityType="journal_entry",
        entityId=draft["id"],
      )
    # SQLSTATEs the RPC sets itself: 23505 already posted, P0002 the asset row is gone. A bad draft (22023) is real.
    # The typed errors carry no cause (as in the TS): a chained RPC error would be read as the error itself by
    # get_structured_error (as_js follows __cause__ to the driver fields).
    if pg_code == "23505":
      raise AssetDepreciationRefusedError("already_posted") from None
    if pg_code == "P0002":
      raise AssetDepreciationRefusedError("asset_not_found") from None
    if pg_code == "PT409" and message == "ASSET_OPENING_CHANGED":
      raise AssetOpeningChangedError() from None
    log.error(
      "commit_asset_depreciation RPC failed",
      error=message,
      operation="commit_asset_depreciation",
      companyId=str(company_id),
      userId=str(user_id),
      entityType="asset",
      entityId=link["asset_id"],
      journalEntryId=draft["id"],
      pgCode=pg_code,
    )
    raise BookkeepingDatabaseError("commit_asset_depreciation", message, pg_code) from None

  row = (data[0] if data else None) if isinstance(data, list) else data
  if not row or not row.get("schedule_id"):
    raise BookkeepingDatabaseError("commit_asset_depreciation", "RPC returned no schedule row for a committed depreciation")

  entry, last_error = await _reload_twice(session, company_id, draft["id"])
  if entry is None:
    log.error(
      "asset depreciation committed but posted entry reload failed",
      error=last_error,
      operation="commit_asset_depreciation",
      companyId=str(company_id),
      userId=str(user_id),
      entityType="asset",
      entityId=link["asset_id"],
      journalEntryId=draft["id"],
    )
    raise BookkeepingDatabaseError(
      "fetch_asset_depreciation_entry", f"depreciation voucher is committed but could not be reloaded: {last_error or 'posted entry not found'}"
    )

  await event_bus.emit(event(JournalEntryCommitted(entry=entry, user_id=str(user_id), company_id=str(company_id))), session=session)
  return {"entry": entry, "scheduleId": str(row["schedule_id"])}


def prepared_line_values(lines: list[LineInput], account_ids: dict[str, str]) -> list[dict[str, Any]]:
  """buildLineValues as an RPC takes them (p_lines jsonb): the line values with `dimensions` a JSON object."""
  return [{**value, "dimensions": json.loads(value["dimensions"])} for value in _build_line_values(lines, account_ids)]


async def _entries_by_ids(session: AsyncSession, company_id: UUID | str, ids: list[str]) -> list[Entry]:
  """`select('*, lines:journal_entry_lines(*)').eq('company_id', company).in('id', ids)`. Raises DBAPIError."""
  async with session.begin_nested():
    headers = (
      (
        await session.execute(
          text("SELECT * FROM journal_entries WHERE company_id = :c AND id = ANY(CAST(:ids AS text[])::uuid[])"), {"c": str(company_id), "ids": ids}
        )
      )
      .mappings()
      .all()
    )
    return [await _with_lines(session, header) for header in headers]


async def replace_opening_balance_entry(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, expected_old_entry_id: str, input_: dict[str, Any]
) -> dict[str, Any]:
  """replaceOpeningBalanceEntry: atomically replace a period's posted opening balance with a new engine voucher and a
  storno of the old one (commit_opening_balance_replacement owns the period row lock, authorization, the
  compare-and-swap, the voucher commits, the status transition and the pointer swap). Returns
  {newEntryId, stornoEntryId, newVoucherNumber, stornoVoucherNumber}; the committed/reversed events follow for the
  entries the refresh finds."""
  if input_["source_type"] != "opening_balance":
    raise BookkeepingDatabaseError("replace_opening_balance", "Replacement entry must use source_type opening_balance")

  assert_lines_well_formed(input_["lines"])
  valid, total_debit, total_credit = validate_balance(input_["lines"])
  if not valid:
    raise JournalEntryNotBalancedError(total_debit, total_credit, "draft")

  await dimensions.validate_entry_dimensions(session, company_id, input_["lines"])

  account_ids = await _resolve_account_ids(session, company_id, input_["lines"])
  account_numbers = list(dict.fromkeys(line["account_number"] for line in input_["lines"]))
  missing = [n for n in account_numbers if n not in account_ids]
  if missing:
    seeded = await account_backfill.backfill_standard_bas_accounts(session, company_id, user_id, missing)
    if seeded:
      account_ids.update(await _resolve_account_ids(session, company_id, input_["lines"]))
      missing = [n for n in account_numbers if n not in account_ids]
    if missing:
      raise AccountsNotInChartError(missing)

  # `input.voucher_series ?? resolveSeriesFromSettings(...)`: only a missing series falls back.
  voucher_series = input_.get("voucher_series")
  if voucher_series is None:
    voucher_series = await _resolve_series_from_settings(session, company_id, "opening_balance")
  prepared_lines = prepared_line_values(input_["lines"], account_ids)

  try:
    data = await sie.commit_opening_balance_replacement(
      session,
      company_id,
      str(input_["fiscal_period_id"]),
      expected_old_entry_id,
      user_id,
      str(input_["entry_date"]),
      input_["description"],
      voucher_series,
      prepared_lines,
    )
  except (journal_rpc.RpcError, DBAPIError) as e:
    message, pg_code = _rpc_failure(e)
    log.error(
      "commit_opening_balance_replacement RPC failed",
      error=message,
      operation="replace_opening_balance",
      companyId=str(company_id),
      userId=str(user_id),
      entityType="journal_entry",
      entityId=expected_old_entry_id,
      fiscalPeriodId=str(input_["fiscal_period_id"]),
      pgCode=pg_code,
    )
    raise BookkeepingDatabaseError("replace_opening_balance", message, pg_code) from None  # no cause, as in the TS

  row = (data[0] if data else None) if isinstance(data, list) else data
  if not row or not row.get("new_entry_id") or not row.get("storno_entry_id"):
    raise BookkeepingDatabaseError("replace_opening_balance", "Atomic replacement returned no journal entry ids")

  result = {
    "newEntryId": str(row["new_entry_id"]),
    "stornoEntryId": str(row["storno_entry_id"]),
    "newVoucherNumber": row["new_voucher_number"],
    "stornoVoucherNumber": row["storno_voucher_number"],
  }

  try:
    entries = await _entries_by_ids(session, company_id, [expected_old_entry_id, result["newEntryId"], result["stornoEntryId"]])
  except DBAPIError as e:
    log.error(
      "atomic opening balance replacement committed but entry refresh failed",
      error=pg_error_message(e),
      companyId=str(company_id),
      entityId=result["newEntryId"],
    )
    return result

  by_id = {entry["id"]: entry for entry in entries}
  original_entry = by_id.get(expected_old_entry_id)
  new_entry = by_id.get(result["newEntryId"])
  storno_entry = by_id.get(result["stornoEntryId"])
  if original_entry is None or new_entry is None or storno_entry is None:
    log.error(
      "atomic opening balance replacement committed but event entries are missing",
      error="journal entry refresh returned incomplete replacement data",
      companyId=str(company_id),
      expectedOldEntryId=expected_old_entry_id,
      newEntryId=result["newEntryId"],
      stornoEntryId=result["stornoEntryId"],
      missingOriginalEntry=original_entry is None,
      missingNewEntry=new_entry is None,
      missingStornoEntry=storno_entry is None,
    )

  company = str(company_id)
  if new_entry is not None:
    await event_bus.emit(event(JournalEntryCommitted(entry=new_entry, user_id=str(user_id), company_id=company)), session=session)
  if storno_entry is not None:
    await event_bus.emit(event(JournalEntryCommitted(entry=storno_entry, user_id=str(user_id), company_id=company)), session=session)
  if original_entry is not None and storno_entry is not None:
    await event_bus.emit(
      event(JournalEntryReversed(original_entry=original_entry, reversal_entry=storno_entry, user_id=str(user_id), company_id=company)), session=session
    )
  return result


# ── bookkeeping.delta.18: the accrual doors, ported early for accruals/service.ts ────────────────────────────────


async def _commit_accrual_draft(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  draft_id: str,
  fn: Literal["commit_accrual_installment", "commit_accrual_dissolution"],
  entity: tuple[str, str],
  commit: Awaitable[dict[str, Any]],
) -> dict[str, Any]:
  """commitAccrualDraft: the one function's answer. On a refusal, and when nothing was waiting for the draft any more,
  the draft (which has no voucher number) is cancelled; a posted verifikat is announced."""

  async def cancel_draft() -> None:
    cancel_error = await _set_status(session, draft_id, "cancelled", " AND status = 'draft'")
    if cancel_error is not None:
      log.error(
        "orphan posting draft cleanup failed (phantom draft remains)",
        error=pg_error_message(cancel_error),
        operation=f"{fn}.cleanup",
        companyId=str(company_id),
        entityType="journal_entry",
        entityId=draft_id,
      )

  try:
    answer = await commit
  except journal_rpc.RpcError as e:
    # One transaction, so on any error the draft is still a draft.
    await cancel_draft()
    log.error(
      f"{fn} RPC failed",
      error=e.message,
      operation=fn,
      companyId=str(company_id),
      userId=str(user_id),
      entityType=entity[0],
      entityId=entity[1],
      journalEntryId=draft_id,
      pgCode=e.code,
    )
    raise BookkeepingDatabaseError(fn, e.message, e.code) from None  # no cause, as in the TS
  if answer["outcome"] == "not_pending":
    await cancel_draft()
    return {"outcome": "not_pending"}

  what = "accrual installment" if fn == "commit_accrual_installment" else "accrual dissolution"
  entry, last_error = await _reload_twice(session, company_id, draft_id)
  if entry is None:
    log.error(
      f"{what} committed but posted entry reload failed",
      error=last_error,
      operation=fn,
      companyId=str(company_id),
      userId=str(user_id),
      journalEntryId=draft_id,
    )
    raise BookkeepingDatabaseError(
      "fetch_accrual_installment_entry" if fn == "commit_accrual_installment" else "fetch_accrual_dissolution_entry",
      f"{what} voucher is committed but could not be reloaded: {last_error or 'posted entry not found'}",
    )
  await event_bus.emit(event(JournalEntryCommitted(entry=entry, user_id=str(user_id), company_id=str(company_id))), session=session)
  return {"outcome": "posted", "entry": entry}


async def commit_accrual_installment(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, draft: Mapping[str, Any], installment_id: str
) -> dict[str, Any]:
  """commitAccrualInstallment: commit a periodisering month's draft, the verifikat AND the month's row (pending to
  posted) in one transaction. {"outcome": "posted", "entry"}, or {"outcome": "not_pending"} for a month that is no
  longer waiting (another run posted it, a credit cancelled it, a re-plan removed it): the draft, which has no voucher
  number, is cancelled and nothing is posted. Any other refusal cancels the draft too and raises."""
  return await _commit_accrual_draft(
    session,
    company_id,
    user_id,
    draft["id"],
    "commit_accrual_installment",
    ("accrual_schedule_installment", installment_id),
    journal_rpc.commit_accrual_installment(session, company_id, installment_id, draft["id"], default_commit_method(get_actor())),
  )


async def commit_accrual_dissolution(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, draft: Mapping[str, Any], link: Mapping[str, Any]
) -> dict[str, Any]:
  """commitAccrualDissolution: commit the one verifikat that dissolves the rest of a periodisering, with every pending
  month of the schedule and its completion, in one transaction. `link` is {"scheduleId", "installmentIds"}: the months
  the draft's amount was added up from. When the pending months are no longer exactly those the answer is not_pending,
  as commit_accrual_installment's."""
  return await _commit_accrual_draft(
    session,
    company_id,
    user_id,
    draft["id"],
    "commit_accrual_dissolution",
    ("accrual_schedule", link["scheduleId"]),
    journal_rpc.commit_accrual_dissolution(
      session, company_id, link["scheduleId"], draft["id"], list(link["installmentIds"]), default_commit_method(get_actor())
    ),
  )
