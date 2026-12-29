"""Ägarskatt och närstående (ports of src/app/api/bolaget/owner-tax/**/route.ts): the K10 underlag (IL 57 kap.), the owner
loan register (ABL 21 kap.) and KU20. Behind the 'all' gate."""

from fastapi import Request
from starlette.responses import Response

from api.common.dates import today_iso_stockholm
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.corporate import repository
from api.corporate.http import (
  data_response,
  is_dry_run,
  outcome_response,
  parse_income_year,
  pdf_response,
  read_body,
  read_income_year,
  refusal,
  safe_name,
  xml_response,
)
from api.corporate.owner_tax import k10, ku20, loans, loans_view, pdf
from api.corporate.owner_tax.schemas import K10InputsBody, LoanInterestBody, OwnerLoanCreateBody, OwnerLoanUpdateBody
from api.corporate.router import router
from api.corporate.session import bolaget_gate_response, caller_is_company_admin, company_for_pdf, operation_context


@router.get("/bolaget/owner-tax", summary="The Ägarskatt och närstående page for an inkomstår", response_model=None)
@with_route_context("bolaget.owner_tax_get")
async def get_owner_tax(request: Request, ctx: RouteContext) -> Response:
  """?year=YYYY: the K10 underlag per delägare, the owner loan register (reconciled today), the 21:10 special list and the
  ÅRL 5:18 note of the year, the KU20 status, and whether the caller may download KU20 (an owner or admin: the file carries
  personnummer). Names and masked identities only."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  year = read_income_year(request)
  if year is None:
    return refusal(ctx, "VALIDATION_ERROR")
  op = operation_context(ctx)
  # The balance day of the räkenskapsår that ends in the year, else 31 December.
  period_end = await repository.period_end_in_year(ctx.session, ctx.company_id, year)
  loan_view = await loans_view.load_owner_loans_view(op)
  return data_response(
    {
      "year": year,
      "k10": await k10.load_k10_year(op, year),
      "loans": loan_view,
      "special_list": await loans_view.special_list(op, loan_view, year),
      "ku20": await ku20.load_ku20_status(op, year),
      "board_note": await loans_view.load_board_loans_note(op, period_end.isoformat() if period_end else f"{year}-12-31"),
      "can_download_ku20": await caller_is_company_admin(ctx.session, ctx.user.id, ctx.company_id, ctx.role),
    }
  )


@router.put("/bolaget/owner-tax/k10/{year}/owners/{party_id}", summary="Save what a delägare enters for the K10 underlag", response_model=None)
@with_route_context("bolaget.k10_inputs_set", require_write=True)
async def set_k10_inputs(request: Request, ctx: RouteContext, year: str, party_id: str) -> Response:
  """?dry_run=true previews."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  income_year = parse_income_year(year)
  if income_year is None or not is_uuid(party_id):
    return refusal(ctx, "VALIDATION_ERROR")
  body = await read_body(request, K10InputsBody)
  if isinstance(body, Response):
    return body
  input_ = {**body, "party_id": party_id, "income_year": income_year}
  return outcome_response(await k10.save_k10_inputs(operation_context(ctx), input_, dry_run=is_dry_run(request)), ctx)


@router.get("/bolaget/owner-tax/k10/{year}/owners/{party_id}/pdf", summary="The K10 underlag of one delägare as a PDF", response_model=None)
@with_route_context("bolaget.k10_pdf")
async def get_k10_pdf(ctx: RouteContext, year: str, party_id: str) -> Response:
  """Every line with its source. Masked identity only: the owner files K10 with their own personnummer."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  income_year = parse_income_year(year)
  if income_year is None or not is_uuid(party_id):
    return refusal(ctx, "VALIDATION_ERROR")
  view = await k10.load_k10_year(operation_context(ctx), income_year)
  company = await company_for_pdf(ctx.session, ctx.company_id)
  if not view["supported"]:
    return refusal(ctx, "K10_YEAR_UNSUPPORTED")
  owner = next((o for o in view["owners"] if o["party_id"] == party_id), None)
  if owner is None:
    return refusal(ctx, "K10_OWNER_NOT_FOUND")
  rendered = await pdf.render_k10_underlag_pdf({"company": company, "year": view, "owner": owner, "generated_at": today_iso_stockholm()})
  return pdf_response(rendered, f"K10-underlag_{income_year}_{safe_name(owner['name']) or 'agare'}.pdf")


@router.get("/bolaget/owner-tax/ku20/{year}/file", summary="The KU20 XML file for Skatteverket", response_model=None)
@with_route_context("bolaget.ku20_file", require_write=True)
async def get_ku20_file(ctx: RouteContext, year: str) -> Response:
  """For the e-service "Lämna kontrolluppgifter" (filöverföring). An owner or administrator only: the file carries full
  personnummer, read and decrypted here and nowhere else. No API key or agent door."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  income_year = parse_income_year(year)
  if income_year is None:
    return refusal(ctx, "VALIDATION_ERROR")
  return xml_response(await ku20.generate_ku20_file(operation_context(ctx), income_year), ctx)


