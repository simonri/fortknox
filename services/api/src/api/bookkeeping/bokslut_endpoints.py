"""The year-end routes of bookkeeping.api.13 on one räkenskapsår (ports of src/app/api/bookkeeping/fiscal-periods/[id]/):
arsredovisning/signatures/from-roles, arsredovisning/versions/[versionId]/signing-request, deferred-tax,
ef-declaration and its inputs, forenklat-arsbokslut and its PDF, opening-balance-review/sie-file, and reopen. The
statements, the declaration and the signing are the closing module's; the reopen is api.bookkeeping.fiscal_year_reopen."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import ConfigDict
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping import fiscal_year_reopen
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.router import router
from api.bookkeeping.rows import pg_error_code, pg_row, pg_value
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.closing import deferred_tax, forenklat_arsbokslut, ne_declaration_inputs
from api.closing import service as closing
from api.closing.deferred_tax import DeferredTaxAssessmentSchema
from api.closing.forenklat_arsbokslut import ForenklatArsbokslutInputsUpdateSchema
from api.closing.ne_declaration_inputs import NeDeclarationInputsSchema
from api.common.api_schemas.periods import EfDeclarationPreviewQuerySchema
from api.common.api_schemas.tail import FiscalYearReopenSchema
from api.common.errors import error_response_from_code
from api.common.file_response import file_response
from api.common.invariants.uuid import is_uuid
from api.common.js_error import UNDEFINED
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZBool, ZInt, ZodModel, ZString, gte, lte, max_len, safe_parse, trim, uuid, zod_output
from api.common.zod import email as zod_email
from api.corporate import service as corporate
from api.corporate.gate import bolaget_gate
from api.corporate.roster import RosterCandidate, roster_from_roles
from api.sie import service as sie

_P = "/bookkeeping/fiscal-periods/{period_id}"


def _data(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse({"data": pg_value(data)}, status_code=status_code)


def _error(ctx: RouteContext, code: str) -> Response:
  return error_response_from_code(code, ctx.log, request_id=ctx.request_id)


def _operation_context(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


async def _period(ctx: RouteContext, period_id: str, columns: str) -> dict[str, Any] | None:
  """The company's period, None when there is none. A read the database refuses (an id that is not a uuid, on the routes
  that do not check it) raises, as the TS threw its PostgREST error."""
  async with ctx.session.begin_nested():
    row = (
      (
        await ctx.session.execute(
          text(f"SELECT {columns} FROM fiscal_periods WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"), {"id": period_id, "c": ctx.company_id}
        )
      )
      .mappings()
      .one_or_none()
    )
  return pg_row(row) if row is not None else None


# ── arsredovisning/signatures/from-roles ─────────────────────────────────────────────────────────────────────────────


async def _roster_candidates(ctx: RouteContext, period_id: str) -> list[RosterCandidate]:
  roles = await corporate.load_roles(_operation_context(ctx), None)
  roster = await closing.list_signature_requests(ctx.session, ctx.company_id, period_id)
  pending = [r for r in roster if r["status"] == "pending" and r["annual_report_version_id"] is None]
  return roster_from_roles(roles, pending)


@router.get(f"{_P}/arsredovisning/signatures/from-roles", summary="The board members and VD not yet on the signer roster", response_model=None)
@with_route_context("period.arsredovisning_signatures_from_roles")
async def roster_candidates(ctx: RouteContext, period_id: str) -> Response:
  """In office per Styrelse och firmateckning. Outside the Bolaget rollout there is no register to read, so nobody is
  missing: an empty list. The årsredovisning page asks on every load and after every signer change, and as a 404 that
  was 120 failed requests a week (2026-11). The POST below still refuses."""
  if await bolaget_gate(ctx.session, ctx.company_id, "registers"):
    return _data({"candidates": []})
  return _data({"candidates": await _roster_candidates(ctx, period_id)})


@router.post(f"{_P}/arsredovisning/signatures/from-roles", summary='Add them to the roster ("Hämta från styrelsen")', response_model=None)
@with_route_context("period.arsredovisning_signatures_from_roles_add", require_write=True)
async def add_roster_candidates(ctx: RouteContext, period_id: str) -> Response:
  """Each through the roster's own rules."""
  if gate := await bolaget_gate(ctx.session, ctx.company_id, "registers"):
    return _error(ctx, gate)
  added = []
  for candidate in await _roster_candidates(ctx, period_id):
    outcome = await closing.add_arsredovisning_signatory(_operation_context(ctx), period_id, candidate, dry_run=False)
    if not outcome.ok:
      if outcome.code == "ARSREDOVISNING_SIGNER_ALREADY_EXISTS":
        continue
      return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
    if not outcome.dry_run:
      added.append(outcome.data)
  return _data({"added": added})


