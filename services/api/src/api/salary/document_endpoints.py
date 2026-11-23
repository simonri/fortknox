"""The salary run's documents: the Lönesammanställning PDF (port of src/app/api/salary/runs/[id]/underlag/pdf/
route.ts), the payslip PDF (runs/[id]/payslips/[employeeId]/pdf/route.ts), the public payslip link's PDF
(src/app/api/payslip/[token]/pdf/route.ts) and the payslip send (runs/[id]/payslips/send/route.ts)."""

from typing import Any
from uuid import UUID

from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.responses import Response

from api.agent import service as agent_service
from api.auth.service import require_write_permission
from api.common.content_disposition import content_disposition
from api.common.db.context import DBContext, set_session_context
from api.common.db_error import db_error
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.token_rate_limit import create_token_rate_limiter
from api.companies import capabilities
from api.companies import context as companies_context
from api.companies.entitlement_keys import CAPABILITY
from api.postgres import DBSession
from api.salary.payment_endpoints import js_json
from api.salary.payslips import links
from api.salary.payslips.build_payslip_data import build_payslip_data, parse_payslip_audience_param, payslip_file_name
from api.salary.payslips.links import is_valid_payslip_token_format
from api.salary.payslips.payslip_pdf import render_payslip_pdf
from api.salary.payslips.section_snapshot import issue_payslip_sections
from api.salary.payslips.send import send_payslips
from api.salary.router import router
from api.salary.rows import attempt, json_row
from api.salary.run_underlag import build_salary_run_underlag, render_run_underlag_pdf, salary_run_underlag_file_name


@router.get("/salary/runs/{run_id}/underlag/pdf", summary="The booked salary run's bokföringsunderlag as a PDF", response_model=None)
@with_route_context("salary.run.underlag.pdf")
async def get_run_underlag_pdf(ctx: RouteContext, run_id: str) -> Response:
  """Lönesammanställning: per-employee figures plus the posted verifikat. Read-only; booked and corrected runs."""
  result = await build_salary_run_underlag(ctx.session, ctx.company_id, run_id)
  if not result["ok"]:
    return error_response_from_code(result["code"], ctx.log, request_id=ctx.request_id)
  pdf = await render_run_underlag_pdf(result["data"])
  return Response(
    pdf,
    headers={"Content-Type": "application/pdf", "Content-Disposition": content_disposition("inline", salary_run_underlag_file_name(result["data"]))},
  )


def _sections_unavailable(ctx: RouteContext, cause: Any) -> Response:
  """The section switches (or the run's issued snapshot) could not be read: the canonical 500 with the route's own
  sentence; the cause goes to the log only."""
  return error_response_from_code(
    "INTERNAL_ERROR",
    ctx.log,
    request_id=ctx.request_id,
    message_sv="Kunde inte läsa lönespecifikationens inställningar",
    message_en="Could not read the payslip section settings.",
    reason=str(db_error(cause, "payslip sections unavailable")),
  )


async def load_payslip_sources(ctx: RouteContext, run_id: str, employee_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
  """The run (company-scoped) and the run employee with its employee embed and line items, `.single()` each."""
  run_result = await attempt(
    ctx.session, "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": run_id, "c": ctx.company_id}
  )
  run = json_row(run_result.rows[0]) if run_result.error is None and len(run_result.rows) == 1 else None
  if run is None:
    return None, None
  sre_result = await attempt(
    ctx.session,
    """
      SELECT to_jsonb(sre) || jsonb_build_object(
        'employee', (SELECT jsonb_build_object('first_name', e.first_name, 'last_name', e.last_name, 'personnummer', e.personnummer,
                     'personnummer_last4', e.personnummer_last4, 'employment_type', e.employment_type, 'tax_table_number', e.tax_table_number,
                     'tax_column', e.tax_column, 'clearing_number', e.clearing_number, 'bank_account_number', e.bank_account_number)
                     FROM employees e WHERE e.id = sre.employee_id),
        'line_items', coalesce((SELECT jsonb_agg(to_jsonb(li) ORDER BY li.ctid) FROM salary_line_items li
                                WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb)
      ) AS row
      FROM salary_run_employees sre
      WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.employee_id = CAST(CAST(:e AS text) AS uuid) AND sre.company_id = :c
    """,
    {"id": run_id, "e": employee_id, "c": ctx.company_id},
  )
  sre = sre_result.rows[0]["row"] if sre_result.error is None and len(sre_result.rows) == 1 else None
  return run, sre


