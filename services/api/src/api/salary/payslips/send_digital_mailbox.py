"""Lönebesked to employees' digital mailboxes (Kivra, Billo), the mailbox half of send_payslips' digital channel (port of
src/lib/salary/payslips/send-digital-mailbox.ts, ported early by salary.delta.03).

The payslip goes as its PDF, which is safe here where it is not in email: a Kivra or Billo mailbox opens with BankID.
Kivra also takes its figures as data (salaryslip), which names the employer with address, email and phone, so a company
without them in its settings cannot send to Kivra. Billo (SendEasy) reaches every employee with a personnummer: a user in
the mailbox, anyone else by a BankID or Freja protected link. Kivra reaches the employees it matches as its users.
Whoever the mailbox does not reach, or whose send fails, is left to the email link that send_payslips sends next.

Each mailbox attempt is a salary_payslip_deliveries row with the provider named (BFL 7 kap.). The providers and the
connection live in the channels module (api.notifications.digital_mailboxes, stubs until it lands).
"""

import calendar
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.notifications import digital_mailboxes
from api.salary.payslips.load_payslip import PayslipLoadFailure, SectionsUnavailable, load_payslip, prepare_payslip
from api.salary.payslips.payslip_pdf import render_payslip_pdf
from api.salary.personnummer import decrypt_personnummer
from api.salary.rows import attempt, db_message, insert_returning, json_row

# What the email_address column holds for a mailbox delivery to someone without an address on file.
MAILBOX_DELIVERY_ADDRESS_PLACEHOLDER = "(digital brevlåda)"

NO_EMPLOYER_CONTACT: dict[str, str | None] = {"streetAddress": None, "postalCode": None, "city": None, "country": None, "email": None, "phone": None}


def _employee_personnummer(stored: str | None) -> str | None:
  if not stored:
    return None
  try:
    return digital_mailboxes.personnummer12(decrypt_personnummer(stored))
  except PortStub:
    raise
  except Exception:
    return None


async def _load_employer_contact(session: AsyncSession, company_id: Any) -> dict[str, str | None]:
  """The company's address, email and phone from its settings, which a Kivra payslip names the employer by."""
  result = await attempt(
    session, "SELECT address_line1, postal_code, city, country, phone, email FROM company_settings WHERE company_id = :c", {"c": company_id}
  )
  if result.error is not None:
    raise RuntimeError(f"company settings read failed: {db_message(result.error)}")
  row = json_row(result.rows[0]) if result.rows else {}
  return {
    "streetAddress": row.get("address_line1"),
    "postalCode": row.get("postal_code"),
    "city": row.get("city"),
    "country": row.get("country"),
    "email": row.get("email"),
    "phone": row.get("phone"),
  }


def payslip_statement(data: Mapping[str, Any], period: Mapping[str, Any], contact: Mapping[str, str | None]) -> dict[str, Any]:
  """The figures a mailbox shows next to the payslip PDF, read from the same data the PDF prints."""
  month = f"{period['year']}-{period['month']:02d}"
  return {
    "employer": {"name": data["companyName"], "orgNumber": data["companyOrgNumber"], **contact},
    "periodStart": f"{month}-01",
    "periodEnd": f"{month}-{calendar.monthrange(period['year'], period['month'])[1]:02d}",
    "payoutDate": period["paymentDate"][:10],
    "grossPay": data["grossSalary"],
    "taxDeducted": data["taxWithheld"],
    "netPay": data["netSalary"],
    "yearToDateGrossPay": data["ytdGross"],
    "yearToDateTax": data["ytdTax"],
  }


def _sender_of(provider: str) -> Any:
  configured = digital_mailboxes.get_digital_mailbox_providers().get(provider)
  return configured.get("sender") if configured else None