# ── arsredovisning/versions/{version_id}/signing-request ─────────────────────────────────────────────────────────────


class ArsredovisningSignerSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  signature_id: Annotated[ZString, uuid()]
  email: Annotated[ZString, trim(), zod_email(), max_len(254)] | None = None
  user_id: Annotated[ZString, uuid()] | None = None
  # The app's dialog only: locks the slot to this person's BankID.
  personal_number: Annotated[ZString, max_len(20)] | None = None


class ArsredovisningSigningRequestSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  signers: Annotated[list[ArsredovisningSignerSchema], max_len(20)]
  message: Annotated[ZString, max_len(1000)] | None = None
  expires_in_days: Annotated[ZInt, gte(1), lte(90)] | None = None
  send_email: ZBool = OMIT


@router.post(
  f"{_P}/arsredovisning/versions/{{version_id}}/signing-request",
  summary="Send the locked annual report version for BankID signing",
  status_code=201,
  response_model=None,
)
@with_route_context("arsredovisning.request_signatures", require_write=True)
async def request_arsredovisning_signatures(request: Request, ctx: RouteContext, period_id: str, version_id: str) -> Response:
  """To the board: the same service as the v1 operation arsredovisning.request-signatures, plus the optional
  personnummer lock only the app may set."""
  if not is_uuid(period_id) or not is_uuid(version_id):
    return _error(ctx, "NOT_FOUND")
  try:
    body = await validate_body(request, ArsredovisningSigningRequestSchema)
  except ValidationFailed as e:
    return e.response
  outcome = await closing.request_arsredovisning_signatures(
    _operation_context(ctx),
    {
      "fiscal_period_id": period_id,
      "version_id": version_id,
      "signers": [{k: getattr(s, k) for k in ("signature_id", "email", "user_id", "personal_number")} for s in body.signers],
      "message": body.message,
      "expires_in_days": body.expires_in_days,
      "send_email": body.send_email,
      "created_via": "app",
    },
    dry_run=False,
  )
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return _data(outcome.preview)
  return _data(outcome.data, 201)


# ── deferred-tax ─────────────────────────────────────────────────────────────────────────────────────────────────────


@router.get(f"{_P}/deferred-tax", summary="The uppskjuten skatt inputs and movements of a K3 year", response_model=None)
@with_route_context("period.deferred_tax.get", uuid_params={"period_id": "PERIOD_NOT_FOUND"})
async def get_deferred_tax(ctx: RouteContext, period_id: str) -> Response:
  """K3 kap. 29: the year's inputs, and its movements on 2240/1370 and per kind of temporary difference."""
  if not await _period(ctx, period_id, "id"):
    return _error(ctx, "PERIOD_NOT_FOUND")
  assessment = await deferred_tax.load_deferred_tax_assessment(ctx.session, ctx.company_id, period_id)
  movements = await deferred_tax.deferred_tax_movements(ctx.session, ctx.company_id, period_id)
  return _data({"assessment": assessment, "movements": movements})


@router.put(f"{_P}/deferred-tax", summary="Save the uppskjuten skatt inputs", response_model=None)
@with_route_context("period.deferred_tax.save", require_write=True, uuid_params={"period_id": "PERIOD_NOT_FOUND"})
async def save_deferred_tax(request: Request, ctx: RouteContext, period_id: str) -> Response:
  """Whether the loss carried forward is recognised and why (K3 29.29), and temporary differences entered by hand.
  Answers the year-end dispositions as they now stand, as the dispositions PUT does."""
  try:
    body = await validate_body(request, DeferredTaxAssessmentSchema)
  except ValidationFailed as e:
    return e.response
  period = await _period(ctx, period_id, "id, is_closed, locked_at, closing_entry_id")
  if not period:
    return _error(ctx, "PERIOD_NOT_FOUND")
  if period["is_closed"] or period["locked_at"] or period["closing_entry_id"]:
    return _error(ctx, "PERIOD_LOCKED")
  await deferred_tax.save_deferred_tax_assessment(ctx.session, ctx.company_id, ctx.user.id, period_id, zod_output(body))
  return _data(await closing.build_dispositions_proposal(ctx.session, ctx.company_id, period_id))


