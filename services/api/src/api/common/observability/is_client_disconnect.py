"""Is this error a client hanging up mid-response, rather than a failure? (port of
lib/observability/is-client-disconnect.ts)

When a browser navigates away while a response is still streaming, React's cancel handler aborts the render with a
bare `Error('The destination stream closed early.')`, and Next's own filter only knows `AbortError` and
`ResponseAborted` by name, so the cancel error was reported as an exception that never happened. This predicate
closes that gap.

Matching is on the EXACT message: a rewording brings the noise back, which is the safe direction; a substring
match would let a real error hide behind the phrase. Deliberately NOT matched: a bare `AbortError`, `ECONNRESET`,
`ERR_STREAM_PREMATURE_CLOSE`. Those are how outbound calls report genuine failures, and swallowing them would hide
real integration breakage.

The value is read as the TS read `unknown`: `name` and `message` of a mapping's items or an object's attributes
(an exception's `name`/`message` as api.common.js_error reads them).
"""

from collections.abc import Mapping
from typing import Any

from api.common.js_error import error_message, error_name

CLIENT_DISCONNECT_MESSAGES = frozenset(
  {
    "The destination stream closed early.",
    "The destination stream errored while writing data.",
  }
)

RESPONSE_ABORTED_NAME = "ResponseAborted"
"""Next's own error for a response the client aborted. Unlike a plain AbortError, only that situation produces it."""


def is_client_disconnect_error(error: Any) -> bool:
  if error is None or isinstance(error, str | bool | int | float):
    return False
  if isinstance(error, BaseException):
    name: Any = error_name(error)
    message: Any = error_message(error)
  elif isinstance(error, Mapping):
    name, message = error.get("name"), error.get("message")
  else:
    name, message = getattr(error, "name", None), getattr(error, "message", None)
  if name == RESPONSE_ABORTED_NAME:
    return True
  return isinstance(message, str) and message in CLIENT_DISCONNECT_MESSAGES
