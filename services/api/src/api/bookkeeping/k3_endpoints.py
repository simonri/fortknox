"""The K3 routes of the bokslut (ports of src/app/api/bookkeeping/{contract-revenue,finance-leases,k3-transition}/**/
route.ts and currency-revaluation/monthly/route.ts, bookkeeping.api.13): pågående arbeten (K3 kapitel 23), the lessee's
finansiella leasingavtal (kapitel 20), the transition to K3 (kap. 35), whose registers and bookings are the closing
module's (api.closing), and the month-end valutaomvärdering."""

from typing import Annotated, Any

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import ConfigDict
from sqlalchemy import text
from starlette.responses import Response

from api.bookkeeping.router import router
from api.bookkeeping.rows import pg_value
from api.closing import contract_revenue, finance_lease, k3_transition
from api.closing.contract_revenue import BookContractRevenueSchema, ContractRevenueError, ContractRevenueSettingsSchema, ContractSchema
from api.closing.finance_lease import BookFinanceLeaseYearSchema, CreateFinanceLeaseSchema, FinanceLeaseError
from api.closing.k3_transition import K3TransitionPostingSchema, StartK3TransitionSchema, UpdateK3TransitionSchema
from api.common.errors import error_response_from_code
from api.common.invariants.zod import IsoDateSchema
from api.common.js_error import UNDEFINED
from api.common.route_context import RouteContext, with_route_context
from api.common.switches.contract_revenue_switch import contract_revenue_enabled
from api.common.switches.finance_lease_switch import finance_lease_enabled
from api.common.switches.fx_monthly_revaluation_switch import fx_monthly_revaluation_enabled
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZodModel, ZString, safe_parse, uuid, zod_output
from api.currency.revaluation import ClosingRateUnavailableError
from api.currency.revaluation_monthly import MonthlyRevaluationError, execute_monthly_currency_revaluation


def _data(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse({"data": pg_value(data)}, status_code=status_code)


def _refusal(err: ContractRevenueError | FinanceLeaseError, ctx: RouteContext) -> Response:
  return error_response_from_code(err.code, ctx.log, request_id=ctx.request_id, details=err.details if err.details is not None else UNDEFINED)


def _voucher(entry: Any) -> dict[str, Any]:
  return {"journal_entry_id": entry["id"], "voucher_series": entry.get("voucher_series"), "voucher_number": entry.get("voucher_number")}


# ── /bookkeeping/contract-revenue ────────────────────────────────────────────────────────────────────────────────────

_CONTRACT_REVENUE = "/bookkeeping/contract-revenue"


def _contract_revenue_off(ctx: RouteContext) -> Response | None:
  """Behind CONTRACT_REVENUE_ENABLED."""
  return None if contract_revenue_enabled() else error_response_from_code("CONTRACT_REVENUE_DISABLED", ctx.log, request_id=ctx.request_id)


@router.get(_CONTRACT_REVENUE, summary="The method and account for pågående arbeten, and the company's uppdrag", response_model=None)
@with_route_context("bookkeeping.contract-revenue.get")
async def get_contract_revenue(ctx: RouteContext) -> Response:
  if off := _contract_revenue_off(ctx):
    return off
  settings = await contract_revenue.get_contract_revenue_settings(ctx.session, ctx.company_id)
  contracts = await contract_revenue.list_contracts(ctx.session, ctx.company_id)
  return _data({"settings": settings, "contracts": contracts})


@router.put(_CONTRACT_REVENUE, summary="Choose the method and the account of the year's adjustment", response_model=None)
@with_route_context("bookkeeping.contract-revenue.settings", require_write=True)
async def put_contract_revenue(request: Request, ctx: RouteContext) -> Response:
  """The class 3 account is pinned outside the momsdeklaration (momssats 0, no momskod); one that a ruta reads, or one
  with posted lines for something else, is refused."""
  if off := _contract_revenue_off(ctx):
    return off
  try:
    body = await validate_body(request, ContractRevenueSettingsSchema, log=ctx.log, operation="bookkeeping.contract-revenue.settings")
  except ValidationFailed as e:
    return e.response
  try:
    return _data(await contract_revenue.save_contract_revenue_settings(ctx.session, ctx.company_id, ctx.user.id, zod_output(body)))
  except ContractRevenueError as err:
    return _refusal(err, ctx)


@router.delete(_CONTRACT_REVENUE, summary="Stop using pågående arbeten", response_model=None)
@with_route_context("bookkeeping.contract-revenue.settings.delete", require_write=True)
async def delete_contract_revenue(ctx: RouteContext) -> Response:
  """The method and account go; the uppdrag stay. The account is released unless a booked year took the adjustment on
  it, which keeps it outside the momsdeklaration."""
  if off := _contract_revenue_off(ctx):
    return off
  try:
    await contract_revenue.delete_contract_revenue_settings(ctx.session, ctx.company_id)
  except ContractRevenueError as err:
    return error_response_from_code(err.code, ctx.log, request_id=ctx.request_id)
  return _data(None)


@router.get(f"{_CONTRACT_REVENUE}/year", summary="What booking the year's pågående arbeten would do", response_model=None)
@with_route_context("bookkeeping.contract-revenue.year.preview")
async def preview_contract_revenue_year(request: Request, ctx: RouteContext) -> Response:
  """?fiscal_period_id=: each uppdrag's position on balansdagen, the adjustment's lines against what the ledger holds,
  and any open issue."""
  if off := _contract_revenue_off(ctx):
    return off
  parsed = safe_parse(BookContractRevenueSchema, {"fiscal_period_id": request.query_params.get("fiscal_period_id")})
  if not parsed.success:
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id)
  try:
    return _data(await contract_revenue.preview_contract_revenue_year(ctx.session, ctx.company_id, parsed.data.fiscal_period_id))
  except ContractRevenueError as err:
    return _refusal(err, ctx)


