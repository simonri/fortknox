"""Who is relaying a journal-entry commit (port of src/lib/bookkeeping/actor-context.ts and actor-context-node.ts,
bookkeeping.api.02).

The approval entry points (an API key's v1 call, the MCP server, a pending operation's approval) run the commit inside
`run_with_actor(actor, fn)`; commit_journal_entry reads `get_actor()` and stamps journal_entries.committed_actor_* and
the COMMIT audit row with it, without a parameter threaded through every executor and entry generator in between.
Outside a scope there is no actor: the columns stay NULL and the audit row keeps the request's own actor, as before
attribution existed.

Accounted split this in two (an isomorphic registry and a server-only AsyncLocalStorage binding) because engine.ts was
reachable from client bundles; Python has one runtime, so a ContextVar is both halves. A ContextVar follows the task
across awaits, and each asyncio task (asyncio.gather) gets its own copy, so concurrent scopes stay isolated as
AsyncLocalStorage kept them.
"""

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

type CommitActorType = Literal["user", "api_key", "mcp_oauth", "cron", "system", "agent_chat"]


@dataclass(frozen=True, slots=True)
class CommitActor:
  """`type` matches the journal_entries.committed_actor_type CHECK; `label` is the credential's human-readable name
  (the API key name). `unattended_commit_limit` is the SEK ceiling the credential may commit without human approval
  (None: no limit), read from api_keys by validate_and_increment_api_key; only ever set for an api_key actor."""

  type: CommitActorType
  label: str | None = None
  unattended_commit_limit: Decimal | None = None
  # The person booked without seeing the booking's review (a row's one click, a bulk booking), so the commit is never
  # stamped as reviewed and a booking a review rule matches is refused.
  without_review: bool = False


_actor: ContextVar[CommitActor | None] = ContextVar("commit_actor", default=None)


def get_actor() -> CommitActor | None:
  """The actor of the current execution scope, if any."""
  return _actor.get()


async def run_with_actor[T](actor: CommitActor, fn: Callable[[], Awaitable[T]]) -> T:
  """Run `fn` with `actor` visible to get_actor() across its awaits; the previous actor is back afterwards."""
  token = _actor.set(actor)
  try:
    return await fn()
  finally:
    _actor.reset(token)
