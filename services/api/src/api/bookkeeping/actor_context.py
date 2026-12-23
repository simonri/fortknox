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
from uuid import UUID

type CommitActorType = Literal["user", "api_key", "mcp_oauth", "cron", "system", "agent_chat", "service_account"]


@dataclass(frozen=True, slots=True)
class CommitActor:
  """`type` matches the journal_entries.committed_actor_type CHECK ('service_account': a key of a service account, whose
  label is the account's name; the row's user_id is its sponsor). `label` is the credential's human-readable name (the
  API key name). `unattended_commit_limit` is the SEK ceiling the credential may commit without human approval (None: no
  limit), read from api_keys by validate_and_increment_api_key; only ever set for a key credential (api_key, mcp_oauth,
  service_account). `user_id` is the person the credential acts for: the signed-in user, the key's owner, a service
  account's sponsor, the approver of a pending operation; None for a cron run. `without_review`: the person booked
  without seeing the booking's review (a row's one click, a bulk booking), so the commit is never stamped as reviewed
  and a booking a review rule matches is refused."""

  type: CommitActorType
  label: str | None = None
  unattended_commit_limit: Decimal | None = None
  user_id: UUID | None = None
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


def default_commit_method(actor: CommitActor | None) -> Literal["user_accept", "api_key", "agent"] | None:
  """defaultCommitMethod: the commit_method a commit records when its caller names none, read off WHO is committing.
  Derived at the commit doors, so a new booking path cannot leave HOW blank. cron and system stay NULL: no
  journal_entries_commit_method_check value describes them, and committed_actor_type already says what they are."""
  match actor.type if actor is not None else None:
    case "user":
      return "user_accept"
    case "api_key" | "mcp_oauth" | "service_account":
      return "api_key"
    case "agent_chat":
      return "agent"
    case _:
      return None
