"""The approvals of periods, year-end, verifikat and their underlag (from src/lib/pending-operations/commit.ts)."""

import math
from collections.abc import Awaitable, Callable, Mapping
from decimal import Decimal
from typing import Any, Final

from api.agent.inbox_pair_guard import refuse_when_pair_booked
from api.agent.pending.commit.results import (
  Approval,
  ExecutorResult,
  fail_unless_bookkeeping_error,
  in_savepoint,
  log,
  message_sv,
  read_row,
  registry_refusal,
  thrown_message,
)
from api.agent.pending.errors import PartialCommitError
from api.bookkeeping import kontantmetod_cutoff as cutoff
from api.bookkeeping import posting_port
from api.bookkeeping.bank_line_business_events import own_rows_storno_business_event
from api.bookkeeping.book_direct_prefill import book_direct_carries_face_amount, book_direct_document_currency
from api.bookkeeping.document_service import link_to_journal_entry
from api.bookkeeping.engine import LineInput, find_fiscal_period, validate_balance
from api.bookkeeping.ledger_business_events import correction_business_events, manual_voucher_business_event, voucher_storno_business_event
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.period_service import close_period, lock_period
from api.bookkeeping.period_status import resolve_period_status_for_date
from api.bookkeeping.voucher_gaps import save_voucher_gap_explanation, voucher_gap_explanation_from_params
from api.bookkeeping.voucher_warnings_guard import record_voucher_warnings_acknowledged, run_voucher_warnings_guard
from api.bookkeeping.year_end_service import execute_year_end_closing, generate_opening_balances
from api.common.api_schemas.sie import SIEImportFlagsSchema
from api.common.dates import has_ended, today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.errors import classify_error, is_period_lock_refusal
from api.common.js_error import is_number
from api.common.js_json import js_number, js_to_number
from api.common.structured_errors import get_error_entry
from api.common.user_facing import user_facing_code
from api.common.zod import safe_parse, zod_output
from api.companies.entity_type import parse_entity_type
from api.currency.revaluation import execute_currency_revaluation
from api.dimensions.resolver import coerce_dimensions_bag
from api.documents.inbox_item_claim import ClaimOptions, claim_inbox_item_or_reverse_entry, read_inbox_item_booking_state
from api.documents.link_document import LinkDocumentInput, LinkDocumentRefusal, link_document_copy_to_voucher, link_document_to_voucher
from api.documents.link_holder import DocumentAlreadyLinkedError, document_held_elsewhere_reason_sv, is_document_immutability_refusal
from api.money import from_double, to_double
from api.operations.inbox_companion import companion_context, follow_paired_receipt
from api.reconciliation import db
from api.reconciliation.voucher_bank_link import link_open_bank_rows_to_corrected_voucher, link_open_bank_rows_to_voucher
from api.sie.import_jobs import SIEJobDatabaseError, SIEJobValidationError
from api.sie.job_submission import submit_sie_job
from api.sie.opening_balance_existing import (
  OPENING_BALANCE_EXISTS_CODE,
  OpeningBalanceExistsError,
  existing_opening_balance_message,
  find_existing_opening_balance,
  link_opening_balance,
)
from api.vat.kontantmetod_cutoff_preflight import kontantmetod_cutoff_preflight, kontantmetod_cutoff_write_dates
from api.vat.moved_correction_vat import correction_landing

_PERIOD_LOCKED: Final = "Räkenskapsperioden är låst. Öppna perioden eller använd omprövning för redan inlämnade momsdeklarationer."
_BY_ID: Final = "id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"


def _user_created() -> dict[str, Any]:
  """What the door saw, for the posting port's events: the operation its person approved."""
  return {"linkBasis": link_basis_columns("user_created")}


# ── Periods and year-end ─────────────────────────────────────────────────────────────────────────────────────


async def _period_transition(approval: Approval, transition: Callable[..., Awaitable[Mapping[str, Any]]], timestamp: str, fallback: str) -> ExecutorResult:
  period_id = approval.params.get("fiscal_period_id")
  if not period_id:
    return {"error": "fiscal_period_id is required", "status": 400}
  try:
    period = await in_savepoint(approval, transition(approval.session, approval.company_id, approval.user_id, period_id))
  except Exception as err:
    # period_service's refusals carry their codes, so the approval answers the same one as the dashboard and v1.
    code = classify_error(err).code
    if code == "UNKNOWN_ERROR":
      return {"error": thrown_message(err) or fallback, "status": 400}
    entry = get_error_entry(code)
    return {"error": thrown_message(err) or fallback, "status": entry.http_status if entry else 400, "errorCode": code}
  return {"data": {"period_id": str(period["id"]), timestamp: period[timestamp]}}


async def commit_close_period(approval: Approval) -> ExecutorResult:
  return await _period_transition(approval, close_period, "closed_at", "Close failed")


async def commit_lock_period(approval: Approval) -> ExecutorResult:
  return await _period_transition(approval, lock_period, "locked_at", "Lock failed")


async def commit_run_year_end(approval: Approval) -> ExecutorResult:
  period_id = approval.params.get("fiscal_period_id")
  if not period_id:
    return {"error": "fiscal_period_id is required", "status": 400}
  try:
    result = await in_savepoint(approval, execute_year_end_closing(approval.session, approval.company_id, approval.user_id, period_id, _user_created))
  except Exception as err:
    return fail_unless_bookkeeping_error(err, "Year-end failed", 400)

  def id_of(name: str) -> Any:
    return (result.get(name) or {}).get("id")

  return {
    "data": {
      "closing_entry_id": id_of("closingEntry"),
      "next_period_id": id_of("nextPeriod"),
      "opening_balance_entry_id": id_of("openingBalanceEntry"),
    }
  }


