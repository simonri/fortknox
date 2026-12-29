"""Bank file import routes (ports of src/app/api/import/bank-file/**, import_export.api.01 and .17):

GET    /import/bank-file                    the company's bank file imports, newest first (?limit, ?offset, ?status)
POST   /import/bank-file/parse              read a bank file and preview its rows
POST   /import/bank-file/check-duplicates   which parsed rows execute will skip as duplicates (read-only)
POST   /import/bank-file/execute            import the confirmed rows
POST   /import/bank-file/deposit-specification  attach a deposit specification's payments to the stored bank rows
DELETE /import/bank-file/{import_id}/undo   undo a completed import (owner/admin)
"""

import math
import re
from decimal import Decimal
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile
from starlette.responses import Response

from api.accounts.ops import attempt
from api.agent import service as operations
from api.auth.service import get_company_role
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.rows import pg_value
from api.cash_accounts.file_account import load_file_account_match
from api.common.api_schemas.tail import BankFileAccountIdentitySchema, BankFileCheckDuplicatesSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import js_trim, safe_parse, zod_output
from api.parties.rows import json_rows
from api.sie.bank_file import formats, import_file
from api.sie.bank_file.account_identity import account_identity
from api.sie.bank_file.arrival import archive_bank_file_original
from api.sie.bank_file.columns import unrecognized_columns_messages
from api.sie.bank_file.currency_summary import dominant_currency
from api.sie.bank_file.import_file import BankFileArrival, BankFileRefusal, ImportBankFileInput
from api.sie.bank_file.parser import generate_external_id, generate_file_hash, import_source, parse_bank_file
from api.sie.bank_file.types import BankFileAccountIdentity
from api.sie.bank_file.undo import undo_bank_import
from api.sie.bank_file.workbook import decode_bank_file
from api.sie.bgmax.parser import detect_bg_max
from api.sie.camt054.parser import detect_camt054
from api.sie.deposit_specification import attach_deposit_specification_file
from api.sie.endpoints import router
from api.sie.shared.encoding import decode_file_content
from api.sie.shared.list_range import range_error
from api.sie.shared.register_parse_route import size_mb
from api.sie.shared.workbook_reader import UnreadableWorkbookError
from api.sie.skattekonto_file.parser import detect_skattekonto_file
from api.transactions import dedup_preview

_STATUSES = ("pending", "processing", "completed", "failed", "undone")
_MAX_FILE_SIZE = 10 * 1024 * 1024
_DEFAULT_LIMIT = 20
_MAX_LIMIT = 100
_DIGITS = re.compile(r"[0-9]+")
_MAX_SAFE_INTEGER = 2**53 - 1


def _param(request: Request, name: str) -> str | None:
  values = request.query_params.getlist(name)
  return values[0] if values else None


def _non_negative_int(raw: str | None, fallback: int) -> int | None:
  """parseNonNegativeInt: a strictly-digits nonnegative integer, or None when the value is invalid."""
  if raw is None:
    return fallback
  if not _DIGITS.fullmatch(raw) or len(raw) > 400:
    return None
  number = int(raw)
  return number if number <= _MAX_SAFE_INTEGER else None


@router.get("/import/bank-file", summary="List the company's bank file imports", response_model=None)
@with_route_context("bank_file.list")
async def list_bank_file_imports(request: Request, ctx: RouteContext) -> Response:
  """{data, count, limit, offset}, newest first; feeds the 'Tidigare bankfilsimporter' table, where the undo lives. A
  limit, offset or status it cannot use is a 400, and limit is capped so one request cannot page the whole table."""
  raw_limit, raw_offset, status = _param(request, "limit"), _param(request, "offset"), _param(request, "status")
  limit = _non_negative_int(raw_limit, _DEFAULT_LIMIT)
  offset = _non_negative_int(raw_offset, 0)
  if limit is None or not 1 <= limit <= _MAX_LIMIT or offset is None or (status is not None and status not in _STATUSES):
    details = {"limit": raw_limit, "offset": raw_offset, "status": status, "maxLimit": _MAX_LIMIT}
    return error_response_from_code("BANK_FILE_LIST_INVALID_QUERY", ctx.log, request_id=ctx.request_id, details=details)

  where = "company_id = :company_id" + (" AND status = :status" if status else "")
  params: dict[str, Any] = {"company_id": ctx.company_id, **({"status": status} if status else {})}
  found = await attempt(
    ctx.session,
    f"SELECT * FROM bank_file_imports WHERE {where} ORDER BY created_at DESC LIMIT :limit OFFSET :offset",
    {**params, "limit": limit, "offset": offset},
  )
  total = await attempt(ctx.session, f"SELECT count(*) AS count FROM bank_file_imports WHERE {where}", params)
  count = total.first["count"] if total.first else 0
  error = found.error or total.error or range_error(offset, count)
  if error is not None:
    return JSONResponse({"error": get_error_message(error)}, status_code=500)
  return JSONResponse({"data": json_rows(found), "count": count, "limit": limit, "offset": offset})


