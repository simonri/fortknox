"""Storno and rättelse (port of src/lib/core/bookkeeping/storno-service.ts, bookkeeping.api.11; ported early by
bookkeeping.api.02 for the correct and recordate routes, at the f55bc8614 pin since bookkeeping.delta.28).

Swedish bookkeeping law requires that committed entries cannot be modified. A correction is a storno (reversal)
that nullifies the original, a corrected (rättelse) entry with the right data, and the three linked via reverses_id,
reversed_by_id and correction_of_id (BFL 5 kap 5 §). This module orchestrates the flow; every journal write goes
through api.bookkeeping.engine (PLAN 4.3).

`business_events` are the posting port's links (bookkeeping.api.18): absent, nothing is written for them.
"""

# ruff: noqa: TRY400 - log.error is the TS console.error, logged without a traceback

from collections.abc import Callable
from typing import Any, NoReturn, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import account_backfill
from api.bookkeeping import engine
from api.bookkeeping.business_event_link import BusinessEventLink, link_business_event_to_draft
from api.bookkeeping.correction_bank_leg import assert_correction_keeps_bank_account
from api.bookkeeping.correction_chain import CORRECTION_CHAIN_GUARD_DEPTH, correction_chain_depth
from api.bookkeeping.correction_payment_relink import relink_booked_records_to_entry, relink_payment_rows_to_entry
from api.bookkeeping.correction_shape import negates_original
from api.bookkeeping.counterparty_setoff_voucher_lock import SetoffVoucherLockedError
from api.bookkeeping.customer_loss_voucher_lock import CustomerLossVoucherLockedError
from api.bookkeeping.import_vat_base import assert_corrected_import_vat_base
from api.bookkeeping.kontantmetod_carry_guard import find_kontantmetod_carry
from api.bookkeeping.line_balance import stored_line_values
from api.bookkeeping.own_correction_flow import assert_no_own_correction_flow
from api.bookkeeping.period_service import resolve_period_status_for_date
from api.bookkeeping.posted_line_input import posted_line_as_input
from api.bookkeeping.rows import pg_error_message, pg_value
from api.bookkeeping.service import (
  AccountsNotInChartError,
  BookkeepingDatabaseError,
  CannotCorrectNonPostedError,
  CorrectionChainTooDeepError,
  CutoffCarryCorrectionRefusedError,
  EntryAlreadyReversedError,
  EntryDateOutsideFiscalPeriodError,
  FiscalPeriodNotFoundError,
  JournalEntryNotBalancedError,
  JournalEntryNotFoundError,
  MeaninglessCorrectionError,
  NoOpenPeriodForDateError,
  TargetPeriodClosedError,
  TargetPeriodLockedError,
  UnattendedCommitLimitExceededError,
)
from api.bookkeeping.storno_target import assert_storno_target, is_standing_storno, moved_correction_description, moved_storno_description
from api.bookkeeping.unattended_ceiling import assert_lines_within_unattended_ceiling
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.currency.currency_utils import is_kronor_currency
from api.dimensions import service as dimensions
from api.documents import service as documents
from api.events.bus import event_bus
from api.events.types import JournalEntryCommitted, JournalEntryCorrected, event
from api.money import round_ore_double, to_double

log = structlog.get_logger("bookkeeping.storno")

type Entry = dict[str, Any]
type LineInput = dict[str, Any]
type StoredLine = dict[str, Any]


class CorrectionBusinessEvents(TypedDict, total=False):
  """The business events a correction's two new verifikat come from, already recorded by the posting port: the storno's
  (ledger.storno, role reversal) and the corrected verifikat's (ledger.correction, role correction). Each is linked
  right after its draft header and before commit_journal_entry draws its number."""

  reversal: BusinessEventLink
  correction: BusinessEventLink


def _nets_to_zero_per_account(lines: list[LineInput]) -> bool:
  """True when every account's (debit − credit) sum across the proposed lines is zero: such a rättelse describes no
  real affärshändelse and would erase the original posting (BFL 5 kap. 5 § / BFNAR 2013:2)."""
  nets: dict[str, float] = {}
  for line in lines:
    delta = round_ore_double(to_double(line.get("debit_amount") or 0)) - round_ore_double(to_double(line.get("credit_amount") or 0))
    nets[line["account_number"]] = nets.get(line["account_number"], 0.0) + delta
  return all(abs(n) < 0.005 for n in nets.values())


