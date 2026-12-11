"""Refusals for the doors that report failures by raising: the hand-written MCP tools and anything else whose
errors reach get_structured_error (lib/errors/refusal.ts).

The dispatch reads three things off a raised error (api.common.errors): `code` (a code wins over any message
inference), the error's text (it becomes message_en verbatim) and, through get_error_message, the Swedish text: the
registry's message_sv for a registered code whose text is not Swedish, or "field: reason" per entry of `issues` for
VALIDATION_ERROR. So a refusal is raised with ENGLISH text and takes its Swedish from the registry or from `issues`;
both languages then name the same cause.

Why this exists: a bare `raise Exception('<prose>')` resolves to UNKNOWN_ERROR ("Något gick fel. Försök igen."),
which tells an agent to retry a call that cannot succeed until it changes an argument (one agent sent the same
rejected payroll call 241 times).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from api.common.error_entry import StructuredErrorRemediation
from api.common.error_messages import is_swedish_user_message
from api.common.invariants.iso_date import ISO_DATE_MESSAGE, ISO_DATE_MESSAGE_SV
from api.common.js_error import UNDEFINED, error_with, js_record_get, js_str
from api.common.js_json import js_number
from api.common.js_regex import js_re
from api.common.structured_errors import get_error_entry
from api.common.zod import ZodIssue, ZodValidationError


@dataclass(frozen=True, slots=True)
class FieldIssue:
  """One field at fault, with its reason in both languages."""

  # Dotted path of the argument, e.g. `vacation_days_per_year` or `items.0`.
  field: str
  # The reason in English (message_en).
  en: str
  # The reason in Swedish (message_sv).
  sv: str


# How many issues message_en spells out before summarising the rest.
_SHOWN_ISSUES = 3


def coded_refusal(code: str, message_en: str, remediation: StructuredErrorRemediation | None = None) -> Exception:
  """A refusal carrying a structured-errors code. message_en is `message_en`, so it can name what the registry
  cannot (which id, which period); message_sv is the registry sentence. A `remediation` attached here wins over the
  registry's, for hints that need the call's own arguments."""
  return error_with(message_en, code=code, **({"remediation": remediation} if remediation else {}))


def field_validation_error(context: str, issues: Sequence[FieldIssue]) -> Exception:
  """VALIDATION_ERROR naming every field at fault. message_en is "<context>: <field>: <reason>; ..." and
  message_sv is "<field>: <skäl>", composed by get_error_message from `issues`: the canonical validation-details
  shape the REST envelope carries (details.issues[].field / .message)."""
  shown = [f"{issue.field}: {issue.en}" for issue in issues[:_SHOWN_ISSUES]]
  hidden = len(issues) - _SHOWN_ISSUES
  text = f"{context}: {'; '.join(shown)}{f' (+{hidden} more)' if hidden > 0 else ''}"
  return error_with(text, code="VALIDATION_ERROR", issues=[{"field": issue.field, "message": issue.sv} for issue in issues])


_IS_REQUIRED = js_re(r"\b(is|are) required\b")


def bad_argument(field: str, message: str, sv: str | None = None) -> Exception:
  """VALIDATION_ERROR for one argument a door checks by hand (the hand-written MCP tools). `message` is the English
  sentence the agent reads, verbatim as message_en, so it names the field itself. The Swedish reason is `sv`, else
  the message when it is Swedish already, else the generic one for a missing or a wrong value; message_sv renders it
  as "<field>: <skäl>"."""
  reason = (
    sv
    if sv is not None
    else message
    if is_swedish_user_message(message)
    else "Obligatoriskt fält saknas."
    if _IS_REQUIRED.search(message)
    else "Ogiltigt värde."
  )
  return error_with(message, code="VALIDATION_ERROR", issues=[{"field": field, "message": reason}])


def zod_field_issues(error: ZodValidationError, parsed_input: Any) -> list[FieldIssue]:
  """Every issue of a failed Zod parse as a FieldIssue: Zod's own message in English, and a Swedish reason (the
  schema's words where it wrote Swedish, otherwise rendered from the issue). `parsed_input` is what was parsed, so a
  missing field reads as missing rather than as a type error."""
  return [_field_issue(issue, _value_at_path(parsed_input, issue.path)) for issue in error.issues]


_RECEIVED = js_re(r" received (undefined|null)$")


def zod_error_field_issues(error: ZodValidationError) -> list[FieldIssue]:
  """zod_field_issues for an error whose input is gone: a `.parse()` that raised past its call site and reached the
  dispatch on its own. Only the Swedish reason for a type error needs the value, and Zod 4 names what it received at
  the end of its own message ("expected string, received undefined")."""
  out = []
  for issue in error.issues:
    match = _RECEIVED.search(issue.message)
    received = match.group(1) if match else None
    # Any other value reads as "wrong type"; which one does not matter here.
    out.append(_field_issue(issue, UNDEFINED if received == "undefined" else None if received == "null" else issue.message))
  return out


def _field_issue(issue: ZodIssue, value: Any) -> FieldIssue:
  # A refinement worded in Swedish may carry its English in params.en.
  en = issue.params.get("en") if issue.code == "custom" and isinstance(issue.params.get("en"), str) else issue.message
  return FieldIssue(field=".".join(js_str(p) for p in issue.path) or "arguments", en=en, sv=_swedish_reason(issue, value))


def service_refusal(context: str, failure: Mapping[str, Any]) -> Exception:
  """A service's `{ok: False, code, details}` as a refusal. A VALIDATION_ERROR whose details name a field becomes a
  field refusal. Any other code keeps itself, and message_en adds the registry's English sentence, the run's
  current_status when the service names it (which way out depends on it), and the database message a service passes
  along in details.message, so a statement timeout behind an INTERNAL_ERROR still reads as transient."""
  code = failure["code"]
  details = failure.get("details") or {}
  field = details.get("field")
  detail = details.get("message")
  if code == "VALIDATION_ERROR" and isinstance(field, str) and isinstance(detail, str):
    return field_validation_error(context, [FieldIssue(field=field, en=detail, sv=detail)])
  status = details.get("current_status")
  entry = get_error_entry(code)
  parts = [
    f"{context}: {code}.",
    entry.message_en if entry is not None else None,
    f"Current status: {status}." if isinstance(status, str) else None,
    detail if isinstance(detail, str) else None,
  ]
  return coded_refusal(code, " ".join(p for p in parts if p))


_SWEDISH_TYPE: dict[str, str] = {
  "string": "text",
  "number": "ett tal",
  "int": "ett heltal",
  "boolean": "true eller false",
  "object": "ett objekt",
  "array": "en lista",
  "date": "ett datum",
}


def _limit(value: Any) -> str:
  """String(issue.minimum / issue.maximum)."""
  return js_number(value) if isinstance(value, int | float) and not isinstance(value, bool) else js_str(value)


def _swedish_reason(issue: ZodIssue, value: Any) -> str:
  # The schema's own words: refinements and explicit messages are written in Swedish there ("Månadslön krävs ...",
  # the personnummer pattern).
  if issue.code == "custom" or is_swedish_user_message(issue.message):
    return issue.message
  if issue.message == ISO_DATE_MESSAGE:
    return ISO_DATE_MESSAGE_SV
  params = issue.params
  match issue.code:
    case "invalid_type":
      if value is UNDEFINED:
        return "Obligatoriskt fält saknas."
      if value is None:
        return "Fältet kan inte tömmas (null är inte tillåtet)."
      expected = params.get("expected")
      # `SWEDISH_TYPE[expected] ?? expected` on a plain object: an Object.prototype key answers the inherited member.
      swedish = js_record_get(_SWEDISH_TYPE, expected) if isinstance(expected, str) else None
      return f"Fel typ: ska vara {swedish if swedish is not None else js_str(expected)}."
    case "too_small":
      minimum = params.get("minimum")
      limit = _limit(minimum)
      origin = params.get("origin")
      if origin == "string":
        return "Får inte vara tomt." if minimum == 1 else f"Minst {limit} tecken."
      if origin in ("array", "set"):
        return "Minst en rad." if minimum == 1 else f"Minst {limit} rader."
      return f"Måste vara större än {limit}." if params.get("inclusive") is False else f"Måste vara minst {limit}."
    case "too_big":
      maximum = params.get("maximum")
      limit = _limit(maximum)
      origin = params.get("origin")
      if origin == "string":
        return f"Högst {limit} tecken."
      if origin in ("array", "set"):
        return f"Högst {limit} rader."
      return f"Måste vara mindre än {limit}." if params.get("inclusive") is False else f"Får vara högst {limit}."
    case "invalid_value":
      return f"Måste vara ett av: {', '.join(js_str(v) for v in params.get('values', []))}."
    case "invalid_format":
      if params.get("format") == "email":
        return "Ogiltig e-postadress."
      if params.get("format") == "uuid":
        return "Ogiltigt id: förväntade ett UUID."
      return "Ogiltigt format."
    case "unrecognized_keys":
      return f"Okända fält: {', '.join(js_str(k) for k in params.get('keys', []))}."
    case _:
      return "Ogiltigt värde."


def swedish_issue_reason(issue: ZodIssue, parsed_input: Any) -> str:
  """The Swedish reason for one Zod issue, read against the input that was parsed: the dashboard's validation summary
  (api.common.validate) words its field messages with the same sentences as an agent's field refusal (refusal.ts at
  the f55bc8614 pin, ported early by platform.delta.03)."""
  return _swedish_reason(issue, _value_at_path(parsed_input, issue.path))


def _value_at_path(parsed_input: Any, path: Sequence[str | int]) -> Any:
  """The value at `path` in `parsed_input`, UNDEFINED where a key is missing (JS `undefined`), None for an explicit null."""
  node = parsed_input
  for key in path:
    if node is None or node is UNDEFINED or isinstance(node, str | int | float | bool):
      return UNDEFINED
    if isinstance(node, Mapping):
      node = node.get(key if isinstance(key, str) else str(key), UNDEFINED) if not isinstance(key, int) or key not in node else node[key]
    elif isinstance(node, list | tuple):
      index = key if isinstance(key, int) else int(key) if isinstance(key, str) and key.isdigit() else None
      node = node[index] if index is not None and 0 <= index < len(node) else UNDEFINED
    else:
      node = getattr(node, str(key), UNDEFINED)
  return node
