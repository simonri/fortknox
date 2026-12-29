"""Starta aktiebolag (ports of src/app/api/formation/**/route.ts): the founder's
answers, the document package and the one approval after registration. Signed-in user, no company yet."""

from typing import Annotated, Any

from fastapi import Request
from pydantic import ConfigDict
from starlette.responses import Response

from api.common.dates import today_iso_stockholm
from api.common.file_response import file_response
from api.common.invariants.uuid import is_uuid
from api.common.invariants.zod import SaneIsoDateSchema as SaneIsoDate
from api.common.port_stub import PortStub
from api.common.refusal import coded_refusal
from api.common.zod import OMIT, ZBool, ZNumber, ZodModel, ZString, max_len, min_len, trim
from api.companies.http import RouteUser
from api.corporate.formation import docx, pdf, setup, start_company_skill
from api.corporate.formation.answers import FormationAnswersSchema, empty_answers
from api.corporate.formation.documents import bolaget_md
from api.corporate.formation.documents import service as documents
from api.corporate.formation.documents.catalog import FORMATION_CATALOG
from api.corporate.formation.documents.context import DocumentContext
from api.corporate.formation.flags import shareholder_agreement_enabled
from api.corporate.formation.route import FormationRouteContext, formation_route
from api.corporate.formation.store import (
  FormationStateError,
  create_formation,
  current_formation,
  get_formation,
  is_ready,
  mark_submitted,
  open_answers,
  parse_stored_answers,
  save_answers,
  to_view,
)
from api.corporate.http import data_response, read_body
from api.corporate.router import router
from api.integrations.catalog import configured_extension_ids
from api.models.corporate import CompanyFormation, CompanyFormationStatus
from api.postgres import DBSession
from api.reports.zip_writer import ZipEntry, write_zip
from api.transactions.search_params import search_param
from api.workspace import acceptance

_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


@router.get("/formation", summary="The signed-in user's current company formation, or null", response_model=None)
async def get_current_formation(session: DBSession, route_user: RouteUser) -> Response:
  async def handler(ctx: FormationRouteContext) -> Response:
    formation = await current_formation(ctx.session, ctx.user.id)
    return data_response(to_view(formation) if formation else None)

  return await formation_route("formation.get", session, route_user, handler)


@router.get("/formation/page", summary="What the start-a-company page opens on", response_model=None)
async def get_formation_page(session: DBSession, route_user: RouteUser) -> Response:
  """The reads of src/app/starta-bolag/page.tsx and its layout: the current formation, whether the company lookup and the
  shareholder agreement are on, and the terms a new signup still has to accept."""

  async def handler(ctx: FormationRouteContext) -> Response:
    formation = await current_formation(ctx.session, ctx.user.id)
    try:
      accepted = await acceptance.read_acceptance_state(ctx.session, ctx.user.id)
    except PortStub:  # Until workspace.api.02 ports it, as in the dashboard context.
      accepted = None
    return data_response(
      {
        "formation": to_view(formation) if formation else None,
        "tic_enabled": "tic" in configured_extension_ids(),
        "shareholder_agreement": shareholder_agreement_enabled(),
        "acceptance": accepted,
      }
    )

  return await formation_route("formation.page", session, route_user, handler)


class CreateFormationBody(ZodModel):
  answers: FormationAnswersSchema = OMIT


@router.post("/formation", summary="Start a company formation", status_code=201, response_model=None)
async def start_formation(request: Request, session: DBSession, route_user: RouteUser) -> Response:
  """Answers the current one when it already exists, so a double click never makes two."""

  async def handler(ctx: FormationRouteContext) -> Response:
    body = await read_body(request, CreateFormationBody)
    if isinstance(body, Response):
      return body
    existing = await current_formation(ctx.session, ctx.user.id)
    if existing and existing.status != CompanyFormationStatus.SET_UP:
      return data_response(to_view(existing))
    answers = body.get("answers") or empty_answers()
    if not answers["contact"]["email"] and ctx.user.email:
      answers = {**answers, "contact": {**answers["contact"], "email": ctx.user.email}}
    return data_response(to_view(await create_formation(ctx.session, ctx.user.id, answers)), 201)

  return await formation_route("formation.create", session, route_user, handler)


class SaveAnswersBody(ZodModel):
  answers: FormationAnswersSchema


@router.put("/formation/{formation_id}", summary="Save the formation's answers (autosave from the interview)", response_model=None)
async def save_formation(request: Request, session: DBSession, route_user: RouteUser, formation_id: str) -> Response:
  async def handler(ctx: FormationRouteContext) -> Response:
    if not is_uuid(formation_id):
      raise FormationStateError("FORMATION_NOT_FOUND")
    body = await read_body(request, SaveAnswersBody)
    if isinstance(body, Response):
      return body
    return data_response(to_view(await save_answers(ctx.session, ctx.user.id, formation_id, body["answers"])))

  return await formation_route("formation.save", session, route_user, handler)


class SubmittedBody(ZodModel):
  deed_date: SaneIsoDate


@router.post("/formation/{formation_id}/submitted", summary="Every founder has signed and the application is sent in", response_model=None)
async def submit_formation(request: Request, session: DBSession, route_user: RouteUser, formation_id: str) -> Response:
  """The deed date becomes the date of the first aktiebok entries; it can never be in the future."""

  async def handler(ctx: FormationRouteContext) -> Response:
    body = await read_body(request, SubmittedBody)
    if isinstance(body, Response):
      return body
    if body["deed_date"] > today_iso_stockholm():
      raise coded_refusal("FORMATION_DEED_DATE_INVALID", "The deed date is not a date or lies in the future.")
    return data_response(to_view(await mark_submitted(ctx.session, ctx.user.id, formation_id, body["deed_date"])))

  return await formation_route("formation.submitted", session, route_user, handler)


