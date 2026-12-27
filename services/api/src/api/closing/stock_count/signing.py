"""Signing the inventeringslista "på heder och samvete" (LIV 2 §; src/lib/bokslut/stock-count/signing.ts), two ways: with BankID
where signing is open for the company (the archived PDF goes through api.signing like any document, and the count follows the request
once it completes), or by hand: the name and day on the paper list, optionally with its scan. Either way the count is frozen from
then on and the bokslut checklist's inventory step is marked done with who and when."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import document_service
from api.bookkeeping.document_content import validate_document_file
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.closing import checklist
from api.closing.settings_repository import statement_company
from api.closing.stock_count import repository
from api.closing.stock_count.errors import StockCountError
from api.closing.stock_count.pdf import StockCountPdfInput, render_stock_count_pdf, stock_count_pdf_filename
from api.closing.stock_count.register import build_stock_count_view, load_fiscal_period, load_stock_count_record, load_stock_count_rows, write
from api.common.dates import stockholm_wall_time_to_utc, today_iso_stockholm
from api.models.corporate import SigningRequest
from api.signing import requests as signing

log = structlog.get_logger("bokslut/stock-count/signing")


async def stock_count_pdf_input(session: AsyncSession, company_id: UUID, view: Mapping[str, Any]) -> StockCountPdfInput:
  """What the PDF says: the count, its rows and totals, the company."""
  period = await load_fiscal_period(session, company_id, view["fiscal_period_id"])
  company = await statement_company(session, company_id)
  signed = view["status"] != "draft"
  return StockCountPdfInput(
    company_name=company.company_name if company else None,
    org_number=company.org_number if company else None,
    period_start=period.period_start,
    period_end=period.period_end,
    balance_date=view["balance_date"],
    count_date=view["count_date"],
    roll_forward_note=view["roll_forward_note"],
    note=view["note"],
    rows=view["rows"],
    totals=view["totals"],
    total_value=view["total_value"],
    signed_by=view["signer_name"] if signed else None,
    signed_on=_stockholm_day(view["signed_at"]) if signed and view["signed_at"] else None,
    generated_at=today_iso_stockholm(),
  )


def _stockholm_day(instant: str) -> str:
  return today_iso_stockholm(datetime.fromisoformat(instant))


async def render_stock_count_pdf_for(session: AsyncSession, company_id: UUID, count: Mapping[str, Any]) -> bytes:
  return await render_stock_count_pdf(await stock_count_pdf_input(session, company_id, count))


async def _mark_inventory_checklist_done(session: AsyncSession, company_id: UUID, user_id: UUID, record: Mapping[str, Any]) -> None:
  """Mark the bokslut checklist's inventory step done for the count's year, naming who signed and when. Best effort: the signed
  count is the record, the checklist row only points at it."""
  day = _stockholm_day(record["signed_at"]) if record["signed_at"] else today_iso_stockholm()
  note = f"Inventeringslista signerad {day} av {record['signer_name'] or ''}".strip()
  try:
    async with session.begin_nested():
      await checklist.set_checklist_item(
        session, company_id, user_id, record["fiscal_period_id"], {"item_key": "inventory_valued", "state": "done", "note": note}
      )
  except Exception as error:
    log.warning("inventory checklist step not marked", companyId=str(company_id), message=str(error))


async def _load_signable(session: AsyncSession, company_id: UUID, count_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """The draft and its rows, refused when it cannot be sent for signing."""
  record = await load_stock_count_record(session, company_id, count_id)
  rows = await load_stock_count_rows(session, company_id, record["id"])
  if record["status"] != "draft":
    raise StockCountError("STOCK_COUNT_LOCKED")
  if record["signing_request_id"]:
    raise StockCountError("STOCK_COUNT_SIGNING_PENDING")
  if not rows:
    raise StockCountError("STOCK_COUNT_EMPTY")
  return record, rows


async def sign_stock_count_manually(session: AsyncSession, company_id: UUID, user_id: UUID, count_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Signed by hand: name and day, and the scan when there is one. `input_` is {signer_name, signed_on, file: {name, buffer, type} |
  None}."""
  record, rows = await _load_signable(session, company_id, count_id)
  signed_document_id = None
  if file := input_.get("file"):
    if invalid := validate_document_file({"size": len(file["buffer"]), "type": file["type"]}):
      raise StockCountError("STOCK_COUNT_FILE_INVALID", {"reason": invalid})
    document = await document_service.upload_document(session, user_id, company_id, file, {"upload_source": "file_upload", "extractionOwner": "none"})
    signed_document_id = UUID(str(document["id"]))

  signed_on = input_["signed_on"]
  values = {
    "status": "signed",
    "signer_name": input_["signer_name"].strip(),
    "signed_at": datetime.now(UTC) if signed_on == today_iso_stockholm() else stockholm_wall_time_to_utc(signed_on, "12:00"),
    "signed_document_id": signed_document_id,
  }
  async with write(session):
    signed = await repository.update_count(session, company_id, UUID(record["id"]), status="draft", values=values)
  if signed is None:
    raise StockCountError("STOCK_COUNT_LOCKED")
  await _mark_inventory_checklist_done(session, company_id, user_id, signed)
  return build_stock_count_view(signed, rows)


