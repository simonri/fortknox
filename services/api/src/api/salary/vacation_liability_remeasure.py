"""Remeasurement of the semesterlöneskuld (port of src/lib/salary/vacation-liability-remeasure.ts; the stored underlag by
salary.delta.10, the plan and the standalone event by salary.api.11): book the difference between the computed liability
(vacation_liability_valuation) and what 2920/2940 hold, so the balance sheet carries the day-valued liability on the date
instead of an accrual that is trued up once a year.

Three producers, one posting model:
  - a salary run of a company on salary_vacation_liability_method 'remeasure' (snapshotted into the run's
    calculation_params when it is calculated): its vacation verifikat is the remeasurement as of the run's payment date,
    after the run (create_salary_run_entries);
  - "stäm av per datum" (kind standalone): the same voucher on a date without a run, typically a month end;
  - the switch to 'remeasure' (kind method_switch): the first, catch-up remeasurement, previewed before the method changes.

As-of date of a run's remeasurement: the payment date, the date every verifikat of the run carries. The lines are
build_remeasure_plan's. What 2920 holds beyond the employees' booked shares is spread over them pro rata, so the voucher
always brings 2920 to the computed total; a side whose every amount stays within 1 krona is not booked.

The frozen calculation is stored per remeasurement (vacation_liability_remeasurements): it is the verifikat's underlag and
the Semesterskuld report's next anchor.

Retry: a run's booking that stops after its vacation verifikat posted is resumed by create_salary_run_entries, which adopts
a posted voucher only when it is exactly the one it would post now. The remeasurement therefore reads 2920/2940 WITHOUT the
run's own posted vouchers, and the specification leaves out the run's own remeasurement row (its run is not booked yet), so
a retry on unchanged books computes the same lines.
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port
from api.bookkeeping.link_stamp import LinkBasisColumns
from api.bookkeeping.posting_categories import category_for_template_group
from api.bookkeeping.posting_types import BusinessEventDraft
from api.dimensions.resolver import coerce_dimensions_bag, dimensions_bag_key
from api.money import round_ore_double, to_double
from api.parties.collation import SvKey, en_key
from api.reports import vacation_liability
from api.salary.account_mapping import SALARY_ACCOUNTS
from api.salary.rows import attempt, db_message, update_returning, upsert_returning
from api.salary.semesterberedning import booked_vacation_balances
from api.salary.vacation_liability_plan import build_remeasure_plan
from api.salary.vacation_liability_valuation import VacationLiabilityValuation, compute_vacation_liability


class VacationLiabilityRemeasureError(Exception):
  """The TS's plain `new Error(...)`: a run's remeasurement could not be stored, so its vouchers must not post."""


async def dimension_bag_order(session: AsyncSession, valuation: VacationLiabilityValuation) -> SvKey:
  """build_remeasure_plan's bag_order: the employees' dimension bags ranked as the TS's localeCompare sorts them."""
  return await en_key((dimensions_bag_key(coerce_dimensions_bag(row["default_dimensions"])) for row in valuation["rows"]), session)


async def _booked_balances_without_run(session: AsyncSession, company_id: Any, as_of: str, exclude_run_id: str | None) -> dict[str, Any]:
  """2920/2940 as booked on `as_of`, without the posted vouchers of `exclude_run_id` (a run whose booking is being
  resumed: its own vacation verifikat must not count as the starting point it is computed from)."""
  booked = await booked_vacation_balances(session, company_id, as_of)
  if not booked["ok"] or not exclude_run_id:
    return booked
  own = await attempt(
    session,
    "SELECT l.account_number, COALESCE(SUM(COALESCE(l.credit_amount, 0) - COALESCE(l.debit_amount, 0)), 0) AS credit "
    + "FROM journal_entries je JOIN journal_entry_lines l ON l.journal_entry_id = je.id "
    + "WHERE je.company_id = :c AND je.source_type = 'salary_payment' AND je.source_id = CAST(CAST(:run AS text) AS uuid) AND je.status = 'posted' "
    + "AND je.entry_date <= CAST(CAST(:d AS text) AS date) GROUP BY l.account_number",
    {"c": company_id, "run": str(exclude_run_id), "d": as_of},
  )
  if own.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(own.error)}}
  credit = {row["account_number"]: to_double(row["credit"]) for row in own.rows}
  return {
    "ok": True,
    "data": {
      "booked2920": round_ore_double(booked["data"]["booked2920"] - credit.get(SALARY_ACCOUNTS["VACATION_ACCRUAL_LIABILITY"], 0)),
      "booked2940": round_ore_double(booked["data"]["booked2940"] - credit.get(SALARY_ACCOUNTS["VACATION_AVGIFTER_LIABILITY"], 0)),
    },
  }


