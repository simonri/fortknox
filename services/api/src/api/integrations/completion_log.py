"""What a skip_auth integration handler tells the dispatcher about its own request, for the one "extension call
completed" line the dispatcher (api.integrations.endpoints.dispatch_extension_route) writes per call.

Port of src/lib/extensions/completion-log.ts. The dispatcher sees only the HTTP status and the wall time; the handler
knows what the call was (for the MCP endpoint: the JSON-RPC method, the tool, the key and company). Accounted keyed
the note by the Request object in a WeakMap; a Starlette Request is unhashable, so the note lives in the ASGI scope of
the request the dispatcher handed the handler, and no return path has to thread anything back.

Only identifiers and protocol vocabulary go here: never tool arguments, results or anything else a customer typed.
"""

from dataclasses import dataclass, field

from starlette.requests import Request

type CompletionLogValue = str | int | float | bool | None

_SCOPE_KEY = "fortknox.completion_log"


@dataclass(frozen=True, slots=True)
class CompletionLogNote:
  # Extra fields on the completion line (ids and protocol names only).
  fields: dict[str, CompletionLogValue] = field(default_factory=dict)
  # The call is protocol chatter (a handshake, a notification, a probe the spec answers with a fixed status) that
  # something else already records: the dispatcher writes no line for it unless it failed with a 5xx.
  quiet: bool | None = None


def note_completion_log(request: Request, note: CompletionLogNote) -> None:
  """Merge `note` into what is already noted for `request`."""
  current: CompletionLogNote | None = request.scope.get(_SCOPE_KEY)
  request.scope[_SCOPE_KEY] = CompletionLogNote(
    fields={**(current.fields if current else {}), **note.fields},
    quiet=note.quiet if note.quiet is not None else (current.quiet if current else None),
  )


def read_completion_log(request: Request) -> CompletionLogNote | None:
  """What the handler noted for `request`, if anything."""
  return request.scope.get(_SCOPE_KEY)


def should_write_completion_log(note: CompletionLogNote | None, status: int) -> bool:
  """Whether the dispatcher writes its completion line for this call."""
  return not (note and note.quiet) or status >= 500