async def request_stock_count_bankid_signature(ctx: OperationContext, count_id: str, input_: Mapping[str, Any]) -> OperationOutcome:
  """Send the list for BankID signing: the PDF is rendered and archived, one signer (the member asking, locked to their own BankID
  when they log in with one) gets a link, and the count is frozen while the request runs. `input_` is {signer_name, email}; the
  outcome that of create_signing_request."""
  session, company_id = ctx.session, ctx.company_id
  if refusal := await signing.signing_start_refusal(session, company_id):
    return OperationOutcome(ok=False, code=refusal)
  record, rows = await _load_signable(session, company_id, count_id)
  pdf = await render_stock_count_pdf_for(session, company_id, build_stock_count_view(record, rows))
  archived = await document_service.upload_document(
    session,
    ctx.user_id,
    company_id,
    {"name": stock_count_pdf_filename(record["balance_date"]), "buffer": pdf, "type": "application/pdf"},
    {"upload_source": "system", "extractionOwner": "none"},
  )
  email = input_.get("email")
  outcome = await signing.create_signing_request(
    ctx,
    {
      "document_id": str(archived["id"]),
      "title": f"Inventeringslista per {record['balance_date']}",
      "message": None,
      "expires_in_days": None,
      "send_email": bool(email),
      "created_via": "app",
      "annual_report_version_id": None,
      "signers": [
        {
          "name": input_["signer_name"].strip(),
          "email": email,
          "role_label": None,
          "user_id": str(ctx.user_id),
          "personal_number": None,
          "annual_report_signature_id": None,
        }
      ],
    },
  )
  if not outcome.ok or outcome.dry_run:
    return outcome
  async with write(session):
    values = {"signing_request_id": UUID(str(outcome.data["signing_request_id"]))}
    await repository.update_count(session, company_id, UUID(record["id"]), status="draft", values=values)
  return outcome


async def sync_stock_count_signing(session: AsyncSession, company_id: UUID, user_id: UUID, record: dict[str, Any]) -> dict[str, Any]:
  """Bring a count in line with its BankID request: completed signs the count (the signer's BankID name, the time, the signed copy),
  declined, cancelled or expired opens the draft again. A later read fills in the signed copy if the seal was still running. Answers
  the record as it now stands; a write the caller may not make (a viewer reading) leaves it as it was."""
  if not record["signing_request_id"]:
    return record
  if record["status"] != "draft" and record["signed_document_id"]:
    return record
  request_id = UUID(record["signing_request_id"])
  try:
    async with session.begin_nested():
      request = await repository.signing_request(session, company_id, request_id)
  except SQLAlchemyError as error:
    log.warning("signing request unreadable for the count", countId=record["id"], message=str(error))
    return record

  if request is not None and request.status == "completed":
    values = await _completed(session, company_id, record, request)
  elif record["status"] == "draft" and _reopens(request):
    values = {"signing_request_id": None}
  else:
    values = None
  if values is None:
    return record

  try:
    async with session.begin_nested():
      updated = await repository.update_count(session, company_id, UUID(record["id"]), status=record["status"], values=values)
  except SQLAlchemyError as error:
    log.warning("count not synced with its signing request", countId=record["id"], message=str(error))
    return record
  if updated is None:
    return record
  if record["status"] == "draft" and updated["status"] == "signed":
    await _mark_inventory_checklist_done(session, company_id, user_id, updated)
  return updated


async def _completed(session: AsyncSession, company_id: UUID, record: Mapping[str, Any], request: SigningRequest) -> dict[str, Any] | None:
  """What a completed request changes on the count."""
  if record["status"] != "draft":
    return {"signed_document_id": request.signed_document_id} if request.signed_document_id else None
  signer = await repository.first_signer(session, company_id, request.id)
  bankid_name = " ".join(part for part in (signer.bankid_given_name, signer.bankid_surname) if part).strip() if signer else ""
  return {
    "status": "signed",
    "signer_name": bankid_name or (signer.name if signer else None) or record["signer_name"] or "BankID",
    "signed_at": (signer.signed_at if signer else None) or request.completed_at or datetime.now(UTC),
    "signed_document_id": request.signed_document_id,
  }


def _reopens(request: SigningRequest | None) -> bool:
  if request is None or request.status in ("declined", "cancelled"):
    return True
  return request.status == "open" and request.expires_at <= datetime.now(UTC)


async def get_stock_count(session: AsyncSession, company_id: UUID, user_id: UUID, count_id: str) -> dict[str, Any]:
  """One count with its rows and totals, in step with its BankID request."""
  record = await sync_stock_count_signing(session, company_id, user_id, await load_stock_count_record(session, company_id, count_id))
  return build_stock_count_view(record, await load_stock_count_rows(session, company_id, record["id"]))
