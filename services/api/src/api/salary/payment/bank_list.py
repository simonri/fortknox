"""Banklista: the payments a salary payment file carries (payee, masked account, amount, the file reference) with the
total, for checking the file before it goes to the bank (port of src/lib/salary/payment/bank-list.ts and
src/lib/salary/pdf/bank-list-template.tsx, ported early by salary.api.01).

There is no second computation: the list is the payees / totalAmount of build_salary_payment_file itself, run as a
dry run (every precondition checked, the real generator run, nothing archived or stamped). A run the builder refuses
has no list either, with the same reason.
"""

from pathlib import Path
from typing import Any, Literal

from api.common.errors import error_response, error_response_from_code
from api.common.pdf.number_text import pdf_amount, pdf_text
from api.common.pdf.render import render_pdf
from api.companies.branding_config import get_branding
from api.salary.payment.build_payment_file import build_salary_payment_file, salary_payment_file_refusal
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

LIST_KEYS = ("format", "filename", "paymentDate", "periodLabel", "employeeCount", "totalAmount", "payees", "payer", "warnings", "correction")


# The refusals whose `details.message` is the builder's own sentence.
NAMED_REFUSALS = (
  "EMPLOYEE_BANK_INVALID",
  "GENERATOR_FAILED",
  "SWEDBANK_IDS_MISSING",
  "NORDEA_SIGNER_ID_MISSING",
  "NORDEA_AGREEMENT_ID_MISSING",
  "IBAN_MISSING",
  "BIC_MISSING",
)


class SalaryBankListQuery(BaseModel):
  """Query of the bank-list routes: the file format to list (default: the company's preferred format)."""

  model_config = ConfigDict(extra="ignore")
  format: Literal["pain001", "bg_lb"] | None = None


async def build_salary_bank_list(session: AsyncSession, *, company_id: Any, run_id: str, user_id: Any, file_format: str | None = None) -> dict[str, Any]:
  """`{"ok": True, "list"}` (the dry run's list fields) or the builder's refusal."""
  result = await build_salary_payment_file(session, company_id=company_id, run_id=run_id, user_id=user_id, file_format=file_format, dry_run=True)  # type: ignore[arg-type]
  if not result["ok"]:
    return result
  return {"ok": True, "list": {key: result[key] for key in LIST_KEYS}}


def salary_bank_list_file_name(bank_list: dict[str, Any]) -> str:
  """Download name of the bank-list PDF, beside the payment file it describes."""
  return f"banklista_lon_{bank_list['periodLabel']}_{bank_list['format']}.pdf"


def salary_bank_list_error_response(result: dict[str, Any], log: Any, request_id: str) -> JSONResponse:
  """The structured error for a refused bank list: the v1 payment-file codes; where the builder wrote a sentence
  naming the affected employees, the paying account or the missing bank ids, that sentence is the message, since it
  says what to fix."""
  refusal = salary_payment_file_refusal(result)
  if refusal is None:
    return error_response(result.get("cause"), log, request_id=request_id)
  message = result["details"].get("message")
  named = message if result["code"] in NAMED_REFUSALS and isinstance(message, str) and message else None
  kwargs: dict[str, Any] = {"request_id": request_id}
  if refusal.get("reason") is not None:
    kwargs["reason"] = refusal["reason"]
  if refusal.get("details"):
    kwargs["details"] = refusal["details"]
  if named:
    kwargs["message_sv"] = named
    # The paying account's refusal says it in English too.
    message_en = result["details"].get("message_en")
    if isinstance(message_en, str):
      kwargs["message_en"] = message_en
  return error_response_from_code(refusal["code"], log, **kwargs)


FORMAT_LABEL = {"pain001": "ISO 20022 pain.001", "bg_lb": "Bankgirot LB"}
REFERENCE_LABEL = {"pain001": "Referens (EndToEndId)", "bg_lb": "Utbetalningsnummer"}
PAYER_ACCOUNT_LABEL = {"pain001": "Från konto (IBAN)", "bg_lb": "Från bankgiro"}


def _warning_text(text: str) -> str:
  """A builder warning made drawable in Helvetica (WinAnsi): the settings-path arrow prints as '>'."""
  return pdf_text(text).replace("→", ">")


def bank_list_pdf_context(bank_list: dict[str, Any], generated_at: str) -> dict[str, Any]:
  """What the template prints, every value already formatted as the react-pdf document formatted it."""
  fmt = bank_list["format"]
  return {
    "title": "Banklista",
    "list": bank_list,
    "format_label": FORMAT_LABEL[fmt],
    "reference_label": REFERENCE_LABEL[fmt],
    "payer_account_label": PAYER_ACCOUNT_LABEL[fmt],
    "warnings": [_warning_text(w) for w in bank_list["warnings"]],
    "payees": [{**p, "amount_text": pdf_amount(p["amount"])} for p in bank_list["payees"]],
    "total_text": pdf_amount(bank_list["totalAmount"]),
    "generated_date": generated_at[:10],
    "app_name": get_branding().app_name.lower(),
  }


async def render_bank_list_pdf(bank_list: dict[str, Any], generated_at: str) -> bytes:
  return await render_pdf("salary/bank_list.html", bank_list_pdf_context(bank_list, generated_at), [TEMPLATES_DIR])
