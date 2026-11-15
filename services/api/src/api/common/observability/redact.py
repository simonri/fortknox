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
  3. Substring patterns for emails, Swedish IBANs and gnubok API keys, replaced in place with a placeholder naming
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
# gnubok API keys (secret keys and invite tokens). The wire-format prefix is permanent (PLAN 1 decision 2).
_API_KEY_PATTERN = js_re(r"gnubok_(?:sk|inv)_[A-Za-z0-9_]+", "g")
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