# ── ef-declaration ───────────────────────────────────────────────────────────────────────────────────────────────────

# Räntefördelning needs the kapitalunderlag, which the books cannot give: an empty field means the item is missing from
# the preview, not zero. A negative kapitalunderlag below the threshold makes it mandatory, so the owner is asked to
# enter the figure even when it is 0 or negative.
KAPITALUNDERLAG_MISSING = "Kapitalunderlag saknas: räntefördelning beräknas inte. Fyll i kapitalunderlaget vid årets ingång, även om det är 0 eller negativt."

# The expansionsfond cap is 125,94 % of the kapitalunderlag at this year's utgång (IL 34 kap), a different figure from
# the räntefördelning one. Without it an avsättning is capped to 0, so the owner is told why.
EXPANSIONSFOND_KAPITALUNDERLAG_MISSING = (
  "Kapitalunderlag för expansionsfond saknas: avsättningen begränsas till 0 kr. Fyll i kapitalunderlaget vid årets utgång."
)

# A fund above 125,94 % of the closing kapitalunderlag must return the excess (IL 34 kap), so an existing fund cannot be
# checked without it.
EXPANSIONSFOND_BALANCE_UNCHECKED = (
  "Kapitalunderlag för expansionsfond saknas: det går inte att se om expansionsfonden ryms inom 125,94 % av kapitalunderlaget. "
  + "Det som överstiger måste återföras. Fyll i kapitalunderlaget vid årets utgång."
)


def _input_warnings(inputs: dict[str, Any]) -> list[str]:
  warnings = [] if "kapitalunderlag" in inputs else [KAPITALUNDERLAG_MISSING]
  if "expansionsfondKapitalunderlag" not in inputs:
    if inputs.get("expansionsfondDesiredChange", 0) > 0:
      warnings.append(EXPANSIONSFOND_KAPITALUNDERLAG_MISSING)
    elif inputs.get("expansionsfondExistingBalance", 0) > 0:
      warnings.append(EXPANSIONSFOND_BALANCE_UNCHECKED)
  return warnings


@router.get(f"{_P}/ef-declaration", summary="The year-end wizard's NE-bilaga preview", response_model=None)
@with_route_context("period.ef_declaration_preview")
async def preview_ef_declaration(request: Request, ctx: RouteContext, period_id: str) -> Response:
  """Read-only: egenavgifter, räntefördelning, periodiseringsfond and expansionsfond are declaration-only and never
  booked. Same computation as the MCP tool gnubok_preview_ef_declaration; a form that does not file NE-bilagan gets
  EF_DECLARATION_WRONG_LEGAL_FORM (400) from compute_ef_declaration_preview."""
  try:
    query = validate_query(request.query_params, EfDeclarationPreviewQuerySchema, log=ctx.log, operation="period.ef_declaration_preview")
  except ValidationFailed as e:
    return e.response
  if not await _period(ctx, period_id, "id"):
    return _error(ctx, "FISCAL_PERIOD_NOT_FOUND")
  inputs = zod_output(query)
  preview = await ne_declaration_inputs.compute_ef_declaration_preview(ctx.session, ctx.company_id, period_id, inputs)
  # Same definition as the entry-count route: a reversed entry is still in the books. Zero tells the owner the surplus
  # is empty because nothing is booked yet, not because the calculation failed.
  count = (
    await ctx.session.execute(
      text(
        "SELECT count(*) FROM journal_entries WHERE company_id = :c AND fiscal_period_id = CAST(CAST(:p AS text) AS uuid) AND status IN ('posted', 'reversed')"
      ),
      {"c": ctx.company_id, "p": period_id},
    )
  ).scalar_one()
  return _data({**preview, "postedEntryCount": count, "inputWarnings": _input_warnings(inputs)})