async def commit_set_opening_balances(approval: Approval) -> ExecutorResult:
  closed_id, next_id = approval.params.get("closed_period_id"), approval.params.get("next_period_id")
  if not closed_id or not next_id:
    return {"error": "closed_period_id and next_period_id are required", "status": 400}
  try:
    entry = await in_savepoint(approval, generate_opening_balances(approval.session, approval.company_id, approval.user_id, closed_id, next_id, _user_created))
  except OpeningBalanceExistsError as err:
    # Refused before anything was posted, with the code the staging tool and create_voucher use.
    return {"error": thrown_message(err), "errorCode": OPENING_BALANCE_EXISTS_CODE, "status": 409}
  except Exception as err:
    return fail_unless_bookkeeping_error(err, "Opening balances failed", 400)
  return {"data": {"opening_balance_entry_id": entry["id"]}}


async def commit_run_currency_revaluation(approval: Approval) -> ExecutorResult:
  period_id, closing_date = approval.params.get("fiscal_period_id"), approval.params.get("closing_date")
  if not period_id or not closing_date:
    return {"error": "fiscal_period_id and closing_date are required", "status": 400}
  try:
    result = await in_savepoint(approval, execute_currency_revaluation(approval.session, approval.company_id, closing_date, period_id, approval.user_id))
  except Exception as err:
    return fail_unless_bookkeeping_error(err, "Revaluation failed", 400)
  if not result:
    return {"data": {"entry_id": None, "items_revalued": 0, "message": "No foreign-currency items to revalue"}}
  return {"data": {"entry_id": result["entry"]["id"], "items_revalued": len(result["preview"]["items"])}}


async def commit_explain_voucher_gap(approval: Approval) -> ExecutorResult:
  result = await save_voucher_gap_explanation(approval.session, approval.company_id, approval.user_id, voucher_gap_explanation_from_params(approval.params))
  if not result["ok"]:
    return {"error": message_sv(result["code"]), "errorCode": result["code"], "status": result["status"]}
  return {"data": {"explanation_id": result["data"]["id"]}}


# ── Kontantmetodens bokslutsavgränsning ──────────────────────────────────────────────────────────────────────


def _strict_string_list(value: Any) -> list[str] | None:
  """Absent is empty; anything but a list of strings is None."""
  if value is None:
    return []
  return value if isinstance(value, list) and all(isinstance(v, str) for v in value) else None


def _cutoff_answer(result: Any, refusals: list[Any], amended: Any) -> dict[str, Any]:
  def named(item: Any) -> dict[str, Any]:
    return {"side": item.side, "invoice_id": item.invoice_id, "reference": item.reference}

  return {
    "posted": [{**named(c), "journal_entry_id": c.entry_id} for c in result.posted],
    "compensated": [{**named(c), "journal_entry_id": c.entry_id, "storno_entry_id": c.storno_entry_id, "code": c.code} for c in result.compensated],
    "corrected": [
      {**named(c), "cash_entry_id": c.entry_id, "storno_entry_id": c.storno_entry_id, "correction_entry_id": c.correction_entry_id} for c in result.corrected
    ],
    "correction_failed": [{**named(c), "cash_entry_id": c.entry_id, "code": c.code, "message": c.message} for c in result.correction_failed],
    "manual_corrections": [
      {
        **named(r),
        "cash_entry_id": r.entry_id,
        "entry_date": r.entry_date,
        "reason": r.reason,
        "code": "KONTANTMETOD_CUTOFF_PAID_BEFORE_POSTING_MANUAL",
      }
      for r in refusals
    ],
    "amended_vat_periods_required": amended,
    "remaining": result.remaining,
  }


async def commit_post_kontantmetod_cutoff(approval: Approval) -> ExecutorResult:
  """Per invoice (#3440): assesses the period again, recomputes every carry and every correction of a cash verifikat booked before the cut-off, and
  posts only when the fingerprint the approver saw (acknowledgements included) still matches. The pre-flight (locks, filed VAT periods) runs
  again here, before any write."""
  session, company_id, params = approval.session, approval.company_id, approval.params
  period_id, staged_end = params.get("fiscal_period_id"), params.get("period_end")
  staged_type, staged_fingerprint = params.get("entity_type"), params.get("preview_fingerprint")
  filed_acknowledged = _strict_string_list(params.get("acknowledge_filed_vat_periods"))
  legacy_acknowledged = _strict_string_list(params.get("acknowledge_legacy_invoice_ids"))
  if not period_id or not staged_end or not staged_type or not staged_fingerprint or filed_acknowledged is None or legacy_acknowledged is None:
    return {"error": "Invalid staged kontantmetod cut-off parameters", "status": 400}

  period, _ = await read_row(
    session, f"SELECT id, period_start, period_end, is_closed, locked_at FROM fiscal_periods WHERE {_BY_ID}", {"id": period_id, "c": company_id}
  )
  settings, _ = await read_row(session, "SELECT accounting_method, entity_type FROM company_settings WHERE company_id = :c", {"c": company_id})
  if not period:
    return {"error": "Fiscal period not found", "status": 404}
  if period["is_closed"] or period["locked_at"]:
    return {"error": "Räkenskapsperioden är stängd eller låst", "status": 409}
  if not has_ended(period["period_end"], today_iso_stockholm()):
    return {"error": "Bokslutsavgränsningen kan bokföras först efter periodens slut", "status": 409}
  if period["period_end"] != staged_end or settings is None or settings["entity_type"] != staged_type:
    return {"error": "Period- eller företagsuppgifter har ändrats sedan förhandsgranskningen", "status": 409}
  if settings["accounting_method"] != "cash":
    return {"error": "Företaget använder inte kontantmetoden", "status": 409}
  try:
    return await in_savepoint(
      approval,
      _post_cutoff(approval, period, parse_entity_type(settings["entity_type"]), staged_fingerprint, filed_acknowledged, legacy_acknowledged),
    )
  except PartialCommitError:
    raise
  except Exception as err:
    return fail_unless_bookkeeping_error(err, "Kontantmetodens bokslutsavgränsning misslyckades", 400)


