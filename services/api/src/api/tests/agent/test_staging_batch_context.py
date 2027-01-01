"""Port of src/lib/pending-operations/__tests__/batch-context.test.ts."""

import asyncio

import pytest
from api.agent.pending.batch_context import assert_stageable_in_batch, batch_high_risk_refusal, current_staging_batch_id, run_with_staging_batch
from api.agent.risk_tiers import RiskLevel, get_risk_level

pytestmark = pytest.mark.asyncio


async def refused(operation_type: str, risk_level: RiskLevel) -> Exception:
  with pytest.raises(Exception, match=rf"^{operation_type} .*never staged in batch") as caught:
    assert_stageable_in_batch(operation_type, risk_level)
  assert caught.value.code == "VALIDATION_ERROR"  # type: ignore[attr-defined]
  return caught.value


class TestAssertStageableInBatch:
  async def test_lets_every_tier_through_outside_a_batch(self) -> None:
    assert_stageable_in_batch("create_voucher", "high")
    assert batch_high_risk_refusal() is None
    assert current_staging_batch_id() is None

  async def test_lets_low_and_medium_through_inside_a_batch(self) -> None:
    async def batch() -> None:
      assert_stageable_in_batch("ignore_transaction", "low")
      assert_stageable_in_batch("match_transaction_invoice", "medium")
      assert batch_high_risk_refusal() is None
      assert current_staging_batch_id() == "batch-1"

    await run_with_staging_batch("batch-1", batch)
    assert current_staging_batch_id() is None

  async def test_refuses_high_inside_a_batch_and_records_the_first_refusal_for_the_batch_only(self) -> None:
    async def batch() -> None:
      await refused("book_invoice", "high")
      await refused("send_invoice_peppol", "high")
      assert batch_high_risk_refusal() == "book_invoice"

    async def later() -> None:
      assert batch_high_risk_refusal() is None

    await run_with_staging_batch("batch-2", batch)
    await run_with_staging_batch("batch-3", later)

  @pytest.mark.parametrize("operation_type", ["dispose_asset", "match_batch_allocate", "settle_rot_rut_payout"])
  async def test_is_high_risk_and_refused_in_a_batch(self, operation_type: str) -> None:
    assert get_risk_level(operation_type) == "high"

    async def batch() -> None:
      await refused(operation_type, get_risk_level(operation_type))

    await run_with_staging_batch("batch-4", batch)

  async def test_concurrent_batches_do_not_see_each_other(self) -> None:
    """Not in Accounted's test: AsyncLocalStorage's promise, which its file states."""
    both_open = asyncio.Barrier(2)

    async def batch(operation_type: str) -> tuple[str | None, str | None]:
      await both_open.wait()
      # A refusal inside a task of the batch reaches the batch.
      await asyncio.create_task(refused(operation_type, "high"))
      await both_open.wait()
      return current_staging_batch_id(), batch_high_risk_refusal()

    seen = await asyncio.gather(
      run_with_staging_batch("a", lambda: batch("book_invoice")),
      run_with_staging_batch("b", lambda: batch("dispose_asset")),
    )
    assert seen == [("a", "book_invoice"), ("b", "dispose_asset")]
