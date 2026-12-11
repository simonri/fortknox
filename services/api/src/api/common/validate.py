"""Request validation with Accounted's 400 shapes (port of lib/api/validate.ts, ported early by platform.api.01).

    body:  400 {"error": "Valideringsfel: <field>: <message>. ...", "type": "validation_error", "errors": [...]}
    JSON:  400 {"error": "Invalid JSON in request body", "type": "validation_error"}
    query: 400 {"error": "Valideringsfel: <field>: <message>. ...", "type": "validation_error", "errors": [...]}

`errors[]` carries Zod's issue codes and messages (api.common.zod), which clients branch on. The `error` summary is
what a person reads: a field label ("Antal (rad 2)") and a Swedish reason. The 'Valideringsfel' lead-in is
load-bearing: getErrorMessage() recognizes it as an already-Swedish user message and passes it through, so a client
that forwards `body.error` alone still shows the field message.
"""

from collections.abc import Sequence
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.datastructures import QueryParams

from api.common.error_messages import looks_like_user_facing_swedish
from api.common.js_json import json_parse
from api.common.js_regex import js_re
from api.common.refusal import swedish_issue_reason
from api.common.zod import ZodIssue, ZodValidationError, js_trim, parse
from api.logging import Logger

# How many field issues the human-readable `error` summary names before truncating.
SUMMARY_ISSUE_LIMIT = 3


class ValidationFailed(Exception):
  """A request failed validation; `response` is the 400 to return."""

  def __init__(self, response: JSONResponse) -> None:
    super().__init__("validation failed")
    self.response = response


QueryValidationFailed = ValidationFailed


def _errors(issues: list[ZodIssue]) -> list[dict[str, Any]]:
  return [{"field": ".".join(str(p) for p in i.path), "message": i.message, "code": i.code} for i in issues]


_TRAILING_PUNCTUATION = js_re(r"[.:;,]+$")


def summarize_issues(errors: Sequence[dict[str, Any]]) -> str:
  shown = []
  for issue in errors[:SUMMARY_ISSUE_LIMIT]:
    # One sentence per issue: the Swedish reasons end with a period, a schema's own message may not.
    message = _TRAILING_PUNCTUATION.sub("", js_trim(issue["message"]))
    text = f"{issue['field']}: {message}" if issue["field"] else message
    if js_trim(text) != "":
      shown.append(text)
  if not shown:
    return "Valideringsfel: kontrollera fälten och försök igen."
  hidden = len(errors) - SUMMARY_ISSUE_LIMIT
  more = f" (+{hidden} till)" if hidden > 0 else ""
  return f"Valideringsfel: {'. '.join(shown)}.{more}"


# The words a person knows for the fields the dashboard's forms send. A field not named here keeps its key; the
# reason after it is Swedish either way.
FIELD_LABELS: dict[str, str] = {
  "name": "Namn",
  "email": "E-postadress",
  "phone": "Telefonnummer",
  "org_number": "Organisationsnummer",
  "personal_number": "Personnummer",
  "vat_number": "Momsregistreringsnummer",
  "bankgiro": "Bankgiro",
  "plusgiro": "Plusgiro",
  "iban": "IBAN",
  "bic": "BIC/SWIFT",
  "clearing_number": "Clearingnummer",
  "bank_account": "Bankkonto",
  "address_line1": "Adress",
  "address_line2": "Adress",
  "postal_code": "Postnummer",
  "city": "Ort",
  "country": "Land",
  "description": "Beskrivning",
  "title": "Titel",
  "notes": "Anteckning",
  "amount": "Belopp",
  "quantity": "Antal",
  "unit": "Enhet",
  "unit_price": "À-pris",
  "vat_rate": "Momssats",
  "currency": "Valuta",
  "exchange_rate": "Växelkurs",
  "account_number": "Kontonummer",
  "entry_date": "Datum",
  "invoice_date": "Fakturadatum",
  "due_date": "Förfallodatum",
  "invoice_number": "Fakturanummer",
  "supplier_invoice_number": "Fakturanummer",
  "your_reference": "Er referens",
  "our_reference": "Vår referens",
  "customer_number": "Kundnummer",
  "start_date": "Startdatum",
  "end_date": "Slutdatum",
  "period_start": "Startdatum",
  "period_end": "Slutdatum",
  "items": "Rader",
  "lines": "Rader",
}