async def _post_cutoff(
  approval: Approval, period: dict[str, Any], entity_type: str, staged_fingerprint: str, filed_acknowledged: list[str], legacy_acknowledged: list[str]
) -> ExecutorResult:
  session, company_id, period_end = approval.session, approval.company_id, period["period_end"]
  assessment = await cutoff.assess_kontantmetod_cutoff(session, company_id, period, None, entity_type, acknowledged_legacy_invoice_ids=legacy_acknowledged)
  # A legacy period (aggregate cut-off with vändning) takes no new posting: its cut-off stands or is corrected by hand.
  if assessment.mode == "legacy":
    return {
      "error": "Perioden har redan en äldre bokslutsavgränsning med vändning. Den bedöms som tidigare och inget nytt bokförs i den.",
      "status": 409,
    }
  collection = assessment.collection
  try:
    manual = cutoff.resolve_kontantmetod_manual_carries(collection, approval.params.get("manual_carries"))
  except cutoff.KontantmetodManualCarryError as err:
    return {"error": err.message, "errorCode": err.code, "status": 409}
  plans = [*assessment.plans, *manual]
  if not plans and not collection.paid_before_posting:
    return {
      "error": "Kontantmetodens bokslutsavgränsning är redan bokförd för perioden"
      if assessment.complete
      else "Det finns inget att bokföra automatiskt: de fakturor som återstår måste hanteras manuellt",
      "status": 409,
    }
  previewed = await cutoff.preview_paid_before_posting_corrections(session, company_id, collection.paid_before_posting, assessment.plans)
  corrections, refusals = previewed.corrections, previewed.refusals
  fingerprint = cutoff.cutoff_preview_fingerprint(
    collection=collection,
    lines=assessment.lines,
    entity_type=entity_type,
    period_end=period_end,
    plans=plans,
    corrections=corrections,
    correction_refusals=refusals,
    acknowledged_filed_vat_periods=filed_acknowledged,
    acknowledged_legacy_invoice_ids=legacy_acknowledged,
  )
  if fingerprint != staged_fingerprint:
    return {"error": "Reskontran har ändrats sedan förhandsgranskningen. Skapa en ny förhandsgranskning innan du bokför.", "status": 409}

  preflight = await kontantmetod_cutoff_preflight(
    session,
    company_id,
    dates=kontantmetod_cutoff_write_dates(period_end, plans, corrections),
    acknowledged_filed_vat_periods=filed_acknowledged,
    manual_correction_dates=[day for day in (*(m.entry_date for m in collection.paid_before_posting_manual), *(r.entry_date for r in refusals)) if day],
  )
  if not preflight["ok"]:
    entry = get_error_entry(preflight["code"])
    return {"error": preflight["message_sv"], "errorCode": preflight["code"], "status": entry.http_status if entry else 409}

  correctable = {(c.side, c.invoice_id, c.entry_id) for c in corrections}
  try:
    result = await cutoff.post_kontantmetod_cutoff(
      session,
      company_id,
      approval.user_id,
      fiscal_period_id=period["id"],
      period_end=period_end,
      plans=plans,
      paid_before_posting=[item for item in collection.paid_before_posting if (item.side, item.invoice_id, item.entry_id) in correctable],
      unknown_vat_treatment=collection.unknown_vat_treatment,
      stray_vat_on_zero_rate=collection.stray_vat_on_zero_rate,
      posting=_user_created,
    )
  except cutoff.KontantmetodCutoffPartialError as err:
    raise PartialCommitError(err.message, err.posted_ids, err.cause) from err
  return {"data": _cutoff_answer(result, refusals, preflight["amended_vat_periods_required"])}


# ── Underlag ─────────────────────────────────────────────────────────────────────────────────────────────────


def _document_refusal(refusal: LinkDocumentRefusal) -> ExecutorResult:
  details = refusal.details
  match refusal.code:
    case "DOC_LINK_ALREADY_LINKED":
      error = (
        "Bilagan är redan kopplad till en rad på verifikationen och kopplingen kan inte ändras (BFL 5 kap 6 §)."
        if details.get("line_change")
        else document_held_elsewhere_reason_sv(details.get("holder"))
      )
      return {"error": error, "status": 409, "errorCode": refusal.code}
    case "PERIOD_LOCKED":
      return {"error": message_sv("DOC_UPLOAD_PERIOD_LOCKED"), "status": 409, "errorCode": refusal.code}
    case _:
      missing = {"document": "Bilagan hittades inte.", "journal_entry": "Verifikationen hittades inte."}
      return {"error": missing.get(details["resource"], "Raden finns inte på verifikationen."), "status": 404, "errorCode": refusal.code}


def _is_document_conflict(err: BaseException) -> bool:
  """The immutability trigger refused the write, typed by link_to_journal_entry or raw."""
  return isinstance(err, DocumentAlreadyLinkedError) or is_document_immutability_refusal(thrown_message(err))