@router.get("/salary/runs/{run_id}/payslips/{employee_id}/pdf", summary="One employee's payslip PDF in a salary run", response_model=None)
@with_route_context("salary.run.payslip.pdf")
async def get_run_payslip_pdf(request: Request, ctx: RouteContext, run_id: str, employee_id: str) -> Response:
  """The employer's own view (every section) or, with ?audience=employee, the copy the employer hands out. A member
  who may write the run issues it on that download (section-snapshot); a viewer only reads."""
  audience_kind = parse_payslip_audience_param(request.query_params.get("audience"))
  if not audience_kind:
    return error_response_from_code(
      "VALIDATION_ERROR",
      ctx.log,
      request_id=ctx.request_id,
      message_sv="Ogiltig mottagare för lönespecifikationen",
      message_en="Invalid payslip audience: use employer or employee.",
      details={"field": "audience"},
    )

  run, sre = await load_payslip_sources(ctx, run_id, employee_id)
  if run is None:
    return JSONResponse({"error": "Lönekörning hittades inte"}, status_code=404)
  if sre is None:
    return JSONResponse({"error": "Anställd hittades inte i lönekörningen"}, status_code=404)
  company_result = await attempt(ctx.session, "SELECT name, org_number FROM companies WHERE id = :c", {"c": ctx.company_id})
  company = json_row(company_result.rows[0]) if company_result.error is None and len(company_result.rows) == 1 else None
  if company is None:
    return JSONResponse({"error": "Företag hittades inte"}, status_code=404)
  emp = sre["employee"]
  # The employer name follows the current company name, not the onboarding companies.name.
  display_name = await companies_context.get_company_display_name(ctx.session, ctx.company_id)

  audience: dict[str, Any] = {"kind": "employer"}
  render_run = run
  if audience_kind == "employee":
    settings_result = await attempt(
      ctx.session, "SELECT salary_payslip_show_employer_cost, salary_payslip_show_breakdown FROM company_settings WHERE company_id = :c", {"c": ctx.company_id}
    )
    # Fail closed: a failed read must not fall back to the defaults and print hidden sections.
    if settings_result.error is not None:
      return _sections_unavailable(ctx, settings_result.error)
    section_settings = dict(settings_result.rows[0]) if len(settings_result.rows) == 1 else None
    audience = {"kind": "employee", "settings": section_settings}
    # Only a member who may write the run issues it; a viewer renders from the run as stored.
    write_check = await require_write_permission(ctx.session, ctx.user.id, company_id=ctx.company_id)
    if write_check.ok:
      issued = await issue_payslip_sections(ctx.session, company_id=ctx.company_id, run=run, settings=section_settings)
      if not issued.ok:
        return _sections_unavailable(ctx, issued.error)
      render_run = {**run, **issued.snapshot}

  data = build_payslip_data(
    run=render_run,
    sre=sre,
    employee=emp,
    company={"name": display_name if display_name is not None else company["name"], "org_number": company["org_number"]},
    audience=audience,
  )
  pdf = await render_payslip_pdf(data)
  return Response(pdf, headers={"Content-Type": "application/pdf", "Content-Disposition": content_disposition("inline", payslip_file_name(run, emp))})


# 20 requests per minute per token, process-local (same limiter as the calendar feed).
payslip_token_rate_limiter = create_token_rate_limiter(max=20, window_ms=60_000)
# The page's own limiter, so viewing the link and downloading its PDF never spend each other's budget.
payslip_page_rate_limiter = create_token_rate_limiter(max=20, window_ms=60_000)


