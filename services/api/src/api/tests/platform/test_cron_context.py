"""api.common.cron_context (port of src/lib/api/with-cron-context.ts, which had no test file of its own): per-item
isolation, the summary, and the request ids."""

import re

import pytest
from api.common.cron_context import CronContext, CronForEachResult, CronItemContext, with_cron_context


class TestWithCronContext:
  @pytest.mark.asyncio
  async def test_for_each_isolates_a_failing_item_and_counts_it(self) -> None:
    seen: list[tuple[int, str, str]] = []

    @with_cron_context("cron.test")
    async def run(ctx: CronContext) -> CronForEachResult:
      async def iteratee(item: int, item_ctx: CronItemContext) -> None:
        seen.append((item, item_ctx.parent_request_id, item_ctx.request_id))
        if item == 2:
          raise ValueError("boom")

      return await ctx.for_each("item", [1, 2, 3], iteratee)

    result = await run()
    assert result == CronForEachResult(total=3, succeeded=2, failed=1, failures=[{"index": 1, "error": "boom"}])
    # Every item ran, under the same parent id and its own child id.
    assert [s[0] for s in seen] == [1, 2, 3]
    assert len({s[1] for s in seen}) == 1
    assert re.fullmatch(r"cron_[0-9a-f-]{36}", seen[0][1])
    assert all(re.fullmatch(r"cron_item_[0-9a-f-]{36}", s[2]) for s in seen)
    assert len({s[2] for s in seen}) == 3

  @pytest.mark.asyncio
  async def test_a_failing_run_raises_so_the_worker_records_it(self) -> None:
    @with_cron_context("cron.test")
    async def run(ctx: CronContext) -> None:
      raise RuntimeError("down")

    with pytest.raises(RuntimeError, match="down"):
      await run()

  @pytest.mark.asyncio
  async def test_an_empty_run_reports_zero_items(self) -> None:
    @with_cron_context("cron.test")
    async def run(ctx: CronContext) -> CronForEachResult:
      async def iteratee(item: object, item_ctx: CronItemContext) -> None:
        raise AssertionError("never called")

      return await ctx.for_each("item", [], iteratee)

    assert await run() == CronForEachResult(total=0)
