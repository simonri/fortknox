# ruff: noqa: E501 (Swedish and English messages are kept on one line, verbatim from the TS)
"""Structured errors for agents and the REST envelope (lib/errors/get-structured-error.ts).

get_structured_error is the shape designed for agents (MCP, automation) that dispatch on an error programmatically
rather than read the Swedish prose:
  - `code` is machine-readable and stable; agents pattern-match on it
  - `message_sv` is the UI string from get_error_message()
  - `message_en` gives the agent a translation it can act on without parsing Swedish tokens
  - `remediation`, when present, points the agent at a tool/args/resource that fixes the problem
  - `retryable` is always present

error_response() produces the standard REST envelope from the same registry, so a single registry covers every
entry point:

    {"error": {"code", "message" (Swedish), "message_en", "remediation"?, "requestId"?, "details"?}}

A raised value reads as the TS read `unknown` (api.common.js_error): an exception's attributes are its own props,
and a driver error (SQLAlchemy/asyncpg) reads as the `{code, message, details, hint}` object supabase-js returned.
"""

from dataclasses import dataclass, replace
from typing import Any

import structlog
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from api.common.error_entry import StructuredErrorEntry, StructuredErrorRemediation
from api.common.error_messages import get_error_message
from api.common.foreign_key_refusal import foreign_key_refusal
from api.common.js_error import UNDEFINED, Undefined, as_js, error_message, error_name, is_array, is_error, is_number, is_object, js_str, js_trim, prop
from api.common.js_regex import js_re
from api.common.refusal import field_validation_error, zod_error_field_issues
from api.common.structured_errors import conflict_code, get_error_entry
from api.common.user_facing import user_facing_code
from api.common.zod import ZodValidationError, issues_of
from api.logging import Logger

__all__ = [
  "StructuredError",
  "StructuredErrorEntry",
  "StructuredErrorRemediation",
  "build_response",
  "entry_for",
  "error_response",
  "error_response_from_code",
  "get_structured_error",
  "is_ignored_transaction_journal_constraint",
]


@dataclass(frozen=True, slots=True)
class StructuredError:
  # UNDEFINED where the TS object held undefined: message_sv when get_error_message returned it, and code, message_en
  # and remediation for a refused delete on a constraint named after an Object.prototype key (PLAN §1 decision 1,
  # ported quirks). to_dict drops those keys, as JSON.stringify does.
  code: str | Undefined
  message_sv: str | Undefined
  message_en: str | Undefined
  # ALWAYS present. True: transient, the identical request may succeed after a short backoff. False: permanent for
  # these inputs. From the registry entry when the code declares it, otherwise inferred by _is_transient_failure.
  retryable: bool
  remediation: StructuredErrorRemediation | None | Undefined = None

  def to_dict(self) -> dict[str, Any]:
    """The TS object as JSON.stringify writes it: {code, message_sv, message_en, remediation?, retryable}, without the
    keys whose value is undefined."""
    out: dict[str, Any] = {"code": self.code, "message_sv": self.message_sv, "message_en": self.message_en}
    if self.remediation is not None:
      out["remediation"] = self.remediation
    out["retryable"] = self.retryable
    return {key: value for key, value in out.items() if value is not UNDEFINED}


# Postgres SQLSTATEs that indicate a transient condition: the same statement can succeed on retry without any input
# change.
_TRANSIENT_SQLSTATES = frozenset(
  {
    "40001",  # serialization_failure
    "40P01",  # deadlock_detected
    "57014",  # query_canceled (statement timeout)
    "57P03",  # cannot_connect_now
    "53300",  # too_many_connections
    "53400",  # configuration_limit_exceeded
    "55P03",  # lock_not_available
    "08000",  # connection_exception
    "08003",  # connection_does_not_exist
    "08006",  # connection_failure
  }
)

_TRANSIENT_HTTP_STATUSES = frozenset({408, 429, 502, 503, 504, 522, 524})

