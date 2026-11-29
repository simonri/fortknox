"""Year-to-date (Ackumulerat) totals per employee for the payslip (port of src/lib/salary/ytd.ts, ported early by
salary.api.01).

The prior months come from runs of the same year in an authorized status (YTD_COUNTED_STATUSES) before the period,
plus a cutover opening balance (employee_opening_balances) when the period is in the cutover year on or after the
cutover month. A cutover row without a historical net taints the year's net (None: never inferred from gross minus
tax). Amounts are summed in the doubles the TS held (rows come back as PostgREST JSON numbers) and rounded with
roundOre where the TS rounded; the refresh writes the from_double Decimals.
"""

from collections.abc import Sequence
from typing import Any, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.money import from_double, round_ore_double, to_double
from api.salary.payment.effective_net import effective_net_payout_double
from api.salary.rows import attempt, db_message, json_rows, update_returning

YTD_COUNTED_STATUSES = ("approved", "paid", "booked")


class YtdTotals(TypedDict):
  gross: float
  tax: float
  net: float | None


class DbReadError(Exception):
  """A paginated read failed (fetchAllRows threw the PostgrestError)."""


async def load_opening_balances(session: AsyncSession, company_id: Any, employee_ids: Sequence[str]) -> list[dict[str, Any]]:
  """The cutover opening balances of the given employees, in PK order."""
  if not employee_ids:
    return []
  result = await attempt(
    session,
    "SELECT employee_id, cutover_date, ytd_gross, ytd_tax, ytd_net, karens_periods_adjustment FROM employee_opening_balances "
    + "WHERE company_id = :c AND employee_id::text = ANY(CAST(:ids AS text[])) ORDER BY id",
    {"c": company_id, "ids": [str(i) for i in employee_ids]},
  )
  if result.error is not None:
    raise DbReadError(db_message(result.error))
  return json_rows(result)


def _cutover(row: dict[str, Any]) -> tuple[int, int]:
  date = str(row["cutover_date"])
  return int(date[0:4]), int(date[5:7])


def _num(value: Any) -> float:
  return 0.0 if value is None else to_double(value)


async def compute_prior_ytd(
  session: AsyncSession,
  *,
  company_id: Any,
  period_year: int,
  period_month: int,
  employee_ids: Sequence[str],
  opening_rows: list[dict[str, Any]] | None = None,
) -> dict[str, YtdTotals]:
  """employee_id -> the YTD before this period (the prior runs of the year, plus the opening balance)."""
  ytd: dict[str, YtdTotals] = {}
  if not employee_ids:
    return ytd
  opening = opening_rows if opening_rows is not None else await load_opening_balances(session, company_id, employee_ids)
  opening_by_employee = {row["employee_id"]: row for row in opening}

  prior = await attempt(
    session,
    "SELECT sre.employee_id, sre.gross_salary, sre.tax_withheld, sre.tax_withheld_override, sre.net_salary, "
    + "r.period_year, r.period_month FROM salary_run_employees sre JOIN salary_runs r ON r.id = sre.salary_run_id "
    + "WHERE sre.company_id = :c AND sre.employee_id::text = ANY(CAST(:ids AS text[])) AND r.period_year = :y "
    + "AND r.status = ANY(CAST(:statuses AS text[])) AND r.period_month < :m ORDER BY sre.id",
    {"c": company_id, "ids": [str(i) for i in employee_ids], "y": period_year, "m": period_month, "statuses": list(YTD_COUNTED_STATUSES)},
  )
  if prior.error is not None:
    raise DbReadError(db_message(prior.error))

  for row in json_rows(prior):
    # The opening balance is authoritative for pre-cutover YTD: a run backdated before the cutover month covers a
    # month the opening already carries.
    employee_opening = opening_by_employee.get(row["employee_id"])
    if employee_opening is not None:
      cutover_year, cutover_month = _cutover(employee_opening)
      if row["period_year"] == cutover_year and row["period_month"] < cutover_month:
        continue
    current = ytd.get(row["employee_id"]) or {"gross": 0.0, "tax": 0.0, "net": 0.0}
    current["gross"] += to_double(row["gross_salary"])
    override = row.get("tax_withheld_override")
    current["tax"] += to_double(row["tax_withheld"] if override is None else override)
    if current["net"] is not None:
      current["net"] += effective_net_payout_double(row)
    ytd[row["employee_id"]] = current

  for row in opening:
    cutover_year, cutover_month = _cutover(row)
    if not (period_year == cutover_year and period_month >= cutover_month):
      continue
    current = ytd.get(row["employee_id"]) or {"gross": 0.0, "tax": 0.0, "net": 0.0}
    current["gross"] = round_ore_double(current["gross"] + _num(row.get("ytd_gross") or 0))
    current["tax"] = round_ore_double(current["tax"] + _num(row.get("ytd_tax") or 0))
    current["net"] = None if row.get("ytd_net") is None or current["net"] is None else round_ore_double(current["net"] + _num(row.get("ytd_net") or 0))
    ytd[row["employee_id"]] = current
  return ytd