@router.post("/import/bank-file/parse", summary="Parse a bank file", response_model=None)
@with_route_context("bank_file.parse")
async def parse_bank_file_upload(request: Request, ctx: RouteContext) -> Response:
  """Reads a CSV, XML or Excel (.xls, .xlsx) statement, detecting its format, and answers its rows. A workbook is read as
  semicolon text, which is answered as `file_content` for the manual column mapping; one the reader cannot open is
  refused, and a 500 is left for a fault on our side. The file is archived here as the import's original. Which rows are
  duplicates is /check-duplicates' question, since a generic CSV is parsed again in the browser."""
  form = await request.form()
  file = form.get("file")
  chosen = form.get("format")
  override: Any = chosen if isinstance(chosen, str) and chosen else None
  if not isinstance(file, UploadFile):
    return error_response_from_code("BANK_FILE_NO_FILE", ctx.log, request_id=ctx.request_id)
  data = await file.read()
  if len(data) > _MAX_FILE_SIZE:
    return error_response_from_code("BANK_FILE_TOO_LARGE", ctx.log, request_id=ctx.request_id, details={"sizeMb": size_mb(len(data))})
  filename = file.filename or ""
  log = ctx.log.bind(filename=filename, sizeBytes=len(data))

  # The step it threw on: the log's redaction can blank an error's message whole.
  stage = "decode"
  try:
    content, workbook = decode_bank_file(data, filename)
    stage = "detect"

    # A deposit specification (BG Max, camt.054) is not a statement: its deposits are bank rows that already exist, so it
    # goes to the deposit specification route (crm#1170, crm#1883), whatever format was chosen.
    if detect_bg_max(content) or detect_camt054(content):
      return error_response_from_code("BANK_FILE_DEPOSIT_SPEC_DETECTED", log, request_id=ctx.request_id)

    file_hash = generate_file_hash(content)
    earlier = await attempt(
      ctx.session,
      "SELECT id, status, imported_count, created_at FROM bank_file_imports WHERE company_id = :company_id AND file_hash = :file_hash",
      {"company_id": ctx.company_id, "file_hash": file_hash},
    )
    # `.single()`: several imports of one file read as none.
    if len(earlier.rows) == 1 and earlier.rows[0]["status"] == "completed":
      previous = json_rows(earlier)[0]
      details = {"importId": previous["id"], "importedCount": previous["imported_count"], "importedAt": previous["created_at"]}
      return error_response_from_code("BANK_FILE_DUPLICATE", log, request_id=ctx.request_id, details=details)

    # A skattekonto statement's rows belong on 1630 and have an importer of their own; a chosen format is the way past.
    if not override and detect_skattekonto_file(content, filename):
      return error_response_from_code("BANK_FILE_SKATTEKONTO_DETECTED", log, request_id=ctx.request_id)

    detected = None if override else formats.detect_file_format(content, filename)
    stage = "parse"
    parsed = parse_bank_file(content, filename, override)
    stage = "preview"

    # None of the bank's columns were found (crm#1236): name the file's columns and the needed ones.
    columns = parsed.get("unrecognized_columns")
    if not parsed["transactions"] and columns:
      message_sv, message_en = unrecognized_columns_messages(parsed["format_name"], columns)
      return error_response_from_code(
        "BANK_FILE_COLUMNS_UNRECOGNIZED",
        log,
        request_id=ctx.request_id,
        message_sv=message_sv,
        message_en=message_en,
        details={"format": parsed["format"], "found_columns": columns["found"], "expected_columns": columns["expected"]},
      )

    # This is the one request that holds the file: execute gets the parsed rows only. Best effort, keyed by the hash. A
    # file with nothing to import is not kept, but a generic CSV is mapped in the browser, so it always is.
    if parsed["transactions"] or parsed["format"] == "generic_csv":
      await archive_bank_file_original(ctx.company_id, file_hash=file_hash, filename=filename, data=data, mime=file.content_type)

    # The cash account the file's own account already is (crm#1204). Advisory here: execute reads it again and refuses
    # any other.
    account_match = None
    try:
      account_match = await load_file_account_match(ctx.session, ctx.company_id, parsed.get("account"), dominant_currency(parsed["transactions"]))
    except Exception as err:
      log.warning("bank file account match failed", error=str(err))

    preview = {
      "parse_result": pg_value(parsed),
      "detected_format": detected.id if detected else override,
      "detected_format_name": detected.name if detected else parsed["format_name"],
      "file_hash": file_hash,
      "filename": filename,
      "file_content": content if workbook else None,
      "account_match": account_match,
      "headers": [js_trim(header) for header in content.split("\n")[0].split(",")] if parsed["format"] == "generic_csv" else None,
    }
    return JSONResponse({"data": preview})
  except UnreadableWorkbookError as err:
    log.warning("bank file workbook unreadable", error=str(err), errorClass=type(err.__cause__ or err).__name__)
    return error_response_from_code("BANK_FILE_WORKBOOK_UNREADABLE", log, request_id=ctx.request_id)
  except Exception as err:
    log.error("bank file parse failed", error=str(err), errorClass=type(err).__name__, stage=stage)  # noqa: TRY400
    return error_response_from_code("BANK_FILE_PARSE_FAILED", log, request_id=ctx.request_id, details={"reason": get_error_message(err)})


