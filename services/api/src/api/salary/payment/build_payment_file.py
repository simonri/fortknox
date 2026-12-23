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
  5. the paying account (pain.001, api.cash_accounts.paying_account): the cash account the salary verifikat credits (a
     booked run's posted entry, else the primary bank account), with an IBAN and a BIC saved or derivable, and the
     ids a Swedbank or Nordea debtor's bank requires
  6. the run has employees
  7. every employee with a positive payout has clearing + account
  8. every one of those accounts names a payable account (all affected employees named at once, never the number)
  9. on a live call, no bank payment of the run is live: the archive refuses the file (IN_BANK_PAYMENT)

Every amount is the run's payable amount (api.salary.payment.payable): for a correction run only the difference against
what the corrected run already paid. An employee a correction overpaid is left out of the file and named
(`correction.overpaid` and a warning); a correction with no positive difference has no file (NOTHING_TO_PAY).

Versions (crm#1219). A pain.001 carries the run's payment file version in its ids (salary_payment_message_id). Every
download returns the current version, so a re-download is the same message to the bank and its duplicate check refuses
a second upload. A new version gets new ids so the bank takes a corrected file; it is refused unless the person
confirms the earlier file was not approved at the bank, and the archive trigger raises the run only with that
confirmation.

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

import structlog
from api.cash_accounts.nordea import NORDEA_AGREEMENT_ID_MISSING_SV, NORDEA_SIGNER_ID_MISSING_SV
from api.cash_accounts.paying_account import (
  derived_bic_warning_sv,
  paying_account_missing_en,
  paying_account_missing_sv,
  paying_account_summary,
  resolve_paying_account,
)
from api.common.error_messages import get_error_message
from api.common.format import format_currency
from api.common.invariants.org_number import format_org_number_display, org_number_key
from api.common.port_stub import PortStub
from api.companies.branding_config import get_branding
from api.companies.org_number import bank_file_id_org, effective_org_number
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
from api.salary.payment.in_bank_payment import is_salary_in_bank_payment_error
from api.salary.payment.pain001_generator import generate_pain001, pain001_transaction_id
from api.salary.payment.payable import CORRECTION_DIFFERENCE_ONLY_SV, load_correction_paid_before, overpaid_employees, overpaid_sentence_sv, payable_amount
from api.salary.posted_run_entries import booked_net_pay_account
from api.salary.rows import attempt, insert_returning, json_row, json_rows, update_returning
from api.transactions.payments.initiating_party import resolve_bank_file_ids
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger("salary/payment/build-payment-file")

type SalaryPaymentFileFormat = Literal["pain001", "bg_lb"]

SALARY_PAYMENT_FILE_FORMATS: tuple[SalaryPaymentFileFormat, ...] = ("pain001", "bg_lb")
SALARY_PAYMENT_FILE_ALLOWED_STATUSES = ("approved", "paid", "booked")

# Why a Swedbank debtor's pain.001 cannot be made: Swedbank identifies the sender and the agreement by ids it assigns,
# and refuses a file without them at upload.
SWEDBANK_IDS_MISSING_SV = (
  "Swedbank kräver företagets SignerID och avtals-id (Corporate Pay) i betalfilen. Du får dem av Swedbank. Fyll i dem under Inställningar → Fakturor."
)

# resolve_bank_file_ids' refusals as the builder's codes and messages.
_FILE_ID_REFUSALS: dict[str, tuple[str, str]] = {
  "swedbank_ids": ("SWEDBANK_IDS_MISSING", SWEDBANK_IDS_MISSING_SV),
  "nordea_signer_id": ("NORDEA_SIGNER_ID_MISSING", NORDEA_SIGNER_ID_MISSING_SV),
  "nordea_agreement_id": ("NORDEA_AGREEMENT_ID_MISSING", NORDEA_AGREEMENT_ID_MISSING_SV),
}

_MISSING_BANK_DETAILS = (
  "SETTINGS_MISSING",
  "IBAN_MISSING",
  "BIC_MISSING",
  "SWEDBANK_IDS_MISSING",
  "NORDEA_SIGNER_ID_MISSING",
  "NORDEA_AGREEMENT_ID_MISSING",
  "BANKGIRO_MISSING",
  "BANKGIRO_INVALID",
)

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
  if code in _MISSING_BANK_DETAILS:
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
  if code == "NEW_VERSION_UNCONFIRMED":
    return {"code": "SALARY_RUN_PAYMENT_FILE_NEW_VERSION_UNCONFIRMED"}
  if code == "NEW_VERSION_UNSUPPORTED":
    return {"code": "SALARY_RUN_PAYMENT_FILE_NEW_VERSION_UNSUPPORTED", "details": {"format": result["format"]}}
  if code == "IN_BANK_PAYMENT":
    return {"code": "SALARY_RUN_IN_BANK_PAYMENT", "details": {"format": result["format"]}}
  if code == "NOTHING_TO_PAY":
    return {"code": "SALARY_RUN_PAYMENT_FILE_NOTHING_TO_PAY", "details": {"format": result["format"], **details}}
  return None


def _payee_line(e: Mapping[str, Any], reference: str) -> dict[str, Any]:
  return {
    "employeeId": e["employeeId"],
    "name": e["name"],
    "maskedAccount": mask_payee_account(e["clearingNumber"], e["bankAccountNumber"]),
    "amount": from_double(e["netSalary"]),
    "reference": reference,
  }


def salary_payment_message_id(brand: str, org: str, period_label: str, version: int) -> str:
  """The pain.001 MsgId of a run's payment file at a version. Version 1 is `<BRAND>-<org>-<period>`, unchanged so a
  re-download stays the same message to the bank. A later version is `LON-<org>-<period>-V<n>`: short enough that
  PmtInfId and every EndToEndId keep the period and the version after the generator's suffixes (Max35Text)."""
  if version <= 1:
    return f"{brand}-{org}-{period_label}"
  return f"LON-{org}-{period_label}-V{version}"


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


async def _pain001_debtor(session: AsyncSession, company_id: Any, run: dict[str, Any], settings: dict[str, Any], warnings: list[str]) -> dict[str, Any]:
  """The debtor account and the bank-assigned ids: `{iban, bic, cashAccount, ids}`, or a `_fail` result. Never the
  customer-invoice IBAN (crm#1483): the cash account the salary verifikat credits."""
  fmt = "pain001"
  try:
    booked_ledger_account = await booked_net_pay_account(session, company_id, run)
    paying = await resolve_paying_account(session, company_id, log, settings=settings, booked_ledger_account=booked_ledger_account)
  except PortStub:
    return _settings_debtor(settings, warnings)
  except Exception as err:
    return _fail("DB_ERROR", fmt, stage="account", cause=err)
  account = paying["account"]
  if not paying["ok"]:
    missing = paying["missing"]
    return _fail(
      "IBAN_MISSING" if missing == "iban" else "BIC_MISSING",
      fmt,
      {
        "field": missing,
        "account": paying_account_summary(account),
        "message": paying_account_missing_sv(missing, account),
        "message_en": paying_account_missing_en(missing, account),
      },
    )
  if account["bic_derived"]:
    warnings.append(derived_bic_warning_sv(account))

  return _with_file_ids(account["iban"], account["bic"], paying_account_summary(account), settings)


def _with_file_ids(iban: str, bic: str, cash_account: Any, settings: dict[str, Any]) -> dict[str, Any]:
  file_ids = resolve_bank_file_ids(bic, settings)
  if not file_ids["ok"]:
    code, message = _FILE_ID_REFUSALS[file_ids["missing"]]
    return _fail(code, "pain001", {"fields": file_ids["fields"], "message": message})
  return {"ok": True, "iban": iban, "bic": bic, "cashAccount": cash_account, "ids": file_ids["ids"]}


def _settings_debtor(settings: dict[str, Any], warnings: list[str]) -> dict[str, Any]:
  """The debtor from company_settings, the rule before crm#1483, while banking's resolve_paying_account is a stub.
  Delete with the PortStub branch above once it lands (stubs/salary.csv)."""
  fmt = "pain001"
  iban = _JS_SPACE.sub("", settings.get("iban") or "").upper()
  if not iban:
    message = "Företagets IBAN saknas i företagsinställningar. Fyll i det under Inställningar → Fakturor för att skapa betalfil (ISO 20022)."
    return _fail("IBAN_MISSING", fmt, {"field": "iban", "message": message})
  saved_bic = (settings.get("bic") or "").strip() or None
  bic = saved_bic or lookup_bic_by_clearing(normalize_bank_number(settings.get("clearing_number"))) or lookup_bic_by_bank_name(settings.get("bank_name"))
  if not bic:
    message = "Företagsbankens BIC saknas och kunde inte härledas. Fyll i BIC under Inställningar → Fakturor för att skapa betalfil."
    return _fail("BIC_MISSING", fmt, {"field": "bic", "message": message})
  if not saved_bic:
    warnings.append(f"BIC ({bic}) härleddes från företagets clearingnummer eller banknamn. Spara BIC under Inställningar → Fakturor om banken avvisar filen.")
  return _with_file_ids(iban, bic, None, settings)


async def build_salary_payment_file(
  session: AsyncSession,
  *,
  company_id: Any,
  run_id: str,
  user_id: Any,
  file_format: SalaryPaymentFileFormat | None = None,
  dry_run: bool = False,
  new_version: bool = False,
  confirm_previous_not_approved: bool = False,
) -> dict[str, Any]:
  """`{"ok": True, ...}` with the file, its digest, the payees (the banklista) and the payer, or a `_fail` result.

  `new_version` makes the next version of the run's pain.001 and needs `confirm_previous_not_approved`: two approved
  files pay the month twice, and the bank's duplicate check no longer stops a new version."""
  requested_format = file_format

  # Refused before anything is read: the guard against paying the month twice.
  if new_version and confirm_previous_not_approved is not True:
    return _fail("NEW_VERSION_UNCONFIRMED", requested_format)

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

  # 4. Settings: the sender's name, town, bankgiro and bank-assigned file ids live here, not on companies.
  settings_result = await attempt(
    session,
    "SELECT company_name, org_number, iban, bic, clearing_number, bank_name, bankgiro, preferred_payment_format, city, swedbank_signer_id, "
    + "swedbank_corporate_pay_id, nordea_signer_id, nordea_agreement_id FROM company_settings WHERE company_id = :c",
    {"c": company_id},
  )
  if settings_result.error is not None:
    return _fail("DB_ERROR", requested_format, stage="settings", cause=settings_result.error)

  if not company_result.rows:
    return _fail("COMPANY_NOT_FOUND", requested_format)

  settings = json_row(settings_result.rows[0]) if settings_result.rows else None
  fmt = _resolve_format(file_format, settings)
  # Bankgirot LB has no message id the bank deduplicates on: no versions.
  if new_version and fmt != "pain001":
    return _fail("NEW_VERSION_UNSUPPORTED", fmt)
  company = json_row(company_result.rows[0])
  org_number = org_number_key(effective_org_number(settings.get("org_number") if settings else None, company.get("org_number")))
  warnings: list[str] = []

  pain001_company: dict[str, Any] | None = None
  bg_lb_company: dict[str, Any] | None = None
  paying_cash_account: Any = None
  if fmt == "pain001":
    if not settings:
      return _fail("SETTINGS_MISSING", fmt)
    debtor = await _pain001_debtor(session, company_id, run, settings, warnings)
    if not debtor["ok"]:
      return debtor
    pain001_company = {
      "name": settings.get("company_name") or company["name"],
      "orgNumber": org_number or "",
      "iban": debtor["iban"],
      "bic": debtor["bic"],
      "city": settings.get("city"),
      **debtor["ids"],
    }
    paying_cash_account = debtor["cashAccount"]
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
    + "'bank_account_number', e.bank_account_number, 'specification_number', e.specification_number, 'city', e.city) FROM employees e "
    + "WHERE e.id = sre.employee_id) AS employee FROM salary_run_employees sre "
    + "WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c ORDER BY sre.created_at, sre.ctid",
    {"id": run_id, "c": company_id},
  )
  if employees_result.error is not None:
    return _fail("DB_ERROR", fmt, stage="employees", cause=employees_result.error)
  run_employees = json_rows(employees_result)
  if not run_employees:
    return _fail("NO_EMPLOYEES", fmt)

  # A correction pays only the difference against what the run it corrects already paid.
  chain = await load_correction_paid_before(session, company_id, run)
  if not chain.ok:
    return _fail("DB_ERROR", fmt, stage="correction", cause=chain.error)
  paid_before = chain.paid_before

  # 7. Bank details, only for employees who appear in the file (positive payout), rounded to öre once.
  with_net = [(sre, payable_amount(sre, sre["employee_id"], paid_before)) for sre in run_employees]
  paid = [(sre, net) for sre, net in with_net if net > 0]
  # A correction's overpaid employee is named below, not counted as a zero payout.
  skipped = sum(1 for _, net in with_net if (net == 0 if paid_before else net <= 0))
  correction: dict[str, Any] | None = None
  if paid_before:
    named = [{**sre, "name": f"{sre['employee']['first_name']} {sre['employee']['last_name']}".strip() if sre.get("employee") else ""} for sre in run_employees]
    correction = {
      "correctsRunId": paid_before.corrects_run_id,
      "overpaid": [{**o, "amount": from_double(o["amount"])} for o in await overpaid_employees(named, paid_before, session)],
    }
    # A correction that raises nobody's net has nothing for a file to pay.
    if not paid:
      return _fail("NOTHING_TO_PAY", fmt, {"correction": {"corrects_run_id": correction["correctsRunId"], "overpaid": correction["overpaid"]}})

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

  if correction:
    warnings.append(CORRECTION_DIFFERENCE_ONLY_SV)
    if skipped > 0:
      warnings.append(f"{skipped} anställd(a) utan skillnad mot den tidigare körningen ingår inte i filen.")
    overpaid_sentence = overpaid_sentence_sv(correction["overpaid"], format_currency)
    if overpaid_sentence:
      warnings.append(overpaid_sentence)
  elif skipped > 0:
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
        "city": emp.get("city"),
      }
    )

  total = 0.0
  for e in employees:
    total += e["netSalary"]
  total_amount = js_math_round(total * 100) / 100
  period_label = f"{run['period_year']}-{int(run['period_month']):02d}"

  # The run's current version, or the next one for a confirmed new version.
  current_version = max(1, run.get("payment_file_version") or 1)
  version = current_version + (1 if new_version else 0) if fmt == "pain001" else 1

  # Both generators are pure; they run on a dry run too, so a preview that passes means the real call passes.
  try:
    if fmt == "pain001":
      assert pain001_company is not None
      message_id = salary_payment_message_id(get_branding().app_name.upper(), bank_file_id_org(company.get("org_number"), org_number), period_label, version)
      content = generate_pain001(
        pain001_company,  # type: ignore[arg-type]
        employees,
        {"messageId": message_id, "paymentDate": run["payment_date"], "periodLabel": period_label},
      )
      filename = f"pain001_lon_{period_label}_v{version}.xml" if version > 1 else f"pain001_lon_{period_label}.xml"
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
    "version": version,
    "employeeCount": len(employees),
    "totalAmount": from_double(total_amount),
    "payees": payees,
    "correction": correction,
    "payer": {
      "name": (pain001_company or bg_lb_company or {})["name"],
      "orgNumber": org_number and format_org_number_display(org_number),
      "account": pain001_company["iban"] if pain001_company else (bg_lb_company or {})["senderBankgiro"],
      "cashAccount": paying_cash_account,
    },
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
      # The version and, on a new version, the person's confirmation: the audit of who made which version when.
      "version": version,
      "previous_not_approved_confirmed": new_version,
    },
    returning="id",
  )
  if archived.error is not None:
    if is_salary_in_bank_payment_error(archived.error):
      return _fail("IN_BANK_PAYMENT", fmt)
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