def _document_failure(err: BaseException) -> str:
  """A locked period is recoverable by unlocking, and the raw trigger text is English database prose. Everything else goes through
  get_error_message, so nothing reaches the Granskning panel untranslated."""
  if is_period_lock_refusal(err):
    return message_sv("DOC_UPLOAD_PERIOD_LOCKED")
  if _is_document_conflict(err):
    return "Bilagan är redan kopplad till en verifikation och kopplingen kan inte ändras (BFL 5 kap 6 §)."
  return str(get_error_message(err))


async def _link_document(approval: Approval, link: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None, ExecutorResult | None]:
  """(the row now on the verifikat, the document it is a copy of, the refusal). Staged as a copy (crm#1171), the verifikat gets a byte-identical
  copy whatever is approved first: the document itself never moves."""
  session, company_id = approval.session, approval.company_id
  input_ = LinkDocumentInput(
    document_id=link["document_id"], journal_entry_id=link["journal_entry_id"], journal_entry_line_id=link.get("journal_entry_line_id")
  )
  async with session.begin_nested():
    if link.get("copy") is True:
      copied = await link_document_copy_to_voucher(session, company_id, approval.user_id, input_)
      if isinstance(copied, LinkDocumentRefusal):
        return None, None, _document_refusal(copied)
      return copied.document, link["document_id"], None
    outcome = await link_document_to_voucher(session, company_id, input_, expect_inbox_item=True)
  if isinstance(outcome, LinkDocumentRefusal):
    return None, None, _document_refusal(outcome)
  if outcome.document is None:
    raise RuntimeError("link_document_to_voucher: unexpected dry-run outcome")
  return outcome.document, None, None


async def commit_link_document_to_voucher(approval: Approval) -> ExecutorResult:
  params = approval.params
  if not params.get("document_id") or not params.get("journal_entry_id"):
    return {"error": "document_id and journal_entry_id are required", "status": 400}
  try:
    document, copy_of, refused = await _link_document(approval, params)
  except Exception as err:
    return {"error": _document_failure(err), "status": 409 if is_period_lock_refusal(err) or _is_document_conflict(err) else 500}
  if document is None:
    return refused or {}
  return {
    "data": {
      "document_id": document["id"],
      "file_name": document["file_name"],
      "journal_entry_id": document["journal_entry_id"],
      "journal_entry_line_id": document.get("journal_entry_line_id"),
      **({"copy_of_document_id": copy_of} if copy_of else {}),
    }
  }


async def commit_link_documents_to_vouchers(approval: Approval) -> ExecutorResult:
  """One link at a time, each against the books as the one before left them, through what the single-document executor runs. A batch that linked
  nothing is a failure: recorded as committed it would assert a run that changed nothing."""
  links = approval.params.get("links")
  if not isinstance(links, list) or not links:
    return {"error": "links is required (non-empty)", "status": 400}
  linked: list[dict[str, Any]] = []
  skipped: list[dict[str, Any]] = []

  def skip(link: Mapping[str, Any], reason: str) -> None:
    given = {name: link.get(name) if link.get(name) is not None else "(saknas)" for name in ("document_id", "journal_entry_id")}
    skipped.append({**given, "reason": reason})

  for link in links:
    if not link.get("document_id") or not link.get("journal_entry_id"):
      skip(link, "Raden saknar dokument-id eller verifikations-id.")
      continue
    try:
      document, copy_of, refused = await _link_document(approval, link)
    except Exception as err:
      skip(link, _document_failure(err))
      continue
    if document is None:
      skip(link, (refused or {}).get("error", ""))
    elif copy_of:
      linked.append({"document_id": document["id"], "journal_entry_id": link["journal_entry_id"], "copy_of_document_id": copy_of})
    else:
      linked.append({"document_id": document["id"], "journal_entry_id": document["journal_entry_id"]})
  if not linked:
    return {
      "error": f"Inga bilagor kunde länkas ({len(skipped)} hoppades över). Första orsak: {skipped[0]['reason'] if skipped else 'okänd'}",
      "status": 409,
    }
  log.info(
    "link_documents_to_vouchers committed",
    companyId=str(approval.company_id),
    operationType="link_documents_to_vouchers",
    requested=len(links),
    linkedCount=len(linked),
    skippedCount=len(skipped),
  )
  return {"data": {"linked_count": len(linked), "skipped_count": len(skipped), "linked": linked, "skipped": skipped}}


# ── SIE ──────────────────────────────────────────────────────────────────────────────────────────────────────

_SIE_FLAGS: Final = {
  "createFiscalPeriod": "create_fiscal_period",
  "importOpeningBalances": "import_opening_balances",
  "importTransactions": "import_transactions",
  "updateAccountNames": "update_account_names",
}