async def payslip_mailbox_block(session: AsyncSession, company_id: Any, provider: str) -> dict[str, Any] | None:
  """Why the mailbox channel cannot run for this company, or None. Sending that is not active says where it stands
  (off, waiting for the provider's approval, or declined), with its own message and next step."""
  sender = _sender_of(provider)
  if not sender:
    return {"code": "DIGITAL_MAILBOX_NOT_CONFIGURED"}
  connection = await digital_mailboxes.get_connection(session, company_id, provider)
  if not digital_mailboxes.is_active_sender(connection):
    return digital_mailboxes.sending_not_active_refusal(provider, connection)
  if sender.payslip_needs_employer_contact:
    contact = await _load_employer_contact(session, company_id)
    if not digital_mailboxes.payslip_employer_contact({"name": "", "orgNumber": "", **contact}):
      return {"code": "DIGITAL_MAILBOX_EMPLOYER_CONTACT_MISSING"}
  return None


async def deliver_payslips_to_mailbox(
  session: AsyncSession,
  *,
  company_id: Any,
  user_id: Any,
  log: Any,
  provider: str,
  salary_run_id: str,
  period: Mapping[str, Any],
  employees: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
  """Send each reachable employee's payslip to the mailbox: one `{employee_id, status, error}` per employee it was tried
  for; an employee left out is for the email link."""
  sender = _sender_of(provider)
  connection = await digital_mailboxes.get_connection(session, company_id, provider)
  if not sender or not connection or connection.get("send_state") != "active" or not connection.get("tenant_ref"):
    return []
  tenant_ref = connection["tenant_ref"]
  results: list[dict[str, Any]] = []
  contact = NO_EMPLOYER_CONTACT
  if sender.payslip_needs_employer_contact:
    try:
      contact = await _load_employer_contact(session, company_id)
    except RuntimeError as err:
      # Each send then refuses for the missing contact, and the email link takes over.
      log.warning("payslip employer contact read failed", salaryRunId=salary_run_id, reason=str(err))

  for row in employees:
    emp = row.get("employee")
    pnr = _employee_personnummer(emp.get("personnummer")) if emp else None
    if not emp or not pnr:
      continue

    try:
      if not sender.payslip_reaches_non_users and not await sender.is_reachable(tenant_ref, {"kind": "person", "personnummer": pnr}):
        continue
    except PortStub:
      raise
    except Exception as err:
      log.warning("payslip mailbox match failed; the email link takes over", salaryRunId=salary_run_id, employeeId=row["employee_id"], reason=str(err))
      continue

    delivery = {
      "company_id": str(company_id),
      "salary_run_id": salary_run_id,
      "employee_id": row["employee_id"],
      "user_id": str(user_id),
      "email_address": emp.get("email") or MAILBOX_DELIVERY_ADDRESS_PLACEHOLDER,
      "provider": provider,
    }
    try:
      loaded = await load_payslip(session, company_id=company_id, salary_run_id=salary_run_id, employee_id=row["employee_id"])
      if isinstance(loaded, PayslipLoadFailure):
        raise RuntimeError(f"payslip could not be loaded ({loaded.reason})")
      prepared = await prepare_payslip(session, loaded, company_id=company_id, audience="employee", may_issue=True)
      if isinstance(prepared, SectionsUnavailable):
        raise RuntimeError("payslip sections could not be read")
      pdf = await render_payslip_pdf(prepared.data)

      receipt = await sender.send_payslip(
        tenant_ref,
        pnr,
        {
          "subject": f"Lönebesked {period['year']}-{period['month']:02d}",
          "generatedAt": period["paymentDate"],
          "pdf": {"name": prepared.file_name, "bytes": pdf},
          "statement": payslip_statement(prepared.data, period, contact),
          "firstName": emp["first_name"],
          "lastName": emp["last_name"],
          "email": emp.get("email"),
          "phone": digital_mailboxes.phone_to_e164(emp.get("phone")),
        },
      )
      # Unchecked, as the TS insert was.
      await insert_returning(
        session, "salary_payslip_deliveries", {**delivery, "status": "sent", "provider_message_id": receipt["providerRef"]}, returning="id"
      )
      results.append({"employee_id": row["employee_id"], "status": "sent", "error": None})
    except PortStub:
      raise
    except Exception as err:
      message = str(err)
      log.warning("payslip mailbox send failed; the email link takes over", salaryRunId=salary_run_id, employeeId=row["employee_id"], provider=provider)
      await insert_returning(session, "salary_payslip_deliveries", {**delivery, "status": "failed", "error_message": message[:500]}, returning="id")
      results.append({"employee_id": row["employee_id"], "status": "failed", "error": message})
  return results