def _amounts_key(line: StoredLine) -> tuple[Any, ...]:
  """A line's account, amounts and dimensions bag, as stored."""
  return (line["account_number"], to_double(line["debit_amount"]), to_double(line["credit_amount"]), dimensions.dimensions_bag_key(line["dimensions"]))


def _in_kronor(line: StoredLine) -> bool:
  """Whether a stored line is in kronor, whatever the case of its code."""
  return is_kronor_currency(line["currency"].strip())


def _double_or_none(value: Any) -> float | None:
  return None if value is None else to_double(value)


def _full_key(line: StoredLine) -> tuple[Any, ...]:
  """_amounts_key plus the line's currency facts, as stored: a kronor line is just SEK (a rate or an amount in currency
  on it means nothing), a foreign one its code, amount in currency and rate."""
  currency = (
    "SEK" if _in_kronor(line) else (line["currency"].strip().upper(), _double_or_none(line["amount_in_currency"]), _double_or_none(line["exchange_rate"]))
  )
  return (_amounts_key(line), currency)


def _names_currency(line: LineInput) -> bool:
  """Whether a proposed line names its currency. The dialog never does, and an amount in currency or a rate without a
  code is not a currency: the MCP doors turn a null into 0."""
  return bool((line.get("currency") or "").strip())


def _stored_sides(proposed: list[LineInput], original: list[dict[str, Any]]) -> tuple[list[StoredLine], list[StoredLine]]:
  """Both sides as journal_entry_lines stores them (stored_line_values)."""
  return stored_line_values(proposed, {}), stored_line_values([posted_line_as_input(line) for line in original], {})


def _index_of(lines: list[StoredLine], key: Callable[[StoredLine], tuple[Any, ...]], line: StoredLine) -> int | None:
  wanted = key(line)
  return next((i for i, other in enumerate(lines) if key(other) == wanted), None)


def _is_identical_to_original(proposed: list[LineInput], original: list[dict[str, Any]]) -> bool:
  """The proposed lines are the same multiset as the original's (account, debit, credit, dimensions bag, currency,
  amount in currency and rate), both as journal_entry_lines stores them: a rättelse must change something, and a changed
  tag or currency is a change (crm#2161). A line that names no currency (the correction dialog sends none) matches the
  original line whatever its currency: restating the amounts is not a request to drop the currency, and must not pass
  as a change that does."""
  if len(proposed) != len(original):
    return False
  stored_proposed, remaining = _stored_sides(proposed, original)
  # Lines that name a currency need their exact match; the rest take any original with the same amounts, so they are
  # matched last.
  for explicit in (True, False):
    for line, stored in zip(proposed, stored_proposed, strict=True):
      if _names_currency(line) != explicit:
        continue
      match = _index_of(remaining, _full_key if explicit else _amounts_key, stored)
      if match is None:
        return False
      remaining.pop(match)
  return True


def _incomplete_currency_change(proposed: list[LineInput], original: list[dict[str, Any]]) -> bool:
  """True when a rättelse that changes only currency facts (every line keeps its account, amounts and dimensions)
  leaves a line's currency incomplete: a line that names none where an original line with the same content is foreign
  (that currency would go without anyone asking), or a foreign line without its amount in currency and rate that does
  not restate its original exactly (a revaluation leg carries amount 0). A correction that changes amounts is not
  judged here."""
  if len(proposed) != len(original):
    return False
  stored_proposed, stored_original = _stored_sides(proposed, original)
  if sorted(map(_amounts_key, stored_proposed)) != sorted(map(_amounts_key, stored_original)):
    return False
  foreign_amounts = {_amounts_key(line) for line in stored_original if not _in_kronor(line)}
  unrestated = list(stored_original)
  for line, stored in zip(proposed, stored_proposed, strict=True):
    if not _names_currency(line):
      if _amounts_key(stored) in foreign_amounts:
        return True
      continue
    if _in_kronor(stored) or (stored["amount_in_currency"] and to_double(stored["exchange_rate"] or 0) > 0):
      continue
    restated = _index_of(unrestated, _full_key, stored)
    if restated is None:
      return True
    unrestated.pop(restated)
  return False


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


