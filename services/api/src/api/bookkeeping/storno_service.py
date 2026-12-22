"""Storno and rättelse (src/lib/core/bookkeeping/storno-service.ts, bookkeeping.api.11; ported early by
bookkeeping.api.02 for the correct and recordate routes).

Swedish bookkeeping law requires that committed entries cannot be modified. A correction is a storno (reversal)
that nullifies the original in its own period, a corrected (rättelse) entry with the right data, and the three
linked via reverses_id, reversed_by_id and correction_of_id (BFL 5 kap 5 §). This module orchestrates the flow;
every journal write goes through api.bookkeeping.engine (PLAN 4.3).
"""

# ruff: noqa: TRY400 - log.error is the TS console.error, logged without a traceback

from collections import Counter
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import account_backfill
from api.bookkeeping import engine
from api.bookkeeping.correction_chain import CORRECTION_CHAIN_GUARD_DEPTH, correction_chain_depth
from api.bookkeeping.period_service import resolve_period_status_for_date
from api.bookkeeping.posted_line_input import posted_line_as_input
from api.bookkeeping.rows import pg_error_message, pg_value
from api.bookkeeping.service import (
  AccountsNotInChartError,
  BookkeepingDatabaseError,
  CannotCorrectNonPostedError,
  CorrectionChainTooDeepError,
  EntryAlreadyReversedError,
  EntryDateOutsideFiscalPeriodError,
  FiscalPeriodNotFoundError,
  JournalEntryNotBalancedError,
  JournalEntryNotFoundError,
  MeaninglessCorrectionError,
  NoOpenPeriodForDateError,
  TargetPeriodClosedError,
  TargetPeriodLockedError,
)
from api.common.port_stub import PortStub
from api.dimensions import service as dimensions
from api.documents import service as documents
from api.events.bus import event_bus
from api.events.types import JournalEntryCorrected, event
from api.money import js_round2, to_double

log = structlog.get_logger("bookkeeping.storno")

type Entry = dict[str, Any]
type LineInput = dict[str, Any]


def _round2(value: Any) -> float:
  """`Math.round(n * 100) / 100` on `x || 0`, as the double the TS compared."""
  return float(js_round2(to_double(value) if value else 0))


def _nets_to_zero_per_account(lines: list[LineInput]) -> bool:
  """True when every account's (debit − credit) sum across the proposed lines is zero: such a rättelse describes no
  real affärshändelse and would erase the original posting (BFL 5 kap. 5 § / BFNAR 2013:2)."""
  nets: dict[str, float] = {}
  for line in lines:
    delta = _round2(line.get("debit_amount")) - _round2(line.get("credit_amount"))
    nets[line["account_number"]] = (nets.get(line["account_number"]) or 0) + delta
  return all(abs(n) < 0.005 for n in nets.values())


def _is_identical_to_original(proposed: list[LineInput], original: list[dict[str, Any]]) -> bool:
  """The proposed lines are the same multiset as the original's (account, debit, credit, normalized dimensions bag):
  a rättelse must change something, and a changed tag is a change."""
  if len(proposed) != len(original):
    return False

  def key(line: dict[str, Any]) -> tuple[str, float, float, str]:
    bag = dimensions.dimensions_bag_key(dimensions.normalize_line_dimensions(line))
    return (line["account_number"], _round2(line.get("debit_amount")), _round2(line.get("credit_amount")), bag)

  return Counter(key(line) for line in proposed) == Counter(key(line) for line in original)


async def _cancel_entry(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, entry_id: str) -> bool:
  """Roll back an entry this correction created through the engine's gated cleanup door (cancel_orphaned_entry).
  Never raises: True when the entry is now cancelled, False when the cleanup was refused or failed."""
  error = await engine.cancel_orphaned_entry(session, company_id, user_id, entry_id)
  if error is not None:
    log.error(f"[storno] cancelEntry: failed to cancel {entry_id}:", error=error.get("message"))
    return False
  return True


async def _active_account_ids(session: AsyncSession, company_id: UUID | str, numbers: list[str]) -> dict[str, str]:
  """account_number → id of the company's active chart rows (the TS left the read's error unread: an empty map)."""
  try:
    return await engine.resolve_active_account_ids(session, company_id, numbers)
  except BookkeepingDatabaseError:
    return {}