# Message-level signatures for transient failures. Tools commonly wrap DB errors as plain
# `Exception(f"Database error: {message}")`, losing the SQLSTATE: these patterns survive that wrapping.
_TRANSIENT_MESSAGE_PATTERNS = [
  js_re(r"fetch failed", "i"),
  js_re(r"ECONNRESET|ECONNREFUSED|ETIMEDOUT|EPIPE|EAI_AGAIN"),
  js_re(r"socket hang up", "i"),
  js_re(r"deadlock detected", "i"),
  js_re(r"could not serialize access", "i"),
  js_re(r"canceling statement due to statement timeout", "i"),
  js_re(r"connection terminated", "i"),
  js_re(r"too many clients", "i"),
  js_re(r"rate limit", "i"),
  js_re(r"timed out", "i"),
]


def _is_transient_failure(error: Any, message: str) -> bool:
  if is_object(error):
    inner = prop(error, "error")
    inner = inner if is_object(inner) else UNDEFINED
    for c in (prop(error, "code"), prop(inner, "code")):
      if isinstance(c, str) and c in _TRANSIENT_SQLSTATES:
        return True
    for s in (prop(error, "status"), prop(error, "statusCode")):
      if is_number(s) and s in _TRANSIENT_HTTP_STATUSES:
        return True
  return any(p.search(message) for p in _TRANSIENT_MESSAGE_PATTERNS)


_APP_CODE = js_re(r"^[A-Z_]+$")


def _extract_code(error: Any) -> str | None:
  """A stable code out of the various error shapes."""
  if not is_object(error):
    return None
  code = prop(error, "code")
  # Application conflicts use PT409 so they are never retried as serialization failures. Callers must refresh
  # stale inputs first.
  if code == "PT409":
    return conflict_code(prop(error, "message"))
  # Typed error: {code: 'JOURNAL_ENTRY_NOT_BALANCED', ...}
  if isinstance(code, str) and _APP_CODE.search(code):
    return code
  # Wrapped error: {error: {code: '...'}}
  inner = prop(error, "error")
  if is_object(inner):
    inner_code = prop(inner, "code")
    if inner_code == "PT409":
      return conflict_code(prop(inner, "message"))
    if isinstance(inner_code, str) and _APP_CODE.search(inner_code):
      return inner_code
  return None


_INFERRED_CODES: list[tuple[Any, str]] = [
  (js_re(r"Period must be locked before closing", "i"), "PERIOD_NOT_LOCKED"),
  (js_re(r"Year-end closing must be executed", "i"), "YEAR_END_NOT_RUN"),
  (js_re(r"Kan inte låsa period:.*affärstransaktion", "i"), "PERIOD_HAS_UNBOOKED_TRANSACTIONS"),
  (js_re(r"Insufficient scope", "i"), "INSUFFICIENT_SCOPE"),
  (js_re(r"already has a journal entry", "i"), "TRANSACTION_ALREADY_CATEGORIZED"),
  (js_re(r"already been sent", "i"), "INVOICE_ALREADY_SENT"),
  (js_re(r"already sent", "i"), "INVOICE_ALREADY_SENT"),
  (js_re(r"locked\/closed fiscal period", "i"), "PERIOD_LOCKED"),
  # close_period / lock_period / run_year_end and the period service raise these as plain strings; without a code
  # they surfaced as UNKNOWN_ERROR with "Något gick fel".
  (js_re(r"Period is already closed|already closed", "i"), "PERIOD_ALREADY_CLOSED"),
  (js_re(r"Period is already locked|already locked", "i"), "PERIOD_LOCK_ALREADY_LOCKED"),
  (js_re(r"Bokföringen är låst", "i"), "PERIOD_LOCKED"),
  (js_re(r"Transaction not found", "i"), "NOT_FOUND"),
  (js_re(r"Invoice not found", "i"), "NOT_FOUND"),
  (js_re(r"must be \d+ characters or fewer", "i"), "VALIDATION_ERROR"),
]


def _infer_code(message: str) -> str | None:
  """A code inferred from the message text when nothing structured is available."""
  for pattern, code in _INFERRED_CODES:
    if pattern.search(message):
      return code
  return None


