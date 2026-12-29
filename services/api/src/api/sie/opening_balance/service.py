"""Setting and correcting a year's ingående balans by hand (port of src/lib/import/opening-balance/service.ts), for a
company that moved here without an SIE file. The dashboard, the v1 API and MCP go through this.

Setting: the year is open, starts after the company lock date and has no IB (the year's pointer, or a posted IB verifikat
without one). Correcting: it has one and no bokslut on top, and the caller is an owner or admin. A correction never edits
the posted IB: the corrected one is booked, the year is pointed at it, and only then is the old one stornoed; when a step
fails the year is pointed back and the new one stornoed. A dry run writes nothing."""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.exc import DBAPIError

from api.accounts.ops import attempt, db_message, failure
from api.agent.service import require_company_admin
from api.bookkeeping import posting_port
from api.bookkeeping.entry_preview import to_entry_preview
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.service import is_bookkeeping_error
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.errors import is_lock_date_refusal
from api.invoices.service import OperationOutcome
from api.parties.rows import json_rows
from api.sie.opening_balance.business_events import opening_balance_business_event, opening_balance_storno_business_event
from api.sie.opening_balance.cascade import (
  CASCADE_FAILED,
  CascadeResult,
  cascade_opening_balance_correction,
  compute_account_deltas,
  corrected_description,
  entry_opening_balance_lines,
  has_year_end,
  voucher_label,
)
from api.sie.opening_balance.lines import (
  ValidOpeningBalance,
  activate_missing_accounts,
  find_missing_accounts,
  opening_balance_entry_lines,
  validate_opening_balance_lines,
)
from api.sie.opening_balance.replacement import replace_period_opening_balance_link
from api.sie.opening_balance_existing import find_existing_opening_balance, link_opening_balance

_CORRECT_ADMIN_MESSAGE = "Endast ägare eller administratörer kan rätta ingående balanser."


async def read_period(ctx: OperationContext, fiscal_period_id: str) -> dict[str, Any] | None:
  """The company's year, with its IB verifikat's voucher; None when there is none (or the read failed)."""
  found = await attempt(
    ctx.session,
    """
      SELECT p.id, p.period_start, p.is_closed, p.locked_at, p.opening_balances_set, p.opening_balance_entry_id, je.voucher_series, je.voucher_number
        FROM fiscal_periods p LEFT JOIN journal_entries je ON je.id = p.opening_balance_entry_id
       WHERE p.id = CAST(CAST(:p AS text) AS uuid) AND p.company_id = :c
    """,
    {"p": str(fiscal_period_id), "c": ctx.company_id},
  )
  return next(iter(json_rows(found)), None)


async def read_lock_date(ctx: OperationContext) -> str | None:
  found = await attempt(ctx.session, "SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c", {"c": ctx.company_id})
  row = next(iter(json_rows(found)), None)
  return row["bookkeeping_locked_through"] if row is not None else None


async def correction_refusal(ctx: OperationContext, period: Mapping[str, Any], lock_date: str | None) -> OperationOutcome | None:
  """Why the year's IB cannot be corrected, checked before anything is written. The triggers refuse the same writes, with
  a general error."""
  if period["is_closed"]:
    return failure("OB_PERIOD_CLOSED")
  if period["locked_at"]:
    return failure("OB_PERIOD_LOCKED")
  if lock_date and period["period_start"] <= lock_date:
    return failure("OB_COMPANY_LOCK_DATE", details={"lockDate": lock_date, "entryDate": period["period_start"]})
  if not period["opening_balances_set"] or not period["opening_balance_entry_id"]:
    return failure("OB_CORRECT_NO_EXISTING")
  try:
    closed = await has_year_end(ctx.session, ctx.company_id, period["id"])
  except DBAPIError:
    # correctOpeningBalances discarded this read's error and took no count as no bokslut (docs/port/FOLLOWUPS.md).
    closed = False
  return failure("OB_CORRECT_YEAR_END_EXISTS") if closed else None


