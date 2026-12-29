"""The registers' routes (ports of src/app/api/bolaget/{aktiebok,aktiebrev,beneficial-owners,holders,people,roles,settings,
share-classes,share-register,signatory-rules}/**/route.ts): the aktiebok (ABL 5-6 kap.), styrelse and firmateckning
(ABL 8 kap.) and verkliga huvudmän (LRVH). Behind the 'registers' gate; an owner or admin writes."""

from typing import Annotated, Any, cast, get_args

from fastapi import Request
from pydantic import AfterValidator
from starlette.responses import Response

from api.agent.bolaget_inputs import (
  BeneficialOwnersConfirmIn,
  CompanyRoleCreateIn,
  CompanyRoleEndBody,
  ShareClassCreateIn,
  ShareClassPatchBody,
  ShareEventIn,
  SignatoryRuleSetIn,
)
from api.common.api_schemas._shared import literal_or
from api.common.dates import today_iso_stockholm
from api.common.invariants.zod import SaneIsoDateSchema as SaneIsoDate
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import OMIT, ZBool, ZInt, ZString, email, gte, js_trim, max_len, min_len, regex, run_checks, trim
from api.corporate import beneficial_owners, csv_export, pdf, pdf_data, people, register_state, roles, share_register, view
from api.corporate import service as corporate
from api.corporate.csv_export import AktiebokCsvView
from api.corporate.http import (
  csv_response,
  data_response,
  is_dry_run,
  malformed_as_of,
  outcome_response,
  pdf_response,
  read_as_of,
  read_body,
  refusal,
  safe_name,
)
from api.corporate.router import router
from api.corporate.session import bolaget_gate_response, caller_is_company_admin, company_for_pdf, operation_context
from api.corporate.strict import StrictBody
from api.parties.collation import sv_key
from api.transactions.search_params import search_param

_CSV_VIEWS = get_args(AktiebokCsvView.__value__)


async def _is_admin(ctx: RouteContext) -> bool:
  return await caller_is_company_admin(ctx.session, ctx.user.id, ctx.company_id, ctx.role)


async def _identities(ctx: RouteContext, is_admin: bool, party_ids: list[str]) -> dict[str, str] | None:
  """The full personnummer an owner or admin prints (ABL 5:5); None for everyone else, who gets them masked."""
  return await people.load_full_identity(ctx.session, ctx.company_id, party_ids) if is_admin else None


@router.get("/bolaget/aktiebok/export", summary="The aktiebok printout as of a date, as PDF or CSV", response_model=None)
@with_route_context("bolaget.aktiebok_export")
async def export_aktiebok(request: Request, ctx: RouteContext) -> Response:
  """?format=pdf|csv&as_of=&view=: the full history appended (ABL 5:10, 7:28), or CSV (view shares, holders or history).
  An owner or admin gets the full personnummer the aktiebok must hold (5:5); everyone else masked."""
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  file_format = search_param(request, "format")
  file_format = "pdf" if file_format is None else file_format
  csv_view = search_param(request, "view")
  csv_view = "shares" if csv_view is None else csv_view
  if malformed_as_of(request) or file_format not in ("pdf", "csv") or csv_view not in _CSV_VIEWS:
    return refusal(ctx, "VALIDATION_ERROR")
  op, as_of = operation_context(ctx), read_as_of(request)
  data = await share_register.load_share_register_data(op, as_of)
  company_roles = await corporate.load_roles(op, as_of)
  company = await company_for_pdf(ctx.session, ctx.company_id)
  full = await _identities(ctx, await _is_admin(ctx), list(data["parties"]))
  printout = pdf_data.build_aktiebok_pdf_data(data, company_roles, company, full_personnummer=full, generated_at=today_iso_stockholm())
  name = f"Aktiebok_{data['as_of']}"
  if file_format == "csv":
    return csv_response(csv_export.aktiebok_csv(printout, cast(AktiebokCsvView, csv_view)), f"{name}_{csv_view}.csv")
  return pdf_response(await pdf.render_aktiebok_pdf(printout), f"{name}.pdf")