@router.post("/import/bank-file/check-duplicates", summary="Preview which bank file rows are duplicates", response_model=None)
@with_route_context("bank_file.check_duplicates")
async def check_bank_file_duplicates(request: Request, ctx: RouteContext) -> Response:
  """The rows execute-side ingest will skip, so the wizard can warn before the user confirms. A door of its own because
  the generic CSV path re-parses in the browser. Runs the decision function execute runs over the same external ids;
  advisory while no settlement account is picked. Writes nothing."""
  try:
    body = await validate_body(request, BankFileCheckDuplicatesSchema, log=ctx.log, operation="bank_file.check_duplicates")
  except ValidationFailed as e:
    return e.response
  data = zod_output(body)
  file_format = data["format"]
  raws = [
    {
      "date": tx["date"],
      "description": tx["description"],
      "amount": tx["amount"],
      "currency": tx.get("currency") or "SEK",
      "external_id": generate_external_id(tx, file_format, index),
      # The channel tag execute stamps: the cross-channel and hand-entered mirrors are gated on it.
      "import_source": import_source(file_format),
    }
    for index, tx in enumerate(data["transactions"])
  ]
  options = {"settlementAccount": data["settlement_account"]} if "settlement_account" in data else {}
  return JSONResponse({"data": await dedup_preview.preview_duplicates(ctx.session, ctx.company_id, raws, options)})


def _with_money(tx: dict[str, Any]) -> dict[str, Any]:
  """The request's row with its JSON numbers as Decimal."""
  money = {key: Decimal(repr(tx[key])) for key in ("amount", "balance") if isinstance(tx.get(key), int | float) and not isinstance(tx[key], bool)}
  return {**tx, **money}


