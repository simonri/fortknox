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

from api.common.abort import DOMException
from api.common.database_refusal import database_refusal
from api.common.error_entry import StructuredErrorEntry, StructuredErrorRemediation
from api.common.error_messages import get_error_message
from api.common.foreign_key_refusal import foreign_key_refusal
from api.common.js_error import UNDEFINED, Undefined, as_js, error_message, error_name, is_array, is_error, is_number, is_object, js_str, js_trim, prop, truthy
from api.common.js_regex import js_re
from api.common.match_si_tx_already_booked import bank_row_already_booked_messages
from api.common.refusal import field_validation_error, zod_error_field_issues
from api.common.structured_errors import conflict_code, get_error_entry, si_create_invalid_input_messages
from api.common.to_error import to_error
from api.common.user_facing import user_facing_code
from api.common.zod import ZodValidationError, issues_of
from api.logging import Logger

__all__ = [
  "ErrorClassification",
  "StructuredError",
  "StructuredErrorEntry",
  "StructuredErrorRemediation",
  "build_response",
  "classify_error",
  "entry_for",
  "error_response",
  "error_response_from_code",
  "extract_bookkeeping_details",
  "get_structured_error",
  "is_ignored_transaction_journal_constraint",
  "is_lock_date_refusal",
  "is_period_lock_refusal",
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
  js_re(r"aborted due to timeout", "i"),
  # Cloudflare's 524 page by its title, which is what a gateway page keeps (auth's gateway_error_page); its body's
  # "timed out" is gone.
  js_re(r"a timeout occurred", "i"),
]


def _is_platform_timeout(error: Any) -> bool:
  """The platform's own error for a deadline that ran out: what a fetch rejects with when it outlives
  AbortSignal.timeout, a DOMException named TimeoutError (api.common.abort.timeout_error). Its sentence ("The operation
  was aborted due to timeout") names neither what was waited for nor what to do, so it is answered with the sentences
  below; a timeout its raiser worded (a FetchTimeoutError, or an error that wraps this one) keeps its words. A call that
  got no answer may still have been carried out, hence the check."""
  return isinstance(error, DOMException) and error.name == "TimeoutError"


_TIMEOUT_MESSAGE_SV = "En tjänst som behövs för det här svarade inte i tid. Försök igen om en stund."
_TIMEOUT_MESSAGE_EN = "A service this request depends on did not answer in time. Retry after a short wait; if the request changes something, first check whether it already went through."


def _is_transient_failure(error: Any, message: str) -> bool:
  if is_object(error):
    # A deadline that ran out, by the name the platform gives it (AbortSignal.timeout's DOMException, Python's
    # TimeoutError) and a fetch-with-timeout keeps. Read by name: the sentence differs by who raised it, and the
    # pattern above only catches the platform's once another error wraps it.
    if prop(error, "name") == "TimeoutError":
      return True
    inner = prop(error, "error")
    inner = inner if is_object(inner) else UNDEFINED
    for c in (prop(error, "code"), prop(inner, "code")):
      if isinstance(c, str) and c in _TRANSIENT_SQLSTATES:
        return True
    for s in (prop(error, "status"), prop(error, "statusCode")):
      if is_number(s) and s in _TRANSIENT_HTTP_STATUSES:
        return True
  return any(p.search(message) for p in _TRANSIENT_MESSAGE_PATTERNS)


# The shape of an application error code: upper-case words joined by underscores, digits allowed inside a word
# (INVALID_K3_COMPONENTS). A single word must be letters only, so a five-character SQLSTATE such as P0002 that reached
# here is never taken for one.
_APPLICATION_CODE = js_re(r"^(?:[A-Z_]+|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)$")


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
  if isinstance(code, str) and _APPLICATION_CODE.search(code):
    return code
  # Wrapped error: {error: {code: '...'}}
  inner = prop(error, "error")
  if is_object(inner):
    inner_code = prop(inner, "code")
    if inner_code == "PT409":
      return conflict_code(prop(inner, "message"))
    if isinstance(inner_code, str) and _APPLICATION_CODE.search(inner_code):
      return inner_code
  return None


# The lock refusals the database raises as plain text are read in api.common.database_refusal, once, for every door.
def _database_refusal_code(message: str) -> str | None:
  refusal = database_refusal(message)
  return refusal.code if refusal is not None else None


def is_period_lock_refusal(error: Any) -> bool:
  """The database refused a write behind a lock: a locked or closed period (a verifikat, or a document on one), the
  company lock date, or a locked period's tax figures. Takes the raised value or its message."""
  if error is None or error is UNDEFINED:
    return False
  return database_refusal(_extract_english_message(as_js(error))) is not None