@router.post("/bolaget/owner-tax/loans", summary="Register a loan between the company and an owner or related person", status_code=201, response_model=None)
@with_route_context("bolaget.owner_loan_create", require_write=True)
async def create_owner_loan(request: Request, ctx: RouteContext) -> Response:
  """Or security for one (?dry_run=true previews). The låneförbud check warns, never refuses; nothing is booked."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  body = await read_body(request, OwnerLoanCreateBody)
  if isinstance(body, Response):
    return body
  party = {
    "party_id": body.get("party_id"),
    "name": body.get("party_name"),
    "kind": body.get("party_kind"),
    "org_number": body.get("party_org_number"),
  }
  outcome = await loans.create_owner_loan(operation_context(ctx), {**body, "party": party}, dry_run=is_dry_run(request))
  return outcome_response(outcome, ctx, status_code=201, warnings=True)


@router.patch("/bolaget/owner-tax/loans/{loan_id}", summary="Update an owner loan", response_model=None)
@with_route_context("bolaget.owner_loan_update", require_write=True)
async def update_owner_loan(request: Request, ctx: RouteContext, loan_id: str) -> Response:
  """Outstanding, terms, exception, repaid or cancelled (?dry_run=true previews)."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  if not is_uuid(loan_id):
    return refusal(ctx, "VALIDATION_ERROR")
  body = await read_body(request, OwnerLoanUpdateBody)
  if isinstance(body, Response):
    return body
  outcome = await loans.update_owner_loan(operation_context(ctx), {**body, "owner_loan_id": loan_id}, dry_run=is_dry_run(request))
  return outcome_response(outcome, ctx, warnings=True)


@router.post("/bolaget/owner-tax/loans/{loan_id}/interest", summary="The interest on an owner loan for an inkomstår", response_model=None)
@with_route_context("bolaget.owner_loan_interest_set", require_write=True)
async def set_owner_loan_interest(request: Request, ctx: RouteContext, loan_id: str) -> Response:
  """And the tax withheld (KU20 fields 503 and 001; ?dry_run=true previews)."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  if not is_uuid(loan_id):
    return refusal(ctx, "VALIDATION_ERROR")
  body = await read_body(request, LoanInterestBody)
  if isinstance(body, Response):
    return body
  outcome = await loans.set_loan_interest(operation_context(ctx), {**body, "owner_loan_id": loan_id}, dry_run=is_dry_run(request))
  return outcome_response(outcome, ctx, warnings=True)


@router.get("/bolaget/owner-tax/special-list/{year}", summary="The special list of loans to insiders as a PDF", response_model=None)
@with_route_context("bolaget.loan_special_list")
async def get_special_list(ctx: RouteContext, year: str) -> Response:
  """Loans and security granted under the business-loan exception or a dispensation that were owed in the year (ABL 21:10),
  to keep ten years."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  income_year = parse_income_year(year)
  if income_year is None:
    return refusal(ctx, "VALIDATION_ERROR")
  op = operation_context(ctx)
  view = await loans_view.load_owner_loans_view(op)
  company = await company_for_pdf(ctx.session, ctx.company_id)
  rows = await loans_view.special_list(op, view, income_year)
  rendered = await pdf.render_special_list_pdf({"company": company, "year": income_year, "rows": rows, "generated_at": today_iso_stockholm()})
  return pdf_response(rendered, f"Sarskild_forteckning_lan_{income_year}.pdf")
