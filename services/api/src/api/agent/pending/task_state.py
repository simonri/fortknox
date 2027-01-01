"""A pending operation's state in the vocabulary agent protocols share, the MCP Tasks extension and A2A (port of
src/lib/pending-operations/task-state.ts). A projection: the raw status stays on the wire beside it.

'failed' means an approval was given and the commit did not go through; 'cancelled' that nobody's approval was turned into a commit: a
person rejected it, it expired unanswered, or it was handled another way.
"""

from collections.abc import Mapping
from typing import Any, Final, Literal, get_args

type PendingOperationTaskState = Literal["working", "completed", "failed", "cancelled"]

PENDING_OPERATION_TASK_STATES: Final[tuple[PendingOperationTaskState, ...]] = get_args(PendingOperationTaskState.__value__)

# These never change again; a client stops polling on them.
TERMINAL_TASK_STATES: Final[frozenset[PendingOperationTaskState]] = frozenset({"completed", "failed", "cancelled"})


def _rejected_by_commit(op: Mapping[str, Any]) -> bool:
  """A 'rejected' row the commit wrote: the executor refused or threw. Rows from before the system categories carry none; the commit
  path's result_data identifies them, except the expiry cron's auto-reject, whose reason is 'expired'."""
  if op.get("rejection_category") == "failed":
    return True
  if op.get("rejection_category"):
    return False
  result = op.get("result_data")
  if not isinstance(result, Mapping) or result.get("reason") == "expired":
    return False
  return result.get("threw") is True or result.get("auto_rejected") is True or isinstance(result.get("error"), str)


def pending_operation_task_state(op: Mapping[str, Any]) -> PendingOperationTaskState:
  """pendingOperationTaskState. A status this build does not know is still in flight as far as a client can tell."""
  match op["status"]:
    case "committed":
      return "completed"
    case "failed_partial" | "unknown":
      return "failed"
    case "rejected":
      return "failed" if _rejected_by_commit(op) else "cancelled"
    case _:
      return "working"