class _LookupAddress(ZodModel):
  street: Annotated[ZString, max_len(300)]
  postalCode: Annotated[ZString, max_len(20)]
  city: Annotated[ZString, max_len(120)]


class _LookupRegistration(ZodModel):
  model_config = ConfigDict(extra="allow")

  fTax: ZBool | None = None
  vat: ZBool | None = None


class FormationLookupSchema(ZodModel):
  """What the company lookup answered, passed on as it is (.passthrough())."""

  model_config = ConfigDict(extra="allow")

  companyName: Annotated[ZString, max_len(300)]
  isCeased: ZBool = OMIT
  address: _LookupAddress | None = None
  registration: _LookupRegistration = OMIT
  legalEntityType: Annotated[ZString, max_len(80)] | None = None
  registrationDate: ZNumber | None = None


class FormationSetupBody(ZodModel):
  org_number: Annotated[ZString, min_len(10), max_len(13)]
  company_name: Annotated[ZString, trim(), min_len(1), max_len(200)]
  registration_date: SaneIsoDate
  beneficial_owners_confirmed: ZBool
  lookup: FormationLookupSchema | None = None


@router.post("/formation/{formation_id}/setup", summary="Create the registered company and set it up from the formation", response_model=None)
async def setup_formation(request: Request, session: DBSession, route_user: RouteUser, formation_id: str) -> Response:
  """The one approval after registration. Safe to repeat: a retry continues where an earlier run stopped, and a formation
  already set up answers its company."""

  async def handler(ctx: FormationRouteContext) -> Response:
    body = await read_body(request, FormationSetupBody)
    if isinstance(body, Response):
      return body
    input_: setup.SetupInput = {
      "orgNumber": body["org_number"],
      "companyName": body["company_name"],
      "registrationDate": body["registration_date"],
      "beneficialOwnersConfirmed": body["beneficial_owners_confirmed"],
      "lookup": body.get("lookup"),
    }
    result = await setup.run_formation_setup(
      ctx.session, user_id=ctx.user.id, formation_id=formation_id, input_=input_, log=ctx.log, today=today_iso_stockholm()
    )
    return data_response({"company_id": result["companyId"]})

  return await formation_route("formation.setup", session, route_user, handler)


async def _ready_formation(ctx: FormationRouteContext, formation_id: str) -> CompanyFormation:
  formation = await get_formation(ctx.session, ctx.user.id, formation_id)
  if formation is None:
    raise FormationStateError("FORMATION_NOT_FOUND")
  if not is_ready(formation):
    raise FormationStateError("FORMATION_INCOMPLETE")
  return formation


def _document_context(formation: CompanyFormation) -> DocumentContext:
  return {"today": today_iso_stockholm(), "deedDate": formation.deed_date.isoformat() if formation.deed_date else None, "registration": None}


@router.get("/formation/{formation_id}/skill", summary="The start-company skill for the founder's own AI assistant", response_model=None)
async def get_formation_skill(session: DBSession, route_user: RouteUser, formation_id: str) -> Response:
  """As a folder in a zip: the skill itself and bolaget.md with this formation's answers, personnummer masked. Claude and other
  assistants install a skill from such a folder."""

  async def handler(ctx: FormationRouteContext) -> Response:
    formation = await _ready_formation(ctx, formation_id)
    skill = start_company_skill.read_start_company_skill()
    folder = start_company_skill.SKILL_DIR
    bolaget = bolaget_md.build_bolaget_markdown(open_answers(parse_stored_answers(formation.answers)), _document_context(formation))
    entries = [ZipEntry(f"{folder}/SKILL.md", skill), ZipEntry(f"{folder}/bolaget.md", bolaget.encode())]
    content = b"".join([chunk async for chunk in write_zip(entries)])
    return file_response(content, filename=f"{folder}.zip", content_type="application/zip", cache_control="private, no-store")

  return await formation_route("formation.skill", session, route_user, handler)


def _offered(slug: str, file_format: str, answers: dict[str, Any]) -> bool:
  entry = next((d for d in FORMATION_CATALOG if d.slug == slug), None)
  if entry is None or file_format not in entry.formats or not entry.available(answers):
    return False
  return slug != "aktieagaravtal" or shareholder_agreement_enabled()


@router.get("/formation/{formation_id}/documents/{slug}", summary="One document of the formation package", response_model=None)
async def get_formation_document(request: Request, session: DBSession, route_user: RouteUser, formation_id: str, slug: str) -> Response:
  """?format=pdf|docx: built from the founder's answers on every request (nothing is stored before the company exists). The
  package is free; a formation whose answers still break a rule is refused."""

  async def handler(ctx: FormationRouteContext) -> Response:
    file_format = "docx" if search_param(request, "format") == "docx" else "pdf"
    formation = await _ready_formation(ctx, formation_id)
    answers = open_answers(parse_stored_answers(formation.answers))
    if not _offered(slug, file_format, answers):
      raise coded_refusal("FORMATION_DOCUMENT_UNAVAILABLE", f"No {file_format} document {slug} for this formation.")
    doc = documents.build_formation_document(slug, answers, _document_context(formation))
    if doc is None:
      raise coded_refusal("FORMATION_DOCUMENT_UNAVAILABLE", f"No document {slug} for this formation.")
    if file_format == "docx":
      return file_response(await docx.render_docx(doc), filename=f"{doc['slug']}.docx", content_type=_DOCX, cache_control="private, no-store")
    return file_response(await pdf.render_formation_pdf(doc), filename=f"{doc['slug']}.pdf", content_type="application/pdf", cache_control="private, no-store")

  return await formation_route("formation.document", session, route_user, handler)