async def commit_import_sie(approval: Approval) -> ExecutorResult:
  """The approval commits the submission; the durable job has its own status. Only an MCP tool stages import_sie: the agent sent the file, the
  person approved it. Every opt-in counts only as the literal value, since the staged params are the caller's JSON."""
  params = approval.params
  content, filename, mappings = params.get("file_content"), params.get("filename"), params.get("mappings")
  # An absent flag takes the job's default (import everything).
  flags = safe_parse(SIEImportFlagsSchema, {name: params[staged] for name, staged in _SIE_FLAGS.items() if staged in params})
  if not flags.success:
    return {
      "error": "create_fiscal_period, import_opening_balances, import_transactions and update_account_names must be booleans",
      "status": 400,
    }
  if not content or not filename or not isinstance(mappings, list):
    return {"error": "file_content, filename, and mappings are required", "status": 400}

  opening_series = params.get("opening_balance_series")
  options: dict[str, Any] = {
    "filename": filename,
    **zod_output(flags.data),
    "confirmOrgNumberMismatch": params.get("confirm_org_number_mismatch") is True,
  }
  if "voucher_series" in params:
    options["voucherSeries"] = params["voucher_series"]
  if isinstance(opening_series, str):
    options["openingBalanceSeries"] = opening_series
  if params.get("only_used_accounts") is True:
    options["onlyUsedAccounts"] = True
  # Append the file's new vouchers to the year's import (issue #108): the job plans again and refuses what changed since.
  if params.get("on_existing_year") == "append":
    options["onExistingPeriod"] = "append"
    if params.get("include_possible_duplicates") is True:
      options["includePossibleDuplicates"] = True
    if params.get("series_map"):
      options["seriesMap"] = params["series_map"]
  try:
    job = await submit_sie_job(
      approval.session,
      approval.company_id,
      approval.user_id,
      content,
      mappings,
      options,
      None,
      "sie_file",
      {"source": "sie", "via": "mcp", "fetchedBy": {"type": "user", "user_id": str(approval.user_id), "label": "mcp-approval"}},
    )
  except (SIEJobDatabaseError, SIEJobValidationError) as err:
    # Nothing started. Answered with its code, the reader's sentence and the registry's remediation, not the database's English (crm#1272).
    entry = None
    if (isinstance(err, SIEJobDatabaseError) or user_facing_code(err)) and (err.code or "").startswith("SIE_"):
      entry = get_error_entry(err.code or "")
    if entry is None:
      raise
    return {
      "error": thrown_message(err) if user_facing_code(err) else entry.message_sv,
      "status": entry.http_status,
      "errorCode": err.code or "",
      **({"data": {"remediation": entry.remediation}} if entry.remediation else {}),
    }
  return {
    "data": {
      "import_id": job["id"],
      "operation_id": job["id"],
      "state": job["job_state"],
      "accepted": True,
      "status_tool": "gnubok_sie_import_status",
      "fiscal_period_id": job["fiscal_period_id"],
    }
  }


# ── Verifikat ────────────────────────────────────────────────────────────────────────────────────────────────


def _number(value: Any) -> Any:
  """`Number(value)`, a Decimal for a numeric string; NaN for anything else."""
  if value is None:
    return 0
  if isinstance(value, str):
    parsed = js_to_number(value)
    return from_double(parsed) if math.isfinite(parsed) else parsed
  return value if is_number(value) else math.nan


def _amount(value: Any) -> Any:
  """`Number(value) || 0`."""
  if value is None:
    return Decimal(0)
  number = _number(value)
  return Decimal(0) if number != number else number or Decimal(0)


def normalize_voucher_lines(raw: Any) -> list[LineInput]:
  """normalizeVoucherLines: staged JSON lines as the engine's line shape. The MCP tool validated them, so this only coerces, except the
  dimensions, which pass the same constraints as the API's line schema (SOC 2 PI1.1)."""
  if not isinstance(raw, list):
    return []
  lines: list[LineInput] = []
  for given in raw:
    line: LineInput = {
      "account_number": str(given.get("account_number")),
      "debit_amount": _amount(given.get("debit_amount")),
      "credit_amount": _amount(given.get("credit_amount")),
    }
    for name in ("line_description", "currency", "tax_code", "cost_center", "project"):
      if given.get(name):
        line[name] = str(given[name])
    for name in ("amount_in_currency", "exchange_rate"):
      if name in given:
        line[name] = _number(given[name])
    dimensions = coerce_dimensions_bag(given.get("dimensions"))
    if dimensions is not None:
      line["dimensions"] = dimensions
    lines.append(line)
  return lines


async def _opening_balance_refusal(approval: Approval, lines: list[LineInput], entry_date: str, period_id: str) -> ExecutorResult | None:
  """What a staged IB must be to keep source_type 'opening_balance' (bank reconciliation leaves only that type out of the period's movement):
  balance-sheet accounts only, dated on the year's first day, and the year's only IB."""
  foreign = list(dict.fromkeys(line["account_number"] for line in lines if line["account_number"][:1] not in ("1", "2")))
  if foreign:
    return {
      "error": f"Ingående balans får bara innehålla balanskonton (klass 1-2). Dessa konton hör inte hemma i en IB: {', '.join(foreign)}. "
      + "Bokför resultatkonton som en vanlig verifikation utan is_opening_balance.",
      "status": 400,
    }
  period, error = await read_row(approval.session, f"SELECT period_start, name FROM fiscal_periods WHERE {_BY_ID}", {"id": period_id, "c": approval.company_id})
  if error is not None or period is None:
    return {"error": "Räkenskapsperioden hittades inte.", "status": 404}
  if entry_date != period["period_start"]:
    return {
      "error": f"En ingående balans måste dateras på räkenskapsårets första dag ({period['period_start']}). Angivet datum: {entry_date}. "
      + "Ändra datumet eller bokför som en vanlig verifikation utan is_opening_balance.",
      "status": 400,
    }
  # One IB per year: every report reads a second one as the IB plus a movement of the same balances. Another can be posted between staging and
  # approval, and the check fails closed.
  try:
    async with approval.session.begin_nested():
      existing = await find_existing_opening_balance(approval.session, approval.company_id, period_id)
  except Exception as err:
    log.warning("create_voucher: existing-IB check failed, refusing the IB", fiscalPeriodId=period_id, error=thrown_message(err))
    return {"error": "Det gick inte att kontrollera om räkenskapsåret redan har en ingående balans. Försök igen.", "status": 500}
  if existing:
    return {"error": existing_opening_balance_message(existing), "errorCode": OPENING_BALANCE_EXISTS_CODE, "status": 409}
  return None


