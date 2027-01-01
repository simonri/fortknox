"""The batch a staged pending operation belongs to, for the length of one request (port of src/lib/pending-operations/batch-context.ts).

`gnubok_stage_across_companies` runs one write tool's staging path per company inside a single MCP request and wants every resulting
pending_operations row to carry the same `batch_id`, so the batch can be listed and approved as one unit. The staging helper sits deep
inside each tool's execute and takes no batch argument, and the tool input schemas reject unknown parameters, so the id cannot travel
through the arguments: a ContextVar, which is per call chain, carries it.
"""

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass

from api.agent.risk_tiers import RiskLevel
from api.common.js_error import error_with


@dataclass(slots=True)
class _StagingBatch:
  """Shared by every task of the batch, so the caller sees a refusal recorded in one of them."""

  batch_id: str
  refused_high_risk: str | None = None


_current: ContextVar[_StagingBatch | None] = ContextVar("staging_batch", default=None)


async def run_with_staging_batch[T](batch_id: str, fn: Callable[[], Awaitable[T]]) -> T:
  """runWithStagingBatch: run `fn` with `batch_id` visible to every staging call it makes."""
  token = _current.set(_StagingBatch(batch_id))
  try:
    return await fn()
  finally:
    _current.reset(token)


def current_staging_batch_id() -> str | None:
  """currentStagingBatchId: the batch id of the enclosing stage-across-companies call, or None."""
  batch = _current.get()
  return batch.batch_id if batch else None


def high_risk_in_batch_error(operation_type: str) -> Exception:
  """highRiskInBatchError: the refusal a batch answers with; the caller stages it per company instead."""
  return error_with(
    f"{operation_type} is a high-risk operation and is never staged in batch: stage it per company and approve each one with confirmed=true.",
    code="VALIDATION_ERROR",
  )


def assert_stageable_in_batch(operation_type: str, risk_level: RiskLevel) -> None:
  """assertStageableInBatch: refuse a high-risk operation inside a batch. Called by the staging helper with the tier the
  pending_operations row would carry, so the tier table (api.agent.risk_tiers) is the only list: a tool cannot slip into a batch by being
  missing from a hand-kept one, and a tier escalated by params (auto_send) counts too. Batch approval skips high risk anyway; this keeps
  such rows from being staged under a batch at all. Records the refusal so the caller can stop the batch and answer once."""
  batch = _current.get()
  if batch is None or risk_level != "high":
    return
  if batch.refused_high_risk is None:
    batch.refused_high_risk = operation_type
  raise high_risk_in_batch_error(operation_type)


def batch_high_risk_refusal() -> str | None:
  """batchHighRiskRefusal: the operation type a high-risk refusal in the enclosing batch named, or None."""
  batch = _current.get()
  return batch.refused_high_risk if batch else None
