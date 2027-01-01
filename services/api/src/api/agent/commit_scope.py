"""The pending operation whose approval is being committed (port of src/lib/pending-operations/commit-scope.ts).

Visible to every write the executor makes: suggestion_log rows and link stamps record it, so a decision an agent staged and a person
approved names the operation that carried it, whichever booking door the executor reached.
"""

from collections.abc import Awaitable, Callable
from contextvars import ContextVar

_committing: ContextVar[tuple[str, str | None] | None] = ContextVar("committing_operation", default=None)


async def run_in_operation_commit[T](operation_id: str, fn: Callable[[], Awaitable[T]], agent_reason: str | None = None) -> T:
  """runInOperationCommit: run `fn` with `operation_id` as the operation being committed, and the reason its stager gave
  (pending_operations.agent_reason), which the receipts the doors write inside the commit copy."""
  token = _committing.set((operation_id, agent_reason))
  try:
    return await fn()
  finally:
    _committing.reset(token)


def committing_operation_id() -> str | None:
  """committingOperationId: the operation being committed in this call chain, None outside an approval."""
  scope = _committing.get()
  return scope[0] if scope else None


def committing_agent_reason() -> str | None:
  """committingAgentReason: the agent's reason on the operation being committed, or None."""
  scope = _committing.get()
  return scope[1] if scope else None