async def correct_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  original_entry_id: str,
  corrected_lines: list[LineInput],
  *,
  new_entry_date: str | None = None,
  new_fiscal_period_id: str | None = None,
  preloaded_original: Entry | None = None,
  description: str | None = None,
  allow_deep_chain: bool | None = None,
  keep_learned_templates: Literal[True] | None = None,
) -> dict[str, Any]:
  """correctEntry: storno the original in its own period and date, post the corrected lines as a rättelse
  (correction_of_id = original; by default on the original's date and period, or `new_entry_date` /
  `new_fiscal_period_id` to re-book it elsewhere), mark the original reversed (CAS), and move its bank transactions
  and underlag to the correction. `description` is the corrected entry's verifikationstext (blank: "Rättelse:
  <original>"). `keep_learned_templates` says the caller is a system step moving a right booking, so the corrected event does
  not unlearn the template it was booked from (crm#1858). Returns {reversal, corrected, transactionRelinkError?, documentRelinkError?}."""
  company = str(company_id)
  valid, total_debit, total_credit = engine.validate_balance(corrected_lines)
  if not valid:
    raise JournalEntryNotBalancedError(total_debit, total_credit, "correction")
  if _nets_to_zero_per_account(corrected_lines):
    raise MeaninglessCorrectionError("net_zero_per_account")

  original = preloaded_original
  if original is None:
    original = await engine.entry_with_lines(session, original_entry_id) if engine.is_uuid(original_entry_id) else None
    if original is None or original["company_id"] != company:
      raise JournalEntryNotFoundError()
  if original["status"] != "posted":
    raise CannotCorrectNonPostedError(original["status"])

  # Chain-depth guard over the DB links: stop corrections stacking on corrections.
  if not allow_deep_chain:
    chain = await correction_chain_depth(session, company_id, original)
    if chain.depth >= CORRECTION_CHAIN_GUARD_DEPTH:
      raise CorrectionChainTooDeepError(chain.depth, chain.root_voucher)

  original_lines: list[dict[str, Any]] = original.get("lines") or []
  corrected_date = new_entry_date if new_entry_date is not None else original["entry_date"]
  corrected_period_id = new_fiscal_period_id if new_fiscal_period_id is not None else original["fiscal_period_id"]
  date_or_period_changed = corrected_date != original["entry_date"] or corrected_period_id != original["fiscal_period_id"]

  # Moving a verifikation to the right year keeps the same lines: the move is the change.
  if not date_or_period_changed and _is_identical_to_original(corrected_lines, original_lines):
    raise MeaninglessCorrectionError("identical_to_original")

  if date_or_period_changed:
    try:
      async with session.begin_nested():
        target = (
          (
            await session.execute(
              text("SELECT name, period_start, period_end FROM fiscal_periods WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"),
              {"id": corrected_period_id, "c": company},
            )
          )
          .mappings()
          .one_or_none()
        )
    except DBAPIError:
      target = None
    if target is None:
      raise FiscalPeriodNotFoundError()
    period_start, period_end = pg_value(target["period_start"]), pg_value(target["period_end"])
    if corrected_date < period_start or corrected_date > period_end:
      raise EntryDateOutsideFiscalPeriodError(corrected_date, target["name"], period_start, period_end)

  # Step 0: resolve the corrected lines' accounts before any journal write (standard BAS accounts missing from the
  # chart are seeded; unknown or deactivated numbers fail with nothing written, so no voucher number is burned).
  account_numbers = list(dict.fromkeys(line["account_number"] for line in corrected_lines))
  account_ids = await _active_account_ids(session, company_id, account_numbers)
  missing = [n for n in account_numbers if n not in account_ids]
  if missing:
    seeded = await account_backfill.backfill_standard_bas_accounts(session, company_id, user_id, missing)
    if seeded:
      account_ids = await _active_account_ids(session, company_id, account_numbers)
      missing = [n for n in account_numbers if n not in account_ids]
    if missing:
      raise AccountsNotInChartError(missing)

  series = original.get("voucher_series") or "A"

  # Step 1: the storno, in the original's period and on its date.
  reversal_number = await engine.allocate_voucher_number(session, company_id, original["fiscal_period_id"], series)
  try:
    reversal_id = await engine.insert_correction_entry_header(
      session,
      {
        "company_id": company,
        "user_id": str(user_id),
        "fiscal_period_id": original["fiscal_period_id"],
        "voucher_number": reversal_number,
        "voucher_series": series,
        "entry_date": original["entry_date"],
        "description": f"Storno: {original['description']}",
        "source_type": "storno",
        "reverses_id": original_entry_id,
      },
    )
  except DBAPIError as e:
    raise BookkeepingDatabaseError("create_reversal_entry", pg_error_message(e)) from e

  lines_error = await engine.insert_entry_lines(session, reversal_id, engine.storno_line_values(original_lines))
  if lines_error is not None:
    await _cancel_entry(session, company_id, user_id, reversal_id)
    raise BookkeepingDatabaseError("create_reversal_lines", pg_error_message(lines_error))
  post_error = await engine.post_entry(session, reversal_id)
  if post_error is not None:
    await _cancel_entry(session, company_id, user_id, reversal_id)
    raise BookkeepingDatabaseError("post_reversal_entry", pg_error_message(post_error))

  # Step 2: the corrected entry. The original is not marked reversed until both entries are posted, so a failure
  # here only cancels the storno.
  try:
    corrected_number = await engine.allocate_voucher_number(session, company_id, corrected_period_id, series)
    try:
      corrected_id = await engine.insert_correction_entry_header(
        session,
        {
          "company_id": company,
          "user_id": str(user_id),
          "fiscal_period_id": corrected_period_id,
          "voucher_number": corrected_number,
          "voucher_series": series,
          "entry_date": corrected_date,
          # A caller-supplied verifikationstext wins; blank falls back to the canonical auto text.
          "description": (description.strip() if description else "") or f"Rättelse: {original['description']}",
          "source_type": "correction",
          "correction_of_id": original_entry_id,
        },
      )
    except DBAPIError as e:
      raise BookkeepingDatabaseError("create_corrected_entry", pg_error_message(e)) from e

    lines_error = await engine.insert_entry_lines(session, corrected_id, engine.build_line_values(corrected_lines, account_ids))
    if lines_error is not None:
      await _cancel_entry(session, company_id, user_id, corrected_id)
      raise BookkeepingDatabaseError("create_corrected_lines", pg_error_message(lines_error))
    post_error = await engine.post_entry(session, corrected_id)
    if post_error is not None:
      await _cancel_entry(session, company_id, user_id, corrected_id)
      raise BookkeepingDatabaseError("post_corrected_entry", pg_error_message(post_error))
  except BaseException:
    # The original was never modified: cancelling the storno is the whole rollback.
    await _cancel_entry(session, company_id, user_id, reversal_id)
    raise

  # Mark the original reversed (CAS: only if still 'posted').
  if not await engine.mark_entry_reversed(session, original_entry_id, reversal_id):
    # A concurrent reversal beat us: cancel the storno first, the replacement only once the storno is gone.
    if await _cancel_entry(session, company_id, user_id, reversal_id):
      await _cancel_entry(session, company_id, user_id, corrected_id)
      raise EntryAlreadyReversedError()
    # The cleanup door refuses a storno the original points at, which is what an ambiguous CAS error that did land
    # looks like: then the chain is complete and this is a successful correction.
    original_now = await engine.entry_with_lines(session, original_entry_id)
    if original_now is None or original_now["company_id"] != company or original_now["status"] != "reversed" or original_now["reversed_by_id"] != reversal_id:
      log.error(
        f"[storno] correctEntry: reversal {reversal_id} could not be cancelled after a failed CAS on {original_entry_id}; "
        + f"replacement {corrected_id} kept posted"
      )
      raise EntryAlreadyReversedError()

  # Bank transactions and underlag follow the live (corrected) entry; a failure is surfaced on the result.
  transaction_relink_error = await _relink_transactions_to_entry(session, company, original_entry_id, corrected_id)
  document_relink_error = await _relink_documents_to_entry(session, user_id, original_entry_id, corrected_id)

  # Step 3: the complete entries.
  result: dict[str, Any] = {
    "reversal": await engine.entry_with_lines(session, reversal_id),
    "corrected": await engine.entry_with_lines(session, corrected_id),
  }
  if transaction_relink_error:
    result["transactionRelinkError"] = transaction_relink_error
  if document_relink_error:
    result["documentRelinkError"] = document_relink_error

  await event_bus.emit(
    event(
      JournalEntryCorrected(
        original=original,
        storno=result["reversal"],
        corrected=result["corrected"],
        user_id=str(user_id),
        company_id=company,
        keep_learned_templates=keep_learned_templates,
      )
    ),
    session=session,
  )
  return result