def _extract_remediation(error: Any) -> StructuredErrorRemediation | None:
  """A raised error may carry its own remediation when the fix depends on the call site and the registry entry is
  shared with surfaces where that hint would be wrong. Only a well-formed hint is honored."""
  if not is_object(error):
    return None
  raw = prop(error, "remediation")
  if not is_object(raw) or is_array(raw):
    return None
  description = prop(raw, "description")
  if not isinstance(description, str) or js_trim(description) == "":
    return None
  out: StructuredErrorRemediation = {"description": description}
  tool, resource, args = prop(raw, "tool"), prop(raw, "resource"), prop(raw, "args")
  if isinstance(tool, str):
    out["tool"] = tool
  if isinstance(resource, str):
    out["resource"] = resource
  if is_object(args) and not is_array(args):
    out["args"] = args
  return out


_ZERO_ROWS = js_re(r"\b0 rows\b")


def _is_no_row_from_single(error: Any) -> bool:
  """PostgREST's PGRST116 from `.single()` with zero rows (more than one row is a query bug and keeps its generic
  code). Kept for errors forwarded in that shape; a `scalar_one()` lookup in the Python services raises its own
  not-found refusal."""
  if not is_object(error) or prop(error, "code") != "PGRST116":
    return False
  details = prop(error, "details")
  details = details if isinstance(details, str) else ""
  return details == "" or bool(_ZERO_ROWS.search(details))


def _extract_english_message(error: Any) -> str:
  if isinstance(error, str):
    return error
  if is_error(error):
    return error_message(error)
  if is_object(error):
    if isinstance(prop(error, "error"), str):
      return prop(error, "error")
    if isinstance(prop(error, "message"), str):
      return prop(error, "message")
    inner = prop(error, "error")
    if is_object(inner) and isinstance(prop(inner, "message"), str):
      return prop(inner, "message")
  return "Unknown error"


def _is_zod_error(err: Any) -> bool:
  """A failed Zod parse: ZodValidationError (or anything named ZodError), and pydantic's own ValidationError, which
  is what a schema parse raises in Python."""
  return isinstance(err, ZodValidationError | ValidationError) or (is_error(err) and error_name(err) == "ZodError")


def _zod_validation_error(err: Any) -> ZodValidationError:
  if isinstance(err, ValidationError):
    return ZodValidationError(issues_of(err))
  return err


_INSUFFICIENT_SCOPE_APPROVE = 'This connection cannot approve or reject agent proposals: it was made without the "pending_operations:approve" scope (Godkänn). The user approves or rejects them in Fortknox under Att göra > Agentförslag (/pending). To let the agent approve in chat, the user disconnects under Inställningar > API och MCP and connects again with Godkänn ticked.'