@router.get(f"{_P}/ef-declaration/inputs", summary="What the owner entered for the NE-bilaga's sida 2", response_model=None)
@with_route_context("period.ef_declaration_inputs.get")
async def get_ef_declaration_inputs(ctx: RouteContext, period_id: str) -> Response:
  """Or, with nothing saved yet, what last year's saved inputs hand on (source 'carried'). A form that does not file
  NE-bilagan gets EF_DECLARATION_WRONG_LEGAL_FORM."""
  if not await _period(ctx, period_id, "id"):
    return _error(ctx, "FISCAL_PERIOD_NOT_FOUND")
  return _data(await ne_declaration_inputs.load_ne_declaration_inputs(ctx.session, ctx.company_id, period_id))


@router.put(f"{_P}/ef-declaration/inputs", summary="Replace the NE-bilaga inputs", response_model=None)
@with_route_context("period.ef_declaration_inputs.put", require_write=True)
async def put_ef_declaration_inputs(request: Request, ctx: RouteContext, period_id: str) -> Response:
  """In the caller's name. Body: the year-end preview's input. Declaration-only figures: nothing is booked, and the year
  may already be closed."""
  try:
    body = await validate_body(request, NeDeclarationInputsSchema)
  except ValidationFailed as e:
    return e.response
  if not await _period(ctx, period_id, "id"):
    return _error(ctx, "FISCAL_PERIOD_NOT_FOUND")
  return _data(await ne_declaration_inputs.save_ne_declaration_inputs(ctx.session, ctx.company_id, period_id, ctx.user.id, zod_output(body)))


# ── forenklat-arsbokslut ─────────────────────────────────────────────────────────────────────────────────────────────


def _refused(outcome: OperationOutcome, ctx: RouteContext) -> Response | None:
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return operations.session_failure_response(OperationOutcome(ok=False, code="INTERNAL_ERROR"), ctx.log, ctx.request_id)
  return None


# The figures are live balances: the reads never answer from a half-imported ledger (require_complete_ledger).
@router.get(f"{_P}/forenklat-arsbokslut", summary="The förenklat årsbokslut of a räkenskapsår", response_model=None)
@with_route_context("period.forenklat_arsbokslut_get", require_complete_ledger=True, uuid_params={"period_id": "FISCAL_PERIOD_NOT_FOUND"})
async def get_forenklat_arsbokslut(ctx: RouteContext, period_id: str) -> Response:
  """BFNAR 2010:1: the statements, checks and inputs. The same service answers v1 and MCP
  (reports.forenklat-arsbokslut)."""
  outcome = await forenklat_arsbokslut.get_forenklat_arsbokslut(_operation_context(ctx), period_id)
  return _refused(outcome, ctx) or _data(outcome.data)


@router.patch(f"{_P}/forenklat-arsbokslut", summary="Save the förenklat årsbokslut's inputs", response_model=None)
@with_route_context("period.forenklat_arsbokslut_update", require_write=True, uuid_params={"period_id": "FISCAL_PERIOD_NOT_FOUND"})
async def update_forenklat_arsbokslut(request: Request, ctx: RouteContext, period_id: str) -> Response:
  """The eligibility confirmation (recorded in the caller's name), the tilläggsupplysningar or the signatories."""
  try:
    body = await validate_body(request, ForenklatArsbokslutInputsUpdateSchema)
  except ValidationFailed as e:
    return e.response
  outcome = await forenklat_arsbokslut.update_forenklat_arsbokslut_inputs(_operation_context(ctx), period_id, zod_output(body))
  return _refused(outcome, ctx) or _data(outcome.data)


@router.get(f"{_P}/forenklat-arsbokslut/pdf", summary="The förenklat årsbokslut as a PDF", response_model=None)
@with_route_context("period.forenklat_arsbokslut_pdf", require_complete_ledger=True, uuid_params={"period_id": "FISCAL_PERIOD_NOT_FOUND"})
async def forenklat_arsbokslut_pdf(ctx: RouteContext, period_id: str) -> Response:
  """As the styrelse signs it; refused with the reasons while the report has blockers. The same service serves the v1
  download (GET /api/v1/companies/{id}/reports/forenklat-arsbokslut/pdf)."""
  outcome = await forenklat_arsbokslut.get_forenklat_arsbokslut_pdf_file(_operation_context(ctx), period_id)
  if refused := _refused(outcome, ctx):
    return refused
  file = outcome.data
  # The förening's figures and its board members' names: no intermediary caches it.
  return file_response(
    file.bytes,
    filename=file.filename,
    content_type=file.content_type,
    disposition="inline",
    cache_control="private, no-store, no-cache, must-revalidate",
    headers={"Pragma": "no-cache"},
  )