async def plan_vacation_liability_remeasure(session: AsyncSession, company_id: Any, as_of: str, *, in_flight_run_id: str | None = None) -> dict[str, Any]:
  """The remeasurement as of `as_of`: `{"ok": True, "data": RemeasurePlan}`, or `{"ok": False, "code", "details"}`:
  VALIDATION_ERROR when no fiscal period covers the date. `in_flight_run_id` is the run being booked (its days and
  rörliga lönedelar count as booked; its own posted vouchers do not). Raises only on an unexpected read failure."""
  booked = await _booked_balances_without_run(session, company_id, as_of, in_flight_run_id)
  if not booked["ok"]:
    return booked
  spec = await vacation_liability.generate_booked_vacation_spec(session, company_id, as_of)
  valuation = await compute_vacation_liability(session, company_id, as_of, in_flight_run_id=in_flight_run_id)
  plan = build_remeasure_plan(
    valuation,
    spec["rows"],
    booked_2920=booked["data"]["booked2920"],
    booked_2940=booked["data"]["booked2940"],
    bag_order=await dimension_bag_order(session, valuation),
  )
  return {"ok": True, "data": plan}


def frozen_remeasure_report(plan: Mapping[str, Any]) -> dict[str, Any]:
  """What the vacation_liability_remeasurements row freezes: the plan without its lines."""
  return {key: value for key, value in plan.items() if key != "lines"}


async def upsert_run_remeasurement(session: AsyncSession, *, company_id: Any, salary_run_id: Any, plan: Mapping[str, Any]) -> None:
  """Store a run's remeasurement before its vouchers post, so the underlag exists whenever the verifikat does. One row
  per run: a resumed booking rewrites its own row. The report anchors on it only once the run is booked."""
  stored = await upsert_returning(
    session,
    "vacation_liability_remeasurements",
    {
      "company_id": str(company_id),
      "as_of_date": plan["as_of_date"],
      "kind": "salary_run",
      "salary_run_id": str(salary_run_id),
      "journal_entry_id": None,
      "report": frozen_remeasure_report(plan),
    },
    on_conflict="salary_run_id",
    returning="id",
  )
  if stored.error is not None:
    raise VacationLiabilityRemeasureError(f"Kunde inte spara beräkningen av semesterlöneskulden: {db_message(stored.error)}")


async def link_run_remeasurement(session: AsyncSession, *, company_id: Any, salary_run_id: Any, journal_entry_id: Any) -> str | None:
  """Link a run's remeasurement to its posted verifikat. Never raises on a refused write (the message is answered): the
  row stands as underlag either way."""
  linked = await update_returning(
    session,
    "vacation_liability_remeasurements",
    {"journal_entry_id": str(journal_entry_id)},
    {"company_id": company_id, "salary_run_id": salary_run_id},
    returning="id",
  )
  return db_message(linked.error) if linked.error is not None else None


def vacation_liability_remeasure_event(plan: Mapping[str, Any], remeasurement_id: str, link_basis: LinkBasisColumns) -> BusinessEventDraft:
  """The business event of a standalone remeasurement or the switch's catch-up (kind payroll.vacation_liability_adjusted),
  for the posting port. Pure. Dated the as-of date, filed under expense.personnel. No amount: the 2920 and 2940 differences
  can move in opposite directions; the lines carry both. Nothing per employee goes into the evidence. A run's
  remeasurement is part of the run's own event (payroll.salary_paid) instead."""
  rows = plan["rows"]
  evidence = link_basis["link_evidence"]
  return {
    "kind": "payroll.vacation_liability_adjusted",
    "category": category_for_template_group("personnel"),
    "occurredOn": plan["as_of_date"],
    "party": {"type": "employee", "id": rows[0]["employee_id"]} if len(rows) == 1 else None,
    "evidence": {"link_basis": link_basis["link_basis"], "link_evidence": evidence},
    "pendingOperationId": (evidence or {}).get("pending_operation_id"),
    "mappingVersion": posting_port.mapping_version("vacationLiabilityRemeasure"),
    "jurisdiction": "SE",
    "idempotencyKey": f"payroll.vacation_liability_adjusted:remeasurement:{remeasurement_id}",
  }