@router.post("/import/bank-file/execute", summary="Import confirmed bank file rows", response_model=None)
@with_route_context("bank_file.execute")
async def execute_bank_file_import(request: Request, ctx: RouteContext) -> Response:
  """Imports the rows the person confirmed: the ledger they picked is checked first, then import_bank_file does what
  every door does. A viewer is let through, and their rows land raw. The per-row skip list stays server-side: the
  wizard's preview already marked those rows; the answer keeps the count and its split by reason."""
  role = await get_company_role(ctx.session, ctx.user.id, company_id=ctx.company_id, role=ctx.role)
  if not role.ok:
    role.response.headers.setdefault("X-Request-Id", ctx.request_id)
    return role.response

  body = json_parse(await request.body())
  rows = body.get("transactions")
  if not rows:
    return error_response_from_code("BANK_FILE_NO_TRANSACTIONS", ctx.log, request_id=ctx.request_id)
  transactions: Any = [_with_money(tx) for tx in rows]
  log = ctx.log.bind(filename=body.get("filename"), fileHash=body.get("file_hash"), txCount=len(transactions))

  # The file names its own bank account (crm#1204). When that is already a cash account here, the rows belong on it and
  # on no other ledger. Checked before any write.
  account: BankFileAccountIdentity | None = None
  if body.get("account") is not None:
    parsed = safe_parse(BankFileAccountIdentitySchema, body["account"])
    if not parsed.success:
      issues = [{"code": i.code, "path": list(i.path), "message": i.message, **i.params} for i in parsed.error.issues] if parsed.error else []
      return error_response_from_code("VALIDATION_ERROR", log, request_id=ctx.request_id, details={"field": "account", "issues": issues})
    account = account_identity(**zod_output(parsed.data))

  def refused(refusal: BankFileRefusal) -> Response:
    return error_response_from_code(
      refusal.code, log, request_id=ctx.request_id, details=refusal.details, message_sv=refusal.message_sv, message_en=refusal.message_en
    )

  op = OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=log)
  chosen = await import_file.choose_bank_file_ledger(op, transactions, account, body.get("settlement_account", UNDEFINED))
  if isinstance(chosen, BankFileRefusal):
    return refused(chosen)

  outcome = await import_file.import_bank_file(
    op,
    ImportBankFileInput(
      transactions=transactions,
      format=body.get("format"),
      filename=body.get("filename"),
      file_hash=body.get("file_hash"),
      settlement_account=chosen.ledger,
      raw_insert_only=role.role == "viewer",
      arrival=BankFileArrival(fetched_by={"type": "user", "user_id": str(ctx.user.id)}, via="app"),
    ),
  )
  if isinstance(outcome, BankFileRefusal):
    return refused(outcome)
  summary = {key: value for key, value in outcome.ingest.items() if key != "skipped"}
  return JSONResponse({"data": {"import_id": outcome.import_id, **summary}})


@router.post("/import/bank-file/deposit-specification", summary="Attach a deposit specification", response_model=None)
@with_route_context("bank_file.deposit_specification", require_write=True)
async def attach_deposit_specification(request: Request, ctx: RouteContext) -> Response:
  """multipart/form-data: `file`, Bankgirot's BG Max file (crm#1170) or the bank's own notification of incoming payments
  (ISO 20022 camt.054, crm#1883), and `apply` ("true" writes; anything else is the preview, which reads and matches only).
  Each deposit in the file is attached to the stored bank row that is that deposit, as the row's split (one part per
  payment with OCR, payer and amount), and each payment gets the open customer invoice its reference names. Never creates
  or changes a bank row; a deposit with no stored row is reported and attaches when the same file is uploaded after the
  next bank sync."""
  form = await request.form()
  file = form.get("file")
  if not isinstance(file, UploadFile):
    return error_response_from_code("BANK_FILE_NO_FILE", ctx.log, request_id=ctx.request_id)
  data = await file.read()
  if len(data) > _MAX_FILE_SIZE:
    details = {"sizeMb": math.floor(len(data) / 1024 / 1024 + 0.5)}
    return error_response_from_code("BANK_FILE_TOO_LARGE", ctx.log, request_id=ctx.request_id, details=details)

  op = OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)
  outcome = await attach_deposit_specification_file(op, filename=file.filename or "", content=decode_file_content(data), dry_run=form.get("apply") != "true")
  if not outcome["ok"]:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  # The preview and the applied answer are the same summary; `applied` tells them apart.
  return JSONResponse({"data": jsonable_encoder(outcome["preview"] if outcome.get("dryRun") else outcome["data"])})


@router.delete("/import/bank-file/{import_id}/undo", summary="Undo a bank file import", response_model=None)
@with_route_context("bank_file.undo", require_write=True, uuid_params={"import_id": "BANK_FILE_UNDO_NOT_FOUND"})
async def undo_bank_file_import(request: Request, ctx: RouteContext, import_id: str) -> Response:
  """Deletes the import's unbooked transactions, ignored ones included, and marks it 'undone' so the same file can be
  imported again. Booked rows and rows with match history stay and are reported. Owner/admin only."""
  log = ctx.log.bind(bankFileImportId=import_id)
  op = OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=log)
  outcome = await undo_bank_import(op, import_id)
  if not outcome.ok:
    return operations.session_failure_response(outcome, log, ctx.request_id)
  return JSONResponse(
    {
      "success": True,
      "deletedTransactions": outcome.data["deleted_transactions"],
      "skippedBooked": outcome.data["skipped_booked"],
      "skippedMatchHistory": outcome.data["skipped_match_history"],
    }
  )