@router.get("/payslip/{token}", summary="Public payslip summary behind an emailed link", response_model=None)
async def get_public_payslip(session: DBSession, token: str) -> Response:
  """What the public /payslip/[token] page read through the service client (src/app/payslip/[token]/page.tsx, a
  server component in Accounted): the link's state, and for a live link the run's period and payout date, the
  employee's name, the company name and the four amounts. `data.status` is the page's branch: `expired`, `revoked`,
  `not_found` (an invalid or unknown token) or `unavailable` (a live link whose run, payslip row or company could not
  be read). The token is the authentication; no-store, and the raw token is never logged."""
  if not payslip_page_rate_limiter.allow(token):
    return PlainTextResponse("Too many requests", status_code=429)

  def page(body: dict[str, Any]) -> Response:
    response = js_json({"data": body})
    response.headers["Cache-Control"] = "no-store"
    return response

  resolved = await links.resolve_payslip_token(session, token)
  if not resolved.ok or resolved.link is None:
    return page({"status": resolved.reason if resolved.reason in ("expired", "revoked") else "not_found"})
  link = resolved.link
  await set_session_context(session, DBContext(company_id=UUID(str(link["company_id"])), actor_type="system", actor_label="payslip-link"))

  company_id = str(link["company_id"])
  run_result = await attempt(
    session,
    "SELECT period_year, period_month, payment_date FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id::text = :c",
    {"id": str(link["salary_run_id"]), "c": company_id},
  )
  sre_result = await attempt(
    session,
    """
      SELECT sre.gross_salary, sre.tax_withheld, sre.tax_withheld_override, sre.net_salary,
             (SELECT jsonb_build_object('first_name', e.first_name, 'last_name', e.last_name) FROM employees e WHERE e.id = sre.employee_id) AS employee
      FROM salary_run_employees sre
      WHERE sre.salary_run_id = CAST(CAST(:r AS text) AS uuid) AND sre.employee_id = CAST(CAST(:e AS text) AS uuid)
    """,
    {"r": str(link["salary_run_id"]), "e": str(link["employee_id"])},
  )
  company_result = await attempt(session, "SELECT name FROM companies WHERE id::text = :c", {"c": company_id})

  # .single(): an error, no row or more than one row is no data.
  def single(result: Any) -> dict[str, Any] | None:
    return json_row(result.rows[0]) if result.error is None and len(result.rows) == 1 else None

  run, sre, company = single(run_result), single(sre_result), single(company_result)
  if run is None or sre is None or company is None:
    return page({"status": "unavailable"})
  return page(
    {
      "status": "ok",
      "company_name": company["name"],
      "period_year": run["period_year"],
      "period_month": run["period_month"],
      "payment_date": run["payment_date"],
      "gross_salary": sre["gross_salary"],
      "tax_withheld": sre["tax_withheld"],
      "tax_withheld_override": sre["tax_withheld_override"],
      "net_salary": sre["net_salary"],
      "employee": sre["employee"],
    }
  )


