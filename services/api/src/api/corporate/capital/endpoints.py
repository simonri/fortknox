"""The capital events' routes (ports of src/app/api/bolaget/capital/**/route.ts): dividends (ABL 17-18 kap.), KU31 (SFL 24
kap.), aktieägartillskott and the changes of aktiekapital (ABL 12, 13 and 20 kap.). Behind the 'all' gate."""

import math

from fastapi import Request
from starlette.responses import Response

from api.agent.bolaget_capital_inputs import CapitalChangeCreateIn, DividendCreateIn, ShareholderContributionCreateIn
from api.common.invariants.uuid import is_uuid
from api.common.js_json import js_to_number
from api.common.route_context import RouteContext, with_route_context
from api.corporate.capital import capital_changes, contributions, dividends, ku31, view
from api.corporate.capital.schemas import CapitalChangeBookBody, DividendBookBody, DividendPayBody, Ku31SettingsBody, LedgerDividendBody
from api.corporate.http import data_response, is_dry_run, outcome_response, parse_income_year, read_body, refusal, xml_response
from api.corporate.router import router
from api.corporate.session import bolaget_gate_response, caller_is_company_admin, operation_context
from api.transactions.search_params import search_param


@router.get("/bolaget/capital", summary="The capital events page", response_model=None)
@with_route_context("bolaget.capital_get")
async def get_capital(ctx: RouteContext) -> Response:
  """Dividends with the split per holder, tillskott and capital changes (names and masked identities only), the years that
  have a dividend, and whether the caller may download KU31 (an owner or admin: the file carries personnummer)."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  capital = await view.load_capital_view(operation_context(ctx))
  is_admin = await caller_is_company_admin(ctx.session, ctx.user.id, ctx.company_id, ctx.role)
  years = sorted({int(d["payment_date"][:4]) for d in capital["dividends"] if d["status"] != "cancelled"}, reverse=True)
  return data_response({**capital, "dividend_years": years, "can_download_ku31": is_admin})


@router.post("/bolaget/capital/changes", summary="Record a nyemission, fondemission or minskning", status_code=201, response_model=None)
@with_route_context("bolaget.capital_change_create", require_write=True)
async def create_capital_change(request: Request, ctx: RouteContext) -> Response:
  """With its deadlines (?dry_run=true previews)."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  body = await read_body(request, CapitalChangeCreateIn)
  if isinstance(body, Response):
    return body
  outcome = await capital_changes.create_capital_change(operation_context(ctx), body, dry_run=is_dry_run(request))
  return outcome_response(outcome, ctx, status_code=201, warnings=True)


@router.post("/bolaget/capital/changes/{change_id}/book", summary="Book a nyemission's payment or the registration of a capital change", response_model=None)
@with_route_context("bolaget.capital_change_book", require_write=True)
async def book_capital_change(request: Request, ctx: RouteContext, change_id: str) -> Response:
  """?dry_run=true previews."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  if not is_uuid(change_id):
    return refusal(ctx, "CAPITAL_CHANGE_NOT_FOUND")
  body = await read_body(request, CapitalChangeBookBody)
  if isinstance(body, Response):
    return body
  outcome = await capital_changes.book_capital_change(operation_context(ctx), {**body, "capital_change_id": change_id}, dry_run=is_dry_run(request))
  return outcome_response(outcome, ctx)


@router.post("/bolaget/capital/contributions", summary="Register and book an aktieägartillskott or its repayment", status_code=201, response_model=None)
@with_route_context("bolaget.contribution_create", require_write=True)
async def create_contribution(request: Request, ctx: RouteContext) -> Response:
  """?dry_run=true previews."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  body = await read_body(request, ShareholderContributionCreateIn)
  if isinstance(body, Response):
    return body
  holder = {
    "party_id": body.pop("party_id", None),
    "name": body.pop("holder_name", None),
    "kind": body.pop("holder_kind", None),
    "org_number": body.pop("holder_org_number", None),
  }
  outcome = await contributions.create_shareholder_contribution(operation_context(ctx), {**body, "holder": holder}, dry_run=is_dry_run(request))
  return outcome_response(outcome, ctx, status_code=201, warnings=True)


@router.post("/bolaget/capital/dividends", summary="Record a dividend the stämma decided", status_code=201, response_model=None)
@with_route_context("bolaget.dividend_create", require_write=True)
async def create_dividend(request: Request, ctx: RouteContext) -> Response:
  """Split per holder (?dry_run=true previews)."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  body = await read_body(request, DividendCreateIn)
  if isinstance(body, Response):
    return body
  outcome = await dividends.create_dividend(operation_context(ctx), body, dry_run=is_dry_run(request))
  return outcome_response(outcome, ctx, status_code=201, warnings=True)


def _ledger_year(request: Request) -> int | None:
  raw = search_param(request, "year")
  year = js_to_number(raw) if raw else math.nan
  return int(year) if year.is_integer() and 2000 <= year <= 2099 else None


@router.get("/bolaget/capital/dividends/ledger", summary="Dividend payouts in the ledger the register does not know", response_model=None)
@with_route_context("bolaget.dividend_ledger_list")
async def list_ledger_dividends(request: Request, ctx: RouteContext) -> Response:
  """The payouts of a year (?year=) already in the ledger (posted verifikat debiting 2898) that no dividend in the register
  points at: where the one-time "who received" step starts for a dividend paid before the aktiebok existed."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  year = _ledger_year(request)
  if year is None:
    return refusal(ctx, "VALIDATION_ERROR")
  return data_response({"payouts": await dividends.list_ledger_dividend_payouts(ctx.session, ctx.company_id, year)})


