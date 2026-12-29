"""Carries a corrected ingående balans into the later years (port of src/lib/import/opening-balance/cascade.ts).

A migrated company has one IB verifikat per year, so correcting one year leaves every later year's IB on the old figures.
The same per-account change is applied to each: in 'storno' mode as a new verifikat and a storno of the old one, in one
transaction (engine.replace_opening_balance_entry); in 'inline' mode as adjustment lines inside the same verifikat. The
old lines are kept as they are, so a year the user never opened can be reviewed line by line. A year that is closed,
locked or has a bokslut is skipped and reported."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping import engine, posting_port
from api.bookkeeping.entry_lines import fetch_entry_lines
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import today_iso_stockholm
from api.logging import Logger
from api.money import round_ore
from api.parties.rows import json_rows
from api.sie.opening_balance.business_events import opening_balance_business_event, opening_balance_storno_business_event
from api.sie.opening_balance.lines import ValidOpeningBalance, validate_opening_balance_lines

type AccountDeltas = Mapping[str, Decimal]
type CascadeSkipReason = Literal["closed", "locked", "lock_date", "year_end", "no_opening_balance", "validation_failed", "correction_failed"]


class CascadeCorrectedPeriod(TypedDict):
  fiscal_period_id: str
  period_name: str | None
  journal_entry_id: str
  # None in inline mode: the same verifikat was corrected in place.
  reversed_entry_id: str | None


class CascadeSkippedPeriod(TypedDict):
  fiscal_period_id: str
  period_name: str | None
  reason: CascadeSkipReason


class CascadeResult(TypedDict):
  corrected: list[CascadeCorrectedPeriod]
  skipped: list[CascadeSkippedPeriod]
  # The cascade itself broke: the first correction stands, and the user must check the later years.
  failed: NotRequired[bool]


CASCADE_FAILED: CascadeResult = {"corrected": [], "skipped": [], "failed": True}


def corrected_description(voucher: Mapping[str, Any]) -> str:
  """The corrected IB's text, naming the verifikat it corrects (BFL 5 kap 5 §)."""
  label = voucher_label(voucher)
  return f"Ingående balanser (korrigerade, rättelse av {label})" if label else "Ingående balanser (korrigerade)"


def voucher_label(voucher: Mapping[str, Any]) -> str | None:
  return format_voucher(voucher) if voucher.get("voucher_series") and voucher.get("voucher_number") else None


def compute_account_deltas(old_lines: Sequence[Mapping[str, Any]], new_lines: Sequence[Mapping[str, Any]]) -> dict[str, Decimal]:
  """computeAccountDeltas: what each account's net changed by, without the accounts it did not change."""
  deltas: dict[str, Decimal] = {}
  for sign, lines in ((-1, old_lines), (1, new_lines)):
    for line in lines:
      account = line["account_number"]
      net = Decimal(str(line["debit_amount"])) - Decimal(str(line["credit_amount"]))
      deltas[account] = round_ore(deltas.get(account, Decimal(0)) + sign * net)
  return {account: delta for account, delta in deltas.items() if delta != 0}


def adjustment_lines(deltas: AccountDeltas) -> list[dict[str, Any]]:
  """buildAdjustmentLines: one labelled line per changed account. They balance, since the deltas do."""
  return [
    {
      "account_number": account,
      "debit_amount": max(Decimal(delta), Decimal(0)),
      "credit_amount": max(-Decimal(delta), Decimal(0)),
      "line_description": f"IB-rättelse {account}",
    }
    for account, delta in sorted(deltas.items())
  ]


def cascaded_lines(existing: Sequence[Mapping[str, Any]], deltas: AccountDeltas) -> list[dict[str, Any]]:
  """buildCascadedLines: the year's own lines with their texts and dimensions, then the adjustment lines."""
  kept = [
    {
      **{key: line[key] for key in ("account_number", "debit_amount", "credit_amount")},
      **{key: line[key] for key in ("line_description", "dimensions") if line[key] is not None},
    }
    for line in existing
    if line["debit_amount"] > 0 or line["credit_amount"] > 0
  ]
  return [*kept, *adjustment_lines(deltas)]


async def entry_opening_balance_lines(session: AsyncSession, company_id: UUID, entry_id: str) -> list[dict[str, Any]]:
  """fetchEntryOpeningBalanceLines."""
  rows = await fetch_entry_lines(
    session,
    line_columns="id, account_number, debit_amount, credit_amount, line_description, dimensions",
    filter_entries=lambda q: q.eq("id", entry_id).eq("company_id", company_id),
    attach_entries_as=None,
  )
  return [
    {
      "account_number": row["account_number"],
      "debit_amount": Decimal(str(row["debit_amount"] or 0)),
      "credit_amount": Decimal(str(row["credit_amount"] or 0)),
      "line_description": row["line_description"],
      "dimensions": row["dimensions"],
    }
    for row in rows
  ]


