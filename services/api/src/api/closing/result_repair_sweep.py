"""The sweep of scripts/repair-result-appropriation.ts: the historical catch-up of the year-open result transfer
(2099 -> 2098).

Normal year-end closing already posts this transfer immediately after it creates the next period's opening balance.
This sweep is only for periods created before that behavior existed.

Historical data cannot be repaired from the frozen opening balance alone. A user or SIE import may already have
disposed of 2099, and replaying the opening amount would then move equity twice. The sweep therefore requires:

- an open and unlocked aktiebolag period,
- an explicit, posted opening_balance entry,
- active 2099 and 2098 accounts,
- no existing posted result_appropriation entry,
- current posted 2099 equal to the explicit opening 2099, and
- no other entry touching 2099 in the period.

Everything else is skipped or printed for manual review. Periods without an explicit opening-balance entry are never
reconstructed from cumulative history. The assessment and the posting are api.bookkeeping.result_appropriation_repair's:
commit mode re-assesses the period immediately before posting, through the bookkeeping engine.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.result_appropriation_repair import (
  HistoricalResultRepairAssessment,
  HistoricalResultRepairPlan,
  HistoricalResultRepairReason,
  assess_historical_result_repair,
  post_historical_result_repair,
)
from api.bookkeeping.rows import pg_error_message
from api.common.js_json import js_number

REASON_LABELS: dict[HistoricalResultRepairReason, str] = {
  "ready": "safe to repair",
  "non_aktiebolag": "not an aktiebolag",
  "period_closed": "period is closed",
  "period_locked": "period is locked",
  "already_corrected": "posted result appropriation already exists",
  "missing_explicit_opening_balance": "no explicit opening-balance entry",
  "invalid_opening_balance_entry": "opening-balance pointer is not a posted opening_balance entry",
  "missing_required_accounts": "active 2099 and 2098 accounts are required",
  "no_result_to_move": "opening and current 2099 are zero",
  "already_disposed": "current 2099 is zero, so the result has already been disposed",
  "current_balance_differs": "current 2099 differs from the explicit opening amount",
  "intervening_2099_activity": "another entry touched 2099 in the period",
}

RULE = "---------------------------------------------------------"

type Print = Callable[[str], None]
type Checkpoint = Callable[[], Awaitable[None]]


@dataclass
class RepairTotals:
  companies_scanned: int = 0
  periods_scanned: int = 0
  safe: int = 0
  manual_review: int = 0
  skipped: int = 0
  posted: int = 0
  revalidation_blocked: int = 0
  failed: int = 0


def _amount(value: Decimal) -> str:
  """The digits JS prints for the amount: no trailing zeros."""
  return js_number(float(value))


def _message(e: Exception) -> str:
  return pg_error_message(e) if isinstance(e, DBAPIError) else str(e)


def describe_assessment(assessment: HistoricalResultRepairAssessment) -> str:
  amounts = (
    f"opening 2099={_amount(assessment.opening_net)}, current 2099={_amount(assessment.current_net)}, "
    + f"other 2099 entries={assessment.non_opening_activity_entries}"
  )
  return f"{REASON_LABELS[assessment.reason]} ({amounts})"


def _describe_plan(plan: HistoricalResultRepairPlan) -> str:
  def side(line: dict[str, Any]) -> str:
    debit = line["debit_amount"]
    return f"{line['account_number']} " + (f"D {_amount(debit)}" if debit else f"K {_amount(line['credit_amount'])}")

  return f"{plan.direction} {_amount(plan.amount)} kr, " + " / ".join(side(line) for line in plan.lines)


async def _list_company_ids(session: AsyncSession, company_id: str | None) -> list[str]:
  if company_id:
    return [company_id]
  return list((await session.execute(text("SELECT id::text FROM companies ORDER BY created_at, id"))).scalars())


async def _list_open_periods(session: AsyncSession, company_id: str, period_id: str | None) -> list[tuple[str, str]]:
  sql = """SELECT id::text, name FROM fiscal_periods
            WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND is_closed = false AND locked_at IS NULL"""
  params = {"c": company_id}
  if period_id:
    sql += " AND id = CAST(CAST(:p AS text) AS uuid)"
    params["p"] = period_id
  async with session.begin_nested():
    rows = (await session.execute(text(sql + " ORDER BY period_start"), params)).all()
  return [(period, name) for period, name in rows]


async def _commit_repair(
  session: AsyncSession, company_id: str, user_id: str, period_id: str, checkpoint: Checkpoint
) -> tuple[HistoricalResultRepairAssessment, dict[str, Any] | None]:
  async with session.begin_nested():
    result = await post_historical_result_repair(session, company_id, user_id, period_id)
  # Counted as posted only once it is durable: the balance trigger is deferred to the commit.
  await checkpoint()
  return result


async def sweep_historical_result_repairs(
  session: AsyncSession,
  *,
  commit: bool,
  company_id: str | None,
  period_id: str | None,
  user_id: str | None,
  checkpoint: Checkpoint,
  log: Print,
  err: Print,
) -> RepairTotals:
  """main(): assess every open period in scope and, with `commit`, post the safe ones. A failing company or period is
  printed and counted, and the sweep goes on."""
  totals = RepairTotals()
  company_ids = await _list_company_ids(session, company_id)
  log(f"Scanning {len(company_ids)} company(ies)...\n")

  for company in company_ids:
    totals.companies_scanned += 1
    try:
      periods = await _list_open_periods(session, company, period_id)
    except Exception as e:
      err(f"  {company}: FAILED to list periods: {_message(e)}")
      totals.failed += 1
      continue

    for period, name in periods:
      totals.periods_scanned += 1
      try:
        async with session.begin_nested():
          assessment = await assess_historical_result_repair(session, company, period)
      except Exception as e:
        err(f"  {company} / {name}: FAILED to assess: {_message(e)}")
        totals.failed += 1
        continue

      if assessment.plan is None:
        if assessment.status == "skipped":
          totals.skipped += 1
          continue
        totals.manual_review += 1
        err(f"  REVIEW {company} / {name} ({period}): {describe_assessment(assessment)}")
        continue

      totals.safe += 1
      log(f"  SAFE {company} / {name} ({period}): {_describe_plan(assessment.plan)}")
      if not commit:
        continue

      assert user_id is not None, "the scope check requires --user-id with --commit"
      try:
        rechecked, entry = await _commit_repair(session, company, user_id, period, checkpoint)
      except Exception as e:
        err(f"  {company} / {name}: FAILED to post: {_message(e)}")
        totals.failed += 1
        continue
      if entry is None:
        totals.revalidation_blocked += 1
        err(f"    NOT POSTED after revalidation: {describe_assessment(rechecked)}")
        continue
      totals.posted += 1
      log(f"    posted {entry['voucher_series']}{entry['voucher_number']} ({entry['id']})")

  return totals


def print_header(log: Print, *, target: str, commit: bool, company_id: str | None, period_id: str | None, user_id: str | None) -> None:
  log(RULE)
  log("Historical Result Appropriation Repair (2099 -> 2098)")
  log(RULE)
  log(f"Database     : {target}")
  log(f"Company scope: {company_id or 'ALL companies'}")
  log(f"Period scope : {period_id or 'all open periods'}")
  log(f"Attribution  : {user_id or 'not needed for dry-run'}")
  log(f"Mode         : {'COMMIT (writes one reviewed period)' if commit else 'DRY RUN (no writes)'}")
  log(f"{RULE}\n")


def print_summary(log: Print, totals: RepairTotals, *, commit: bool) -> None:
  log(f"\n{RULE}")
  log("Summary")
  log(RULE)
  log(f"Companies scanned   : {totals.companies_scanned}")
  log(f"Periods scanned     : {totals.periods_scanned}")
  log(f"Safe candidates     : {totals.safe}")
  log(f"Manual review       : {totals.manual_review}")
  log(f"Skipped             : {totals.skipped}")
  log(f"Posted              : {totals.posted}")
  log(f"Blocked on recheck  : {totals.revalidation_blocked}")
  log(f"Failed              : {totals.failed}")
  log(f"Mode                : {'COMMIT' if commit else 'DRY RUN'}")
  if not commit:
    log("\nCommit mode requires one reviewed --company-id, --period-id, and --user-id.")