async def _inbox_refusal(approval: Approval, item_id: str, lines: list[LineInput]) -> tuple[str | None, ExecutorResult | None]:
  """(the stale pointer the booking replaces, the refusal). Staging checked the item, but another booking can land before the approval: a second
  one posted a duplicate verifikat (accounted#14)."""
  booking = await read_inbox_item_booking_state(approval.session, approval.company_id, item_id)
  if booking["state"] == "error":
    return None, {"error": "Det gick inte att läsa underlaget. Försök igen.", "status": 500}
  if booking["state"] == "missing":
    return None, {"error": f"Inbox item {item_id} not found for this company.", "status": 404}
  if booking["state"] == "booked":
    held = {name: booking[name] for name in ("journal_entry_id", "supplier_invoice_id") if booking.get(name)}
    refusal = registry_refusal("INBOX_ITEM_ALREADY_BOOKED", fallback="Underlaget är redan bokfört.")
    return None, {**refusal, "status": 409, "data": held}
  # A foreign underlag booked with its own total as a kronor line posts 100 EUR as 100 kr (crm#1146).
  extracted = booking.get("extracted_data")
  if book_direct_carries_face_amount(extracted, lines):
    refusal = registry_refusal("INBOX_BOOK_DIRECT_FX_FACE_AMOUNT", fallback="Beloppen är underlagets belopp i utländsk valuta, inte kronor.")
    return None, {**refusal, "status": 400, "data": {"currency": book_direct_document_currency(extracted)}}
  # The other half of this purchase is booked already: approving would book it twice.
  pair = await refuse_when_pair_booked(approval.session, approval.company_id, item_id)
  if pair:
    return None, {"error": pair["message_sv"], "errorCode": pair["code"], "status": 409, "data": pair["details"]}
  return booking["replaces"], None


async def _claim_inbox_item(approval: Approval, item_id: str, entry_id: str, replaces: str | None) -> ExecutorResult | None:
  """Two approvals for one item can both pass the read before the posting; the compare-and-set lets one keep its verifikat and reverses the
  other's. That voucher number is used, so the operation lands in failed_partial carrying the id."""
  claim = await claim_inbox_item_or_reverse_entry(
    approval.session,
    approval.company_id,
    approval.user_id,
    item_id,
    entry_id,
    ClaimOptions(
      expected=replaces,
      # A storno the door makes of its own accord.
      storno_event=lambda: own_rows_storno_business_event("inbox_item", item_id, today_iso_stockholm(), link_basis_columns("system_derived")),
    ),
  )
  if claim["status"] == "claimed":
    return None
  if claim["status"] == "taken":
    return {
      "error": "Underlaget bokfördes samtidigt i en annan verifikation. Verifikationen som skapades här har återförts med en storno.",
      "errorCode": "INBOX_ITEM_ALREADY_BOOKED",
      "status": 409,
      "partialPostedIds": {"journal_entry_id": entry_id},
    }
  message = claim["error"]["message"]
  return {
    "error": f"Verifikationen kunde inte kopplas till underlaget och har återförts med en storno: {message}",
    "status": 500,
    "partialPostedIds": {"journal_entry_id": entry_id},
  }


async def _attach_document(approval: Approval, document_id: str, entry_id: str) -> None:
  """The verifikat is posted and immutable either way: a failed attach is logged, not rolled back."""
  try:
    async with approval.session.begin_nested():
      await link_to_journal_entry(approval.session, approval.company_id, document_id, entry_id, link_basis_columns("user_created"))
  except Exception as err:
    log.warning("Failed to attach inbox document to new voucher", documentId=document_id, journalEntryId=entry_id, error=thrown_message(err))


async def commit_create_voucher(approval: Approval) -> ExecutorResult:
  params = approval.params
  entry_date, description = params.get("entry_date"), params.get("description")
  lines = normalize_voucher_lines(params.get("lines"))
  if not entry_date or not description or len(lines) < 2:
    return {"error": "entry_date, description, and at least two lines are required", "status": 400}
  # The engine runs the same check: this is the Swedish 400 before it.
  balanced, total_debit, total_credit = validate_balance(lines)
  if not balanced:
    return {
      "error": f"Verifikationen balanserar inte: debet {js_number(to_double(total_debit))} SEK, kredit {js_number(to_double(total_credit))} SEK.",
      "status": 400,
    }

  period_id = params.get("fiscal_period_id") or await find_fiscal_period(approval.session, approval.company_id, entry_date)
  if not period_id:
    return {
      "error": f"Ingen öppen räkenskapsperiod täcker datumet {entry_date}. Öppna en period eller välj ett annat datum.",
      "status": 400,
    }
  # Derived here: never trust params.source_type, which would let a staged row claim 'bank' or 'invoice' in the audit trail.
  is_opening = params.get("is_opening_balance") is True
  if is_opening and (refused := await _opening_balance_refusal(approval, lines, entry_date, period_id)):
    return refused
  item_id = params.get("inbox_item_id")
  replaces: str | None = None
  if item_id:
    replaces, refused = await _inbox_refusal(approval, item_id, lines)
    if refused:
      return refused

  # The booking-time warnings against the books as they are now: a duplicate posted since the staging is refused until it too is confirmed. An
  # IB is never asked.
  guard: Mapping[str, Any] | None = None
  if not is_opening:
    staged = params.get("acknowledged_warnings")
    guard = await run_voucher_warnings_guard(
      approval.session,
      approval.company_id,
      {"entry_date": entry_date, "description": description, "lines": lines},
      log,
      acknowledged=[*(staged if isinstance(staged, list) else []), *(approval.acknowledged_warnings or [])],
    )
    if not guard["ok"]:
      refusal = registry_refusal(guard["code"], fallback="Verifikationen behöver bekräftas.")
      return {**refusal, "status": 409, "data": guard["details"]}
  try:
    return await in_savepoint(approval, _post_voucher(approval, lines, period_id, "opening_balance" if is_opening else "manual", replaces, guard))
  except Exception as err:
    return fail_unless_bookkeeping_error(err, "Failed to create voucher", 500)


