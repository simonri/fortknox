"""Remeasuring the semesterlöneskuld (src/lib/salary/vacation-liability-remeasure.ts, salary.api.13). The plan is a stub
for the salary run's journal preview (salary.delta.03): salary.api.13 replaces its body and keeps the signature. The
stored underlag of a run's remeasurement (vacation_liability_remeasurements) is ported by salary.delta.10 for the
booking."""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.dimensions.resolver import coerce_dimensions_bag, dimensions_bag_key
from api.parties.collation import SvKey, en_key
from api.salary.rows import db_message, update_returning, upsert_returning

if TYPE_CHECKING:
  from api.salary.vacation_liability_valuation import VacationLiabilityValuation


class VacationLiabilityRemeasureError(Exception):
  """The TS's plain `new Error(...)`: a run's remeasurement could not be stored, so its vouchers must not post."""


async def dimension_bag_order(session: AsyncSession, valuation: "VacationLiabilityValuation") -> SvKey:
  """build_remeasure_plan's bag_order: the employees' dimension bags ranked as the TS's localeCompare sorts them."""
  return await en_key((dimensions_bag_key(coerce_dimensions_bag(row["default_dimensions"])) for row in valuation["rows"]), session)


async def plan_vacation_liability_remeasure(session: AsyncSession, company_id: Any, as_of: str, *, in_flight_run_id: str | None = None) -> dict[str, Any]:
  """planVacationLiabilityRemeasure: `{"ok": True, "data": plan}` (the plan's `lines` are the vacation voucher's), or
  `{"ok": False, "code"}`: VALIDATION_ERROR when no fiscal period covers the date."""
  raise PortStub("src/lib/salary/vacation-liability-remeasure.ts:planVacationLiabilityRemeasure")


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