@router.post(f"{_CONTRACT_REVENUE}/year", summary="Book the year's change in the pågående arbeten", response_model=None)
@with_route_context("bookkeeping.contract-revenue.year.book", require_write=True)
async def book_contract_revenue_year(request: Request, ctx: RouteContext) -> Response:
  """Booked on balansdagen (K3 23.21, 23.27), one year_end verifikat; booking again books only what changed."""
  if off := _contract_revenue_off(ctx):
    return off
  try:
    body = await validate_body(request, BookContractRevenueSchema, log=ctx.log, operation="bookkeeping.contract-revenue.year.book")
  except ValidationFailed as e:
    return e.response
  try:
    booked = await contract_revenue.book_contract_revenue_year(ctx.session, ctx.company_id, ctx.user.id, body.fiscal_period_id)
  except ContractRevenueError as err:
    return _refusal(err, ctx)
  return _data(_voucher(booked["entry"]) if booked["entry"] else None)


@router.post(f"{_CONTRACT_REVENUE}/contracts", summary="Add a pågående uppdrag", status_code=201, response_model=None)
@with_route_context("bookkeeping.contract-revenue.contracts.create", require_write=True)
async def create_contract(request: Request, ctx: RouteContext) -> Response:
  """With its figures on a balansdag."""
  if off := _contract_revenue_off(ctx):
    return off
  try:
    body = await validate_body(request, ContractSchema, log=ctx.log, operation="bookkeeping.contract-revenue.contracts.create")
  except ValidationFailed as e:
    return e.response
  return _data(await contract_revenue.create_contract(ctx.session, ctx.company_id, ctx.user.id, contract_revenue.contract_input(body)), 201)


