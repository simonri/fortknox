"""Send lönebesked to every employee on a run, or to the employees the caller names, as secure LINKS, never attachments
(port of src/lib/salary/payslips/send.ts, ported early by salary.api.01, at f55bc8614 since salary.delta.03). Each send
rotates the employee's link.

One implementation behind the dashboard route, the v1 operation and gnubok_send_payslips: never from the sandbox
company, only with the email_send capability, only once the run is approved (approved, paid, booked), every attempt
in salary_payslip_deliveries (BFL 7 kap.), and the employee copy's sections fixed on the run before the first one goes.
A dry run reads and checks and answers who would get a link; it sends, rotates and logs nothing. No personnummer is
read for the email link or a dry run, so none can reach a staged payload or a preview; the digital mailbox channel
(Kivra, Billo) reads it to address the mailbox and keeps it in send_digital_mailbox.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api.billing import service as billing
from api.common.port_stub import PortStub
from api.companies import capabilities
from api.companies import context as companies_context
from api.companies.entitlement_keys import CAPABILITY
from api.mailer import brand_sender
from api.mailer.service import SendEmailOptions, get_email_service
from api.onboarding import service as onboarding_service
from api.salary.payslips import links, send_digital_mailbox
from api.salary.payslips.email_template import build_payslip_link_email
from api.salary.payslips.section_snapshot import PAYSLIP_ISSUABLE_STATUSES, issue_payslip_sections
from api.salary.rows import attempt, insert_returning, json_row, json_rows

PAYSLIP_SENDABLE_STATUSES = PAYSLIP_ISSUABLE_STATUSES

# How the payslips go out: the email link, or a digital mailbox first with the email link for whoever it does not reach.
type PayslipChannel = Literal["email", "kivra", "billo"]


@dataclass
class SendPayslipsOutcome:
  """OperationOutcome<SendPayslipsResult>: ok with `data` (or `preview` on a dry run), or a failure code."""

  ok: bool
  code: str | None = None
  message_sv: str | None = None
  message_en: str | None = None
  details: Any = None
  error: Any = None
  remediation: Any = None
  dry_run: bool = False
  preview: dict[str, Any] | None = None
  data: dict[str, Any] | None = None
  # The sandbox guard's own 403, for the route (sandboxBlockedResponse).
  sandbox_response: JSONResponse | None = None
  extra: dict[str, Any] = field(default_factory=dict)


def _name_of(row: dict[str, Any]) -> str:
  emp = row.get("employee")
  return f"{emp['first_name']} {emp['last_name']}".strip() if emp else ""


def _refusal(refusal: dict[str, Any], details: Any) -> SendPayslipsOutcome:
  """A refusal another module's gate answered (the TS object spread into the outcome)."""
  return SendPayslipsOutcome(
    ok=False,
    code=refusal["code"],
    details=details,
    message_sv=refusal.get("messageSv"),
    message_en=refusal.get("messageEn"),
    remediation=refusal.get("remediation"),
  )


