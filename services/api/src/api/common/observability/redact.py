"""PII redaction primitives (port of lib/observability/redact.ts).

The single source of truth for what must never leave the process in clear text. The logger (api.common.logger)
and the observability sink (api.common.observability.sink) share this one implementation, so a direct
`capture_exception()` call cannot reach a third-party provider unredacted.

The logs this guards carry personnummer, bank account numbers and financial data. Under GDPR that data must not be
shipped to an error-tracking vendor, so redaction runs on every path into the sink, not just on the log path.

Three mechanisms:
  1. A key denylist (`REDACT_KEYS`): any mapping key matching case-insensitively has its whole value replaced,
     however deeply nested.
  2. A personnummer regex applied to every string. UUIDs are stripped first, because a UUID's hex runs can otherwise
     look like a 10/12-digit personnummer. A hit replaces the WHOLE string: the digits around a personnummer are
     usually themselves identifying.
  3. Substring patterns for emails, Swedish IBANs and API keys, replaced in place with a placeholder naming
     what was removed, so the rest of a log line or stack trace stays useful.

`redact()` is idempotent: running it twice produces the same result, which is what lets the sink re-redact records
the logger already cleaned.

The patterns are the TS sources compiled with JS semantics (api.common.js_regex: ASCII `\\d`/`\\b`, JS `\\s`).
This module imports nothing from the logger: it sits at the bottom of the import graph.
"""

import traceback
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from api.common.content_disposition import decode_uri_component
from api.common.js_error import UNDEFINED, error_message, error_name
from api.common.js_regex import js_re

REDACTED = "[REDACTED]"

REDACT_KEYS = frozenset(
  {
    "password",
    "token",
    "access_token",
    "refresh_token",
    "apikey",
    "api_key",
    "secret",
    "authorization",
    "cookie",
    "bank_account",
    "bankaccount",
    "iban",
    "personnummer",
    "ssn",
    "credentials",
  }
)

_UUID_PATTERN = js_re(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "gi")
_PERSONNUMMER_PATTERN = js_re(r"\b\d{6}-?\d{4}\b|\b\d{8}-?\d{4}\b")
# Credentials this app issues: API keys (sk), invite tokens (inv), MCP OAuth refresh tokens (rt) and connector keys
# (ck). The wire-format prefix is permanent (PLAN 1 decision 2). The prefixes are listed, not matched loosely: MCP tool
# names share the gnubok_ namespace (gnubok_get_..., gnubok_set_...) and must stay readable in logs. The body is
# base64url, which includes '-': without it in the class the match stopped at the first hyphen and left the rest of
# the credential in the log line.
_API_KEY_PATTERN = js_re(r"gnubok_(?:sk|inv|rt|ck)_[A-Za-z0-9_-]+", "g")
# Swedish IBAN: SE + 22 digits, optionally grouped with spaces.
_SE_IBAN_PATTERN = js_re(r"\bSE(?:\s?\d){22}\b", "g")
# Pragmatic email shape: the domain must end in a TLD, so "pkg@1.2.3" is not an email.
_EMAIL_PATTERN = js_re(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "g")


def redact_string(value: str) -> str:
  # Strip UUIDs first to avoid false-positive personnummer matches.
  stripped = _UUID_PATTERN.sub("", value)
  if _PERSONNUMMER_PATTERN.search(stripped):
    return REDACTED
  # The placeholders contain no digits and no '@', so re-running this over them is a no-op (idempotence).
  value = _API_KEY_PATTERN.sub("[REDACTED_API_KEY]", value)
  value = _SE_IBAN_PATTERN.sub("[REDACTED_IBAN]", value)
  return _EMAIL_PATTERN.sub("[REDACTED_EMAIL]", value)


def error_stack(error: BaseException) -> str:
  """`error.stack` as V8 prints it: an own `stack` string if the error carries one, else "Name: message" followed by
  one "    at <function> (<file>:<line>)" line per frame, innermost first. A Python exception has no frames until
  it is raised, so an error that never was gets the header line alone (V8 records the construction site)."""
  own = vars(error).get("stack") if hasattr(error, "__dict__") else None
  if isinstance(own, str):
    return own
  name, message = error_name(error), error_message(error)
  lines = [f"{name}: {message}" if message else name]
  frames = traceback.extract_tb(error.__traceback__) if error.__traceback__ is not None else []
  lines += [f"    at {frame.name} ({frame.filename}:{frame.lineno})" for frame in reversed(frames)]
  return "\n".join(lines)