async def has_year_end(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> bool:
  """Whether a bokslut is posted in the year. Raises when the read fails: that must not read as none."""
  found = await attempt(
    session,
    """
      SELECT 1 FROM journal_entries
       WHERE company_id = :c AND fiscal_period_id = CAST(CAST(:p AS text) AS uuid) AND source_type = 'year_end' AND status = 'posted' LIMIT 1
    """,
    {"c": company_id, "p": fiscal_period_id},
  )
  if found.error is not None:
    raise found.error
  return bool(found.rows)


async def cascade_opening_balance_correction(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  *,
  base_period_start: str,
  deltas: AccountDeltas,
  lock_date: str | None,
  mode: Literal["storno", "inline"] = "storno",
  log: Logger,
) -> CascadeResult:
  """cascadeOpeningBalanceCorrection. The years are independent: one that fails is left as it was, reported, and the next
  one is tried."""
  result: CascadeResult = {"corrected": [], "skipped": []}
  if not deltas:
    return result
  later = await attempt(
    session,
    """
      SELECT p.id, p.name, p.period_start, p.is_closed, p.locked_at, p.opening_balance_entry_id, je.voucher_series, je.voucher_number
        FROM fiscal_periods p LEFT JOIN journal_entries je ON je.id = p.opening_balance_entry_id
       WHERE p.company_id = :c AND p.period_start > CAST(CAST(:start AS text) AS date) ORDER BY p.period_start
    """,
    {"c": company_id, "start": base_period_start},
  )
  if later.error is not None:
    # The first correction is booked, so this does not fail the request.
    log.error(
      "opening balance cascade: could not list subsequent periods",
      audit=True,
      auditEvent="opening_balance.cascade_list_failed",
      companyId=str(company_id),
      reason=db_message(later.error),
    )
    return result

  for period in json_rows(later):
    outcome = await _correct_year(session, company_id, user_id, period, deltas=deltas, lock_date=lock_date, mode=mode, log=log)
    year = {"fiscal_period_id": period["id"], "period_name": period["name"]}
    if isinstance(outcome, str):
      result["skipped"].append({**year, "reason": outcome})  # type: ignore[typeddict-item]
    else:
      result["corrected"].append({**year, **outcome})  # type: ignore[typeddict-item]
  return result


async def _correct_year(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  period: Mapping[str, Any],
  *,
  deltas: AccountDeltas,
  lock_date: str | None,
  mode: Literal["storno", "inline"],
  log: Logger,
) -> CascadeSkipReason | dict[str, Any]:
  """The year's {journal_entry_id, reversed_entry_id}, or why it was skipped."""
  old_entry_id: str | None = period["opening_balance_entry_id"]
  if not old_entry_id:
    # The reports compute this year's IB from the years before it, which have the correction.
    return "no_opening_balance"
  if period["is_closed"]:
    return "closed"
  if period["locked_at"]:
    return "locked"
  if lock_date and period["period_start"] <= lock_date:
    return "lock_date"

  phase = "year_end_check_failed"
  try:
    if await has_year_end(session, company_id, period["id"]):
      return "year_end"

    if mode == "inline":
      phase = "inline_rattelse_failed"
      added = [{**line, "dimensions": {}} for line in adjustment_lines(deltas)]
      await engine.correct_entry_lines_inline(session, company_id, old_entry_id, [], added, user_id)
      return {"journal_entry_id": old_entry_id, "reversed_entry_id": None}

    phase = "line_fetch_failed"
    lines = cascaded_lines(await entry_opening_balance_lines(session, company_id, old_entry_id), deltas)
    if not isinstance(validate_opening_balance_lines(lines), ValidOpeningBalance):
      return "validation_failed"

    phase = "replacement_failed"
    return await _replace(session, company_id, user_id, period, old_entry_id, lines)
  except Exception as err:
    reason = db_message(err) if isinstance(err, DBAPIError) else err.message if isinstance(err, RpcError) else str(err)
    log.error(  # noqa: TRY400
      "audit: opening balance cascade correction failed",
      audit=True,
      auditEvent="opening_balance.cascade_period_failed",
      companyId=str(company_id),
      userId=str(user_id),
      fiscalPeriodId=period["id"],
      oldEntryId=old_entry_id,
      phase=phase,
      reason=reason,
    )
    return "correction_failed"


async def _replace(
  session: AsyncSession, company_id: UUID, user_id: UUID, period: Mapping[str, Any], old_entry_id: str, lines: list[dict[str, Any]]
) -> dict[str, Any]:
  def events() -> list[dict[str, Any]]:
    """By position: the corrected IB's, the storno's."""
    basis = link_basis_columns("user_created")
    return [
      opening_balance_business_event(period["id"], period["period_start"], basis),
      opening_balance_storno_business_event(period["id"], today_iso_stockholm(), basis),
    ]

  recorded = await posting_port.record_events_for_sql(session, company_id, events=events)
  replacement_input = {
    "fiscal_period_id": period["id"],
    "entry_date": period["period_start"],
    "description": corrected_description(period),
    "source_type": "opening_balance",
    "voucher_series": "A",
    "lines": lines,
  }
  args: list[Any] = [old_entry_id, replacement_input, *([{"businessEvents": recorded}] if recorded else [])]
  replaced = await posting_port.commit_sql_posting(session, company_id, user_id, fn="commit_opening_balance_replacement", args=args)
  return {"journal_entry_id": replaced["newEntryId"], "reversed_entry_id": old_entry_id}