def get_structured_error(error: Any, *, attempted_scope: str | None = None, tool_name: str | None = None) -> StructuredError:
  """A StructuredError for an arbitrary raised value. Never raises, except PortStub while get_error_message's
  invoicing and ledger helpers are stubs: an INVOICE_SEND_PAYMENT_ACCOUNT_MISSING envelope whose details.currency is
  a string, or a DIMENSION_VALIDATION_FAILED envelope with a non-empty details.issues array (FOLLOWUPS); and the
  TypeError the TS throws too, for a value whose `issues` or `errors` array has a null entry among its first three, or
  an `issues` entry whose `path` is neither an array nor nullish (get_error_message's Zod-shape reader).

  `attempted_scope`: the scope the agent attempted to use, for INSUFFICIENT_SCOPE remediation. `tool_name`: the tool
  being called (accepted for the TS signature's fallback hints)."""
  error = as_js(error)

  # A `.single()` lookup that matched no row: a wrong or other-company id surfaced as UNKNOWN_ERROR, which tells an
  # agent to retry a call that can never succeed.
  if _is_no_row_from_single(error):
    entry = get_error_entry("NOT_FOUND")
    return StructuredError(
      code="NOT_FOUND",
      message_sv=entry.message_sv if entry else "Resursen kunde inte hittas.",
      message_en="Not found: no record with that id exists in this company. Check the id, and company_id if the record belongs to another company.",
      retryable=False,
    )

  # A delete the database refused because other rows still point at the row (#2831): a code to branch on, English
  # an agent can act on and the way back.
  refusal = foreign_key_refusal(error)
  if refusal is not None:
    return StructuredError(
      code=refusal.code,
      message_sv=get_error_message(error) if refusal.message_sv is None or refusal.message_sv is UNDEFINED else refusal.message_sv,
      message_en=refusal.message_en,
      remediation=refusal.remediation,
      retryable=False,
    )

  # A Zod parse that raised past its call site. error_response has always answered VALIDATION_ERROR for it. A parse
  # of data the server built itself is a server bug, not a caller mistake: such a site must catch its own failure
  # and raise INTERNAL_ERROR.
  if _is_zod_error(error):
    zod_error = _zod_validation_error(error)
    # `Array.isArray(error.issues) && error.issues.length > 0`: an Error merely named ZodError without an issues list
    # falls through to the generic path instead of raising here.
    issues = getattr(zod_error, "issues", None)
    if isinstance(issues, list) and issues:
      return get_structured_error(
        field_validation_error("Invalid arguments", zod_error_field_issues(zod_error)), attempted_scope=attempted_scope, tool_name=tool_name
      )

  message_en = _extract_english_message(error)
  message_sv = get_error_message(error)

  transient = _is_transient_failure(error, message_en)
  code = (
    "TX_CATEGORIZE_IGNORED_CONFLICT" if is_ignored_transaction_journal_constraint(error) else _extract_code(error) or _infer_code(message_en) or "UNKNOWN_ERROR"
  )
  # Nothing more specific matched but the failure is transient: the stable TRANSIENT_ERROR code agents dispatch on.
  if code == "UNKNOWN_ERROR" and transient:
    code = "TRANSIENT_ERROR"

  entry = get_error_entry(code)
  # The raise site knows more than the registry when it attaches a hint.
  remediation = _extract_remediation(error) or (entry.remediation if entry else None)

  # INSUFFICIENT_SCOPE names the scope when known. Approve gets its own hint: it is never pre-ticked on the MCP
  # consent page (issue #3408), so the way forward is the review list in the app, or reconnecting with it ticked
  # (scopes cannot be added to an existing key).
  if code == "INSUFFICIENT_SCOPE" and attempted_scope and remediation:
    remediation = {
      **remediation,
      "description": _INSUFFICIENT_SCOPE_APPROVE
      if attempted_scope == "pending_operations:approve"
      else f'The current API key does not have the "{attempted_scope}" scope. Mint a new key with that scope or add it to the existing key in API settings.',
    }

  # Registry declaration wins; otherwise the transient inference decides. Always explicit.
  retryable = entry.retryable if entry is not None and entry.retryable is not None else transient
  return StructuredError(code=code, message_sv=message_sv, message_en=message_en, remediation=remediation, retryable=retryable)


# ── REST error envelope ─────────────────────────────────────────────────────────────────────────────────────────


def _log_at_level(log: Logger, status: int, message: str, error: Any, **fields: Any) -> None:
  """4xx outcomes are expected request failures (auth, validation, domain guards): logged at warning so only genuine
  5xx surface as errors."""
  fields = {k: v for k, v in fields.items() if v is not None}
  if isinstance(error, BaseException):
    fields["error"] = repr(error)
  elif error is not None:
    fields["reason"] = error if isinstance(error, str) else js_str(error)
  if status < 500:
    log.warning(message, **fields)
  else:
    log.error(message, **fields)


def entry_for(code: str | Undefined) -> StructuredErrorEntry:
  # An UNDEFINED code (see build_response) is REGISTRY[undefined], i.e. REGISTRY['undefined']: not registered.
  return (
    (get_error_entry(code) if isinstance(code, str) else None)
    or get_error_entry("INTERNAL_ERROR")
    or StructuredErrorEntry(500, "Något gick fel. Försök igen.", "Internal server error.")
  )