async def recordate_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  entry_id: str,
  new_entry_date: str,
  *,
  allow_deep_chain: bool | None = None,
) -> dict[str, Any]:
  """recordateEntry: move a posted verifikation to another date, and thereby period, without changing its lines:
  storno in its own period plus an identical rättelse on `new_entry_date` in the target period (underlag and bank
  rows follow). A closed year (TargetPeriodClosed), a locked period or the company lock date (TargetPeriodLocked) or
  no covering period (NoOpenPeriodForDate) fail fast. Returns {reversal, corrected}."""
  original = await engine.entry_with_lines(session, entry_id) if engine.is_uuid(entry_id) else None
  if original is None or original["company_id"] != str(company_id):
    raise JournalEntryNotFoundError()
  if original["status"] != "posted":
    raise CannotCorrectNonPostedError(original["status"])
  if new_entry_date == original["entry_date"]:
    raise MeaninglessCorrectionError("no_date_change")

  # The same two layers the DB triggers enforce (company lock date, then the period's is_closed / locked_at).
  target = await resolve_period_status_for_date(session, company_id, new_entry_date)
  if target.status == "closed":
    raise TargetPeriodClosedError(new_entry_date)
  if target.status == "locked":
    raise TargetPeriodLockedError(new_entry_date, target.lock_date)
  if not target.period_id:
    # 'open' but no covering period: a fix never creates a period.
    raise NoOpenPeriodForDateError(new_entry_date)

  # The lines were right; only the date was wrong.
  copied = [posted_line_as_input(line) for line in sorted(original.get("lines") or [], key=lambda line: line["sort_order"])]
  return await correct_entry(
    session,
    company_id,
    user_id,
    entry_id,
    copied,
    new_entry_date=new_entry_date,
    new_fiscal_period_id=target.period_id,
    preloaded_original=original,
    allow_deep_chain=allow_deep_chain,
  )


