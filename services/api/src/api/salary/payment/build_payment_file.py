"""Build the salary payment file for a run: ISO 20022 pain.001 XML or the legacy Bankgirot LB text file (port of
src/lib/salary/payment/build-payment-file.ts, ported early by salary.api.01).

The single source of truth for the loading, the preconditions and the payment_file_format /
payment_file_generated_at stamp shared by the dashboard routes (/salary/runs/{id}/payment/{pain001,bg-lb,bank-list}),
the v1 endpoint and the MCP operation. The doors only translate the result.

Preconditions, in the order they are checked (and the order the queries run):
  1. run exists for the company
  2. run status is approved, paid or booked
  3. company row exists
  4. company_settings row (pain.001) / bankgiro (LB) present and valid
  5. company IBAN present and BIC present or derivable (pain.001)
  6. the run has employees
  7. every employee with a positive payout has clearing + account
  8. every one of those accounts names a payable account (all affected employees named at once, never the number)

Per BFL 7 kap. 1 § the generated file is räkenskapsinformation linked to the salary journal entry: on a live call the
exact file is archived as a salary_payment_files row (WORM) before it is handed out. The archived sha256 / byte_size
are over the bytes the HTTP layer sends (UTF-8 for pain.001, ISO 8859-1 for LB).

Amounts are computed in the doubles the TS held (money.to_double / from_double at the edges); `totalAmount` and the
payee amounts are the Decimals of those doubles.
"""

import hashlib
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

from api.common.error_messages import get_error_message
from api.companies.branding_config import get_branding
from api.money import from_double, js_math_round
from api.payment_files import service as payment_files
from api.salary.payment.bank_account import (
  check_employee_account_checksum,
  describe_payee_account_problems,
  lookup_bic_by_bank_name,
  lookup_bic_by_clearing,
  mask_payee_account,
  normalize_bank_number,
  payee_account_problem,
)
from api.salary.payment.bg_lb_generator import generate_bg_lb, utbetalningsnummer
from api.salary.payment.effective_net import effective_net_payout_double
from api.salary.payment.pain001_generator import generate_pain001, pain001_transaction_id
from api.salary.rows import attempt, insert_returning, json_row, json_rows, update_returning
from sqlalchemy.ext.asyncio import AsyncSession

type SalaryPaymentFileFormat = Literal["pain001", "bg_lb"]

SALARY_PAYMENT_FILE_FORMATS: tuple[SalaryPaymentFileFormat, ...] = ("pain001", "bg_lb")
SALARY_PAYMENT_FILE_ALLOWED_STATUSES = ("approved", "paid", "booked")

# ECMAScript \s for String.prototype.replace(/\s/g, '').
_JS_SPACE = re.compile("[\t\n\v\f\r    -     　﻿]")


def parse_salary_payment_format(value: Any) -> SalaryPaymentFileFormat | None:
  """The format when `value` is a known one, otherwise None (payment-format.ts)."""
  return value if value in SALARY_PAYMENT_FILE_FORMATS else None


def _fail(code: str, fmt: str | None, details: dict[str, Any] | None = None, *, stage: str | None = None, cause: Any = None) -> dict[str, Any]:
  out: dict[str, Any] = {"ok": False, "code": code, "format": fmt, "details": details or {}}
  if stage is not None:
    out["stage"] = stage
  if cause is not None:
    out["cause"] = cause
  return out


def salary_payment_file_refusal(result: Mapping[str, Any]) -> dict[str, Any] | None:
  """The structured-errors code (and details) for a builder failure, shared by v1 and MCP. None for DB_ERROR and
  ARCHIVE_FAILED: those carry the database error in `cause`, whose SQLSTATE decides the answer."""
  code = result["code"]
  details = result["details"]
  if code == "RUN_NOT_FOUND":
    return {"code": "SALARY_RUN_NOT_FOUND"}
  if code == "RUN_NOT_READY":
    return {"code": "SALARY_RUN_PAYMENT_FILE_NOT_READY", "details": details}
  if code == "COMPANY_NOT_FOUND":
    return {"code": "COMPANY_NOT_FOUND"}
  if code in ("SETTINGS_MISSING", "IBAN_MISSING", "BIC_MISSING", "BANKGIRO_MISSING", "BANKGIRO_INVALID"):
    return {
      "code": "SALARY_RUN_PAYMENT_FILE_MISSING_BANK_DETAILS",
      "reason": code,
      "details": {"format": result["format"], "problem": code.lower(), **details},
    }
  if code == "NO_EMPLOYEES":
    return {"code": "SALARY_RUN_NO_EMPLOYEES"}
  if code == "EMPLOYEE_BANK_MISSING":
    return {"code": "SALARY_RUN_PAYMENT_FILE_EMPLOYEE_BANK_MISSING", "details": {"format": result["format"], **details}}
  if code == "EMPLOYEE_BANK_INVALID":
    return {
      "code": "SALARY_RUN_PAYMENT_FILE_EMPLOYEE_BANK_INVALID",
      "reason": str(details.get("message") or ""),
      "details": {"format": result["format"], **details},
    }
  if code == "GENERATOR_FAILED":
    return {
      "code": "SALARY_RUN_PAYMENT_FILE_GENERATION_FAILED",
      "reason": str(details.get("message") or ""),
      "details": {"format": result["format"], **details},
    }
  return None


