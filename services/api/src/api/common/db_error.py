"""Wrap a database error without throwing away its identity (lib/errors/db-error.ts).

The idiom `raise Exception(f"Database error: {error.message}")` keeps the prose and discards `code`, the SQLSTATE,
which get_structured_error's transient check reads FIRST: 57014 (statement timeout), 40001, 40P01, 53300 and friends
are in TRANSIENT_SQLSTATES. Strip the code and a retryable timeout arrives as an anonymous error, misses every
transient check, and resolves to UNKNOWN_ERROR ("Något gick fel. Försök igen."). Most agent tool failures used to
arrive that way, and a statement timeout among them looked like every other failure when it should have been
TRANSIENT_ERROR all along. Agents cannot dispatch on "something went wrong", so they repeated the same failing call.

Attaching `code` is safe: extract_code() only reads a code as an application code when it matches /^[A-Z_]+$/, and
every SQLSTATE (57014, 42P01, 23505) and PostgREST code (PGRST200) carries a digit.

`error` is what the TS took as the `error` half of a supabase-js result: a `{message, code, details, hint}` mapping
or object, or here also the driver's exception (SQLAlchemy DBAPIError / asyncpg), read through
database_error_fields().
"""

from typing import Any

from api.common.js_error import UNDEFINED, database_error_fields, error_name, is_error, js_trim, prop


class DatabaseError(Exception):
  """An error carrying the driver's SQLSTATE and diagnostics. `details` and `hint` are kept for the server log, not
  for the agent: get_structured_error never reads them, so they cannot leak into a tool result."""

  js_name = "Error"  # dbError() returns a plain Error: its name is 'Error', never a tag of its own

  code: str
  details: str
  hint: str


def db_error(error: Any, context: str | None = "Database error") -> DatabaseError:
  """`context` prefixes the message; it defaults to the historical "Database error" so the message reads as before
  (and the database lock refusals classifyError reads still match). None keeps the driver's message verbatim, for
  call sites whose exact text callers already depend on."""
  source = database_error_fields(error) or (error if error is not None else {})
  message_value = prop(source, "message")
  raw = js_trim(message_value) if isinstance(message_value, str) and js_trim(message_value) else None

  # Never render the literal "undefined": a driver-level failure (an aborted request, a gateway timeout) can
  # arrive with no message at all.
  prefix = context or ""
  message = (f"{prefix}: {raw}" if prefix else raw) if raw else f"{prefix or 'Database error'}: no message from the database driver"

  wrapped = DatabaseError(message)
  for key, source_key in (("code", "code"), ("details", "details"), ("hint", "hint")):
    value = prop(source, source_key)
    if isinstance(value, str) and value:
      setattr(wrapped, key, value)
  return wrapped


def error_cause_tag(error: Any) -> str | None:
  """A PII-safe identifier for what failed, for telemetry. A SQLSTATE is five characters of protocol vocabulary
  and carries no tenant data; a raw driver message can quote row values in a constraint violation, so it belongs in
  the server log, never in event_log."""
  if error is None or error is UNDEFINED:
    return None
  fields = database_error_fields(error)
  code = fields["code"] if fields else prop(error, "code")
  if isinstance(code, str) and code:
    return code
  if is_error(error):
    name = error_name(error)
    if name and name != "Error":
      return name
  return None
