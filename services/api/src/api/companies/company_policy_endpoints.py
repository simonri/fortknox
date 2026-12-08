"""Company policy and choice routes (tenancy.api.05):

  GET/PATCH  /company/accounting-policies                    the K3 punkt 18.7 model (closing's development-model)
  GET/PATCH  /settings/data-sharing                          the company's data choices (workspace's store)
  POST       /settings/registered-office/from-register       ask the register for a missing säte
  GET/PUT    /settings/skattekonto-account                   the skattekonto's ledger account (PH 175)
  POST       /settings/skattekonto-account/transfer-draft    a draft moving the balance left on the previous account
  POST       /packages/{package_id}                          the Anpassa page's switch for one package (agent's ops)
  GET        /settings/anpassa                               the Anpassa page's packages (tenancy.web.08, its server half)

The owners' services are stubs until they land (stubs/tenancy.csv); the routes keep Accounted's wrappers, statuses
and envelopes.
"""

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import ConfigDict
from starlette.responses import Response

from api.accounts.ops import LedgerOperationContext
from api.agent import service as agent
from api.closing import service as closing
from api.common.api_schemas.settings import SetSkattekontoAccountSchema, SkattekontoTransferDraftSchema
from api.common.api_schemas.tail import PackageSwitchBodySchema
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, RefineCtx, ZBool, ZodModel, zod_refine
from api.companies.modules.capabilities import CompanyCapabilities, PackageCapability, load_company_capabilities
from api.companies.registered_office import fill_registered_office_from_registry
from api.companies.router import router
from api.skatteverket import service as skatteverket
from api.workspace import service as workspace

# ── /company/accounting-policies ─────────────────────────────────────────────────────────────────────────────


@router.get("/company/accounting-policies", summary="The company's accounting policies", response_model=None)
@with_route_context("company.accounting_policies.get")
async def get_accounting_policies(ctx: RouteContext) -> Response:
  """The accounting policies the books depend on: today the model for internally generated intangible assets under
  K3 (punkt 18.7)."""
  try:
    current = await closing.get_development_model(ctx.session, ctx.company_id)
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": {"development_expenditure_model": current["model"]}})


@router.patch("/company/accounting-policies", summary="Choose the development expenditure model", response_model=None)
@with_route_context("company.accounting_policies.update", require_admin=True)
async def update_accounting_policies(request: Request, ctx: RouteContext) -> Response:
  """set_development_expenditure_model writes it for an owner or admin and records the change in audit_log, so the
  route asks for an admin."""
  try:
    body = await validate_body(request, closing.DevelopmentModelSchema)
  except ValidationFailed as failed:
    return failed.response
  try:
    model = await closing.set_development_model(ctx.session, ctx.company_id, body.development_expenditure_model, user_id=ctx.user.id)
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": {"development_expenditure_model": model}})


# ── /settings/data-sharing ───────────────────────────────────────────────────────────────────────────────────


class DataSharingPatchSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  ai: ZBool = OMIT
  pooling: ZBool = OMIT
  contribution: ZBool = OMIT

  @zod_refine
  def _at_least_one(self) -> "DataSharingPatchSchema":
    ctx = RefineCtx()
    if not self.model_fields_set:
      ctx.add("At least one choice is required")
    ctx.done()
    return self


def _switch_on_blocked(capabilities: CompanyCapabilities, pkg: PackageCapability) -> str | None:
  if not pkg["switchable"]:
    return None
  refusal = agent.switch_on_refusal(capabilities, pkg["id"])
  return refusal["code"] if refusal else None


@router.get("/settings/anpassa", summary="The Anpassa page's packages", response_model=None)
@with_route_context("settings.anpassa.read")
async def get_anpassa(ctx: RouteContext) -> Response:
  """The server half of src/app/(dashboard)/settings/anpassa/page.tsx (tenancy.web.08): every package with its status
  and whether its switch would be refused, read from the same resolved capabilities the menu reads, with the open
  obligations of a switched-off package. A capability read that fails answers `packages: null` (the page's
  `.catch(() => null)`), which the page renders as its retry state."""
  try:
    capabilities = await load_company_capabilities(ctx.session, ctx.company_id)
  except Exception:
    capabilities = None
  if not capabilities:
    return JSONResponse({"data": {"profileNameSv": "", "profileName": "", "packages": None}})
  packages = [
    {
      "id": pkg["id"],
      "switchable": pkg["switchable"],
      "availability": pkg["availability"],
      "switchedOff": "turned_off_by_company" in pkg["reasons"] or "off_in_profile" in pkg["reasons"],
      "openObligations": list(pkg["open_obligations"]),
      "switchOnBlocked": _switch_on_blocked(capabilities, pkg),
    }
    for pkg in capabilities["packages"]
  ]
  return JSONResponse({"data": {"profileNameSv": capabilities["profile"]["name_sv"], "profileName": capabilities["profile"]["name"], "packages": packages}})