def _entry_input(period: Mapping[str, Any], description: str, lines: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  return {
    "fiscal_period_id": period["id"],
    "entry_date": period["period_start"],
    "description": description,
    "source_type": "opening_balance",
    "voucher_series": "A",
    "lines": opening_balance_entry_lines(lines),
  }


async def _post(ctx: OperationContext, period: Mapping[str, Any], entry_input: dict[str, Any]) -> dict[str, Any] | OperationOutcome:
  """Activate the accounts the chart lacks and post the IB verifikat."""
  reason = await activate_missing_accounts(ctx.session, ctx.company_id, ctx.user_id, _accounts(entry_input["lines"]))
  if reason is not None:
    ctx.log.error("opening balance account activation failed", error=reason)
    return failure("OB_ACCOUNT_ACTIVATION_FAILED", details={"reason": reason})
  return await posting_port.post_journal_entry(
    ctx.session,
    ctx.company_id,
    ctx.user_id,
    event=lambda: opening_balance_business_event(period["id"], period["period_start"], link_basis_columns("user_created")),
    input_=entry_input,
  )


def _accounts(lines: Sequence[Mapping[str, Any]]) -> list[str]:
  return list(dict.fromkeys(line["account_number"] for line in lines))


def _failed(ctx: OperationContext, code: str, message: str, err: Exception) -> OperationOutcome:
  """A bookkeeping error keeps its own envelope."""
  if is_bookkeeping_error(err):
    return failure(code, error=err)
  ctx.log.error(message, error=str(err), errorClass=type(err).__name__)
  return failure(code, details={"reason": get_error_message(err)})


async def set_opening_balances(
  ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool = False, balance_sheet_only: bool = False
) -> OperationOutcome:
  """setOpeningBalances. `input_`: fiscal_period_id, lines and the verifikat's text (`description`)."""
  try:
    period = await read_period(ctx, input_["fiscal_period_id"])
    if period is None:
      return failure("OB_PERIOD_NOT_FOUND")
    if period["is_closed"]:
      return failure("OB_PERIOD_CLOSED")
    if period["locked_at"]:
      return failure("OB_PERIOD_LOCKED")
    existing = await find_existing_opening_balance(ctx.session, ctx.company_id, period["id"])
    if existing is not None:
      return failure("OB_PERIOD_ALREADY_HAS_BALANCES", details={"existingEntryId": existing.journal_entry_id})
    lock_date = await read_lock_date(ctx)
    if lock_date and period["period_start"] <= lock_date:
      return failure("OB_SET_COMPANY_LOCK_DATE", details={"lockDate": lock_date, "entryDate": period["period_start"]})

    valid = validate_opening_balance_lines(input_["lines"], balance_sheet_only=balance_sheet_only)
    if not isinstance(valid, ValidOpeningBalance):
      return valid
    description = input_.get("description")
    entry_input = _entry_input(period, "Ingående balanser" if description is None else description, valid.lines)

    if dry_run:
      preview = {
        "fiscal_period_id": period["id"],
        "entry_date": period["period_start"],
        "total_debit": valid.total_debit,
        "total_credit": valid.total_credit,
        "accounts_to_activate": await find_missing_accounts(ctx.session, ctx.company_id, _accounts(valid.lines)),
        "journal_entry": to_entry_preview(entry_input),
      }
      return OperationOutcome(ok=True, dry_run=True, preview=preview)

    entry = await _post(ctx, period, entry_input)
    if isinstance(entry, OperationOutcome):
      return entry
    link_error = await link_opening_balance(ctx.session, ctx.company_id, period["id"], entry["id"])
    if link_error:
      # Posted, but a year without the pointer cannot be corrected through correct_opening_balances.
      ctx.log.error(
        "audit: opening balance posted but the period link failed",
        audit=True,
        auditEvent="opening_balance.link_failed",
        companyId=str(ctx.company_id),
        fiscalPeriodId=period["id"],
        entryId=str(entry["id"]),
        reason=link_error,
      )
    data = {
      "journal_entry_id": str(entry["id"]),
      "voucher_series": entry.get("voucher_series"),
      "voucher_number": entry.get("voucher_number"),
      "fiscal_period_id": period["id"],
      "entry_date": period["period_start"],
      "lines_created": len(valid.lines),
      "total_debit": valid.total_debit,
      "total_credit": valid.total_credit,
    }
    return OperationOutcome(ok=True, created=True, data=data)
  except Exception as err:
    return _failed(ctx, "OB_EXECUTE_FAILED", "opening balance execute failed", err)


async def correct_opening_balances(
  ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool = False, balance_sheet_only: bool = False
) -> OperationOutcome:
  """correctOpeningBalances. `input_`: fiscal_period_id, the corrected lines, and `cascade` to carry the change into every
  later year's IB."""
  try:
    return await _correct(ctx, input_, dry_run=dry_run, balance_sheet_only=balance_sheet_only)
  except Exception as err:
    if is_lock_date_refusal(err):
      # The lock date moved after the check.
      return failure("OB_COMPANY_LOCK_DATE", details={"reason": get_error_message(err)})
    return _failed(ctx, "OB_CORRECT_FAILED", "opening balance correct failed", err)


async def _correct(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool, balance_sheet_only: bool) -> OperationOutcome:
  session, company_id, user_id = ctx.session, ctx.company_id, ctx.user_id
  cascade = input_.get("cascade")
  period = await read_period(ctx, input_["fiscal_period_id"])
  if period is None:
    return failure("OB_PERIOD_NOT_FOUND")
  # Moving the year's pointer takes an owner or admin, so ask before anything is booked, on a dry run too.
  denied = await require_company_admin(session, user_id, company_id, _CORRECT_ADMIN_MESSAGE)
  if denied is not None:
    return denied
  lock_date = await read_lock_date(ctx)
  refusal = await correction_refusal(ctx, period, lock_date)
  if refusal is not None:
    return refusal
  valid = validate_opening_balance_lines(input_["lines"], balance_sheet_only=balance_sheet_only)
  if not isinstance(valid, ValidOpeningBalance):
    return valid
  old_entry_id: str = period["opening_balance_entry_id"]
  entry_input = _entry_input(period, corrected_description(period), valid.lines)

  if dry_run:
    deltas = compute_account_deltas(await entry_opening_balance_lines(session, company_id, old_entry_id), valid.lines)
    preview = {
      "fiscal_period_id": period["id"],
      "method": "storno",
      "reverses_journal_entry_id": old_entry_id,
      "reverses_voucher": voucher_label(period),
      "total_debit": valid.total_debit,
      "total_credit": valid.total_credit,
      "account_changes": [{"account_number": account, "delta": delta} for account, delta in deltas.items()],
      "cascade": cascade is True,
      "accounts_to_activate": await find_missing_accounts(session, company_id, _accounts(valid.lines)),
      "journal_entry": to_entry_preview(entry_input),
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  original_lines = await entry_opening_balance_lines(session, company_id, old_entry_id) if cascade else None
  entry = await _post(ctx, period, entry_input)
  if isinstance(entry, OperationOutcome):
    return entry
  new_entry_id = str(entry["id"])
  failed = await _swap(ctx, period, old_entry_id, new_entry_id)
  if failed is not None:
    return failed

  cascaded: CascadeResult | None = None
  if original_lines is not None:
    # The correction is booked: the later years never turn it into an error.
    try:
      cascaded = await cascade_opening_balance_correction(
        session,
        company_id,
        user_id,
        base_period_start=period["period_start"],
        deltas=compute_account_deltas(original_lines, valid.lines),
        lock_date=lock_date,
        log=ctx.log,
      )
    except Exception as err:
      ctx.log.error("opening balance cascade failed", error=str(err), errorClass=type(err).__name__)  # noqa: TRY400
      cascaded = CASCADE_FAILED
  data = {
    "journal_entry_id": new_entry_id,
    "voucher_series": entry.get("voucher_series"),
    "voucher_number": entry.get("voucher_number"),
    "reversed_entry_id": old_entry_id,
    "fiscal_period_id": period["id"],
    "lines_created": len(valid.lines),
    "total_debit": valid.total_debit,
    "total_credit": valid.total_credit,
    **({"cascade": cascaded} if cascaded is not None else {}),
  }
  return OperationOutcome(ok=True, created=True, data=data)


async def _swap(ctx: OperationContext, period: Mapping[str, Any], old_entry_id: str, new_entry_id: str) -> OperationOutcome | None:
  """Point the year at the new IB, then storno the old one. In this order the year has one live, linked IB whichever step
  fails; a failure is undone in reverse and answered."""

  def audit(phase: str, **fields: Any) -> None:
    """Both entry ids, so an operator can put the year right by hand."""
    ctx.log.error(
      "audit: opening balance correction failed",
      audit=True,
      auditEvent="opening_balance.correction_failed",
      companyId=str(ctx.company_id),
      userId=str(ctx.user_id),
      fiscalPeriodId=period["id"],
      newEntryId=new_entry_id,
      oldEntryId=old_entry_id,
      phase=phase,
      **fields,
    )

  async def relink(entry_id: str) -> None:
    try:
      await replace_period_opening_balance_link(ctx.session, ctx.company_id, period["id"], entry_id, ctx.user_id)
    except RpcError as err:
      raise RuntimeError(f"replace_period_opening_balance_link failed: {err.message}") from err

  async def storno(entry_id: str, *, chosen: bool) -> None:
    def event() -> dict[str, Any]:
      return opening_balance_storno_business_event(period["id"], today_iso_stockholm(), link_basis_columns("user_created" if chosen else "system_derived"))

    await posting_port.reverse_journal_entry(ctx.session, ctx.company_id, ctx.user_id, event=event, entry_id=entry_id, role="reversal")

  relinked = False
  try:
    await relink(new_entry_id)
    relinked = True
    await storno(old_entry_id, chosen=True)
  except Exception as err:
    reason = _reason(err)
    audit("sequence_failed", reason=reason, relinked=relinked)
    if relinked:
      # Before the new IB is stornoed: a storno of the IB the year names clears the year's pointer.
      try:
        await relink(old_entry_id)
      except Exception as back_err:
        audit("relink_back_failed", reason=reason, relinkBackError=_reason(back_err))
    try:
      await storno(new_entry_id, chosen=False)
      audit("compensated", reason=reason)
    except Exception as undo_err:
      audit("compensation_failed", reason=reason, compensationError=_reason(undo_err))
    details = {"reason": get_error_message(err), "newEntryId": new_entry_id, "oldEntryId": old_entry_id}
    return failure("OB_CORRECT_FAILED", details=details)
  return None


def _reason(err: Exception) -> str:
  return db_message(err)