def is_lock_date_refusal(error: Any) -> bool:
  """The company lock date (enforce_company_lock_date) refused it, not a period's own lock."""
  if error is None or error is UNDEFINED:
    return False
  refusal = database_refusal(_extract_english_message(as_js(error)))
  return refusal is not None and refusal.lock_date is True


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


_NO_ROW_MESSAGE_EN = "Not found: no record with that id exists in this company. Check the id, and company_id if the record belongs to another company."


@dataclass(frozen=True, slots=True)
class ErrorClassification:
  """What a raised value is, as a registry code. The one decision behind every door: error_response (REST, and v1
  through it) and get_structured_error (MCP) both take the code from here, so a failure answers the same code
  wherever it surfaces. The doors differ only in their wording (the registry sentence for REST, the raised text for
  an agent) and their fallback name."""

  # Registry code; UNKNOWN_ERROR when nothing identifies the failure.
  code: str
  # The identical request may succeed after a backoff.
  transient: bool
  # Structured context for the REST envelope (field issues, pgCode, the typed error's fields).
  details: dict[str, Any] | None = None
  # A sentence that replaces the registry's: the refusal's own, or the one its raiser wrote.
  message_sv: str | None = None
  message_en: str | None = None
  # Both messages were written for this failure (user_facing): nothing may reword them.
  authored: bool = False
  remediation: StructuredErrorRemediation | None = None


def _as_details(value: Any) -> dict[str, Any] | None:
  return value if isinstance(value, dict) else None


def _thrown_issues(error: Any) -> dict[str, Any] | None:
  """The field issues a VALIDATION_ERROR refusal carries (field_validation_error, bad_argument)."""
  issues = prop(error, "issues")
  return {"issues": issues} if is_array(issues) and len(issues) > 0 else None


def _present(value: Any) -> bool:
  """Not nullish (`?? ` reads past None and undefined only)."""
  return value is not None and value is not UNDEFINED


def classify_error(error: Any) -> ErrorClassification:
  """The registry code of a raised value, with what the doors need to answer it (classifyError)."""
  from api.bookkeeping.service import is_bookkeeping_error

  # Typed bookkeeping errors carry their own code and the fields behind it.
  if is_bookkeeping_error(error):
    code, details = extract_bookkeeping_details(error)
    return ErrorClassification(code=code, details=_as_details(details), transient=False)

  error = as_js(error)

  # A Zod `.parse()` that raised past its call site. A parse of data the server built itself is a server bug, not a
  # caller mistake: such a site must catch its own failure and raise INTERNAL_ERROR.
  if _is_zod_error(error):
    zod_issues = getattr(_zod_validation_error(error), "issues", None)
    if isinstance(zod_issues, list) and zod_issues:
      issues = [{"field": ".".join(js_str(p) for p in i.path), "message": i.message, "code": i.code} for i in zod_issues]
      return ErrorClassification(code="VALIDATION_ERROR", details={"issues": issues}, transient=False)

  # A `.single()` lookup that matched no row: a wrong or other-company id surfaced as UNKNOWN_ERROR with "Något gick
  # fel. Försök igen.", which tells an agent to retry a call that can never succeed.
  if _is_no_row_from_single(error):
    entry = get_error_entry("NOT_FOUND")
    return ErrorClassification(
      code="NOT_FOUND",
      message_sv=entry.message_sv if entry is not None else "Det gick inte att hitta. Det kan ha tagits bort: ladda om sidan.",
      message_en=_NO_ROW_MESSAGE_EN,
      transient=False,
    )

  # A delete the database refused because other rows still point at the row (#2831): a code to branch on, English
  # to act on and the way back. details names the referencing table so an API client knows what holds it.
  refusal = foreign_key_refusal(error)
  if refusal is not None:
    refusal_details: dict[str, Any] = {}
    if _is_postgres_error(error):
      refusal_details["pgCode"] = prop(error, "code")
    if refusal.referenced_by:
      refusal_details["referenced_by"] = refusal.referenced_by
    if refusal.register:
      refusal_details["register"] = refusal.register
    return ErrorClassification(
      code=refusal.code,
      details=refusal_details,
      message_sv=refusal.message_sv if truthy(refusal.message_sv) else None,
      message_en=refusal.message_en if _present(refusal.message_en) else None,
      remediation=refusal.remediation if truthy(refusal.remediation) else None,
      transient=False,
    )

  message = _extract_english_message(error)
  transient = _is_transient_failure(error, message)

  if _is_postgres_error(error):
    # Application conflicts use PT409 so they are never retried as serialization failures. A serialization failure
    # or a statement timeout is the opposite: the same statement may succeed on retry.
    pg_code = prop(error, "code")
    code = (
      "TX_CATEGORIZE_IGNORED_CONFLICT"
      if is_ignored_transaction_journal_constraint(error)
      else conflict_code(prop(error, "message"))
      if pg_code == "PT409"
      else "TRANSIENT_ERROR"
      if pg_code in _TRANSIENT_SQLSTATES
      else _postgres_code_to_structured(pg_code)
    )
    if code:
      return ErrorClassification(code=code, details={"pgCode": pg_code}, transient=transient)

  # The raise site knows more than the registry when it attaches a hint.
  remediation = _extract_remediation(error)

  # A refusal its author wrote for the reader keeps that sentence in both languages (Swedish, like the engine's other
  # domain errors).
  spoken = user_facing_code(error)
  if spoken:
    return ErrorClassification(code=spoken, message_sv=message, message_en=message, authored=True, remediation=remediation, transient=transient)

  code = _extract_code(error)
  if code:
    return ErrorClassification(code=code, details=_thrown_issues(error) if code == "VALIDATION_ERROR" else None, remediation=remediation, transient=transient)

  database_code = _database_refusal_code(message)
  if database_code:
    return ErrorClassification(code=database_code, transient=False)

  # Nothing more specific matched but the failure is transient: the stable TRANSIENT_ERROR code lets a client
  # dispatch on it.
  if not transient:
    return ErrorClassification(code="UNKNOWN_ERROR", transient=transient)
  if _is_platform_timeout(error):
    return ErrorClassification(code="TRANSIENT_ERROR", message_sv=_TIMEOUT_MESSAGE_SV, message_en=_TIMEOUT_MESSAGE_EN, transient=transient)
  return ErrorClassification(code="TRANSIENT_ERROR", transient=transient)