@router.get("/settings/data-sharing", summary="The company's data choices", response_model=None)
@with_route_context("settings.data_sharing.read")
async def get_data_sharing(ctx: RouteContext) -> Response:
  """The company's data choices (Inställningar, Datadelning och AI): AI processing, pooled anonymous patterns,
  content contribution. Every member reads them."""
  return JSONResponse({"data": await workspace.read_company_data_choices(ctx.session, ctx.company_id)})


@router.patch("/settings/data-sharing", summary="Change the company's data choices", response_model=None)
@with_route_context("settings.data_sharing.update", require_admin=True)
async def update_data_sharing(request: Request, ctx: RouteContext) -> Response:
  """Owners and admins change them (set_company_data_choice asks the same predicate again). Each change is a
  company_capability_config row with who decided and a dated line in behandlingshistorik. Browser-only: what a company
  lets us do with its data is decided by a person, never an agent."""
  try:
    body = await validate_body(request, DataSharingPatchSchema)
  except ValidationFailed as failed:
    return failed.response
  for choice in workspace.DATA_CHOICES:
    if choice not in body.model_fields_set:
      continue
    result = await workspace.set_company_data_choice(
      ctx.session, company_id=ctx.company_id, choice=choice, enabled=getattr(body, choice), decided_by=ctx.user.id, actor_type="user"
    )
    if not result.ok:
      return error_response_from_code("FORBIDDEN", ctx.log, request_id=ctx.request_id, reason=result.code)
  return JSONResponse({"data": await workspace.read_company_data_choices(ctx.session, ctx.company_id)})


# ── /settings/registered-office/from-register ─────────────────────────────────────────────────────────────────

REGISTER_ANSWER_DEADLINE_MS = 3_000
"""The annual report page holds its first paint for this answer, so the register gets less time here than at company
creation. A register that has not answered by then counts as having no answer: the page asks again next visit."""


@router.post("/settings/registered-office/from-register", summary="Fill a missing säte from the register", response_model=None)
@with_route_context("settings.registered_office_from_register", require_admin=True)
async def registered_office_from_register(ctx: RouteContext) -> Response:
  """Asks the register for the company's säte when it has none, and stores the answer. Never replaces a stored säte,
  and answers 200 with what happened (present, filled, not_found, not_saved): the register having no answer is an
  outcome here, not an error. Owner and admin only, like every write to company_settings."""
  fill = await fill_registered_office_from_registry(ctx.session, ctx.company_id, deadline_ms=REGISTER_ANSWER_DEADLINE_MS)
  if fill.status != "present":
    ctx.log.info("registered office asked from the register", status=fill.status)
  data: dict[str, str] = {"status": fill.status}
  if fill.registered_office is not None:
    data["registered_office"] = fill.registered_office
  return JSONResponse({"data": data})


# ── /settings/skattekonto-account ────────────────────────────────────────────────────────────────────────────


def _operation_context(ctx: RouteContext) -> LedgerOperationContext:
  return LedgerOperationContext(session=ctx.session, company_id=ctx.company_id, log=ctx.log, user_id=ctx.user.id)


def _outcome_response(outcome: object, ctx: RouteContext, *, status: int = 200) -> Response:
  if not getattr(outcome, "ok", False):
    return agent.session_failure_response(outcome, ctx.log, ctx.request_id)
  if getattr(outcome, "dry_run", False):
    return JSONResponse({"data": getattr(outcome, "preview", None)})
  return JSONResponse({"data": getattr(outcome, "data", None)}, status_code=status)