@router.get("/payslip/{token}/pdf", summary="Public payslip PDF behind an emailed link", response_model=None)
async def get_public_payslip_pdf(session: DBSession, token: str) -> Response:
  """The token IS the authentication: strict hash equality, revocation and expiry, a per-token rate limit. Salary
  PII: masked personnummer only, no-store, and the raw token is never logged."""
  if not is_valid_payslip_token_format(token):
    return PlainTextResponse("Invalid token", status_code=400)
  if not payslip_token_rate_limiter.allow(token):
    return PlainTextResponse("Too many requests", status_code=429)

  resolved = await links.resolve_payslip_token(session, token)
  if not resolved.ok or resolved.link is None:
    if resolved.reason in ("expired", "revoked"):
      return PlainTextResponse("Link no longer valid", status_code=410)
    return PlainTextResponse("Not found", status_code=404)
  link = resolved.link
  # The writes below (the section snapshot) run as the link's company, actor `system`.
  await set_session_context(session, DBContext(company_id=UUID(str(link["company_id"])), actor_type="system", actor_label="payslip-link"))

  company_id = str(link["company_id"])
  run_result = await attempt(
    session,
    "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id::text = :c",
    {"id": str(link["salary_run_id"]), "c": company_id},
  )
  run = json_row(run_result.rows[0]) if run_result.error is None and len(run_result.rows) == 1 else None
  sre_result = await attempt(
    session,
    """
      SELECT to_jsonb(sre) || jsonb_build_object(
        'employee', (SELECT jsonb_build_object('first_name', e.first_name, 'last_name', e.last_name, 'personnummer', e.personnummer,
                     'employment_type', e.employment_type, 'tax_table_number', e.tax_table_number, 'tax_column', e.tax_column,
                     'clearing_number', e.clearing_number, 'bank_account_number', e.bank_account_number)
                     FROM employees e WHERE e.id = sre.employee_id),
        'line_items', coalesce((SELECT jsonb_agg(to_jsonb(li) ORDER BY li.ctid) FROM salary_line_items li
                                WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb)
      ) AS row
      FROM salary_run_employees sre
      WHERE sre.salary_run_id = CAST(CAST(:r AS text) AS uuid) AND sre.employee_id = CAST(CAST(:e AS text) AS uuid)
    """,
    {"r": str(link["salary_run_id"]), "e": str(link["employee_id"])},
  )
  sre = sre_result.rows[0]["row"] if sre_result.error is None and len(sre_result.rows) == 1 else None
  company_result = await attempt(session, "SELECT name, org_number FROM companies WHERE id::text = :c", {"c": company_id})
  company = json_row(company_result.rows[0]) if company_result.error is None and len(company_result.rows) == 1 else None
  settings_result = await attempt(
    session,
    "SELECT company_name, salary_payslip_show_employer_cost, salary_payslip_show_breakdown FROM company_settings WHERE company_id::text = :c",
    {"c": company_id},
  )
  if run is None or sre is None or company is None:
    return PlainTextResponse("Not found", status_code=404)
  # Fail closed: without the switches this copy would print sections hidden from the employee.
  if settings_result.error is not None:
    return PlainTextResponse("Could not load payslip", status_code=500)
  settings = dict(settings_result.rows[0]) if len(settings_result.rows) == 1 else None

  # The send fixed the sections on the run; a run issued some other way first is fixed here, before the employee
  # sees it. Either way the copy renders what was issued.
  issued = await issue_payslip_sections(session, company_id=link["company_id"], run=run, settings=settings)
  if not issued.ok:
    return PlainTextResponse("Could not load payslip", status_code=500)
  emp = sre["employee"]
  data = build_payslip_data(
    run={**run, **issued.snapshot},
    sre=sre,
    employee=emp,
    company={"name": (settings or {}).get("company_name") or company["name"], "org_number": company["org_number"]},
    audience={"kind": "employee", "settings": settings},
  )
  pdf = await render_payslip_pdf(data)
  return Response(
    pdf,
    headers={
      "Content-Type": "application/pdf",
      "Content-Disposition": content_disposition("attachment", payslip_file_name(run, emp)),
      "Cache-Control": "no-store",
    },
  )


@router.post("/salary/runs/{run_id}/payslips/send", summary="Email every employee a secure link to their payslip", response_model=None)
@with_route_context("salary_run.payslips_send", require_write=True)
async def send_run_payslips(ctx: RouteContext, run_id: str) -> Response:
  """Links, never attachments; each send rotates the employee's link and every attempt lands in the delivery log
  (lib: api.salary.payslips.send, shared with the v1 operation)."""
  outcome = await send_payslips(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log, salary_run_id=run_id)
  if not outcome.ok:
    if outcome.code == "SALARY_PAYSLIPS_SEND_SANDBOX" and outcome.sandbox_response is not None:
      return outcome.sandbox_response
    if outcome.code == "SALARY_PAYSLIPS_SEND_CAPABILITY_BLOCKED":
      return capabilities.capability_blocked_response(CAPABILITY.email_send)
    return agent_service.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return js_json({"data": outcome.preview})
  data = outcome.data or {}
  body = {"sent": data["sent"], "skipped": data["skipped"], "total": data["total"]}
  if data["errors"]:
    body = {"sent": data["sent"], "skipped": data["skipped"], "errors": data["errors"], "total": data["total"]}
  return js_json({"data": body})