@router.get("/bolaget/aktiebrev/{event_id}", summary="The printable aktiebrev of an 'aktiebrev issued' entry", response_model=None)
@with_route_context("bolaget.aktiebrev_pdf")
async def get_aktiebrev(ctx: RouteContext, event_id: str) -> Response:
  """ABL 6:2: the holder on the issue date, the share numbers, the class and its förbehåll, with the board's printed names
  (6:3). 404 for any other entry."""
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  op = operation_context(ctx)
  data = await share_register.load_share_register_data(op, None)
  company_roles = await corporate.load_roles(op, None)
  company = await company_for_pdf(ctx.session, ctx.company_id)
  event = next((e for e in data["events"] if e["id"] == event_id), None)
  if event is None:
    return refusal(ctx, "NOT_FOUND")
  # The register as it stood when the aktiebrev was entered: later entries of the same day do not count; corrections always do.
  on_issue = register_state.replay_share_register(
    [e for e in data["events"] if e["kind"] == "rattelse" or e["event_date"] < event["event_date"] or e["event_number"] <= event["event_number"]],
    event["event_date"],
  )
  full = await _identities(ctx, await _is_admin(ctx), list(data["parties"]))
  brev = pdf_data.build_aktiebrev_data(event, data, on_issue, company_roles, company, full)
  if brev is None:
    return refusal(ctx, "NOT_FOUND")
  return pdf_response(await pdf.render_aktiebrev_pdf(brev), f"Aktiebrev_{brev['number']}.pdf")


@router.get("/bolaget/beneficial-owners", summary="Verkliga huvudmän: the proposal, the confirmed set and the assessments", response_model=None)
@with_route_context("bolaget.beneficial_owners")
async def get_beneficial_owners(request: Request, ctx: RouteContext) -> Response:
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  if malformed_as_of(request):
    return refusal(ctx, "VALIDATION_ERROR", {"field": "as_of"})
  return data_response(await beneficial_owners.load_beneficial_owner_view(operation_context(ctx), read_as_of(request)))


@router.post("/bolaget/beneficial-owners/assessments", summary="Record the assessment of verkliga huvudmän", status_code=201, response_model=None)
@with_route_context("bolaget.beneficial_owners_confirm", require_admin=True)
async def confirm_beneficial_owners(request: Request, ctx: RouteContext) -> Response:
  """The LRVH 2:1 assessment; a changed set adds the Bolagsverket filing deadline."""
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  body = await read_body(request, BeneficialOwnersConfirmIn)
  if isinstance(body, Response):
    return body
  outcome = await beneficial_owners.confirm_beneficial_owners(operation_context(ctx), body, dry_run=False)
  return outcome_response(outcome, ctx, status_code=201)


@router.get("/bolaget/holders/{party_id}/extract", summary="One holder's extract of the aktiebok as a PDF", response_model=None)
@with_route_context("bolaget.holder_extract")
async def get_holder_extract(request: Request, ctx: RouteContext, party_id: str) -> Response:
  """Their shares on the date (?as_of=) and every entry that names them. 404 for a party the register does not name."""
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  if malformed_as_of(request):
    return refusal(ctx, "VALIDATION_ERROR", {"field": "as_of"})
  data = await share_register.load_share_register_data(operation_context(ctx), read_as_of(request))
  company = await company_for_pdf(ctx.session, ctx.company_id)
  full = await _identities(ctx, await _is_admin(ctx), [party_id])
  extract = pdf_data.build_holder_extract_data(data, party_id, company, full_personnummer=full, generated_at=today_iso_stockholm())
  if extract is None:
    return refusal(ctx, "BOLAGET_PARTY_NOT_FOUND")
  name = safe_name(extract["holder"]["name"])[:40]
  return pdf_response(await pdf.render_holder_extract_pdf(extract), f"Aktiebok_utdrag_{name}_{data['as_of']}.pdf")


def _email(value: str) -> str:
  return str(run_checks(js_trim(value), email(), max_len(254)))


class PersonBody(StrictBody):
  # The name the registers print, and a company's organisationsnummer.
  name: Annotated[ZString, trim(), min_len(1), max_len(200)] = OMIT
  org_number: Annotated[ZString, trim(), max_len(20)] | None = None
  personnummer: Annotated[ZString, trim(), max_len(20)] | None = None
  birth_date: SaneIsoDate | None = None
  foreign_id: Annotated[ZString, trim(), max_len(64)] | None = None
  address_line1: Annotated[ZString, trim(), max_len(200)] | None = None
  address_line2: Annotated[ZString, trim(), max_len(200)] | None = None
  postal_code: Annotated[ZString, trim(), max_len(20)] | None = None
  city: Annotated[ZString, trim(), max_len(100)] | None = None
  country: Annotated[ZString, trim(), regex(r"^[A-Za-z]{2}$")] | None = None
  # Untrimmed for the union: only a literal '' clears the address, a blank string is no email.
  email: Annotated[ZString, AfterValidator(literal_or(_email))] | None = None
  phone: Annotated[ZString, trim(), max_len(40)] | None = None