_INDEX = js_re(r"^\d+$")


def field_label(path: Sequence[str | int]) -> str:
  """'Antal (rad 2)' for items.1.quantity; the dotted key when the field has no label."""
  keys = [str(k) for k in path]
  named_at = len(keys) - 1
  while named_at >= 0 and _INDEX.search(keys[named_at]):
    named_at -= 1
  # A plain dict where the TS indexed an object literal: a key like 'constructor' is no label (DECISIONS).
  label = FIELD_LABELS.get(keys[named_at]) if named_at >= 0 else None
  if not label:
    return ".".join(keys)
  row = int(keys[named_at - 1]) + 1 if named_at > 0 and _INDEX.search(keys[named_at - 1]) else None
  return label if row is None else f"{label} (rad {row})"


def shown_issues(issues: Sequence[ZodIssue], parsed_input: Any) -> list[dict[str, Any]]:
  """The issues as a person reads them: a field label and a Swedish reason. A schema's own Swedish message ('Ange
  periodens startdatum') is the reason; Zod's English defaults get the shared Swedish sentence."""
  return [
    {
      "field": field_label(issue.path),
      "message": issue.message if looks_like_user_facing_swedish(issue.message) else swedish_issue_reason(issue, parsed_input),
    }
    for issue in issues
  ]


def _log_issues(log: Logger | None, operation: str | None, kind: str, issues: list[dict[str, Any]] | str) -> None:
  if log is None:
    return
  if isinstance(issues, str):
    log.warning("validation failed", operation=operation, kind=kind, reason=issues)
  else:
    log.warning("validation failed", operation=operation, kind=kind, issueCount=len(issues), issues=issues)


def validate_json[T](raw: Any, schema: type[T] | Any, *, log: Logger | None = None, operation: str | None = None) -> T:
  """validateBody's second half, for a body already parsed: the validated value, or ValidationFailed."""
  try:
    return parse(schema, raw)
  except ZodValidationError as e:
    errors = _errors(e.issues)
    _log_issues(log, operation, "body", errors)
    summary = summarize_issues(shown_issues(e.issues, raw))
    raise ValidationFailed(JSONResponse({"error": summary, "type": "validation_error", "errors": errors}, status_code=400)) from e


async def validate_body[T](request: Request, schema: type[T] | Any, *, log: Logger | None = None, operation: str | None = None) -> T:
  """validateBody(request, schema): the validated body, or ValidationFailed carrying the 400."""
  try:
    body = json_parse(await request.body())
  except (ValueError, RecursionError) as e:  # json.loads recurses where V8 does not: refuse rather than 500
    _log_issues(log, operation, "json", "Invalid JSON in request body")
    raise ValidationFailed(JSONResponse({"error": "Invalid JSON in request body", "type": "validation_error"}, status_code=400)) from e
  return validate_json(body, schema, log=log, operation=operation)


def validate_query[T](params: QueryParams, schema: type[T] | Any, *, log: Logger | None = None, operation: str | None = None) -> T:
  """validateQuery: Object.fromEntries(searchParams), so the last value of a repeated key wins."""
  raw = dict(params.items())
  try:
    return parse(schema, raw)
  except ZodValidationError as e:
    errors = _errors(e.issues)
    _log_issues(log, operation, "query", errors)
    # The same Swedish summary as a body: 'Invalid query parameters' reached a Swedish user verbatim, or as the
    # generic line.
    summary = summarize_issues(shown_issues(e.issues, raw))
    raise ValidationFailed(JSONResponse({"error": summary, "type": "validation_error", "errors": errors}, status_code=400)) from e