@router.put(f"{_CONTRACT_REVENUE}/contracts/{{contract_id}}", summary="State an uppdrag's figures anew", response_model=None)
@with_route_context("bookkeeping.contract-revenue.contracts.update", require_write=True)
async def update_contract(request: Request, ctx: RouteContext, contract_id: str) -> Response:
  """E.g. for the next balansdag."""
  if off := _contract_revenue_off(ctx):
    return off
  try:
    body = await validate_body(request, ContractSchema, log=ctx.log, operation="bookkeeping.contract-revenue.contracts.update")
  except ValidationFailed as e:
    return e.response
  try:
    return _data(await contract_revenue.update_contract(ctx.session, ctx.company_id, contract_id, contract_revenue.contract_input(body)))
  except ContractRevenueError as err:
    return error_response_from_code(err.code, ctx.log, request_id=ctx.request_id)


@router.delete(f"{_CONTRACT_REVENUE}/contracts/{{contract_id}}", summary="Remove an uppdrag", response_model=None)
@with_route_context("bookkeeping.contract-revenue.contracts.delete", require_write=True)
async def delete_contract(ctx: RouteContext, contract_id: str) -> Response:
  """Its position leaves the next booking: a finished uppdrag goes once its last year is booked; an unfinished one
  reverses its position."""
  if off := _contract_revenue_off(ctx):
    return off
  try:
    await contract_revenue.delete_contract(ctx.session, ctx.company_id, contract_id)
  except ContractRevenueError as err:
    return error_response_from_code(err.code, ctx.log, request_id=ctx.request_id)
  return _data({"id": contract_id})


# ── /bookkeeping/finance-leases ──────────────────────────────────────────────────────────────────────────────────────

_FINANCE_LEASES = "/bookkeeping/finance-leases"


def _finance_lease_off(ctx: RouteContext) -> Response | None:
  """Behind FINANCE_LEASE_ENABLED."""
  return None if finance_lease_enabled() else error_response_from_code("FINANCE_LEASE_DISABLED", ctx.log, request_id=ctx.request_id)


@router.get(_FINANCE_LEASES, summary="The lessee's finansiella leasingavtal", response_model=None)
@with_route_context("bookkeeping.finance-leases.list")
async def list_finance_leases(ctx: RouteContext) -> Response:
  """With their recognised amounts, and whether the company has chosen capitalisation (K3 20.5) over the 20.29 relief."""
  if off := _finance_lease_off(ctx):
    return off
  rows = await finance_lease.list_finance_leases(ctx.session, ctx.company_id)
  chosen = await finance_lease.finance_lease_capitalisation_chosen(ctx.session, ctx.company_id)
  leases = []
  for row in rows:
    schedule = finance_lease.lease_schedule(finance_lease.lease_from_row(row))
    leases.append(
      {
        **row,
        "initial_asset": schedule.initial_asset,
        "initial_liability": schedule.initial_liability,
        "depreciation_months": schedule.depreciation_months,
      }
    )
  return _data({"capitalisation_chosen": chosen, "leases": leases})


@router.post(_FINANCE_LEASES, summary="Register a finansiellt leasingavtal", status_code=201, response_model=None)
@with_route_context("bookkeeping.finance-leases.create", require_write=True)
async def create_finance_lease(request: Request, ctx: RouteContext) -> Response:
  if off := _finance_lease_off(ctx):
    return off
  try:
    body = await validate_body(request, CreateFinanceLeaseSchema, log=ctx.log, operation="bookkeeping.finance-leases.create")
  except ValidationFailed as e:
    return e.response
  return _data(await finance_lease.create_finance_lease(ctx.session, ctx.company_id, ctx.user.id, finance_lease.finance_lease_input(body)), 201)