@router.patch("/bolaget/people/{party_id}", summary="The name, identity and postal address the aktiebok prints for a holder", response_model=None)
@with_route_context("bolaget.person_update", require_admin=True)
async def update_person(request: Request, ctx: RouteContext, party_id: str) -> Response:
  """ABL 5:5. The personnummer is stored encrypted with a keyed HMAC and answered masked; this is the only door that takes
  one (never v1 or MCP). A changed name or organisationsnummer of a party the aktiebok names is entered in the register by
  the database as a dated note, and a replaced identity number or address is kept (ABL 5:3, 5:9)."""
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  body = await read_body(request, PersonBody)
  if isinstance(body, Response):
    return body
  rename = {key: body[key] for key in ("name", "org_number") if key in body}
  particulars = {key: value for key, value in body.items() if key not in rename}
  op = operation_context(ctx)
  # Neither half is written when the other is refused: the name is checked first without being written, the particulars
  # are saved (a personnummer is validated there), and the name is written last.
  if rename:
    checked = await people.rename_register_party(op, party_id, rename, dry_run=True)
    if not checked.ok:
      return outcome_response(checked, ctx)
  outcome = await people.save_person_private(ctx.session, ctx.company_id, party_id, particulars)
  if not outcome.ok:
    return refusal(ctx, outcome.code or "UNKNOWN_ERROR")
  if rename:
    renamed = await people.rename_register_party(op, party_id, rename)
    if not renamed.ok:
      return outcome_response(renamed, ctx)
  return data_response({"party_id": party_id, "personnummer_masked": outcome.data["personnummer_masked"]})


@router.get("/bolaget/roles", summary="Styrelse, VD and revisor over time, and the firmateckning", response_model=None)
@with_route_context("bolaget.roles")
async def list_roles(request: Request, ctx: RouteContext) -> Response:
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  if malformed_as_of(request):
    return refusal(ctx, "VALIDATION_ERROR", {"field": "as_of"})
  return data_response(view.roles_view(await corporate.load_roles(operation_context(ctx), read_as_of(request))))


@router.post("/bolaget/roles", summary="Add a role from a date", status_code=201, response_model=None)
@with_route_context("bolaget.role_create", require_admin=True)
async def create_role(request: Request, ctx: RouteContext) -> Response:
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  body = await read_body(request, CompanyRoleCreateIn)
  if isinstance(body, Response):
    return body
  outcome = await roles.add_company_role(
    operation_context(ctx),
    {
      "party": {key: body.get(key) for key in ("party_id", "name", "kind", "org_number")},
      "role": body["role"],
      "valid_from": body["valid_from"],
      "registered_at": body.get("registered_at"),
      "source": "decision" if body.get("decision_id") else "person",
      "decision_id": body.get("decision_id"),
    },
    dry_run=False,
  )
  return outcome_response(outcome, ctx, status_code=201)


@router.post("/bolaget/roles/{role_id}/end", summary="End a role on its last day", response_model=None)
@with_route_context("bolaget.role_end", require_admin=True)
async def end_role(request: Request, ctx: RouteContext, role_id: str) -> Response:
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  body = await read_body(request, CompanyRoleEndBody)
  if isinstance(body, Response):
    return body
  input_ = {"company_role_id": role_id, "valid_to": body["valid_to"], "reason": body.get("end_reason")}
  return outcome_response(await roles.end_company_role(operation_context(ctx), input_, dry_run=False), ctx)


class SettingsBody(StrictBody):
  is_avstamningsbolag: ZBool


@router.patch("/bolaget/settings", summary="Mark the company an avstämningsbolag, or not", response_model=None)
@with_route_context("bolaget.settings_update", require_admin=True)
async def update_bolaget_settings(request: Request, ctx: RouteContext) -> Response:
  """The central securities depository then keeps the aktiebok (ABL 5:11-12) and this register takes no entries; what is in
  it stays."""
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  body = await read_body(request, SettingsBody)
  if isinstance(body, Response):
    return body
  await share_register.set_avstamningsbolag(operation_context(ctx), body["is_avstamningsbolag"])
  return data_response({"is_avstamningsbolag": body["is_avstamningsbolag"]})


