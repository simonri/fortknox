"""The pending operation whose approval is being committed (src/lib/pending-operations/commit-scope.ts).

Stub (PLAN 4.10): agent.api.24 ports the file, both functions over one ContextVar. Needed by platform.tests.10
(tests/integrity/test_pg_posting_parity_blocks.py, the staged mileage flow).
"""

from collections.abc import Awaitable, Callable

from api.common.port_stub import PortStub


async def run_in_operation_commit[T](operation_id: str, fn: Callable[[], Awaitable[T]], agent_reason: str | None = None) -> T:
  """runInOperationCommit: run `fn` with `operation_id` as the operation being committed."""
  raise PortStub("src/lib/pending-operations/commit-scope.ts:runInOperationCommit")


def committing_operation_id() -> str | None:
  """committingOperationId: the operation being committed in this call chain, None outside an approval. Behaving stub:
  no approval can run until run_in_operation_commit is ported, so there is never one. Needed by bookkeeping.api.17
  (api.bookkeeping.link_stamp)."""
  return None