@router.post(f"{_FINANCE_LEASES}/book", summary="Book one financial year of the finansiella leasingavtal", response_model=None)
@with_route_context("bookkeeping.finance-leases.book", require_write=True)
async def book_finance_lease_year(request: Request, ctx: RouteContext) -> Response:
  """The start of each lease that begins in the year (asset and liability, K3 20.5) and the year-end adjustment (20.9,
  20.11). Once per year; refused until the company has chosen capitalisation."""
  if off := _finance_lease_off(ctx):
    return off
  try:
    body = await validate_body(request, BookFinanceLeaseYearSchema, log=ctx.log, operation="bookkeeping.finance-leases.book")
  except ValidationFailed as e:
    return e.response
  try:
    result = await finance_lease.book_finance_lease_year(ctx.session, ctx.company_id, ctx.user.id, body.fiscal_period_id)
  except FinanceLeaseError as err:
    return _refusal(err, ctx)
  year_end = result["year_end_entry"]
  return _data({"initial_entries": [_voucher(e) for e in result["initial_entries"]], "year_end_entry": _voucher(year_end) if year_end else None})


@router.get(f"{_FINANCE_LEASES}/{{lease_id}}", summary="One finansiellt leasingavtal and its schedule", response_model=None)
@with_route_context("bookkeeping.finance-leases.get")
async def get_finance_lease(ctx: RouteContext, lease_id: str) -> Response:
  """Each payment split into interest and amortisation (K3 20.9)."""
  if off := _finance_lease_off(ctx):
    return off
  try:
    row, schedule = await finance_lease.get_finance_lease(ctx.session, ctx.company_id, lease_id)
  except FinanceLeaseError as err:
    return _refusal(err, ctx)
  return _data(
    {
      "lease": row,
      "schedule": {
        "initial_asset": schedule.initial_asset,
        "initial_liability": schedule.initial_liability,
        "depreciation_months": schedule.depreciation_months,
        "rows": [{k: r[k] for k in ("index", "date", "payment", "interest", "amortisation", "liability")} for r in schedule.rows],
      },
    }
  )


# ── /bookkeeping/k3-transition ───────────────────────────────────────────────────────────────────────────────────────
# The TS answers every service error with errorResponse, which is what the route wrapper does with one it is handed.

_K3_TRANSITION = "/bookkeeping/k3-transition"


class K3TransitionQuerySchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  fiscal_period_id: Annotated[ZString, uuid()] = OMIT


@router.get(_K3_TRANSITION, summary="The company's transition to K3", response_model=None)
@with_route_context("k3_transition.get")
async def get_k3_transition(request: Request, ctx: RouteContext) -> Response:
  """BFNAR 2012:1 kap. 35: the first K3 year, the 35.27 choice and the note facts, and the assets the 35.18 split
  concerns. Null transition: not started. With fiscal_period_id, also that year's framework, so the year-end wizard knows
  whether to offer it."""
  try:
    query = validate_query(request.query_params, K3TransitionQuerySchema, log=ctx.log, operation="k3_transition.get")
  except ValidationFailed as e:
    return e.response
  state = await k3_transition.get_k3_transition(ctx.session, ctx.company_id)
  year = await k3_transition.k3_transition_year(ctx.session, ctx.company_id, query.fiscal_period_id) if query.fiscal_period_id else None
  return _data({**state, "year": year})


@router.post(_K3_TRANSITION, summary="Start the transition on the first K3 year", status_code=201, response_model=None)
@with_route_context("k3_transition.start", require_write=True)
async def start_k3_transition(request: Request, ctx: RouteContext) -> Response:
  """An open year reported under K3."""
  try:
    body = await validate_body(request, StartK3TransitionSchema)
  except ValidationFailed as e:
    return e.response
  return _data(await k3_transition.start_k3_transition(ctx.session, ctx.company_id, ctx.user.id, zod_output(body)), 201)


@router.patch(_K3_TRANSITION, summary="The 35.27 relief and the transition's note facts", response_model=None)
@with_route_context("k3_transition.update", require_write=True)
async def update_k3_transition(request: Request, ctx: RouteContext) -> Response:
  """The relief rules applied (35.31) and the principles changed (35.33)."""
  try:
    body = await validate_body(request, UpdateK3TransitionSchema)
  except ValidationFailed as e:
    return e.response
  return _data(await k3_transition.update_k3_transition(ctx.session, ctx.company_id, zod_output(body)))