@router.post("/bolaget/share-classes", summary="Add a share class", status_code=201, response_model=None)
@with_route_context("bolaget.share_class_create", require_admin=True)
async def create_share_class(request: Request, ctx: RouteContext) -> Response:
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  body = await read_body(request, ShareClassCreateIn)
  if isinstance(body, Response):
    return body
  outcome = await corporate.create_share_class(operation_context(ctx), body, dry_run=False)
  return outcome_response(outcome, ctx, status_code=201, warnings=True)


@router.patch("/bolaget/share-classes/{share_class_id}", summary="Change a class's name, votes or förbehåll", response_model=None)
@with_route_context("bolaget.share_class_update", require_admin=True)
async def update_share_class(request: Request, ctx: RouteContext, share_class_id: str) -> Response:
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  body = await read_body(request, ShareClassPatchBody)
  if isinstance(body, Response):
    return body
  outcome = await share_register.update_share_class(operation_context(ctx), share_class_id, body, dry_run=False)
  return outcome_response(outcome, ctx, warnings=True)


def _without_particulars(person: Any) -> dict[str, Any]:
  return {**person, "address": None, "email": None, "birth_date": None}


@router.get("/bolaget/share-register", summary="The Aktiebok page in one read", response_model=None)
@with_route_context("bolaget.share_register")
async def get_share_register(request: Request, ctx: RouteContext) -> Response:
  """The register as of the date (?as_of=), every entry, the roles (for the ABL 8:45 flags) and every person and company the
  registers name, with masked identity. Never a full personnummer.

  The postal address, e-mail and birth date of the people go to an owner or admin only: they fill in the form that keeps
  them. A member or viewer reads who holds what, which needs none of the three."""
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  if malformed_as_of(request):
    return refusal(ctx, "VALIDATION_ERROR", {"field": "as_of"})
  op, as_of = operation_context(ctx), read_as_of(request)
  data = await share_register.load_share_register_data(op, as_of)
  company_roles = await corporate.load_roles(op, as_of)
  is_admin = await _is_admin(ctx)
  parties = await people.load_register_parties(ctx.session, ctx.company_id, [*data["parties"], *(r["party_id"] for r in company_roles["roles"])])
  shown = [person if is_admin else _without_particulars(person) for person in parties.values()]
  by_name = await sv_key((person["name"] for person in shown), ctx.session)
  return data_response(
    {
      "register": view.share_register_view(data, company_roles),
      "events": view.share_events_view(data),
      "roles": view.roles_view(company_roles),
      "people": sorted(shown, key=lambda person: by_name(person["name"])),
      "can_print_full_identity": is_admin,
    }
  )


@router.post("/bolaget/share-register/events", summary="Add an aktiebok entry", status_code=201, response_model=None)
@with_route_context("bolaget.share_register_event_create", require_admin=True)
async def create_share_register_event(request: Request, ctx: RouteContext) -> Response:
  """?dry_run=true previews the holdings before and after."""
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  body = await read_body(request, ShareEventIn)
  if isinstance(body, Response):
    return body
  outcome = await share_register.register_share_event(operation_context(ctx), {**body, "created_via": "app"}, dry_run=is_dry_run(request))
  return outcome_response(outcome, ctx, status_code=201, warnings=True)


class RegisterSetupBody(StrictBody):
  expected_last_event_number: Annotated[ZInt, gte(0)] | None = None


@router.post("/bolaget/share-register/setup", summary="Take the aktiebok into use", response_model=None)
@with_route_context("bolaget.share_register_setup_complete", require_admin=True)
async def complete_share_register_setup(request: Request, ctx: RouteContext) -> Response:
  """Say that every share of the company is entered (?dry_run=true answers what the register holds and what the step means,
  and saves nothing). From then on an entry carries the day it is made and no opening holding is taken; the completion is
  entered in the register as a dated note. Done once."""
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  body = await read_body(request, RegisterSetupBody)
  if isinstance(body, Response):
    return body
  return outcome_response(await share_register.complete_share_register_setup(operation_context(ctx), body, dry_run=is_dry_run(request)), ctx)


@router.post("/bolaget/signatory-rules", summary="Set the firmateckning from a date", status_code=201, response_model=None)
@with_route_context("bolaget.signatory_rule_set", require_admin=True)
async def set_signatory_rule(request: Request, ctx: RouteContext) -> Response:
  if gate := await bolaget_gate_response(ctx, "registers"):
    return gate
  body = await read_body(request, SignatoryRuleSetIn)
  if isinstance(body, Response):
    return body
  input_ = {**body, "source": "decision" if body.get("decision_id") else "person"}
  return outcome_response(await roles.set_signatory_rule(operation_context(ctx), input_, dry_run=False), ctx, status_code=201)