async def _link_correction_draft(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, draft_id: str, link: BusinessEventLink) -> None:
  """Link a correction's draft to its business event, as the engine links its own drafts. A refusal under strict mode
  cancels the draft, which has no number yet, through the cleanup door and stops the correction; shadow mode and a
  missing table were already answered as a success by the writer."""
  linked = await link_business_event_to_draft(session, company_id, draft_id, link)
  if linked.ok:
    return
  await _cancel_entry(session, company_id, user_id, draft_id)
  raise BookkeepingDatabaseError("link_business_event", linked.message, linked.code)


async def _resolve_correction_period(session: AsyncSession, company_id: UUID | str, date: str) -> str:
  """The fiscal period a corrected verifikat dated `date` lands in, classified with the same two layers the DB triggers
  enforce (company lock date, then the period's is_closed / locked_at), so a closed, locked or uncovered date answers
  with a typed Swedish refusal before anything is written. Periods are never created here."""
  target = await resolve_period_status_for_date(session, company_id, date)
  if target.status == "closed":
    raise TargetPeriodClosedError(date)
  if target.status == "locked":
    raise TargetPeriodLockedError(date, target.lock_date)
  if not target.period_id:
    raise NoOpenPeriodForDateError(date)
  return target.period_id


async def _load_original(session: AsyncSession, company_id: UUID | str, entry_id: str) -> Entry:
  original = await engine.entry_with_lines(session, entry_id) if engine.is_uuid(entry_id) else None
  if original is None or original["company_id"] != str(company_id):
    raise JournalEntryNotFoundError()
  return original


def _assert_correctable(original: Entry) -> None:
  if original["status"] != "posted":
    raise CannotCorrectNonPostedError(original["status"])
  # A kundförlust voucher's amounts and date are its decision's (invoice_write_offs), a kvittning voucher's its
  # set-off's (counterparty_setoffs): storno the whole voucher instead.
  if original.get("source_type") == "customer_loss":
    raise CustomerLossVoucherLockedError()
  if original.get("source_type") == "counterparty_setoff":
    raise SetoffVoucherLockedError()


