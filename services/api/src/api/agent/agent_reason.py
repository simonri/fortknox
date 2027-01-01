"""The agent's reason on a staged write: one or two sentences on why it proposes it (port of
src/lib/pending-operations/agent-reason.ts). The approver sees it, and the decision receipt keeps it.

Every staging door takes it as an optional `reason` and none hands it to the write itself: the callers of a tool's execute split
it off with `split_agent_reason` and run the tool inside `with_agent_reason`, where the staging helper reads it. An optional note
never fails the write: anything but a string is dropped, and a long one is cut at a word boundary."""

from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType
from typing import Any, Final, Literal, Protocol

from api.common.js_regex import js_re
from api.common.zod import js_trim

MAX_AGENT_REASON_CHARS: Final = 500

# The argument name, in a tool's input and in a v1 stage-mode body.
AGENT_REASON_ARG: Final = "reason"

# What a staging tool lists for the reason; the same object on every tool.
AGENT_REASON_PROPERTY: Final[Mapping[str, str]] = MappingProxyType(
  {"type": "string", "description": "Why you propose this: the evidence and the pattern you followed."}
)

# 'added': the tool declares AGENT_REASON_PROPERTY, split off before execute. 'own': its own input has a `reason`, kept and copied.
type AgentReasonArg = Literal["added", "own"]

_SPACE = js_re(r"\s")
_TRAILING_SPACE = js_re(r"\s+$")

_current: ContextVar[str | None] = ContextVar("staging_agent_reason", default=None)


class TakesReason(Protocol):
  @property
  def agent_reason(self) -> AgentReasonArg | None: ...


def normalize_agent_reason(raw: Any) -> str | None:
  """normalizeAgentReason: as stored. Counted in code points, as char_length counts them."""
  if not isinstance(raw, str):
    return None
  trimmed = js_trim(raw)
  if not trimmed:
    return None
  if len(trimmed) <= MAX_AGENT_REASON_CHARS:
    return trimmed
  room = trimmed[: MAX_AGENT_REASON_CHARS - 1]
  cut = next((i for i in range(len(room), 0, -1) if _SPACE.search(room[i - 1]) or _SPACE.search(trimmed[i])), len(room))
  # One word longer than the room is cut inside rather than dropped.
  return f"{_TRAILING_SPACE.sub('', room[:cut]) or room}…"


def split_agent_reason(tool: TakesReason, args: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
  """splitAgentReason: the tool's own arguments, and the agent's reason."""
  if tool.agent_reason is None or AGENT_REASON_ARG not in args:
    return args, None
  reason = normalize_agent_reason(args[AGENT_REASON_ARG])
  if tool.agent_reason == "own":
    return args, reason
  return {key: value for key, value in args.items() if key != AGENT_REASON_ARG}, reason


@contextmanager
def with_agent_reason(reason: str | None) -> Iterator[None]:
  """runWithAgentReason: `reason` is visible to the staging call the block makes."""
  token = _current.set(reason)
  try:
    yield
  finally:
    _current.reset(token)


def current_agent_reason() -> str | None:
  """The reason of the enclosing tool call, or None."""
  return _current.get()


def is_missing_column_error(error: Mapping[str, Any] | None) -> bool:
  """PGRST204 on a write, 42703 on a read: the code is live a few minutes before the migration that adds the column
  runs."""
  code = error.get("code") if error else None
  return code in ("PGRST204", "42703")


def agent_reason_column(reason: str | None) -> dict[str, str]:
  """agentReasonColumn: the column for a payload to spread, unnamed without a reason."""
  return {"agent_reason": reason} if reason else {}


async def write_with_agent_reason(reason: str | None, write: Callable[[str | None], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
  """writeWithAgentReason: `write` answers `{error}`, and runs again without the reason while the column is missing."""
  if not reason:
    return await write(None)
  first = await write(reason)
  return await write(None) if is_missing_column_error(first["error"]) else first