_INSUFFICIENT_SCOPE_APPROVE = 'This connection cannot approve or reject agent proposals: it was made without the "pending_operations:approve" scope (Godkänn). The user approves or rejects them in Fortknox under Att göra > Rutin (/pending). To let the agent approve in chat, the user disconnects under Agenter > Koppla en agent (/settings/api) and connects again with Godkänn ticked.'


def get_structured_error(error: Any, *, attempted_scope: str | None = None, tool_name: str | None = None) -> StructuredError:
  """A StructuredError for an arbitrary raised value: the MCP door. Never raises, except PortStub while
  get_error_message's invoicing and ledger helpers are stubs: an INVOICE_SEND_PAYMENT_ACCOUNT_MISSING envelope whose
  details.currency is a string, or a DIMENSION_VALIDATION_FAILED envelope with a non-empty details.issues array
  (FOLLOWUPS); and the TypeError the TS throws too, for a value whose `issues` or `errors` array has a null entry among
  its first three, or an `issues` entry whose `path` is neither an array nor nullish (get_error_message's Zod-shape
  reader).

  `attempted_scope`: the scope the agent attempted to use, for INSUFFICIENT_SCOPE remediation. `tool_name`: the tool
  being called (accepted for the TS signature's fallback hints)."""
  error = as_js(error)

  # A Zod parse names every field at fault in both languages, as a refusal raised with field_validation_error does.
  if _is_zod_error(error):
    zod_error = _zod_validation_error(error)
    # `Array.isArray(error.issues) && error.issues.length > 0`: an Error merely named ZodError without an issues list
    # falls through to the generic path instead of raising here.
    issues = getattr(zod_error, "issues", None)
    if isinstance(issues, list) and issues:
      return get_structured_error(
        field_validation_error("Invalid arguments", zod_error_field_issues(zod_error)), attempted_scope=attempted_scope, tool_name=tool_name
      )

  classified = classify_error(error)
  code = classified.code
  entry = get_error_entry(code)
  # A typed error raised without a sentence of its own (an empty message, or only its code) would answer an agent ""
  # or the bare code, and an empty one "Något gick fel" in Swedish. The registry's sentences say what is wrong and
  # what to send instead (#3907).
  thrown = _extract_english_message(error)
  unworded = entry is not None and (js_trim(thrown) == "" or thrown == code)
  message_en = classified.message_en if classified.message_en is not None else entry.message_en if unworded and entry is not None else thrown
  # get_error_message skips the empty message of a raised Error, and answers a plain object {code, message: code}
  # with that message: the bare code again. An envelope {error: {code, message: '', details}} still goes through it:
  # it words the details (the debit and credit totals, the date).
  said = (
    classified.message_sv if classified.message_sv is not None else "" if unworded and js_trim(thrown) == "" and is_error(error) else get_error_message(error)
  )
  message_sv = entry.message_sv if unworded and entry is not None and (said == "" or said == code) else said

  remediation = classified.remediation or (entry.remediation if entry else None)

  # INSUFFICIENT_SCOPE names the scope when known. Approve gets its own hint: it is never pre-ticked on the MCP
  # consent page (product decision 2026-10-03, issue #3408), so a default connection lacks it, and the way forward is
  # the review list in the app, or reconnecting with it ticked (scopes cannot be added to an existing key).
  if code == "INSUFFICIENT_SCOPE" and attempted_scope and remediation:
    remediation = {
      **remediation,
      "description": _INSUFFICIENT_SCOPE_APPROVE
      if attempted_scope == "pending_operations:approve"
      else f'The current API key does not have the "{attempted_scope}" scope. Mint a new key with that scope or add it to the existing key in API settings.',
    }

  # Registry declaration wins; otherwise the transient inference decides. Always explicit: agents must never have to
  # distinguish absent from false.
  retryable = entry.retryable if entry is not None and entry.retryable is not None else classified.transient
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
  elif isinstance(error, BaseException):
    # The exception itself reaches the observability sink (capture_exception), as the TS logger's error argument did.
    log.error(message, exc_info=error, **fields)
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
  """The canonical REST error envelope for any raised value. The code is classify_error's, so REST, v1 and MCP answer
  the same code for the same failure. Only registered codes are part of the REST contract: an unregistered or
  unidentified failure is the INTERNAL_ERROR (500) it always was. The messages are the registry's, unless the
  failure brought its own.

  Always logs the underlying error (no silent error returns). `status` overrides the registry's status. `details`
  left out is the TS's `ctx.details` undefined (no details key); an explicit None reaches the body as null."""
  from api.bookkeeping.service import is_bookkeeping_error

  log = log or structlog.get_logger()
  classified = classify_error(error)
  code = classified.code if classified.code != "UNKNOWN_ERROR" and get_error_entry(classified.code) else "INTERNAL_ERROR"
  registered = entry_for(code)
  # The failure's own sentences and hint only speak for the code they came with.
  own = classified if code == classified.code else None
  entry = replace(
    registered,
    http_status=status if status is not None else registered.http_status,
    message_sv=own.message_sv if own is not None and own.message_sv is not None else registered.message_sv,
    message_en=own.message_en if own is not None and own.message_en is not None else registered.message_en,
    remediation=own.remediation if own is not None and own.remediation is not None else registered.remediation,
  )
  pg_code = classified.details.get("pgCode") if classified.details else None
  if code == "INTERNAL_ERROR":
    _log_at_level(log, 500, "unhandled error", to_error(error), requestId=request_id, pgCode=pg_code or None)
  else:
    _log_at_level(log, entry.http_status, code, to_error(error), requestId=request_id, pgCode=pg_code or None)
  # A typed bookkeeping error's details are canonical and stand alone; any other failure's details take the route's
  # extra context alongside.
  if own is not None and own.details is not None:
    body_details: Any = own.details if is_bookkeeping_error(error) else _merge_details(own.details, details)
  else:
    body_details = details
  return build_response(code, entry, request_id, body_details, authored_message=own is not None and own.authored)