async def send_payslips(
  session: AsyncSession,
  *,
  company_id: Any,
  user_id: Any,
  log: Any,
  salary_run_id: str,
  dry_run: bool = False,
  channel: PayslipChannel | None = None,
  employee_ids: Sequence[str] | None = None,
) -> SendPayslipsOutcome:
  """`employee_ids` (employees.id) limits the send to those employees: a company that pays groups on different days
  sends each group on its own payout day (crm#1658). An id not on the run refuses the whole send, so a typo never
  silently drops someone."""
  mailbox = channel if channel is not None and channel != "email" else None
  blocked = await onboarding_service.guard_sandbox(session, company_id)
  if blocked is not None:
    return SendPayslipsOutcome(ok=False, code="SALARY_PAYSLIPS_SEND_SANDBOX", sandbox_response=blocked)
  if not await capabilities.has_capability(session, company_id, CAPABILITY.email_send):
    # capabilityBlockedError, so a self-host gets its own remedy, not the hosted upsell.
    return SendPayslipsOutcome(
      ok=False,
      code="SALARY_PAYSLIPS_SEND_CAPABILITY_BLOCKED",
      message_sv=capabilities.capability_blocked_error(CAPABILITY.email_send)["message_sv"],
      details={"capability": CAPABILITY.email_send},
    )

  run_result = await attempt(
    session,
    "SELECT id, status, period_year, period_month, payment_date, payslip_sections_issued_at, payslip_show_employer_cost, payslip_show_breakdown "
    + "FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": salary_run_id, "c": company_id},
  )
  run = json_row(run_result.rows[0]) if run_result.error is None and len(run_result.rows) == 1 else None
  if run is None:
    return SendPayslipsOutcome(ok=False, code="SALARY_RUN_NOT_FOUND")
  if run["status"] not in PAYSLIP_SENDABLE_STATUSES:
    return SendPayslipsOutcome(ok=False, code="SALARY_PAYSLIPS_SEND_INVALID_STATUS", details={"current_status": run["status"]})

  if mailbox:
    mailbox_block = await send_digital_mailbox.payslip_mailbox_block(session, company_id, mailbox)
    if mailbox_block is not None:
      # Sending that is not active brings where it stands, its message and next step.
      return _refusal(mailbox_block, {"channel": mailbox, **(mailbox_block.get("details") or {})})

  company_result = await attempt(session, "SELECT name, org_number FROM companies WHERE id = :c", {"c": company_id})
  company = json_row(company_result.rows[0]) if company_result.error is None and len(company_result.rows) == 1 else None
  if company is None:
    return SendPayslipsOutcome(ok=False, code="COMPANY_NOT_FOUND")
  # The employer name follows the current company name.
  display_name = await companies_context.get_company_display_name(session, company_id)

  mailbox_columns = ", 'phone', e.phone, 'personnummer', e.personnummer" if mailbox and not dry_run else ""
  employees_result = await attempt(
    session,
    f"""
      SELECT sre.employee_id, (SELECT jsonb_build_object('first_name', e.first_name, 'last_name', e.last_name, 'email', e.email{mailbox_columns})
                               FROM employees e WHERE e.id = sre.employee_id) AS employee
      FROM salary_run_employees sre
      WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c
      ORDER BY sre.created_at, sre.ctid
    """,
    {"id": salary_run_id, "c": company_id},
  )
  run_employees = json_rows(employees_result) if employees_result.error is None else []
  if not run_employees:
    return SendPayslipsOutcome(ok=False, code="SALARY_PAYSLIPS_NO_EMPLOYEES")
  if employee_ids is not None:
    wanted = list(dict.fromkeys(employee_ids))
    on_run = {str(r["employee_id"]) for r in run_employees}
    not_on_run = [i for i in wanted if i not in on_run]
    if not_on_run:
      return SendPayslipsOutcome(ok=False, code="SALARY_PAYSLIPS_EMPLOYEE_NOT_ON_RUN", details={"employee_ids": not_on_run})
    run_employees = [r for r in run_employees if str(r["employee_id"]) in wanted]
    if not run_employees:
      return SendPayslipsOutcome(ok=False, code="SALARY_PAYSLIPS_NO_EMPLOYEES")

  # Each payslip the mailbox takes is a unit it prices: past what the month includes the run waits, dry run too, for a
  # subscription and an admin's acceptance. Counted as if the mailbox reaches everyone on the run.
  if mailbox and f"{mailbox}_send" in billing.billed_usage_kinds():
    usage_refusal = await billing.usage_gate_refusal(session, company_id, f"{mailbox}_send", requested=len(run_employees))
    if usage_refusal is not None:
      return _refusal(usage_refusal, usage_refusal.get("details"))

  if dry_run:
    # Names and whether an address is on file, never the addresses.
    recipients = [
      {"employee_id": r["employee_id"], "employee_name": _name_of(r), "has_email": bool((r.get("employee") or {}).get("email"))} for r in run_employees
    ]
    missing = [r for r in recipients if not r["has_email"]]
    return SendPayslipsOutcome(
      ok=True,
      dry_run=True,
      preview={
        "salary_run_id": salary_run_id,
        "period_year": run["period_year"],
        "period_month": run["period_month"],
        "would_email": len(recipients) - len(missing),
        "would_skip_missing_email": len(missing),
        "recipients": recipients,
        "employees_missing_email": [r["employee_name"] for r in missing],
        "delivery": f"The payslip PDF to each employee's {'Kivra' if mailbox == 'kivra' else 'Billo'} mailbox where it reaches them, "
        + "a secure link by email for the rest."
        if mailbox
        else "A secure link per employee (no attachment); any earlier link for the run stops working.",
        "channel": mailbox or "email",
      },
    )

  # Fix the employee copy's sections before the first payslip goes out, only when one will actually be sent.
  # Fail closed: without the switches nothing is sent.
  if mailbox or any((r.get("employee") or {}).get("email") for r in run_employees):
    settings_result = await attempt(
      session, "SELECT salary_payslip_show_employer_cost, salary_payslip_show_breakdown FROM company_settings WHERE company_id = :c", {"c": company_id}
    )
    if settings_result.error is not None:
      issued_ok = False
    else:
      settings = dict(settings_result.rows[0]) if len(settings_result.rows) == 1 else None
      issued_ok = (await issue_payslip_sections(session, company_id=company_id, run=run, settings=settings)).ok
    if not issued_ok:
      log.warning("payslip sections could not be fixed; nothing sent", salaryRunId=salary_run_id)
      return SendPayslipsOutcome(
        ok=False, code="INTERNAL_ERROR", message_sv="Kunde inte läsa lönespecifikationens inställningar. Inga lönebesked skickades. Försök igen."
      )

  email_service = get_email_service()
  # Brand mail (WL-13): the links and the sender follow the company's brand.
  sender = await brand_sender.get_sender_for_company(company_id)
  app_url = brand_sender.get_base_url_for_brand(sender.brand)
  company_name = display_name if display_name is not None else company["name"]

  result: dict[str, Any] = {"sent": 0, "skipped": 0, "failed": 0, "total": len(run_employees), "errors": [], "deliveries": []}

  def record(row: dict[str, Any], status: str, error: str | None, via: PayslipChannel = "email") -> None:
    result["deliveries"].append({"employee_id": row["employee_id"], "employee_name": _name_of(row), "status": status, "channel": via, "error": error})

  async def delivery(row: dict[str, Any], **values: Any) -> None:
    # Unchecked, as the TS insert was.
    await insert_returning(
      session,
      "salary_payslip_deliveries",
      {"company_id": str(company_id), "salary_run_id": salary_run_id, "employee_id": row["employee_id"], "user_id": str(user_id), **values},
      returning="id",
    )

  # Digital mailbox first: whoever it reaches is done; the rest get the email link below.
  reached_by_mailbox: set[str] = set()
  if mailbox:
    delivered = await send_digital_mailbox.deliver_payslips_to_mailbox(
      session,
      company_id=company_id,
      user_id=user_id,
      log=log,
      provider=mailbox,
      salary_run_id=salary_run_id,
      period={"year": run["period_year"], "month": run["period_month"], "paymentDate": run["payment_date"]},
      employees=run_employees,
    )
    for item in delivered:
      if item["status"] != "sent":
        continue
      reached_by_mailbox.add(item["employee_id"])
      reached = next((r for r in run_employees if r["employee_id"] == item["employee_id"]), None)
      if reached is None:
        continue
      result["sent"] += 1
      record(reached, "sent", None, mailbox)

  for sre in run_employees:
    if sre["employee_id"] in reached_by_mailbox:
      continue
    emp = sre.get("employee")
    if not emp or not emp.get("email"):
      result["skipped"] += 1
      # A 'skipped' record keeps the audit trail complete; the column is NOT NULL, hence the placeholder.
      await delivery(sre, email_address="(saknas)", status="skipped", error_message="Anställd saknar e-postadress")
      record(sre, "skipped", "Anställd saknar e-postadress")
      continue
    try:
      token = await links.rotate_link_for_employee(session, company_id=company_id, salary_run_id=salary_run_id, employee_id=sre["employee_id"], user_id=user_id)
      email = build_payslip_link_email(
        employee_first_name=emp["first_name"],
        company_name=company_name,
        period_year=run["period_year"],
        period_month=run["period_month"],
        payment_date=run["payment_date"],
        url=f"{app_url}/payslip/{token}",
      )
      sent = await email_service.send_email(
        SendEmailOptions(
          to=emp["email"],
          subject=email.subject,
          html=email.html,
          text=email.text,
          from_name=sender.from_name,
          from_address=sender.from_address,
          reply_to=sender.reply_to,
        )
      )
      if not sent.success:
        msg = sent.error or "E-postleverantör returnerade ett fel"
        result["failed"] += 1
        result["errors"].append(f"{emp['first_name']} {emp['last_name']}: {msg}")
        await delivery(sre, email_address=emp["email"], status="failed", provider="resend", error_message=msg[:500])
        record(sre, "failed", msg)
        continue
      await delivery(sre, email_address=emp["email"], status="sent", provider="resend", provider_message_id=sent.message_id)
      result["sent"] += 1
      record(sre, "sent", None)
    except PortStub:
      raise
    except Exception as err:
      msg = str(err) or "Okänt fel"
      result["failed"] += 1
      result["errors"].append(f"{emp['first_name']} {emp['last_name']}: {msg}")
      log.warning("payslip send failed for one employee", salaryRunId=salary_run_id, employeeId=sre["employee_id"])
      await delivery(sre, email_address=emp["email"], status="failed", provider="resend", error_message=msg[:500])
      record(sre, "failed", msg)

  return SendPayslipsOutcome(ok=True, data=result)