@router.post("/bolaget/capital/dividends/ledger", summary="Record who received a dividend the ledger already holds", status_code=201, response_model=None)
@with_route_context("bolaget.dividend_ledger_record", require_write=True)
async def record_ledger_dividend(request: Request, ctx: RouteContext) -> Response:
  """?dry_run=true previews. Books nothing. App only: the recipients' personnummer are completed in the person form."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  body = await read_body(request, LedgerDividendBody)
  if isinstance(body, Response):
    return body
  outcome = await dividends.record_ledger_dividend(operation_context(ctx), body, dry_run=is_dry_run(request))
  return outcome_response(outcome, ctx, status_code=201)


@router.post("/bolaget/capital/dividends/{dividend_id}/book", summary="Book the dividend decision", response_model=None)
@with_route_context("bolaget.dividend_book", require_write=True)
async def book_dividend(request: Request, ctx: RouteContext, dividend_id: str) -> Response:
  """Through the engine, D 2098 or 2091 / K 2898 (?dry_run=true previews)."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  if not is_uuid(dividend_id):
    return refusal(ctx, "DIVIDEND_NOT_FOUND")
  body = await read_body(request, DividendBookBody)
  if isinstance(body, Response):
    return body
  outcome = await dividends.book_dividend(operation_context(ctx), {**body, "dividend_id": dividend_id}, dry_run=is_dry_run(request))
  return outcome_response(outcome, ctx, warnings=True)


@router.post("/bolaget/capital/dividends/{dividend_id}/cancel", summary="Cancel a dividend recorded by mistake", response_model=None)
@with_route_context("bolaget.dividend_cancel", require_write=True)
async def cancel_dividend(ctx: RouteContext, dividend_id: str) -> Response:
  """While nothing is booked."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  if not is_uuid(dividend_id):
    return refusal(ctx, "DIVIDEND_NOT_FOUND")
  return outcome_response(await dividends.cancel_dividend(operation_context(ctx), dividend_id), ctx)


@router.post("/bolaget/capital/dividends/{dividend_id}/pay", summary="Book the dividend payout, or link the one already booked", response_model=None)
@with_route_context("bolaget.dividend_pay", require_write=True)
async def pay_dividend(request: Request, ctx: RouteContext, dividend_id: str) -> Response:
  """D 2898 / K bank (?dry_run=true previews)."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  if not is_uuid(dividend_id):
    return refusal(ctx, "DIVIDEND_NOT_FOUND")
  body = await read_body(request, DividendPayBody)
  if isinstance(body, Response):
    return body
  outcome = await dividends.pay_dividend(operation_context(ctx), {**body, "dividend_id": dividend_id}, dry_run=is_dry_run(request))
  return outcome_response(outcome, ctx, warnings=True)


@router.get("/bolaget/capital/ku31/{year}", summary="The KU31 status of an inkomstår", response_model=None)
@with_route_context("bolaget.ku31_status")
async def get_ku31_status(ctx: RouteContext, year: str) -> Response:
  """Masked identities and blockers."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  income_year = parse_income_year(year)
  if income_year is None:
    return refusal(ctx, "VALIDATION_ERROR")
  return data_response(await ku31.load_ku31_status(operation_context(ctx), income_year))


@router.put("/bolaget/capital/ku31/{year}", summary="The fåmansföretag answer and the KU31 contact person of a year", response_model=None)
@with_route_context("bolaget.ku31_settings", require_write=True)
async def save_ku31_settings(request: Request, ctx: RouteContext, year: str) -> Response:
  """The answer a person confirms for the year (field 061 or 062)."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  income_year = parse_income_year(year)
  if income_year is None:
    return refusal(ctx, "VALIDATION_ERROR")
  body = await read_body(request, Ku31SettingsBody)
  if isinstance(body, Response):
    return body
  op = operation_context(ctx)
  outcome = await ku31.save_ku31_settings(op, income_year, body)
  if not outcome.ok or outcome.dry_run:
    return refusal(ctx, "UNKNOWN_ERROR")
  return data_response(await ku31.load_ku31_status(op, income_year))


@router.get("/bolaget/capital/ku31/{year}/file", summary="The KU31 XML file for Skatteverket", response_model=None)
@with_route_context("bolaget.ku31_file", require_write=True)
async def get_ku31_file(ctx: RouteContext, year: str) -> Response:
  """For the e-service "Lämna kontrolluppgifter" (filöverföring). An owner or administrator only: the file carries full
  personnummer, read and decrypted here and nowhere else. No API key or agent door."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  income_year = parse_income_year(year)
  if income_year is None:
    return refusal(ctx, "VALIDATION_ERROR")
  return xml_response(await ku31.generate_ku31_file(operation_context(ctx), income_year), ctx)