# ── opening-balance-review/sie-file ──────────────────────────────────────────────────────────────────────────────────


class BookSieFileOpeningBalanceSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  reviewToken: Annotated[ZString, uuid()]


@router.get(f"{_P}/opening-balance-review/sie-file", summary="The ingående balanser the year's own SIE file stated", response_model=None)
@with_route_context("period.opening_balance.sie_file")
async def sie_file_opening_balance(ctx: RouteContext, period_id: str) -> Response:
  """Which its continuation import did not book. The review dialog previews them when the year has no IB verifikat.
  `previous_year_booked` says the year before holds bokföring again (it was imported anew after the undo that raised the
  review): the year's IB follows it, so the dialog offers no booking and POST refuses one (PH 193)."""
  if not safe_parse(Annotated[ZString, uuid()], period_id).success:
    return _error(ctx, "VALIDATION_ERROR")
  period = await _period(ctx, period_id, "period_start")
  if not period:
    return _data(None)
  file = await sie.read_sie_file_opening_balance(ctx.session, ctx.company_id, period_id)
  previous_year_booked = await sie.previous_year_has_bookkeeping(ctx.session, ctx.company_id, period["period_start"])
  if not file and not previous_year_booked:
    return _data(None)
  file = file or {"import_id": None, "filename": None, "lines": [], "total_debit": 0, "total_credit": 0}
  stated = {k: file[k] for k in ("import_id", "filename", "lines", "total_debit", "total_credit")}
  return _data({**stated, "previous_year_booked": previous_year_booked})


@router.post(f"{_P}/opening-balance-review/sie-file", summary="Book the SIE file's ingående balanser", response_model=None)
@with_route_context("period.opening_balance.sie_file_book", require_admin=True)
async def book_sie_file_opening_balance(request: Request, ctx: RouteContext, period_id: str) -> Response:
  """As the year's IB verifikat, through the same service as the manual IB import, then signs off the review the dialog
  showed. The review must still be open and the year still without IB."""
  if not safe_parse(Annotated[ZString, uuid()], period_id).success:
    return _error(ctx, "VALIDATION_ERROR")
  try:
    body = await validate_body(request, BookSieFileOpeningBalanceSchema)
  except ValidationFailed as e:
    return e.response

  period = await _period(ctx, period_id, "id, period_start, opening_balance_entry_id, opening_balance_review_token")
  if not period:
    return _error(ctx, "OB_PERIOD_NOT_FOUND")
  if period["opening_balance_review_token"] != body.reviewToken or period["opening_balance_entry_id"]:
    return _error(ctx, "OB_REVIEW_CHANGED")
  # The review predates a new import of the year before: the year opens on that year's utgående balanser again, and a
  # second IB from the file would break the continuity the import itself kept (prior_activity).
  if await sie.previous_year_has_bookkeeping(ctx.session, ctx.company_id, period["period_start"]):
    return _error(ctx, "OB_PREVIOUS_YEAR_BOOKED")

  file = await sie.read_sie_file_opening_balance(ctx.session, ctx.company_id, period_id)
  if not file:
    return _error(ctx, "OB_SIE_FILE_MISSING")

  log = ctx.log.bind(fiscalPeriodId=period_id, sieImportId=file["import_id"])
  description = f"Ingående balanser från SIE-filen {file['filename']}".strip()
  outcome = await sie.set_opening_balances(
    ctx.session, ctx.company_id, ctx.user.id, log, {"fiscal_period_id": period_id, "lines": file["lines"], "description": description}
  )
  if not outcome.ok:
    return operations.session_failure_response(outcome, log, ctx.request_id)
  if outcome.dry_run:
    raise RuntimeError("unreachable: no dry run on the dashboard")

  return _data(
    {
      "journal_entry_id": outcome.data["journal_entry_id"],
      "voucher_series": outcome.data["voucher_series"],
      "voucher_number": outcome.data["voucher_number"],
      "reviewed": await _sign_off_review(ctx, log, period["id"], body.reviewToken, outcome.data["journal_entry_id"]),
    }
  )


