"""Errors whose own message is already written for the user (lib/errors/user-facing.ts, ported early by
platform.api.04).

The structured-error registry answers a code with a canned sentence, which is right for the codes it knows. A
handful of domain errors are the opposite case: raised with a complete Swedish sentence naming the account, the
fiscal year or the setting the user has to change, where the registry's generic line throws away the only part that
could have helped (a paused SIE import read as "Förfrågan innehåller ogiltiga uppgifter"; a klarmarkerat
räkenskapsår as a 500).

Opt-in on purpose: letting every exception speak would leak developer English and library internals the first time
something unexpected raised. The marker is how an author says "I wrote this one for the reader". Swedish in both
locales, like the bookkeeping engine's other domain errors.
"""

from typing import Any

from api.common.js_error import error_message, js_trim

# JS keeps the flag as a non-enumerable symbol property so it never rides along into a details payload. Here it is
# a private attribute: own_props() (the `{...err}` of the dispatch) skips underscore names.
_MARK = "_user_facing_code"


def user_facing[E: BaseException](error: E, code: str = "VALIDATION_ERROR") -> E:
  """Mark an error's message as ready to show; returns the same error (`raise user_facing(ValueError(refusal))`).
  `code` decides the HTTP status and the envelope's code; only the sentence comes from the error."""
  setattr(error, _MARK, code)
  return error


def user_facing_code(err: Any) -> str | None:
  """The structured code a user-facing error carries, or None when it is not one. A blank message does not count:
  an empty sentence is worse than the registry's."""
  if not isinstance(err, BaseException):
    return None
  code = getattr(err, _MARK, None)
  if not isinstance(code, str):
    return None
  return None if js_trim(error_message(err)) == "" else code