def extract_bookkeeping_details(err: Any) -> tuple[str, Any]:
  """(code, details) of a typed bookkeeping error, as error_response answers them; details UNDEFINED where the class
  carries none. Public for a route that keeps both but writes the message itself."""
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
  if isinstance(err, b.CannotReverseCollectedPaymentError):
    return code, UNDEFINED
  if isinstance(err, b.CannotCorrectNonPostedError | b.CannotCancelNonDraftError | b.CannotEditNonDraftError):
    return code, pick("currentStatus")
  if isinstance(err, b.EntryAlreadyReversedError):
    return code, UNDEFINED
  if isinstance(err, b.MigratedDeductionHeldByRequestError):
    return code, pick("invoiceId")
  if isinstance(err, b.ReversalHookMissingError):
    return code, pick("sourceType")
  if isinstance(err, b.CurrencyRevaluationAlreadyExistsError):
    return code, UNDEFINED
  if isinstance(err, b.InvalidMappingResultError):
    return code, pick("debitAccount", "creditAccount")
  if isinstance(err, b.TransactionMissingSekValueError):
    return code, pick("transactionId", "currency", "date")
  if isinstance(err, b.TransactionLinesNotBalancedError):
    return code, pick("transactionId", "totalDebit", "totalCredit", "fromLinePattern")
  # The two numbers the remediation refers to, as the staged-operation refusal carries them (pending-operations
  # commit).
  if isinstance(err, b.UnattendedCommitLimitExceededError):
    return code, pick("attempted", "limit")
  if isinstance(err, b.BookingReviewRequiredError | b.AccrualDraftPostedByScheduleError):
    journal_entry_id = prop(err, "journalEntryId")
    return code, {"journal_entry_id": journal_entry_id} if truthy(journal_entry_id) else UNDEFINED
  if isinstance(err, b.BookingReviewLimitError):
    return code, {"amount_sek": prop(err, "amountSek"), "limit_sek": prop(err, "limitSek")}
  if isinstance(err, b.MeaninglessCorrectionError):
    return code, pick("reason")
  if isinstance(err, b.CorrectionChainTooDeepError):
    return code, pick("depth", "chainRootVoucher")
  if isinstance(err, DimensionValidationError):
    return code, pick("issues")
  if isinstance(err, b.ImportVatWithoutBaseError):
    return code, {"import_vat_accounts": prop(err, "importVatAccounts")}
  if isinstance(err, b.CorrectionBankAccountChangedError):
    return code, {"bank_account": prop(err, "bankAccount"), "moved_to": prop(err, "movedTo")}
  # The register whose own flow corrects the verifikat (own-correction-flow).
  if isinstance(err, b.OpeningBalanceCorrectionOwnFlowError):
    return code, pick("fiscalPeriodId")
  if isinstance(err, b.SalaryRunCorrectionOwnFlowError):
    return code, pick("salaryRunId")
  if isinstance(err, b.DepreciationCorrectionOwnFlowError):
    return code, pick("assetId")
  # Without this arm a required-dimension refusal fell through to the INTERNAL_ERROR default: a 500 that never said
  # which account needs which dimension.
  if isinstance(err, MandatoryDimensionMissingError):
    return code, pick("violations")
  if isinstance(err, b.NoOpenPeriodForDateError | b.TargetPeriodClosedError):
    return code, pick("date")
  if isinstance(err, b.TargetPeriodLockedError):
    return code, pick("date", "lockDate")
  if isinstance(err, b.AccruedCostPeriodInvalidError | b.AccruedIncomePeriodInvalidError):
    return code, pick("periodStart", "periodEnd", "invoiceDate")
  if isinstance(err, b.AccruedCostPeriodLockedError | b.AccruedIncomePeriodLockedError):
    return code, pick("blocked")
  if isinstance(err, b.DeferralPeriodPastError):
    return code, b.deferral_period_past_details(err)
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
  # The same for a refused supplier invoice: the sentence for its details.reason, so a v1 client and the dashboard
  # read which rule refused it, not one sentence for all of them (#96).
  invalid_input = si_create_invalid_input_messages(details) if not authored_message and code == "SI_CREATE_INVALID_INPUT" else None
  if invalid_input:
    error["message"] = invalid_input["message_sv"]
    error["message_en"] = invalid_input["message_en"]
  # A match on a booked bank row names the verifikat that books it (accounted#58), on every door that answers with
  # the code.
  already_booked = bank_row_already_booked_messages(code, details) if not authored_message and isinstance(code, str) else None
  if already_booked:
    error["message"] = already_booked["message_sv"]
    error["message_en"] = already_booked["message_en"]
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