def _payee_line(e: Mapping[str, Any], reference: str) -> dict[str, Any]:
  return {
    "employeeId": e["employeeId"],
    "name": e["name"],
    "maskedAccount": mask_payee_account(e["clearingNumber"], e["bankAccountNumber"]),
    "amount": from_double(e["netSalary"]),
    "reference": reference,
  }


def _resolve_format(requested: str | None, settings: Mapping[str, Any] | None) -> SalaryPaymentFileFormat:
  if requested:
    return requested  # type: ignore[return-value]
  preferred = settings.get("preferred_payment_format") if settings else None
  return "bg_lb" if preferred == "bg_lb" else "pain001"


def node_buffer(content: str, charset: str) -> bytes:
  """`Buffer.from(content, 'utf8' | 'latin1')`: a lone surrogate is U+FFFD in UTF-8; Latin-1 keeps each UTF-16
  code unit's low byte."""
  if charset == "utf-8":
    return content.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").encode("utf-8")
  units = content.encode("utf-16-le", "surrogatepass")
  return bytes(units[i] for i in range(0, len(units), 2))


def _now_iso() -> str:
  """`new Date().toISOString()`."""
  now = datetime.now(UTC)
  return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


async def build_salary_payment_file(
  session: AsyncSession,
  *,
  company_id: Any,
  run_id: str,
  user_id: Any,
  file_format: SalaryPaymentFileFormat | None = None,
  dry_run: bool = False,
) -> dict[str, Any]:
  """`{"ok": True, ...}` with the file, its digest, the payees (the banklista) and the payer, or a `_fail` result."""
  requested_format = file_format

  # 1 + 2. The run and its status gate.
  run_result = await attempt(
    session,
    "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": run_id, "c": company_id},
  )
  if run_result.error is not None:
    return _fail("DB_ERROR", requested_format, stage="run", cause=run_result.error)
  if not run_result.rows:
    return _fail("RUN_NOT_FOUND", requested_format)
  run = json_row(run_result.rows[0])
  if run["status"] not in SALARY_PAYMENT_FILE_ALLOWED_STATUSES:
    return _fail("RUN_NOT_READY", requested_format, {"current_status": run["status"], "allowed_statuses": list(SALARY_PAYMENT_FILE_ALLOWED_STATUSES)})

  # 3. Company (name fallback + org number for the pain.001 debtor id).
  company_result = await attempt(session, "SELECT name, org_number FROM companies WHERE id = :c", {"c": company_id})
  if company_result.error is not None:
    return _fail("DB_ERROR", requested_format, stage="company", cause=company_result.error)

  # 4. Settings: the sender's bank details live here, not on companies.
  settings_result = await attempt(
    session,
    "SELECT company_name, iban, bic, clearing_number, bank_name, bankgiro, preferred_payment_format FROM company_settings WHERE company_id = :c",
    {"c": company_id},
  )
  if settings_result.error is not None:
    return _fail("DB_ERROR", requested_format, stage="settings", cause=settings_result.error)

  if not company_result.rows:
    return _fail("COMPANY_NOT_FOUND", requested_format)

  settings = json_row(settings_result.rows[0]) if settings_result.rows else None
  fmt = _resolve_format(file_format, settings)
  company = json_row(company_result.rows[0])
  warnings: list[str] = []

  pain001_company: dict[str, Any] | None = None
  bg_lb_company: dict[str, Any] | None = None
  if fmt == "pain001":
    if not settings:
      return _fail("SETTINGS_MISSING", fmt)
    sender_iban = _JS_SPACE.sub("", settings.get("iban") or "").upper()
    if not sender_iban:
      return _fail("IBAN_MISSING", fmt, {"field": "iban"})
    saved_bic = (settings.get("bic") or "").strip() or None
    sender_bic = (
      saved_bic or lookup_bic_by_clearing(normalize_bank_number(settings.get("clearing_number"))) or lookup_bic_by_bank_name(settings.get("bank_name"))
    )
    if not sender_bic:
      return _fail("BIC_MISSING", fmt, {"field": "bic"})
    if not saved_bic:
      warnings.append(
        f"BIC ({sender_bic}) härleddes från företagets clearingnummer eller banknamn. " + "Spara BIC under Inställningar → Fakturering om banken avvisar filen."
      )
    pain001_company = {
      "name": settings.get("company_name") or company["name"],
      "orgNumber": company.get("org_number") or "",
      "iban": sender_iban,
      "bic": sender_bic,
    }
  else:
    # The settings overview shows a bankgiro from the Bolagsverket snapshot (display only); the file reads this one.
    if not settings or not settings.get("bankgiro"):
      return _fail("BANKGIRO_MISSING", fmt, {"field": "bankgiro"})
    if not payment_files.validate_bankgiro_number(settings["bankgiro"]):
      return _fail("BANKGIRO_INVALID", fmt, {"field": "bankgiro", "value": settings["bankgiro"]})
    warnings.append("Bankgirot LB-filer fasas ut av bankerna under 2026. Byt till ISO 20022 (pain.001) när banken erbjuder det.")
    bg_lb_company = {"name": settings.get("company_name") or company["name"], "senderBankgiro": settings["bankgiro"]}

  # 6. Employees on the run (PostgREST's embed: the employee subset, null when the row is gone).
  employees_result = await attempt(
    session,
    "SELECT sre.*, (SELECT jsonb_build_object('first_name', e.first_name, 'last_name', e.last_name, 'clearing_number', e.clearing_number, "
    + "'bank_account_number', e.bank_account_number, 'specification_number', e.specification_number) FROM employees e "
    + "WHERE e.id = sre.employee_id) AS employee FROM salary_run_employees sre "
    + "WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c ORDER BY sre.created_at, sre.ctid",
    {"id": run_id, "c": company_id},
  )
  if employees_result.error is not None:
    return _fail("DB_ERROR", fmt, stage="employees", cause=employees_result.error)
  run_employees = json_rows(employees_result)
  if not run_employees:
    return _fail("NO_EMPLOYEES", fmt)

  # 7. Bank details, only for employees who appear in the file (positive payout), rounded to öre once.
  with_net = [(sre, js_math_round(effective_net_payout_double(sre) * 100) / 100) for sre in run_employees]
  paid = [(sre, net) for sre, net in with_net if net > 0]
  skipped = len(with_net) - len(paid)

  missing_bank = [
    sre for sre, _ in paid if not (sre.get("employee") or {}).get("clearing_number") or not (sre.get("employee") or {}).get("bank_account_number")
  ]
  if missing_bank:
    return _fail(
      "EMPLOYEE_BANK_MISSING",
      fmt,
      {
        "employee_count": len(missing_bank),
        "employees": [
          {"employee_id": sre["employee_id"], "name": f"{sre['employee']['first_name']} {sre['employee']['last_name']}" if sre.get("employee") else None}
          for sre in missing_bank
        ],
      },
    )

  # 8. Pairs that name no payable account, all named in one pass (names and problem codes, never a number).
  invalid_bank = []
  for sre, _ in paid:
    emp = sre["employee"]
    problem = payee_account_problem(emp["clearing_number"], emp["bank_account_number"])
    if problem:
      invalid_bank.append({"employee_id": sre["employee_id"], "name": f"{emp['first_name']} {emp['last_name']}", "problem": problem})
  if invalid_bank:
    return _fail(
      "EMPLOYEE_BANK_INVALID",
      fmt,
      {"employee_count": len(invalid_bank), "employees": invalid_bank, "message": describe_payee_account_problems(invalid_bank)},
    )

  if skipped > 0:
    warnings.append(f"{skipped} anställd(a) med 0 kr i nettoutbetalning ingår inte i filen.")

  employees: list[dict[str, Any]] = []
  for sre, net in paid:
    emp = sre["employee"]
    name = f"{emp['first_name']} {emp['last_name']}"
    # Advisory only: the check digit catches typos, it does not prove the account exists.
    if check_employee_account_checksum(emp["clearing_number"], emp["bank_account_number"]) == "invalid":
      warnings.append(f"{name}: kontrollsiffran i kontonumret verkar inte stämma. Dubbelkolla numret innan filen skickas.")
    spec = emp.get("specification_number")
    employees.append(
      {
        "employeeId": sre["employee_id"],
        "name": name,
        "clearingNumber": emp["clearing_number"],
        "bankAccountNumber": emp["bank_account_number"],
        "payeeNumber": 0 if spec is None else spec,
        "netSalary": net,
      }
    )

  total = 0.0
  for e in employees:
    total += e["netSalary"]
  total_amount = js_math_round(total * 100) / 100
  period_label = f"{run['period_year']}-{int(run['period_month']):02d}"

  # Both generators are pure; they run on a dry run too, so a preview that passes means the real call passes.
  try:
    if fmt == "pain001":
      assert pain001_company is not None
      org = company.get("org_number")
      message_id = f"{get_branding().app_name.upper()}-{'undefined' if org is None else org.replace('-', '', 1)}-{period_label}"
      content = generate_pain001(
        pain001_company,  # type: ignore[arg-type]
        employees,
        {"messageId": message_id, "paymentDate": run["payment_date"], "periodLabel": period_label},
      )
      filename = f"pain001_lon_{period_label}.xml"
      content_type = "application/xml"
      charset = "utf-8"
      payees = [_payee_line(e, pain001_transaction_id(message_id, i)) for i, e in enumerate(employees)]
    else:
      assert bg_lb_company is not None
      generated = generate_bg_lb(bg_lb_company, employees, {"paymentDate": run["payment_date"], "periodLabel": period_label})  # type: ignore[arg-type]
      content = generated["content"]
      filename = generated["filename"]
      content_type = "text/plain"
      charset = "iso-8859-1"
      payees = [_payee_line(e, utbetalningsnummer(e["payeeNumber"])) for e in employees]
  except Exception as err:
    return _fail("GENERATOR_FAILED", fmt, {"message": get_error_message(err, context="salary")}, cause=err)

  data = node_buffer(content, charset)
  sha256 = hashlib.sha256(data).hexdigest()
  base: dict[str, Any] = {
    "format": fmt,
    "filename": filename,
    "content": content,
    "contentType": content_type,
    "charset": charset,
    "sha256": sha256,
    "byteSize": len(data),
    "paymentDate": run["payment_date"],
    "periodLabel": period_label,
    "employeeCount": len(employees),
    "totalAmount": from_double(total_amount),
    "payees": payees,
    "payer": (
      {"name": pain001_company["name"], "orgNumber": company.get("org_number"), "account": pain001_company["iban"]}
      if pain001_company
      else {"name": bg_lb_company["name"], "orgNumber": company.get("org_number"), "account": bg_lb_company["senderBankgiro"]}  # type: ignore[index]
    ),
    "warnings": warnings,
  }

  if dry_run:
    return {"ok": True, **base, "generatedAt": None, "stamped": False, "paymentFileId": None}

  # Archive first: never hand out an unarchived file (BFL 7 kap. 1 §).
  generated_at = _now_iso()
  payment_file_id = str(uuid4())
  archived = await insert_returning(
    session,
    "salary_payment_files",
    {
      "id": payment_file_id,
      "company_id": str(company_id),
      "salary_run_id": run_id,
      "user_id": str(user_id),
      "format": fmt,
      "filename": filename,
      "content_type": content_type,
      "charset": charset,
      "content": content,
      "sha256": sha256,
      "byte_size": len(data),
      "payment_date": run["payment_date"],
      "employee_count": len(employees),
      "total_amount": from_double(total_amount),
      "generated_at": generated_at,
    },
    returning="id",
  )
  if archived.error is not None:
    return _fail("ARCHIVE_FAILED", fmt, cause=archived.error)

  # The stamp is bookkeeping about the run: a failed UPDATE never withholds the file.
  stamp = await update_returning(
    session,
    "salary_runs",
    {"payment_file_format": fmt, "payment_file_generated_at": generated_at},
    {"id": run_id, "company_id": company_id},
    returning="id",
  )
  return {"ok": True, **base, "generatedAt": generated_at, "stamped": stamp.error is None, "paymentFileId": payment_file_id}