async def refresh_run_ytd(session: AsyncSession, *, company_id: Any, salary_run_id: str) -> dict[str, Any]:
  """Bring a run's ytd_gross / ytd_tax / ytd_net up to date with the authorized months before it:
  `{"ok": True, "updated"}` or `{"ok": False, "message"}`."""
  run = await attempt(
    session,
    "SELECT id, period_year, period_month FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": salary_run_id, "c": company_id},
  )
  if run.error is not None:
    return {"ok": False, "message": db_message(run.error)}
  if not run.rows:
    return {"ok": False, "message": "salary run not found"}
  run_row = run.rows[0]

  try:
    roster = await attempt(
      session,
      "SELECT id, employee_id, gross_salary, tax_withheld, tax_withheld_override, net_salary, ytd_gross, ytd_tax, ytd_net "
      + "FROM salary_run_employees WHERE salary_run_id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c ORDER BY id",
      {"id": salary_run_id, "c": company_id},
    )
    if roster.error is not None:
      raise DbReadError(db_message(roster.error))
    rows = json_rows(roster)
    if not rows:
      return {"ok": True, "updated": 0}
    prior = await compute_prior_ytd(
      session,
      company_id=company_id,
      period_year=int(run_row["period_year"]),
      period_month=int(run_row["period_month"]),
      employee_ids=[row["employee_id"] for row in rows],
    )
  except DbReadError as err:
    return {"ok": False, "message": str(err)}

  updated = 0
  for row in rows:
    carried = prior.get(row["employee_id"]) or {"gross": 0.0, "tax": 0.0, "net": 0.0}
    override = row.get("tax_withheld_override")
    next_gross = round_ore_double(carried["gross"] + to_double(row["gross_salary"]))
    next_tax = round_ore_double(carried["tax"] + to_double(row["tax_withheld"] if override is None else override))
    next_net = None if carried["net"] is None else round_ore_double(carried["net"] + effective_net_payout_double(row))
    stored_net = row.get("ytd_net")
    if (
      next_gross == round_ore_double(_num(row["ytd_gross"]))
      and next_tax == round_ore_double(_num(row["ytd_tax"]))
      and next_net == (None if stored_net is None else round_ore_double(to_double(stored_net)))
    ):
      continue
    result = await update_returning(
      session,
      "salary_run_employees",
      {"ytd_gross": from_double(next_gross), "ytd_tax": from_double(next_tax), "ytd_net": None if next_net is None else from_double(next_net)},
      {"id": row["id"], "company_id": company_id},
      returning="id",
    )
    if result.error is not None:
      return {"ok": False, "message": db_message(result.error)}
    updated += 1
  return {"ok": True, "updated": updated}