def _postgres_code_to_structured(code: str) -> str | None:
  if code in ("23505", "23503", "23514", "22P02", "22003", "23502"):
    return "VALIDATION_ERROR"
  if code == "42501":
    return "FORBIDDEN"
  if code in ("42P01", "P0002"):
    return "NOT_FOUND"
  if code in ("40001", "40P01", "PT409"):
    return "CONFLICT"
  return None


_PG_CODE = js_re(r"^[0-9A-Z]{5}$")


def _is_postgres_error(err: Any) -> bool:
  code = prop(err, "code") if is_object(err) else UNDEFINED
  return isinstance(code, str) and bool(_PG_CODE.search(code))


_IGNORED_TX_CONSTRAINT = js_re(r"transactions_is_ignored_no_journal_entry", "i")


def is_ignored_transaction_journal_constraint(error: Any) -> bool:
  error = as_js(error)
  if not _is_postgres_error(error):
    return False
  message = prop(error, "message")
  return bool(_IGNORED_TX_CONSTRAINT.search(message if isinstance(message, str) else js_str(message)))


def _merge_details(base: dict[str, Any], extra: Any) -> dict[str, Any]:
  if extra is not None and isinstance(extra, dict):
    return {**base, **extra}
  return base


def error_response(
  error: Any, log: Logger | None = None, *, request_id: str | None = None, details: Any = UNDEFINED, status: int | None = None
) -> JSONResponse:
  """The canonical REST error envelope for any raised value. Order of dispatch:
    1. typed bookkeeping error → its code and structured details
    2. Zod/pydantic validation error → VALIDATION_ERROR with field-level details
    3. Postgres error code → a refused delete's own code, else a mapped structured code
    3b. an error marked user_facing() with a registered code → its own sentence
    4. an error with a registered `code` → that code
    5. anything else → INTERNAL_ERROR
  Always logs the underlying error (no silent error returns). `status` overrides the registry's for 3b and 4.
  `details` left out is the TS's `ctx.details` undefined (no details key); an explicit None reaches the body as null."""
  log = log or structlog.get_logger()
  err = as_js(error)

  # 1. Bookkeeping domain errors: through the registry, with the structured details each typed class carries.
  from api.bookkeeping.service import is_bookkeeping_error

  if is_bookkeeping_error(error):
    code, bookkeeping_details = _extract_bookkeeping_details(error)
    entry = entry_for(code)
    _log_at_level(log, entry.http_status, code, error, requestId=request_id)
    # `details ?? ctx.details`
    return build_response(code, entry, request_id, bookkeeping_details if bookkeeping_details not in (None, UNDEFINED) else details)

  # 2. Validation errors
  if _is_zod_error(err):
    zod_error = _zod_validation_error(err)
    issues = [{"field": ".".join(js_str(p) for p in i.path), "message": i.message, "code": i.code} for i in zod_error.issues]
    _log_at_level(log, 400, "validation failed", error, requestId=request_id, issueCount=len(issues))
    return build_response("VALIDATION_ERROR", entry_for("VALIDATION_ERROR"), request_id, _merge_details({"issues": issues}, details))

  # 3. Postgres errors
  if _is_postgres_error(err):
    pg_code = prop(err, "code")
    # A refused delete gets its own code, sentence and remediation instead of the generic VALIDATION_ERROR (#2831).
    # details names the referencing table so an API client knows what still holds the row.
    refusal = foreign_key_refusal(err)
    if refusal is not None:
      entry = entry_for(refusal.code)
      _log_at_level(log, entry.http_status, "refused delete", error, requestId=request_id, pgCode=pg_code)
      refusal_details: dict[str, Any] = {"pgCode": pg_code}
      if refusal.referenced_by:
        refusal_details["referenced_by"] = refusal.referenced_by
      if refusal.register:
        refusal_details["register"] = refusal.register
      return build_response(
        refusal.code,
        replace(
          entry,
          message_sv=entry.message_sv if refusal.message_sv is None or refusal.message_sv is UNDEFINED else refusal.message_sv,
          message_en=refusal.message_en,
          remediation=refusal.remediation,
        ),
        request_id,
        _merge_details(refusal_details, details),
      )
    mapped = (
      "TX_CATEGORIZE_IGNORED_CONFLICT"
      if is_ignored_transaction_journal_constraint(err)
      else conflict_code(prop(err, "message"))
      if pg_code == "PT409"
      else _postgres_code_to_structured(pg_code)
    )
    if mapped:
      entry = entry_for(mapped)
      _log_at_level(log, entry.http_status, "database error", error, requestId=request_id, pgCode=pg_code)
      return build_response(mapped, entry, request_id, _merge_details({"pgCode": pg_code}, details))
    _log_at_level(log, 500, "database error", error, requestId=request_id, pgCode=pg_code)

  # 3b. Errors written for the reader. Before the registry lookup, because the point is to keep the sentence the
  #     author wrote instead of the canned one the code maps to. Swedish in both locales, like the engine's other
  #     domain errors.
  spoken = user_facing_code(error)
  if spoken and get_error_entry(spoken):
    entry = entry_for(spoken)
    http_status = status if status is not None else entry.http_status
    message = error_message(error)
    _log_at_level(log, http_status, spoken, error, requestId=request_id)
    return build_response(spoken, replace(entry, http_status=http_status, message_sv=message, message_en=message), request_id, details, authored_message=True)

  # 4. Errors with a known structured code on them
  code = _extract_code(err)
  if code and get_error_entry(code):
    entry = entry_for(code)
    http_status = status if status is not None else entry.http_status
    _log_at_level(log, http_status, code, error if is_error(error) else js_str(error), requestId=request_id)
    return build_response(code, replace(entry, http_status=http_status), request_id, details)

  # 5. Fallback: log the actual error so it can still be debugged
  _log_at_level(log, 500, "unhandled error", error if is_error(error) else js_str(error), requestId=request_id)
  return build_response("INTERNAL_ERROR", entry_for("INTERNAL_ERROR"), request_id, details)