async def _sign_off_review(ctx: RouteContext, log: Any, period_id: str, review_token: str, entry_id: str) -> bool:
  """The IB is the record; the sign-off only clears the review. A refused sign-off leaves the review open for the owner
  to confirm by hand."""
  try:
    async with ctx.session.begin_nested():
      await sie.acknowledge_sie_opening_balance_review(ctx.session, ctx.company_id, UUID(period_id), ctx.user.id, review_token, entry_id)
  except Exception as err:
    code = pg_error_code(err) if isinstance(err, DBAPIError) else getattr(err, "sqlstate", None)
    if code is None:
      raise
    log.warning("opening balance booked, review sign-off refused", code=code)
    return False
  return True


# ── reopen ───────────────────────────────────────────────────────────────────────────────────────────────────────────


def _refresh_registry(ctx: RouteContext) -> fiscal_year_reopen.RefreshRegistry:
  """Bolagsverket, as the gate reads it: the TIC snapshot, re-fetched when it is older than 7 days or lacks the keys the
  gate needs. The owner is waiting on the dialog, so the Lens fan-out gets 10 s."""

  async def refresh() -> Any:
    return await operations.ensure_tic_snapshot(
      ctx.session,
      ctx.user.id,
      ctx.company_id,
      timeout_ms=10_000,
      require_keys=fiscal_year_reopen.FISCAL_YEAR_REOPEN_REGISTRY_KEYS,
      purpose="refresh",
    )

  return refresh


@router.get(f"{_P}/reopen", summary="What reopening a closed year would do", response_model=None)
@with_route_context("period.reopen.preview", uuid_params={"period_id": "FISCAL_YEAR_REOPEN_NOT_FOUND"})
async def preview_reopen(ctx: RouteContext, period_id: str) -> Response:
  """Owner-only preview for reopening a year closed with a bokslut (crm#1290): the gates that refuse it, the verifikat
  the reopen reverses by storno and the unsigned årsredovisning it supersedes. The reopen checks every gate again, so
  this is informational only."""
  result = await fiscal_year_reopen.get_fiscal_year_reopen_eligibility(ctx.session, ctx.company_id, period_id, ctx.user.id, _refresh_registry(ctx))
  if not result.ok:
    return error_response_from_code(result.code or "", ctx.log.bind(periodId=period_id), request_id=ctx.request_id)
  return _data(result.eligibility)


@router.post(f"{_P}/reopen", summary="Reopen a year closed with a bokslut", response_model=None)
@with_route_context("period.reopen.execute", require_write=True, uuid_params={"period_id": "FISCAL_YEAR_REOPEN_NOT_FOUND"})
async def reopen(request: Request, ctx: RouteContext, period_id: str) -> Response:
  """The database gate and state change, then the engine's stornos of the bokslut and the detach of the closing entry.
  Session only, like the fiscal-year reset: an owner's typed statement about the årsredovisning is not something an API
  key or an agent gives."""
  log = ctx.log.bind(periodId=period_id)
  try:
    body = await validate_body(request, FiscalYearReopenSchema, log=log, operation="period.reopen.execute")
  except ValidationFailed as e:
    return e.response

  result = await fiscal_year_reopen.reopen_closed_fiscal_year(
    ctx.session,
    ctx.company_id,
    period_id,
    ctx.user.id,
    confirm_name=body.confirm_name,
    confirm_not_adopted=body.confirm_annual_report_not_adopted,
    refresh_registry=_refresh_registry(ctx),
    # The posting port's events, while POSTING_EVENTS is on: the owner reopened the year.
    posting=lambda: {"linkBasis": link_basis_columns("user_created")},
  )
  if not result.ok:
    if result.stopped_at:
      log.warning("fiscal year reopen incomplete", stoppedAt=result.stopped_at)
    details = {"blockers": result.blockers} if result.blockers is not None else UNDEFINED
    return error_response_from_code(result.code or "", log, request_id=ctx.request_id, details=details)

  log.info("fiscal year reopened by owner", resumed=result.resumed, reversed=len(result.reversed), supersededVersions=result.superseded_versions)
  return _data(
    {
      "periodName": result.period_name,
      "resumed": result.resumed,
      "reversed": [{"id": e["id"], "kind": e["kind"], "voucher": format_voucher(e)} for e in result.reversed],
      "supersededVersions": result.superseded_versions,
    }
  )