async def _relink_transactions_to_entry(session: AsyncSession, company: str, from_entry_id: str, to_entry_id: str) -> str | None:
  """Re-point both bank-row anchors (transactions.journal_entry_id and the transaction_voucher_links junction) from
  the reversed original to its correction. Failures are logged, not raised; the first message is returned."""
  messages: list[str | None] = []
  for table, label in (("transactions", "transactions"), ("transaction_voucher_links", "voucher links")):
    try:
      async with session.begin_nested():
        await session.execute(
          text(f"UPDATE {table} SET journal_entry_id = CAST(:to AS uuid) WHERE company_id = :c AND journal_entry_id = CAST(:from_ AS uuid)"),
          {"to": to_entry_id, "c": company, "from_": from_entry_id},
        )
    except DBAPIError as e:
      message = pg_error_message(e)
      log.error(f"[storno] relinkTransactionsToEntry: failed to move {label} {from_entry_id} → {to_entry_id}:", error=message)
      messages.append(message)
    else:
      messages.append(None)
  return messages[0] or messages[1]


async def _relink_documents_to_entry(session: AsyncSession, user_id: UUID | str, from_entry_id: str, to_entry_id: str) -> str | None:
  """Move the underlag to the correction through relink_documents_to_correction (documents' RPC: it validates the
  chain and moves the rows under gnubok.allow_correction_relink). A failure is logged and returned, not raised; a
  missing port is not a failure and propagates."""
  try:
    async with session.begin_nested():
      await documents.relink_documents_to_correction(session, user_id, from_entry_id, to_entry_id)
  except PortStub:
    raise
  except Exception as e:
    message = getattr(e, "message", None) or (pg_error_message(e) if isinstance(e, DBAPIError) else str(e))
    log.error(f"[storno] relinkDocumentsToEntry: failed to move documents {from_entry_id} → {to_entry_id}:", error=message)
    return message
  return None