async def _assert_date_in_period(session: AsyncSession, company: str, period_id: str, date: str) -> None:
  try:
    async with session.begin_nested():
      target = (
        (
          await session.execute(
            text("SELECT name, period_start, period_end FROM fiscal_periods WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"),
            {"id": period_id, "c": company},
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
  if date < period_start or date > period_end:
    raise EntryDateOutsideFiscalPeriodError(date, target["name"], period_start, period_end)


async def _resolve_corrected_accounts(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, lines: list[LineInput]) -> dict[str, str]:
  """The corrected lines' accounts, resolved before any journal write: standard BAS accounts missing from the chart are
  seeded; unknown or deactivated numbers fail with nothing written, so no voucher number is burned."""
  account_numbers = list(dict.fromkeys(line["account_number"] for line in lines))
  account_ids = await _active_account_ids(session, company_id, account_numbers)
  missing = [n for n in account_numbers if n not in account_ids]
  if missing:
    seeded = await account_backfill.backfill_standard_bas_accounts(session, company_id, user_id, missing)
    if seeded:
      account_ids = await _active_account_ids(session, company_id, account_numbers)
      missing = [n for n in account_numbers if n not in account_ids]
    if missing:
      raise AccountsNotInChartError(missing)
  return account_ids


def _raise_post_error(operation: str, error: Exception) -> NoReturn:
  if isinstance(error, UnattendedCommitLimitExceededError):
    raise error
  raise BookkeepingDatabaseError(operation, getattr(error, "message", None) or str(error))


async def _assert_moved_storno_stands(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, original_entry_id: str, reversal_id: str) -> None:
  """A moved storno leaves the original 'posted', so no compare-and-set on it keeps a concurrent second correction out:
  the one whose storno does not stand is cancelled here, before its corrected verifikat exists. A storno the cleanup
  door cannot cancel stands without its corrected verifikat and nets the original out of the open year: never a refusal
  that reads as nothing happened."""
  try:
    if await is_standing_storno(session, company_id, original_entry_id, reversal_id):
      return
    refusal: Exception = EntryAlreadyReversedError()
  except Exception as e:
    refusal = e
  if await _cancel_entry(session, company_id, user_id, reversal_id):
    raise refusal
  log.error(f"[storno] correctEntry: moved storno {reversal_id} of {original_entry_id} could not be cancelled; it stands without a corrected verifikat")
  raise BookkeepingDatabaseError("post_reversal_entry", f"storno {reversal_id} could not be cancelled after: {refusal}")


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
  sides_swapped: bool | None = None,
  keep_learned_templates: bool | None = None,
  in_first_open_period_when_locked: bool | None = None,
  business_events: CorrectionBusinessEvents | None = None,
) -> dict[str, Any]:
  """correctEntry: storno the original on its own date and period, post the corrected lines as a rättelse, mark the
  original reversed (CAS), and move its bank transactions, payment rows, booked records and underlag to the correction.

  - new_entry_date / new_fiscal_period_id re-book the corrected entry elsewhere (recordate_entry); then identical lines
    are allowed, the move being the change. A date alone finds its own period, refused when closed, locked or uncovered.
  - preloaded_original: the original with its lines, already loaded by the caller.
  - description: the corrected entry's verifikationstext (blank: "Rättelse: <original>", issue #1031).
  - allow_deep_chain bypasses the correction-chain depth guard.
  - sides_swapped: the original itself was booked with debit and credit swapped. Without it, lines that negate the
    original are refused: the storno already reverses it (crm#1397).
  - keep_learned_templates: a system step, not the person's verdict on the kontering, so the counterparty template the
    booking taught keeps its occurrence (crm#1858).
  - in_first_open_period_when_locked (the person's correction doors): an original whose own date takes no write gets
    its storno and rättelse in the first open, unlocked period after it, their texts naming the original's voucher and
    date, and nothing is written to the original or its year. Unset, such an original is refused.
  - business_events: the posting port's links (CorrectionBusinessEvents).

  Returns {reversal, corrected, transactionRelinkError?, documentRelinkError?, recordRelinkError?}."""
  company = str(company_id)
  valid, total_debit, total_credit = engine.validate_balance(corrected_lines)
  if not valid:
    raise JournalEntryNotBalancedError(total_debit, total_credit, "correction")
  if _nets_to_zero_per_account(corrected_lines):
    raise MeaninglessCorrectionError("net_zero_per_account")

  original = preloaded_original if preloaded_original is not None else await _load_original(session, company_id, original_entry_id)
  _assert_correctable(original)

  # A kontantmetod year-end carry (#3440) is never corrected in place: it is stornoed on its own date and the cut-off is
  # run again. The database refuses the same, but only after both entries are posted, as "already reversed".
  if original.get("source_type") == "year_end" and await find_kontantmetod_carry(session, company_id, original["id"]):
    raise CutoffCarryCorrectionRefusedError()

  # Chain-depth guard over the DB links: stop corrections stacking on corrections.
  if not allow_deep_chain:
    chain = await correction_chain_depth(session, company_id, original)
    if chain.depth >= CORRECTION_CHAIN_GUARD_DEPTH:
      raise CorrectionChainTooDeepError(chain.depth, chain.root_voucher)

  original_lines: list[dict[str, Any]] = original.get("lines") or []

  # A second reversal is never a rättelse, whatever date it carries. Checked before the date's period is resolved, so
  # the refusal names the lines, not the date.
  if not sides_swapped and negates_original(corrected_lines, original_lines):
    raise MeaninglessCorrectionError("negates_original")

  # Where the storno lands. Refused before anything is written, so a correction that cannot land leaves no draft.
  storno_target = await assert_storno_target(session, company_id, original, in_first_open_period_when_locked=bool(in_first_open_period_when_locked))
  moved = storno_target.moved

  # A verifikat a register names (opening balance, payroll run, avskrivning) is corrected through the register's own flow
  # while that flow can act.
  await assert_no_own_correction_flow(session, company_id, original, storno_target)

  # Where the corrected entry lands: the original's own date and period, or the storno's when it was moved.
  corrected_date: str = new_entry_date if new_entry_date is not None else storno_target.date if moved else original["entry_date"]
  if new_fiscal_period_id is not None:
    corrected_period_id = str(new_fiscal_period_id)
  elif new_entry_date and (moved or new_entry_date != original["entry_date"]):
    corrected_period_id = await _resolve_correction_period(session, company_id, new_entry_date)
  else:
    corrected_period_id = storno_target.fiscal_period_id if moved else original["fiscal_period_id"]
  date_or_period_changed = corrected_date != original["entry_date"] or corrected_period_id != original["fiscal_period_id"]
  # A move is the rättelse only when the original leaves its year with it (recordate). A storno moved out of a locked year
  # leaves the original standing there, so the same lines again in the open year change nothing.
  move_is_the_change = date_or_period_changed and not moved

  identical = _is_identical_to_original(corrected_lines, original_lines)
  if not move_is_the_change and identical:
    raise MeaninglessCorrectionError("identical_to_original")
  if not move_is_the_change and _incomplete_currency_change(corrected_lines, original_lines):
    raise MeaninglessCorrectionError("currency_incomplete")

  # Importmoms keeps its ruta 50 base (#94), and a bank row's money stays on the bank row's own account. A pure move
  # writes no new line and is not judged.
  if not (move_is_the_change and identical):
    await assert_corrected_import_vat_base(session, company_id, original.get("source_type"), corrected_lines)
    await assert_correction_keeps_bank_account(session, company_id, original["id"], original_lines, corrected_lines)

  if date_or_period_changed:
    await _assert_date_in_period(session, company, corrected_period_id, corrected_date)

  # An API key's unattended ceiling, for both verifikat before either is drafted: the commit asks again, but by then a
  # refused correction would cancel a storno that already drew its number.
  assert_lines_within_unattended_ceiling(original_lines)
  assert_lines_within_unattended_ceiling(corrected_lines)

  # Step 0: the corrected lines' accounts.
  account_ids = await _resolve_corrected_accounts(session, company_id, user_id, corrected_lines)

  series = original.get("voucher_series") or "A"

  # Step 1: the storno. No note on it: the note describes the affärshändelse, which the correction now represents
  # (correction_column_policy). Both new verifikat are drafts without a number (voucher_number 0), posted through
  # commit_journal_entry, which draws the number and stamps who and how. A moved storno is numbered in its own year's
  # series and names the original.
  try:
    reversal_id = await engine.insert_correction_entry_header(
      session,
      {
        "company_id": company,
        "user_id": str(user_id),
        "fiscal_period_id": storno_target.fiscal_period_id,
        "voucher_number": 0,
        "voucher_series": series,
        "entry_date": storno_target.date,
        "description": moved_storno_description(original) if moved else f"Storno: {original['description']}",
        "source_type": "storno",
        "reverses_id": original_entry_id,
      },
    )
  except DBAPIError as e:
    raise BookkeepingDatabaseError("create_reversal_entry", pg_error_message(e)) from e

  if business_events and (link := business_events.get("reversal")):
    await _link_correction_draft(session, company_id, user_id, reversal_id, link)

  lines_error = await engine.insert_entry_lines(session, reversal_id, engine.storno_line_values(original_lines))
  if lines_error is not None:
    await _cancel_entry(session, company_id, user_id, reversal_id)
    raise BookkeepingDatabaseError("create_reversal_lines", pg_error_message(lines_error))
  post_error = (await engine.commit_storno_or_correction_draft(session, company_id, reversal_id))["error"]
  if post_error is not None:
    await _cancel_entry(session, company_id, user_id, reversal_id)
    _raise_post_error("post_reversal_entry", post_error)

  if moved:
    await _assert_moved_storno_stands(session, company_id, user_id, original_entry_id, reversal_id)

  # Step 2: the corrected entry. The original is not marked reversed until both entries are posted, so a failure
  # here only cancels the storno.
  own_text = js_trim(description) if description else ""
  try:
    try:
      corrected_id = await engine.insert_correction_entry_header(
        session,
        {
          "company_id": company,
          "user_id": str(user_id),
          "fiscal_period_id": corrected_period_id,
          "voucher_number": 0,
          "voucher_series": series,
          "entry_date": corrected_date,
          # A caller-supplied verifikationstext wins; blank falls back to the canonical auto text. Moved out of a locked
          # year, the text names the original's voucher and date either way.
          "description": moved_correction_description(original, description) if moved else own_text or f"Rättelse: {original['description']}",
          "source_type": "correction",
          "correction_of_id": original_entry_id,
          # Carried: what the user said about the affärshändelse follows it (crm#1078).
          "notes": original.get("notes"),
        },
      )
    except DBAPIError as e:
      raise BookkeepingDatabaseError("create_corrected_entry", pg_error_message(e)) from e

    if business_events and (link := business_events.get("correction")):
      await _link_correction_draft(session, company_id, user_id, corrected_id, link)

    lines_error = await engine.insert_entry_lines(session, corrected_id, engine.build_line_values(corrected_lines, account_ids))
    if lines_error is not None:
      await _cancel_entry(session, company_id, user_id, corrected_id)
      raise BookkeepingDatabaseError("create_corrected_lines", pg_error_message(lines_error))
    post_error = (await engine.commit_storno_or_correction_draft(session, company_id, corrected_id))["error"]
    if post_error is not None:
      await _cancel_entry(session, company_id, user_id, corrected_id)
      _raise_post_error("post_corrected_entry", post_error)
  except BaseException:
    # The original was never modified: cancelling the storno is the whole rollback.
    await _cancel_entry(session, company_id, user_id, reversal_id)
    raise

  # A moved storno writes nothing to the original or its locked stretch: the original keeps its status, bank rows,
  # payment rows, booked records and underlag, and the chain is read from the new verifikat.
  relink_errors = {} if moved else await _hand_over_to_correction(session, company_id, user_id, original_entry_id, reversal_id, corrected_id)

  # Step 3: the complete entries.
  result: dict[str, Any] = {
    "reversal": await engine.entry_with_lines(session, reversal_id),
    "corrected": await engine.entry_with_lines(session, corrected_id),
    **relink_errors,
  }

  # Both new verifikat are posted vouchers like any other: each is announced as committed (accounted#58).
  for entry in (result["reversal"], result["corrected"]):
    if entry is not None:
      await event_bus.emit(event(JournalEntryCommitted(entry=entry, user_id=str(user_id), company_id=company)), session=session)

  await event_bus.emit(
    event(
      JournalEntryCorrected(
        original=original,
        storno=result["reversal"],
        corrected=result["corrected"],
        user_id=str(user_id),
        company_id=company,
        keep_learned_templates=True if keep_learned_templates else None,
      )
    ),
    session=session,
  )
  return result


async def _hand_over_to_correction(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, original_entry_id: str, reversal_id: str, corrected_id: str
) -> dict[str, str]:
  """Mark the original reversed and move what it anchored to the corrected verifikat. The relinks are best-effort; a
  failure is returned under its result key so the caller can warn."""
  company = str(company_id)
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

  errors: dict[str, str] = {}
  if transaction_error := await _relink_transactions_to_entry(session, company, original_entry_id, corrected_id):
    errors["transactionRelinkError"] = transaction_error
    # A correction that takes the bank leg out leaves the bank row nothing to anchor: guard_cash_transaction_binding
    # refuses the move, and the row is released the way a storno releases it, back to Att bokföra (crm#1433).
    await engine.release_bank_rows_of_reversed_entry(session, company, original_entry_id)
  # The invoice payment rows follow too (PH 227), and the records the original books: the invoice, the inbox item and the
  # utlägg.
  payment_error = await relink_payment_rows_to_entry(session, company_id, original_entry_id, corrected_id)
  booked_error = await relink_booked_records_to_entry(session, company_id, original_entry_id, corrected_id)
  if document_error := await _relink_documents_to_entry(session, user_id, original_entry_id, corrected_id):
    errors["documentRelinkError"] = document_error
  if record_error := payment_error if payment_error is not None else booked_error:
    errors["recordRelinkError"] = record_error
  return errors


async def recordate_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  entry_id: str,
  new_entry_date: str,
  *,
  allow_deep_chain: bool | None = None,
  business_events: CorrectionBusinessEvents | None = None,
) -> dict[str, Any]:
  """recordateEntry: move a posted verifikation to another date, and thereby period, without changing its lines:
  storno in its own period plus an identical rättelse on `new_entry_date` in the target period (underlag and bank
  rows follow). A closed year (TargetPeriodClosed), a locked period or the company lock date (TargetPeriodLocked) or
  no covering period (NoOpenPeriodForDate) fail fast. Returns correct_entry's result."""
  original = await _load_original(session, company_id, entry_id)
  _assert_correctable(original)
  if new_entry_date == original["entry_date"]:
    raise MeaninglessCorrectionError("no_date_change")

  target_period_id = await _resolve_correction_period(session, company_id, new_entry_date)

  # The lines were right; only the date was wrong.
  copied = [posted_line_as_input(line) for line in sorted(original.get("lines") or [], key=lambda line: line["sort_order"])]
  return await correct_entry(
    session,
    company_id,
    user_id,
    entry_id,
    copied,
    new_entry_date=new_entry_date,
    new_fiscal_period_id=target_period_id,
    preloaded_original=original,
    allow_deep_chain=allow_deep_chain,
    business_events=business_events,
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