def iso_string(value: datetime | date) -> str:
  """`Date.prototype.toISOString()`: UTC, millisecond precision, 'Z'. A naive datetime is read as UTC (the server
  timezone Accounted ran in)."""
  if not isinstance(value, datetime):
    value = datetime(value.year, value.month, value.day, tzinfo=UTC)
  elif value.tzinfo is not None:
    value = value.astimezone(UTC)
  return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def serialize_error(error: BaseException) -> dict[str, Any]:
  """The `{name, message, stack, code}` the TS serializes an Error to, each string redacted. `code` is left out when
  the error has none (the TS's `code: undefined`, which JSON.stringify drops)."""
  out: dict[str, Any] = {
    "name": error_name(error),
    "message": redact_string(error_message(error)),
    # Kept (redacted like any other string) in every environment: the sink needs it to group events. Production
    # STDOUT drops it in the logger's emit path.
    "stack": redact_string(error_stack(error)),
  }
  own = vars(error) if hasattr(error, "__dict__") else {}
  if "code" in own:
    out["code"] = own["code"]
  return out


def redact(value: Any, key_path: str = "") -> Any:
  if value is None or value is UNDEFINED:
    return value
  if isinstance(value, str):
    return redact_string(value)
  if isinstance(value, bool | int | float | Decimal):
    return value
  if isinstance(value, datetime | date):
    return iso_string(value)
  if isinstance(value, BaseException):
    return serialize_error(value)
  if isinstance(value, UUID):
    return str(value)
  if isinstance(value, list | tuple):
    return [redact(v, f"{key_path}[{i}]") for i, v in enumerate(value)]
  if isinstance(value, Mapping):
    entries: Any = value.items()
  elif hasattr(value, "__dict__"):
    # A JS object of any class is walked by its own enumerable properties; a Python object by its public attributes.
    entries = ((k, v) for k, v in vars(value).items() if not k.startswith("_"))
  else:
    return value
  out: dict[str, Any] = {}
  for k, v in entries:
    key = str(k)
    if key.lower() in REDACT_KEYS:
      out[key] = REDACTED
    else:
      out[key] = redact(v, f"{key_path}.{key}" if key_path else key)
  return out


# Ported early by platform.delta.01 (instrumentation.ts and the PostHog sink need them); the rest of redact.ts's head
# (the wider API key pattern) comes with platform.delta.07.

# Query keys whose value is an identity number whatever its written form. An organisationsnummer is listed because a
# sole trader's IS the owner's personnummer, and a form the regex misses ('121212+1212' decodes to a space where the
# '+' was) must not slip through on such a key.
_IDENTITY_QUERY_KEYS = frozenset({"org_number", "orgnr", "personal_number", "pnr"})


def _decode_query_part(part: str) -> str:
  try:
    return decode_uri_component(part.replace("+", " "))
  except ValueError:
    return part


def redact_request_path(path: str) -> str:
  """A request path ('/route?a=1&b=2') as it may leave the process. The pathname goes through redact_string like any
  string; each query value is decoded and goes through it on its own, and the value of a key on the denylist (or one
  naming an identity number) is replaced whole, so `?org_number=` never reaches a vendor in clear while `?page=2`
  stays readable."""
  q = path.find("?")
  pathname = redact_string(path if q == -1 else path[:q])
  query = "" if q == -1 else path[q + 1 :]
  if not query:
    return pathname
  pairs: list[str] = []
  for pair in query.split("&"):
    eq = pair.find("=")
    key = _decode_query_part(pair if eq == -1 else pair[:eq])
    if eq == -1:
      pairs.append(redact_string(key))
      continue
    lower = key.lower()
    if lower in REDACT_KEYS or lower in _IDENTITY_QUERY_KEYS:
      pairs.append(f"{key}={REDACTED}")
    else:
      pairs.append(f"{key}={redact_string(_decode_query_part(pair[eq + 1 :]))}")
  return f"{pathname}?{'&'.join(pairs)}"