async def _post_voucher(
  approval: Approval, lines: list[LineInput], period_id: str, source_type: str, replaces: str | None, guard: Mapping[str, Any] | None
) -> ExecutorResult:
  session, company_id, user_id, params = approval.session, approval.company_id, approval.user_id, approval.params
  entry_date, item_id, document_id = params["entry_date"], params.get("inbox_item_id"), params.get("document_id")
  entry = await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: manual_voucher_business_event(
      source_type=source_type,
      entry_date=entry_date,
      link_basis=link_basis_columns("user_created"),
      inbox_item_id=item_id,
      document_id=document_id if item_id else None,
    ),
    input_={
      "fiscal_period_id": period_id,
      "entry_date": entry_date,
      "description": params["description"],
      "source_type": source_type,
      "voucher_series": params.get("voucher_series") or None,
      "notes": params.get("notes") or None,
      "lines": lines,
    },
    # How it was committed, not who staged it: an agent-relayed approval stays distinguishable in the immutable layer.
    commit_method=approval.commit_method or "user_accept",
  )
  entry_id = str(entry["id"])
  if guard:
    await record_voucher_warnings_acknowledged(
      session,
      company_id=company_id,
      user_id=user_id,
      journal_entry_id=entry_id,
      warnings=guard["acknowledged"],
      door="pending_approval" if approval.acknowledged_warnings else "mcp_create_voucher",
      log=log,
    )
  # Before the IB link and the document attach: a loser must leave neither behind.
  if item_id and (lost := await _claim_inbox_item(approval, item_id, entry_id, replaces)):
    return lost
  # An IB points its year at itself, like every other IB writer. The verifikat is posted either way.
  if source_type == "opening_balance" and (reason := await link_opening_balance(session, company_id, period_id, entry_id)):
    log.error(
      "audit: create_voucher opening balance posted but the period link failed",
      audit=True,
      event_name="opening_balance.link_failed",
      companyId=str(company_id),
      fiscalPeriodId=period_id,
      entryId=entry_id,
      reason=reason,
    )
  if item_id and document_id:
    await _attach_document(approval, document_id, entry_id)
  # The receipt that came with the invoice as one purchase follows onto this verifikat, so it never asks to be booked again. Best effort.
  if item_id:
    await follow_paired_receipt(companion_context(session, company_id, user_id), item_id)

  # Last, once the claim is won: a verifikat reversed for a lost claim never takes a bank row.
  bank = (
    await link_open_bank_rows_to_voucher(session, company_id, user_id, {"journal_entry_id": entry_id, "entry_date": entry_date, "lines": lines}, log)
    if guard
    else {"linked": 0, "suggested": 0}
  )
  return {
    "data": {
      "journal_entry_id": entry_id,
      "voucher_number": entry["voucher_number"],
      "voucher_series": entry["voucher_series"],
      "fiscal_period_id": period_id,
      **({"inbox_item_id": item_id, "inbox_linked": True} if item_id else {}),
      # Said only when it happened, so an agent does not link the same row once more.
      **({"bank_rows_linked": bank["linked"]} if bank["linked"] > 0 else {}),
      **({"bank_rows_suggested": bank["suggested"]} if bank["suggested"] > 0 else {}),
    }
  }


def _staged_as_moved(preview: Any) -> bool:
  """Whether the staged correction already moved to the first open period: the staging tool states the moved pair's date, and only then, as
  preview.correction.entry_date, with the VAT advice for it among the warnings."""
  correction = preview.get("correction") if isinstance(preview, dict) else None
  return isinstance(correction, dict) and isinstance(correction.get("entry_date"), str)


async def _correct(approval: Approval, original: dict[str, Any], lines: list[LineInput]) -> Any:
  """The reversal and the corrected verifikat, or the refusal of a pair that moved since the staging."""
  session, company_id, params = approval.session, approval.company_id, approval.params
  entry_id = params["entry_id"]
  # The period was locked after the staging: the pair would now land in the first open one, and when it changes VAT the approver never saw
  # which momsperiod the error belongs to. Refused before anything is written, so it is staged again with that advice.
  if not _staged_as_moved(approval.operation.get("preview_data")):
    original["lines"] = await db.rows(
      session,
      "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid) ORDER BY sort_order",
      {"id": original["id"]},
    )
    landing = await correction_landing(session, company_id, original, lines)
    if landing["target"]["moved"] and landing["vatWarning"]:
      return registry_refusal(
        "CORRECTION_MOVED_SINCE_STAGED",
        status=409,
        fallback="Rättelsen ändrar momsen och skulle nu bokföras i första öppna period. Inget har bokförts.",
        data={"entry_date": landing["target"]["date"], "vat_warning": landing["vatWarning"]},
      )
  description = params.get("description")
  result = await posting_port.correct_journal_entry(
    session,
    company_id,
    approval.user_id,
    entry_id=entry_id,
    **correction_business_events(entry_id=entry_id, occurred_on=today_iso_stockholm, link_basis=lambda: link_basis_columns("user_created")),
    correction={
      "lines": lines,
      "options": {
        # Staged when the agent overrode the chain-depth guard, which checks again here.
        "allow_deep_chain": params.get("allow_deep_chain") is True,
        "description": description if isinstance(description, str) else None,
        # Without it a correction that negates the original is refused here too (crm#1397).
        **({"sides_swapped": True} if params.get("sides_swapped") is True else {}),
        "in_first_open_period_when_locked": True,
      },
    },
  )
  await link_open_bank_rows_to_corrected_voucher(session, company_id, approval.user_id, result["corrected"]["id"], log)
  return result


