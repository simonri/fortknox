"""Körjournal service: port of src/lib/mileage/mileage-service.ts (ported early by purchasing.api.01 for the /mileage
routes).

The trip log per Skatteverket's documentation requirements, and milersättning booking. Rates come from the DB-driven
payroll config (salary_payroll_config), never hardcoded. V1 always reimburses at exactly the tax-free schablon, so no
taxable excess arises; the 7332 path exists in the salary module for companies that pay above schablon through
payroll.

The amounts are computed in the TS's float arithmetic (roundOre on doubles: round_ore_double) so a verifikat books
the same öre Accounted booked; rows are answered as PostgREST's JSON carried them (numbers as JSON numbers).
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port
from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.period_service import resolve_period_status_for_date
from api.bookkeeping.posting_categories import category_for_template_group
from api.bookkeeping.rows import pg_row
from api.companies.entity_type import EntityType, resolve_company_entity_type
from api.expenses.mileage_counter_accounts import MileageCounterAccount, is_owner_deposit, resolve_mileage_counter_account
from api.money import js_math_round, round_ore_double, to_double
from api.salary import invalidate_calculation
from api.salary import service as salary
from api.salary.line_item_roles import payslip_line_flags

KM_PER_MIL = 10

type MileageVehicleType = Literal["own_car", "company_car_fossil", "company_car_electric"]

VEHICLE_TYPE_LABELS: dict[str, str] = {
  "own_car": "egen bil",
  "company_car_fossil": "förmånsbil (bensin/diesel)",
  "company_car_electric": "förmånsbil (el)",
}

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))


def mileage_taxfree_account() -> str:
  """BAS 7331: skattefria bilersättningar (the TS's module-level MILEAGE_TAXFREE_ACCOUNT, read when used)."""
  return salary.base_line_item_account("mileage_taxfree")


def rate_per_mil(config: dict[str, Any], vehicle_type: str) -> float:
  if vehicle_type == "own_car":
    return to_double(config["milersattningEgenBil"])
  if vehicle_type == "company_car_fossil":
    return to_double(config["milersattningFormansbilFossil"])
  return to_double(config["milersattningFormansbilEl"])


def _num(value: Any) -> float:
  """`Number(value)`."""
  return to_double(value) if value is not None else 0.0


def _js_number(value: float) -> float | int:
  """A double as JSON writes it: an integral value without a fraction (297 rather than 297.0)."""
  return int(value) if value == int(value) and abs(value) < 2**53 else value


def summarize_trips(trips: list[dict[str, Any]], config: dict[str, Any]) -> list[dict[str, Any]]:
  """Per-vehicle-type totals at the schablon rate. Amounts are rounded once per vehicle-type group, so the group
  amounts sum exactly to the verifikat total. Sorted by vehicle_type (localeCompare on ASCII keys)."""
  groups: dict[str, dict[str, Any]] = {}
  for trip in trips:
    group = groups.setdefault(trip["vehicle_type"], {"km": 0.0, "count": 0})
    group["km"] = round_ore_double(group["km"] + _num(trip["distance_km"]))
    group["count"] += 1

  summaries = []
  for vehicle_type, group in groups.items():
    mil = round_ore_double(group["km"] / KM_PER_MIL)
    rate = rate_per_mil(config, vehicle_type)
    summaries.append(
      {
        "vehicle_type": vehicle_type,
        "trip_count": group["count"],
        "total_km": _js_number(group["km"]),
        "total_mil": _js_number(mil),
        "rate_per_mil": _js_number(rate),
        "amount": _js_number(round_ore_double(mil * rate)),
      }
    )
  return sorted(summaries, key=lambda s: s["vehicle_type"])


def _js_str(value: float | int) -> str:
  """`${n}` of a JS number."""
  if isinstance(value, int) or value == int(value):
    return str(int(value))
  return repr(value)


async def list_trips(
  session: AsyncSession,
  company_id: Any,
  *,
  from_: str | None = None,
  to: str | None = None,
  status: str | None = None,
  employee_id: str | None = None,
) -> list[dict[str, Any]]:
  """The company's trips, newest first (trip_date, then created_at). The TS paged past PostgREST's cap; one statement
  reads them all here."""
  where = ["company_id = :c"]
  params: dict[str, Any] = {"c": company_id}
  if from_:
    where.append("trip_date >= CAST(CAST(:from_ AS text) AS date)")
    params["from_"] = from_
  if to:
    where.append("trip_date <= CAST(CAST(:to AS text) AS date)")
    params["to"] = to
  if status:
    where.append("status = :status")
    params["status"] = status
  if employee_id:
    where.append("employee_id = CAST(:employee_id AS uuid)")
    params["employee_id"] = employee_id
  rows = await session.execute(text(f"SELECT * FROM mileage_trips WHERE {' AND '.join(where)} ORDER BY trip_date DESC, created_at DESC"), params)
  return [pg_row(r) for r in rows.mappings()]


class MileageInputError(Exception):
  """createTrip's `throw new Error(<Swedish message>)`."""


def _trim_or_none(value: Any) -> str | None:
  return (value.strip() or None) if isinstance(value, str) else None


async def create_trip(session: AsyncSession, company_id: Any, user_id: Any, input_: dict[str, Any]) -> dict[str, Any]:
  """Insert a draft trip. A förmånsbil trip must name the vehicle (the schablon depends on which car was driven), and
  a given employee must belong to the company (the FK on employee_id is not company-scoped)."""
  if (input_.get("vehicle_type") or "own_car") != "own_car" and not _trim_or_none(input_.get("vehicle_registration")):
    raise MileageInputError("Ange registreringsnummer för förmånsbilen")
  if input_.get("employee_id"):
    employee = (
      await session.execute(
        text("SELECT id FROM employees WHERE company_id = :c AND id = CAST(:e AS uuid)"), {"c": company_id, "e": str(input_["employee_id"])}
      )
    ).first()
    if employee is None:
      raise MileageInputError("Den anställda hittades inte i företaget")
  values = {
    "company_id": company_id,
    "user_id": user_id,
    "employee_id": str(input_["employee_id"]) if input_.get("employee_id") else None,
    "trip_date": str(input_["trip_date"]),
    "vehicle_type": input_.get("vehicle_type") or "own_car",
    "vehicle_registration": _trim_or_none(input_.get("vehicle_registration")),
    "odometer_start": input_.get("odometer_start"),
    "odometer_end": input_.get("odometer_end"),
    # The column is numeric(10,1): round to what will actually be stored (Math.round(x * 10) / 10).
    "distance_km": js_math_round(to_double(input_["distance_km"]) * 10) / 10,
    "from_location": input_["from_location"].strip(),
    "to_location": input_["to_location"].strip(),
    "purpose": input_["purpose"].strip(),
    "visited": _trim_or_none(input_.get("visited")),
    "is_round_trip": bool(input_.get("is_round_trip") or False),
    "notes": _trim_or_none(input_.get("notes")),
    "created_via": input_.get("created_via") or "manual",
  }
  row = (
    (
      await session.execute(
        text(f"""
          INSERT INTO mileage_trips ({", ".join(values)})
          VALUES (:company_id, :user_id, CAST(:employee_id AS uuid), CAST(CAST(:trip_date AS text) AS date), :vehicle_type,
                  :vehicle_registration, :odometer_start, :odometer_end, :distance_km, :from_location, :to_location, :purpose, :visited,
                  :is_round_trip, :notes, :created_via)
          RETURNING *
        """),
        values,
      )
    )
    .mappings()
    .one()
  )
  return pg_row(row)


@dataclass(slots=True)
class BookMileageResult:
  ok: bool
  code: str | None = None
  journal_entry_id: str | None = None
  voucher_number: int | None = None
  voucher_series: str | None = None
  trip_count: int = 0
  total_amount: float | int = 0
  summaries: list[dict[str, Any]] = field(default_factory=list)
  allowed: list[MileageCounterAccount] = field(default_factory=list)
  """COUNTER_ACCOUNT_NOT_ALLOWED: what the company may credit for these trips, the default first."""


def mileage_business_event(*, entry_date: str, employee_id: str | None, total_amount: float | int, link_basis: LinkBasisColumns) -> dict[str, Any]:
  """The business event of a milersättning booking (kind expense.mileage_allowance), for the posting port. Filed under
  the booking template family of 7331 milersättning (personnel); the employee is a party by type and id, the owner's own
  trips name nobody. Schablon amounts: always the ledger currency."""
  evidence = {"link_basis": link_basis["link_basis"], "link_evidence": link_basis["link_evidence"]}
  return {
    "kind": "expense.mileage_allowance",
    "category": category_for_template_group("personnel"),
    "occurredOn": entry_date,
    "party": {"type": "employee", "id": employee_id} if employee_id else None,
    "currency": "SEK",
    "amount": abs(total_amount),
    "amountSek": abs(total_amount),
    "evidence": {key: value for key, value in evidence.items() if value is not None},
    "pendingOperationId": (link_basis["link_evidence"] or {}).get("pending_operation_id"),
    "mappingVersion": mapping_version("mileageAllowance"),
    "jurisdiction": "SE",
  }


async def _claim(session: AsyncSession, company_id: Any, trip_ids: list[str], extra: str = "", params: dict[str, Any] | None = None) -> list[str]:
  rows = await session.execute(
    text(f"UPDATE mileage_trips SET status = 'booked'{extra} WHERE company_id = :c AND status = 'draft' AND id = ANY(:ids) RETURNING id").bindparams(_IDS),
    {"c": company_id, "ids": trip_ids, **(params or {})},
  )
  return [str(r[0]) for r in rows]


async def book_mileage_period(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  *,
  from_: str,
  to: str,
  entry_date: str,
  counter_account: str | None = None,
  employee_id: str | None = None,
  entity_type: EntityType | None = None,
  created_via: str | None = None,
  expected_trip_ids: list[str] | None = None,
) -> BookMileageResult:
  """Book all draft trips in [from, to] as one milersättning verifikat: debit 7331 per vehicle type, credit the
  counter account the legal form allows for these trips (mileage_counter_accounts: 2820 skuld till anställda, the
  owner's account, or 1930 when the payout already left the bank; an enskild firma owner's own trips credit 2018
  Övriga egna insättningar), the form's default when omitted. `entity_type` is whatever the caller already loaded. The
  trips are claimed (draft → booked) before the verifikat is created, so a concurrent second booking loses the race
  instead of booking the same trips twice, and linked to it afterwards; the trip rows are the körjournal underlag
  (7-year retention via DB trigger)."""
  # Rates are per calendar year: a period spanning a year boundary would book every trip at one year's schablon.
  if from_[:4] != to[:4]:
    raise MileageInputError("Milersättning bokförs per kalenderår: dela upp perioden per år")

  # Release orphaned claims from a crashed earlier booking (booked, no verifikat, no salary run). The 5-minute age
  # guard keeps a concurrent in-flight booking's claim safe.
  stale_before = datetime.now(UTC) - timedelta(minutes=5)
  await session.execute(
    text("""
      UPDATE mileage_trips SET status = 'draft'
       WHERE company_id = :c AND status = 'booked' AND journal_entry_id IS NULL AND salary_run_id IS NULL
         AND updated_at < :stale AND trip_date >= CAST(CAST(:from_ AS text) AS date) AND trip_date <= CAST(CAST(:to AS text) AS date)
    """),
    {"c": company_id, "stale": stale_before, "from_": from_, "to": to},
  )

  trips = await list_trips(session, company_id, from_=from_, to=to, status="draft", employee_id=employee_id)
  if not trips:
    return BookMileageResult(ok=False, code="NO_TRIPS")

  if expected_trip_ids is not None and set(expected_trip_ids) != {t["id"] for t in trips}:
    return BookMileageResult(ok=False, code="TRIPS_CHANGED")

  # BFL 5 kap 6-7 §: the verifikat must identify its motpart. A period spanning more than one employee (unassigned
  # trips count as the owner's) must be booked per employee.
  if len({t["employee_id"] or "unassigned" for t in trips}) > 1:
    return BookMileageResult(ok=False, code="MIXED_EMPLOYEES")

  legal_form = await resolve_company_entity_type(session, company_id, entity_type)
  owner_trips = all(not t["employee_id"] for t in trips)
  counter = resolve_mileage_counter_account(legal_form, owner_trips, counter_account)
  if counter.account is None:
    return BookMileageResult(ok=False, code="COUNTER_ACCOUNT_NOT_ALLOWED", allowed=counter.allowed)

  period = await resolve_period_status_for_date(session, company_id, entry_date)
  if period.status != "open" or not period.period_id:
    return BookMileageResult(ok=False, code="PERIOD_NOT_OPEN")

  config = await salary.load_payroll_config(session, int(to[:4]))
  summaries = summarize_trips(trips, config)
  total_amount = round_ore_double(sum((float(s["amount"]) for s in summaries), 0.0))
  total_mil = round_ore_double(sum((float(s["total_mil"]) for s in summaries), 0.0))

  # Name the motpart in the verifikationstext when the period is scoped to an employee (BFL 5 kap 7 §).
  motpart = ""
  employee_for_text = employee_id or trips[0]["employee_id"]
  if employee_for_text:
    employee = (
      (
        await session.execute(
          text("SELECT first_name, last_name FROM employees WHERE company_id = :c AND id = CAST(:e AS uuid)"), {"c": company_id, "e": employee_for_text}
        )
      )
      .mappings()
      .first()
    )
    if employee is not None:
      motpart = f", {employee['first_name']} {employee['last_name']}"

  trip_ids = [t["id"] for t in trips]
  claimed_ids = await _claim(session, company_id, trip_ids)

  async def revert_claim() -> None:
    if not claimed_ids:
      return
    await session.execute(
      text("UPDATE mileage_trips SET status = 'draft' WHERE company_id = :c AND status = 'booked' AND journal_entry_id IS NULL AND id = ANY(:ids)").bindparams(
        _IDS
      ),
      {"c": company_id, "ids": claimed_ids},
    )

  if len(claimed_ids) != len(trip_ids):
    # A concurrent booking claimed part of the set first: distinct from "nothing to book".
    await revert_claim()
    return BookMileageResult(ok=False, code="CLAIM_LOST")

  account = mileage_taxfree_account()
  try:
    entry = await posting_port.post_journal_entry(
      session,
      company_id,
      user_id,
      event=lambda: mileage_business_event(
        entry_date=entry_date, employee_id=employee_for_text or None, total_amount=total_amount, link_basis=link_basis_columns("user_created")
      ),
      input_={
        "fiscal_period_id": period.period_id,
        "entry_date": entry_date,
        "description": f"Milersättning {from_} till {to} ({len(trips)} resor, {_js_str(total_mil)} mil{motpart})",
        "source_type": "manual",
        "lines": [
          *(
            {
              "account_number": account,
              "debit_amount": s["amount"],
              "credit_amount": 0,
              "line_description": f"Milersättning {VEHICLE_TYPE_LABELS[s['vehicle_type']]}: {_js_str(s['total_mil'])} mil × {_js_str(s['rate_per_mil'])} kr",
            }
            for s in summaries
          ),
          {
            "account_number": counter.account,
            "debit_amount": 0,
            "credit_amount": _js_number(total_amount),
            "line_description": "Milersättning, egen insättning" if is_owner_deposit(legal_form, counter.account) else "Milersättning att utbetala",
          },
        ],
      },
    )
  except Exception:
    await revert_claim()
    raise

  linked = await session.execute(
    text("UPDATE mileage_trips SET journal_entry_id = :je WHERE company_id = :c AND status = 'booked' AND id = ANY(:ids) RETURNING id").bindparams(_IDS),
    {"c": company_id, "ids": claimed_ids, "je": entry["id"]},
  )
  if len(linked.all()) != len(claimed_ids):
    # The verifikat exists and the trips are booked, but some rows lost the entry link.
    return BookMileageResult(ok=False, code="STAMP_FAILED", journal_entry_id=str(entry["id"]))

  return BookMileageResult(
    ok=True,
    journal_entry_id=str(entry["id"]),
    voucher_number=entry.get("voucher_number"),
    voucher_series=entry.get("voucher_series"),
    trip_count=len(trips),
    total_amount=_js_number(total_amount),
    summaries=summaries,
  )


@dataclass(slots=True)
class PushToSalaryRunResult:
  ok: bool
  code: str | None = None
  trip_count: int = 0
  total_amount: float | int = 0
  summaries: list[dict[str, Any]] = field(default_factory=list)


class MileageSalaryPushError(Exception):
  """pushMileageToSalaryRun's thrown claim or insert failure."""


async def push_mileage_to_salary_run(
  session: AsyncSession, company_id: Any, *, run_id: str, employee_id: str, from_: str, to: str, include_unassigned: bool | None = None
) -> PushToSalaryRunResult:
  """Push the period's draft trips into a draft/review salary run as mileage_taxfree line items (kostnadsersättning:
  not taxable, no avgifter, not semesterlönegrundande). The run's own booking then carries the amounts into the
  verifikat and AGI."""
  run = (
    (await session.execute(text("SELECT id, status FROM salary_runs WHERE id = CAST(:r AS uuid) AND company_id = :c"), {"r": run_id, "c": company_id}))
    .mappings()
    .first()
  )
  if run is None:
    return PushToSalaryRunResult(ok=False, code="RUN_NOT_FOUND")
  if run["status"] not in ("draft", "review"):
    return PushToSalaryRunResult(ok=False, code="RUN_NOT_EDITABLE")

  sre = (
    await session.execute(
      text("SELECT id FROM salary_run_employees WHERE salary_run_id = CAST(:r AS uuid) AND employee_id = CAST(:e AS uuid) AND company_id = :c"),
      {"r": run_id, "e": employee_id, "c": company_id},
    )
  ).first()
  if sre is None:
    return PushToSalaryRunResult(ok=False, code="EMPLOYEE_NOT_IN_RUN")

  everything = await list_trips(session, company_id, from_=from_, to=to, status="draft")
  unassigned_too = True if include_unassigned is None else include_unassigned
  trips = [t for t in everything if t["employee_id"] == employee_id or (unassigned_too and t["employee_id"] is None)]
  if not trips:
    return PushToSalaryRunResult(ok=False, code="NO_TRIPS")

  config = await salary.load_payroll_config(session, int(to[:4]))
  summaries = summarize_trips(trips, config)
  total_amount = round_ore_double(sum((float(s["amount"]) for s in summaries), 0.0))

  # Claim before inserting the salary lines: a retry after a partial failure would otherwise pay the trips twice.
  trip_ids = [t["id"] for t in trips]
  claimed_ids = await _claim(session, company_id, trip_ids, ", salary_run_id = CAST(:run AS uuid)", {"run": run_id})

  async def revert_claim() -> None:
    if not claimed_ids:
      return
    await session.execute(
      text(
        "UPDATE mileage_trips SET status = 'draft', salary_run_id = NULL WHERE company_id = :c AND status = 'booked' AND journal_entry_id IS NULL"
        + " AND id = ANY(:ids)"
      ).bindparams(_IDS),
      {"c": company_id, "ids": claimed_ids},
    )

  if len(claimed_ids) != len(trip_ids):
    await revert_claim()
    return PushToSalaryRunResult(ok=False, code="CLAIM_LOST")

  invalidated = await invalidate_calculation.invalidate_run_calculation(session, company_id, salary_run_employee_id=str(sre[0]))
  if invalidated is not None:
    await revert_claim()
    raise MileageSalaryPushError(f"Failed to invalidate the salary run's calculation: {invalidated['details']['message']}")

  account = mileage_taxfree_account()
  flags = payslip_line_flags("mileage_taxfree")
  try:
    async with session.begin_nested():
      for index, s in enumerate(summaries):
        await session.execute(
          text("""
            INSERT INTO salary_line_items (salary_run_employee_id, company_id, item_type, description, quantity, unit_price, amount, is_taxable,
                                           is_avgift_basis, is_vacation_basis, is_gross_deduction, is_net_deduction, account_number, sort_order)
            VALUES (:sre, :c, 'mileage_taxfree', :description, :quantity, :unit_price, :amount, :is_taxable, :is_avgift_basis, :is_vacation_basis,
                    :is_gross_deduction, :is_net_deduction, :account, :sort_order)
          """),
          {
            "sre": sre[0],
            "c": company_id,
            "description": f"Milersättning {VEHICLE_TYPE_LABELS[s['vehicle_type']]} {from_} till {to} ({s['trip_count']} resor)",
            "quantity": s["total_mil"],
            "unit_price": s["rate_per_mil"],
            "amount": s["amount"],
            "account": account,
            "sort_order": 100 + index,
            **flags,
          },
        )
  except Exception as error:
    await revert_claim()
    raise MileageSalaryPushError(f"Failed to add mileage line items: {error}") from error

  return PushToSalaryRunResult(ok=True, trip_count=len(trips), total_amount=_js_number(total_amount), summaries=summaries)