def _extract_bookkeeping_details(err: Any) -> tuple[str, Any]:
  """(code, details) of a typed bookkeeping error; details UNDEFINED where the class carries none."""
  import api.bookkeeping.service as b
  from api.dimensions.service import DimensionValidationError, MandatoryDimensionMissingError

  code = prop(err, "code")

  def pick(*keys: str) -> dict[str, Any]:
    # An unset field reads as UNDEFINED and stays so: build_response's _strip_undefined drops it from the body, as
    # JSON.stringify drops an `undefined` property of the TS's `{ debitAccount: err.debitAccount, ... }`. None stays null.
    return {key: prop(err, key) for key in keys}

  if isinstance(err, b.AccountsNotInChartError):
    return code, {"account_numbers": prop(err, "accountNumbers")}
  if isinstance(err, b.JournalEntryNotBalancedError):
    return code, pick("totalDebit", "totalCredit", "kind")
  # Both malformed-line errors: without an arm they fall through to the INTERNAL_ERROR default.
  if isinstance(err, b.JournalLineNegativeAmountError | b.JournalLineBothSidesNonZeroError):
    return code, pick("accountNumber", "debitAmount", "creditAmount")
  if isinstance(err, b.FiscalPeriodNotFoundError):
    return code, UNDEFINED
  if isinstance(err, b.EntryDateOutsideFiscalPeriodError):
    return code, pick("entryDate", "periodName", "periodStart", "periodEnd")
  if isinstance(err, b.JournalEntryNotFoundError):
    return code, UNDEFINED
  if isinstance(err, b.CannotReverseNonPostedError):
    return code, pick("currentStatus")
  if isinstance(err, b.CannotReverseStornoError):
    return code, pick("sourceType")
  if isinstance(err, b.CannotCorrectNonPostedError | b.CannotCancelNonDraftError | b.CannotEditNonDraftError):
    return code, pick("currentStatus")
  if isinstance(err, b.EntryAlreadyReversedError | b.CurrencyRevaluationAlreadyExistsError):
    return code, UNDEFINED
  if isinstance(err, b.InvalidMappingResultError):
    return code, pick("debitAccount", "creditAccount")
  if isinstance(err, b.MeaninglessCorrectionError):
    return code, pick("reason")
  if isinstance(err, b.CorrectionChainTooDeepError):
    return code, pick("depth", "chainRootVoucher")
  if isinstance(err, DimensionValidationError):
    return code, pick("issues")
  # Without this arm a required-dimension refusal fell through to the INTERNAL_ERROR default: a 500 that never said
  # which account needs which dimension.
  if isinstance(err, MandatoryDimensionMissingError):
    return code, pick("violations")
  if isinstance(err, b.NoOpenPeriodForDateError | b.TargetPeriodClosedError):
    return code, pick("date")
  if isinstance(err, b.TargetPeriodLockedError):
    return code, pick("date", "lockDate")
  if isinstance(err, b.BookkeepingDatabaseError):
    pg_code = prop(err, "pgCode")
    return code, {"operation": prop(err, "operation"), **({"pgCode": pg_code} if pg_code and pg_code is not UNDEFINED else {})}
  return "INTERNAL_ERROR", UNDEFINED


