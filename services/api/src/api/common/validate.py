"""Request validation with Accounted's 400 shapes (port of lib/api/validate.ts, ported early by platform.api.01).

    body:  400 {"error": "Valideringsfel: <field>: <message>. ...", "type": "validation_error", "errors": [...]}
    JSON:  400 {"error": "Invalid JSON in request body", "type": "validation_error"}
    query: 400 {"error": "Invalid query parameters", "type": "validation_error", "errors": [{field, message, code}]}

`errors[]` carries Zod's issue codes (api.common.zod), which clients branch on. The 'Valideringsfel' lead-in of the
body summary is load-bearing: getErrorMessage() recognizes it as an already-Swedish user message and passes it
through, so a client that forwards `body.error` alone still shows the field message.
"""

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.datastructures import QueryParams

from api.common.js_json import json_parse
from api.common.zod import ZodIssue, ZodValidationError, parse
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


def summarize_issues(errors: list[dict[str, Any]]) -> str:
  shown = [text for text in ((f"{e['field']}: {e['message']}" if e["field"] else e["message"]) for e in errors[:SUMMARY_ISSUE_LIMIT]) if text.strip()]
  if not shown:
    return "Valideringsfel: kontrollera fälten och försök igen."
  hidden = len(errors) - SUMMARY_ISSUE_LIMIT
  more = f" (+{hidden} till)" if hidden > 0 else ""
  return f"Valideringsfel: {'. '.join(shown)}{more}"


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
    raise ValidationFailed(JSONResponse({"error": summarize_issues(errors), "type": "validation_error", "errors": errors}, status_code=400)) from e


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
    raise ValidationFailed(JSONResponse({"error": "Invalid query parameters", "type": "validation_error", "errors": errors}, status_code=400)) from e