def _non_empty_string(value: Any) -> str | None:
  return value if isinstance(value, str) and value.strip() != "" else None


def _message_of_object(o: Mapping[str, Any]) -> str:
  """The message a captured non-Error object carries: redact()'s serialized Error ({name, message, stack, code}, what
  the logger hands the sink for every logged error), a PostgREST error body ({message, code, details, hint}), a GoTrue
  body ({msg} or {error, error_description}) and a Google-style {error: {message}}. With no message anywhere it names
  the keys only: values are data, and a key list both leaks nothing and groups stably."""
  error = o.get("error")
  nested = _non_empty_string(error.get("message")) if isinstance(error, Mapping) else None
  for candidate in (
    _non_empty_string(o.get("message")),
    _non_empty_string(o.get("msg")),
    _non_empty_string(o.get("error_description")),
    nested,
    _non_empty_string(error),
  ):
    if candidate is not None:
      return candidate
  if isinstance(o.get("message"), str):
    return o["message"]
  keys = sorted(str(k) for k in o)
  if not keys:
    return "Non-Error object captured (no keys)"
  shown = ", ".join(keys[:10]) + (", ..." if len(keys) > 10 else "")
  return f"Non-Error object captured (keys: {shown})"


def _name_of_object(o: Mapping[str, Any]) -> str:
  name = _non_empty_string(o.get("name"))
  if name is not None:
    return name
  if "code" in o and ("details" in o or "hint" in o):
    return "PostgrestError"
  if "error_description" in o or ("msg" in o and "code" in o):
    return "AuthError"
  return "Error"


def _js_string(value: Any) -> str:
  if value is None:
    return "null"
  if value is UNDEFINED:
    return "undefined"
  if isinstance(value, bool):
    return "true" if value else "false"
  return str(value)


def describe_thrown(err: Any) -> dict[str, Any]:
  """The name, message, stack and code of any thrown value: an exception's own, a plain object's from the shapes
  _message_of_object knows, a string as its own message. Not redacted: redacted_error redacts for a vendor."""
  if isinstance(err, BaseException):
    own = vars(err) if hasattr(err, "__dict__") else {}
    return {"name": error_name(err), "message": error_message(err), "stack": error_stack(err), "code": own.get("code", UNDEFINED)}
  if isinstance(err, Mapping):
    return {"name": _name_of_object(err), "message": _message_of_object(err), "stack": _non_empty_string(err.get("stack")), "code": err.get("code", UNDEFINED)}
  message = err if isinstance(err, str) else f"Non-Error value captured: {_js_string(err)}"
  return {"name": "Error", "message": message, "stack": None, "code": UNDEFINED}


class RedactedError(Exception):
  """An exception as redacted_error() hands it to a vendor: name, message, stack and (when the source had one) code."""

  def __init__(self, message: str, name: str, stack: str, code: str | None) -> None:
    super().__init__(message)
    self.message = message
    self.name = name
    self.stack = stack
    self.code = code


def redacted_error(err: Any) -> RedactedError:
  """An exception a vendor SDK can take, with the message and the stack redacted as redact() does them. Any captured
  value comes out as a real exception whose message says what failed: a plain object used to become
  Exception(str(value)), so every logged error (which reaches the adapter as redact()'s serialized dict) shared one
  message and merged into one issue. A value with no stack of its own gets a header-only stack. Only name, message,
  stack and code cross: PostgREST `details` echoes row values, and `cause` is not followed for the same reason."""
  described = describe_thrown(err)
  message = redact_string(described["message"])
  name = redact_string(described["name"])
  stack = redact_string(described["stack"]) if described["stack"] is not None else f"{name}: {message}"
  raw_code = described["code"]
  code = redact_string(_js_string(raw_code)) if isinstance(raw_code, str | int | float) and not isinstance(raw_code, bool) else None
  # The vendor SDK names an exception by its class (Error.name in the TS): one named after the source keeps it.
  named = type(name or "Error", (RedactedError,), {"__module__": RedactedError.__module__})
  return named(message, name, stack, code)