def build_response(code: str | Undefined, entry: StructuredErrorEntry, request_id: str | None, details: Any, *, authored_message: bool = False) -> JSONResponse:
  """The envelope response. `authored_message`: the messages on `entry` were written for THIS failure rather than
  looked up from the registry, so nothing may replace them. A code or message that is UNDEFINED (a refused delete on
  a constraint named after an Object.prototype key) is left out of the body, as JSON.stringify leaves it out."""
  error: dict[str, Any] = {"code": code, "message": entry.message_sv, "message_en": entry.message_en}
  if entry.remediation:
    error["remediation"] = entry.remediation
  if request_id:
    error["requestId"] = request_id
  if details is not UNDEFINED:
    error["details"] = jsonable_encoder(_strip_undefined(details))
  body = {"error": error}
  # Consumers that read only error.message need the same actionable summary as the app. Keep the full issues array
  # and stable code for API clients. Never over an authored message: it arrives here with the sentence its author
  # wrote in exactly those fields.
  if not authored_message and code == "VALIDATION_ERROR" and is_array(prop(details, "issues")):
    error["message"] = get_error_message(body, locale="sv")
    error["message_en"] = get_error_message(body, locale="en")
  response = JSONResponse(_strip_undefined(body), status_code=entry.http_status)
  if request_id:
    response.headers["X-Request-Id"] = request_id
  return response


def _strip_undefined(value: Any) -> Any:
  """JSON.stringify drops `undefined` object values (and writes null for one in an array)."""
  if isinstance(value, dict):
    return {k: _strip_undefined(v) for k, v in value.items() if v is not UNDEFINED}
  if isinstance(value, list | tuple):
    return [None if v is UNDEFINED else _strip_undefined(v) for v in value]
  return value


def error_response_from_code(
  code: str,
  log: Logger | None = None,
  *,
  status: int | None = None,
  request_id: str | None = None,
  details: Any = UNDEFINED,
  reason: str | None = None,
  message_sv: str | None = None,
  message_en: str | None = None,
) -> JSONResponse:
  """The envelope for a failure the route already knows (errorResponseFromCode): skips the dispatch.
  `message_sv`/`message_en` override the registry messages when the route computes a dynamic message; provide both
  or neither so the pair never drifts apart."""
  entry = entry_for(code)
  http_status = status if status is not None else entry.http_status
  _log_at_level(log or structlog.get_logger(), http_status, code, reason or entry.message_en, requestId=request_id)
  return build_response(
    code,
    replace(entry, http_status=http_status, message_sv=message_sv or entry.message_sv, message_en=message_en or entry.message_en),
    request_id,
    details,
    authored_message=bool(message_sv or message_en),
  )
