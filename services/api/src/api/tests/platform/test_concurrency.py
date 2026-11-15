"""Port of src/lib/__tests__/concurrency.test.ts (manifest chunk auth.api.01; ported early with lib/concurrency.ts)."""

import asyncio

import pytest
from api.common.concurrency import map_with_concurrency


class TestMapWithConcurrency:
  @pytest.mark.asyncio
  async def test_preserves_input_order_in_the_result(self) -> None:
    async def fn(ms: int, _i: int) -> int:
      await asyncio.sleep(ms / 1000)
      return ms * 2

    assert await map_with_concurrency([50, 10, 30, 0, 20], 3, fn) == [100, 20, 60, 0, 40]

  @pytest.mark.asyncio
  async def test_never_runs_more_than_limit_workers_at_once(self) -> None:
    in_flight = 0
    peak = 0

    async def fn(_item: int, _i: int) -> None:
      nonlocal in_flight, peak
      in_flight += 1
      peak = max(peak, in_flight)
      await asyncio.sleep(0.005)
      in_flight -= 1

    await map_with_concurrency(list(range(20)), 4, fn)
    assert peak <= 4
    assert peak > 1

  @pytest.mark.asyncio
  async def test_processes_every_item_exactly_once(self) -> None:
    seen: list[int] = []

    async def fn(i: int, _index: int) -> None:
      seen.append(i)

    await map_with_concurrency(list(range(13)), 5, fn)
    assert sorted(seen) == list(range(13))

  @pytest.mark.asyncio
  async def test_handles_an_empty_input(self) -> None:
    async def fn(_item: object, _i: int) -> int:
      return 1

    assert await map_with_concurrency([], 4, fn) == []

  @pytest.mark.asyncio
  async def test_caps_the_pool_at_the_item_count(self) -> None:
    # 2 items with limit 10 must not spin up idle workers that read past the end; the result stays correct.
    async def fn(n: int, _i: int) -> int:
      return n + 1

    assert await map_with_concurrency([1, 2], 10, fn) == [2, 3]

  @pytest.mark.asyncio
  async def test_passes_the_item_index_to_the_worker(self) -> None:
    async def fn(_item: str, i: int) -> int:
      return i

    assert await map_with_concurrency(["a", "b", "c"], 2, fn) == [0, 1, 2]

  @pytest.mark.asyncio
  async def test_rejects_the_whole_map_when_a_worker_rejects_promise_all_semantics(self) -> None:
    async def fn(n: int, _i: int) -> int:
      if n == 2:
        raise RuntimeError("boom")
      return n

    with pytest.raises(RuntimeError, match="boom"):
      await map_with_concurrency([1, 2, 3], 2, fn)

  @pytest.mark.asyncio
  async def test_rejects_a_non_positive_limit_instead_of_hanging(self) -> None:
    async def fn(n: int, _i: int) -> int:
      return n

    with pytest.raises(ValueError, match="limit must be >= 1"):
      await map_with_concurrency([1], 0, fn)

  @pytest.mark.asyncio
  async def test_a_failure_leaves_the_other_workers_running_to_completion_like_promise_all(self) -> None:
    """Fortknox addition: Promise.all rejects on the first failure but never stops the sibling workers."""
    finished: list[int] = []

    async def fn(n: int, _i: int) -> int:
      if n == 0:
        raise RuntimeError("boom")
      await asyncio.sleep(0.02)
      finished.append(n)
      return n

    with pytest.raises(RuntimeError, match="boom"):
      await map_with_concurrency([0, 1, 2], 3, fn)
    assert finished == []
    await asyncio.sleep(0.05)
    assert sorted(finished) == [1, 2]
