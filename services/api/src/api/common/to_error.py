"""Any raised value as an exception that says what failed, for a log line. Port of src/lib/errors/to-error.ts.

A failed query's error used to reach the log as a plain object, and wrapping it as `Error(String(value))` made every
such value "Error: [object Object]": the log line and the error tracker lost the message and the SQLSTATE, and
unrelated failures merged into one issue. An exception is returned as it is. A plain object keeps its own message
(PostgREST, GoTrue, OAuth and nested { error: { message } } shapes), its name and its code; a string becomes the
message. PostgREST `details` is left out: it echoes row values. Redaction stays with the logger and the sink.
"""

from typing import Any

from api.common.js_error import js_str
from api.common.observability.redact import describe_thrown


class ThrownError(Exception):
  """An exception built from a raised value: `name` as the value named itself, `code` set when the value had one."""

  code: str

  def __init__(self, message: str, name: str) -> None:
    super().__init__(message)
    self.message = message
    self.name = name


def to_error(value: Any) -> BaseException:
  if isinstance(value, BaseException):
    return value
  described = describe_thrown(value)
  error = ThrownError(described["message"], described["name"])
  code = described["code"]
  if isinstance(code, str) or (isinstance(code, int | float) and not isinstance(code, bool)):
    error.code = js_str(code)
  return error