@router.get("/settings/skattekonto-account", summary="The skattekonto's ledger account", response_model=None)
@with_route_context("settings.skattekonto_account.get")
async def get_skattekonto_account(request: Request, ctx: RouteContext) -> Response:
  """The skattekonto's ledger account (PH 175): what every skattekonto reader uses now, the stored choice, the
  accounts the legal form may choose, what the books suggest, and the balance on each choosable account.
  ?view=account answers the account alone, for pages that only label or preview with it (one read, no balances)."""
  if request.query_params.get("view") == "account":
    return JSONResponse({"data": {"account": await skatteverket.resolve_skattekonto_account(ctx.session, ctx.company_id)}})
  return _outcome_response(await skatteverket.get_skattekonto_account_state(_operation_context(ctx)), ctx)


@router.put("/settings/skattekonto-account", summary="Choose the skattekonto's ledger account", response_model=None)
@with_route_context("settings.skattekonto_account.update", require_admin=True)
async def set_skattekonto_account(request: Request, ctx: RouteContext) -> Response:
  """Store the choice (owners and admins: a company setting). 2012 only for an enskild firma; the account is added to
  the chart when missing. Nothing in the ledger moves: the answer says what is left on the previous account, and
  POST .../transfer-draft drafts the transfer for the user to post."""
  try:
    body = await validate_body(request, SetSkattekontoAccountSchema)
  except ValidationFailed as failed:
    return failed.response
  return _outcome_response(await skatteverket.set_skattekonto_account(_operation_context(ctx), body.account), ctx)


@router.post("/settings/skattekonto-account/transfer-draft", summary="Draft the skattekonto balance transfer", response_model=None)
@with_route_context("settings.skattekonto_account.transfer_draft", require_write=True)
async def skattekonto_transfer_draft(request: Request, ctx: RouteContext) -> Response:
  """After the skattekonto account changed (PH 175): one DRAFT verifikat that moves the balance left on the previous
  account to the current one. Never posted here: the user reviews and posts it like any draft."""
  try:
    body = await validate_body(request, SkattekontoTransferDraftSchema)
  except ValidationFailed as failed:
    return failed.response
  input_ = {"entry_date": body.entry_date} if "entry_date" in body.model_fields_set else {}
  return _outcome_response(await skatteverket.create_skattekonto_transfer_draft(_operation_context(ctx), input_), ctx, status=201)


# ── /packages/{package_id} ───────────────────────────────────────────────────────────────────────────────────


@router.post("/packages/{package_id}", summary="Switch a package on or off", response_model=None)
@with_route_context("packages.switch", require_write=True)
async def switch_package(request: Request, ctx: RouteContext, package_id: str) -> Response:
  """The Anpassa page's switch for one package. {enabled, dry_run: true} answers the dry run of packages.enable or
  packages.disable: for switching off, what is still open and will keep the package winding down; for switching on, a
  refusal when the plan, the country or the legal form does not offer it. Without dry_run it stages enable_package or
  disable_package as the signed-in user and answers the pending operation; the page then approves it through POST
  /pending-operations/{id}/commit, where set_company_package_choice re-checks that the approver is an owner or admin."""
  if package_id not in agent.SWITCHABLE_PACKAGE_IDS:
    return error_response_from_code("PACKAGE_NOT_SWITCHABLE", ctx.log, request_id=ctx.request_id)
  try:
    body = await validate_body(request, PackageSwitchBodySchema)
  except ValidationFailed as failed:
    return failed.response
  dry_run = "dry_run" in body.model_fields_set and body.dry_run is True

  op = agent.PACKAGES_ENABLE if body.enabled else agent.PACKAGES_DISABLE
  op_ctx = _operation_context(ctx)
  input_ = {"package_id": package_id}

  if dry_run:
    preview = await op.run(op_ctx, input_, dry_run=True)
    if not preview.ok:
      return agent.session_failure_response(preview, ctx.log, ctx.request_id)
    return JSONResponse({"data": preview.preview if preview.dry_run else {}})

  staged = await agent.stage_operation(op, op_ctx, input_, {"type": "user", "label": ctx.user.email}, dry_run=False)
  if not staged["ok"]:
    return agent.session_failure_response(staged["outcome"], ctx.log, ctx.request_id)
  plan = staged["plan"]
  if staged["dryRun"]:
    return JSONResponse({"data": {"preview": plan["preview"]}})
  return JSONResponse(
    {
      "data": {
        "pending_operation_id": staged["row"]["id"],
        "operation_type": plan["pendingType"],
        "title": plan["title"],
        "preview": plan["preview"],
      }
    }
  )