async def commit_correct_entry(approval: Approval) -> ExecutorResult:
  """The storno + rättelse of a posted verifikat. Where the pair lands is correct_entry's own check: on the original's date in an open year, else
  in the first open period after it."""
  session, company_id, params = approval.session, approval.company_id, approval.params
  entry_id, lines = params.get("entry_id"), normalize_voucher_lines(params.get("lines"))
  if not entry_id or len(lines) < 2:
    return {"error": "entry_id and at least two lines are required", "status": 400}
  original, error = await read_row(
    session, f"SELECT id, status, entry_date, fiscal_period_id, source_type FROM journal_entries WHERE {_BY_ID}", {"id": entry_id, "c": company_id}
  )
  if error is not None or original is None:
    return {"error": "Verifikationen hittades inte.", "status": 404}
  if original["status"] != "posted":
    return {
      "error": f"Endast bokförda verifikationer kan rättas. Aktuell status: {original['status']}. Drafts redigeras direkt.",
      "status": 409,
    }
  try:
    result = await in_savepoint(approval, _correct(approval, original, lines))
  except Exception as err:
    return fail_unless_bookkeeping_error(err, "Failed to correct entry", 500)
  if "error" in result:
    return result
  reversal, corrected = result["reversal"], result["corrected"]
  landed = str(reversal["entry_date"]) if reversal.get("entry_date") else None
  moved = bool(original["entry_date"] and landed and landed != original["entry_date"])
  return {
    "data": {
      "original_entry_id": entry_id,
      "storno_entry_id": str(reversal["id"]),
      "corrected_entry_id": str(corrected["id"]),
      "storno_voucher_number": reversal["voucher_number"],
      "corrected_voucher_number": corrected["voucher_number"],
      # The original's date took no write, and the answer says so instead of implying it.
      **(
        {
          "moved_to_first_open_period": True,
          "entry_date": landed,
          "note_sv": f"Originalets period var låst: stornot och rättelsen bokfördes {landed} i första öppna period, med hänvisning till originalet.",
        }
        if moved
        else {}
      ),
    }
  }


async def commit_reverse_entry(approval: Approval) -> ExecutorResult:
  """The storno of a posted verifikat, in the original's own period, which must be open (the period's own lock and the company's lock date)."""
  session, company_id, params = approval.session, approval.company_id, approval.params
  entry_id, staged_date = params.get("entry_id"), params.get("reversal_date")
  if not entry_id:
    return {"error": "entry_id is required", "status": 400}
  original, error = await read_row(
    session,
    """
    SELECT je.id, je.status, je.entry_date, je.fiscal_period_id, fp.is_closed, fp.locked_at
      FROM journal_entries je JOIN fiscal_periods fp ON fp.id = je.fiscal_period_id
     WHERE je.id = CAST(CAST(:id AS text) AS uuid) AND je.company_id = :c
    """,
    {"id": entry_id, "c": company_id},
  )
  if error is not None or original is None:
    return {"error": "Verifikationen hittades inte.", "status": 404}
  if original["status"] != "posted":
    return {"error": f"Endast bokförda verifikationer kan makuleras. Aktuell status: {original['status']}.", "status": 409}
  if original["is_closed"] or original["locked_at"]:
    return {"error": _PERIOD_LOCKED, "status": 409}
  try:
    async with session.begin_nested():
      period = await resolve_period_status_for_date(session, company_id, original["entry_date"])
  except Exception as err:
    return {"error": f"Kunde inte verifiera periodstatus: {thrown_message(err)}", "status": 500}
  if period.status in ("locked", "closed"):
    return {"error": _PERIOD_LOCKED, "status": 409}
  try:
    reversal = await in_savepoint(
      approval,
      posting_port.reverse_journal_entry(
        session,
        company_id,
        approval.user_id,
        entry_id=entry_id,
        reversal_date=staged_date if isinstance(staged_date, str) else None,
        options={"allowDeepChain": params.get("allow_deep_chain") is True},
        event=lambda: voucher_storno_business_event(entry_id=entry_id, occurred_on=today_iso_stockholm(), link_basis=link_basis_columns("user_created")),
        role="reversal",
      ),
    )
  except Exception as err:
    return fail_unless_bookkeeping_error(err, "Failed to reverse entry", 500)
  # BFL 5 kap 5 §: the storno lands in the original's fiscal period. Asserted, so an engine change that breaks it fails instead of silently
  # shifting the period.
  if str(reversal["fiscal_period_id"]) != original["fiscal_period_id"]:
    return {
      "error": f"BFL invariant broken: storno period {reversal['fiscal_period_id']} differs from original {original['fiscal_period_id']}.",
      "status": 500,
    }
  return {
    "data": {
      "original_entry_id": entry_id,
      "reversal_entry_id": str(reversal["id"]),
      "reversal_voucher_number": reversal["voucher_number"],
      "reversal_voucher_series": reversal["voucher_series"],
      "fiscal_period_id": str(reversal["fiscal_period_id"]),
    }
  }