def _provider_code_of(details: Any) -> dict[str, str]:
  """The bank's or provider's own code a refusal carries in its details: the log line names it too, not only the
  response (a generic PAYMENT_PROVIDER_REFUSED says nothing about which refusal it was)."""
  code = details.get("provider_code") if isinstance(details, dict) else None
  return {"provider_code": code} if isinstance(code, str) and code != "" else {}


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
  remediation: StructuredErrorRemediation | None = None,
) -> JSONResponse:
  """The envelope for a failure the route already knows (errorResponseFromCode): skips the dispatch.
  `message_sv`/`message_en` override the registry messages when the route computes a dynamic message; provide both
  or neither so the pair never drifts apart. `remediation` replaces the registry's next step, with them, when a door
  keeps a code it has published but speaks another entry's answer (v1 documents.link: PERIOD_LOCKED with
  DOC_UPLOAD_PERIOD_LOCKED's)."""
  entry = entry_for(code)
  http_status = status if status is not None else entry.http_status
  _log_at_level(log or structlog.get_logger(), http_status, code, reason or entry.message_en, requestId=request_id, **_provider_code_of(details))
  return build_response(
    code,
    replace(
      entry,
      http_status=http_status,
      message_sv=message_sv or entry.message_sv,
      message_en=message_en or entry.message_en,
      remediation=remediation or entry.remediation,
    ),
    request_id,
    details,
    authored_message=bool(message_sv or message_en),
  )