@router.delete(_K3_TRANSITION, summary="Drop a transition that is not committed", response_model=None)
@with_route_context("k3_transition.delete", require_write=True)
async def delete_k3_transition(ctx: RouteContext) -> Response:
  """And that has no component splits left."""
  await k3_transition.delete_k3_transition(ctx.session, ctx.company_id)
  return _data({"deleted": True})


@router.post(f"{_K3_TRANSITION}/preview", summary="The transition voucher as it would be posted", response_model=None)
@with_route_context("k3_transition.preview")
async def preview_k3_transition(request: Request, ctx: RouteContext) -> Response:
  """K3 35.11: the opening deferred tax with its temporary differences, the stated adjustments, all against equity on
  the first day of the first K3 year. Writes nothing."""
  try:
    body = await validate_body(request, K3TransitionPostingSchema)
  except ValidationFailed as e:
    return e.response
  return _data(await k3_transition.preview_k3_transition(ctx.session, ctx.company_id, k3_transition.k3_transition_posting_input(body)))


@router.post(f"{_K3_TRANSITION}/commit", summary="Commit the transition to K3", response_model=None)
@with_route_context("k3_transition.commit", require_write=True)
async def commit_k3_transition(request: Request, ctx: RouteContext) -> Response:
  """The transition voucher (K3 35.11; none when there is nothing to book) and the transition marked committed, in one
  transaction. Reversing the voucher (storno) opens it again."""
  try:
    body = await validate_body(request, K3TransitionPostingSchema)
  except ValidationFailed as e:
    return e.response
  return _data(await k3_transition.commit_k3_transition_posting(ctx.session, ctx.company_id, ctx.user.id, k3_transition.k3_transition_posting_input(body)))


# ── /bookkeeping/currency-revaluation/monthly ────────────────────────────────────────────────────────────────────────


class MonthlyRevaluationSchema(ZodModel):
  month_end: IsoDateSchema


@router.post("/bookkeeping/currency-revaluation/monthly", summary="Revalue the open foreign-currency items at a month end", response_model=None)
@with_route_context("bookkeeping.currency-revaluation.monthly", require_write=True)
async def revalue_month_end(request: Request, ctx: RouteContext) -> Response:
  """Receivables and payables at a month end inside the financial year, reversed on the next day (#523). Needs
  FX_MONTHLY_REVALUATION_ENABLED and the company's own choice (company_settings.fx_revaluation_monthly). Answers the
  revaluation and its storno, or null data when nothing in foreign currency is open."""

  def reply(code: str, details: Any = UNDEFINED) -> Response:
    return error_response_from_code(code, ctx.log, request_id=ctx.request_id, details=details)

  if not fx_monthly_revaluation_enabled():
    return reply("FX_MONTHLY_REVALUATION_DISABLED")
  try:
    body = await validate_body(request, MonthlyRevaluationSchema, log=ctx.log, operation="bookkeeping.currency-revaluation.monthly")
  except ValidationFailed as e:
    return e.response
  period_id = (
    await ctx.session.execute(
      text(
        """
          SELECT id FROM fiscal_periods
          WHERE company_id = :c AND period_start <= CAST(CAST(:m AS text) AS date) AND period_end >= CAST(CAST(:m AS text) AS date)
        """
      ),
      {"c": ctx.company_id, "m": body.month_end},
    )
  ).scalar_one_or_none()
  if period_id is None:
    return reply("FX_MONTHLY_REVALUATION_NO_PERIOD")
  try:
    result = await execute_monthly_currency_revaluation(ctx.session, ctx.company_id, period_id, body.month_end, ctx.user.id)
  except MonthlyRevaluationError as err:
    return reply(err.code)
  except ClosingRateUnavailableError as err:
    return reply(err.code, {"missingRates": err.missingRates})
  if result is None:
    return _data(None)
  return _data({**_voucher(result["entry"]), "reversal_entry_id": result["reversal"]["id"], "net_effect": result["preview"]["netEffect"]})
