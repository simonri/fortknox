"""Port of src/lib/observability/__tests__/trace-column.test.ts."""

from typing import Any

import pytest
from api.common.observability.trace_column import trace_id_column, write_with_trace_id
from api.common.observability.trace_context import run_with_trace

pytestmark = pytest.mark.asyncio

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"


class Write:
  def __init__(self, answer: Any) -> None:
    self.answer = answer
    self.calls: list[str | None] = []

  async def __call__(self, trace_id: str | None) -> dict[str, Any]:
    self.calls.append(trace_id)
    return self.answer(trace_id)


class TestTraceIdColumn:
  def test_names_the_column_only_when_there_is_a_trace(self) -> None:
    assert trace_id_column(TRACE_ID) == {"trace_id": TRACE_ID}
    assert trace_id_column(None) == {}
    assert trace_id_column("") == {}


class TestWriteWithTraceId:
  async def test_writes_once_without_the_column_outside_a_request_scope(self) -> None:
    write = Write(lambda _t: {"error": None})
    assert await write_with_trace_id(write) == {"error": None}
    assert write.calls == [None]

  async def test_writes_once_with_the_scopes_trace_when_the_column_is_there(self) -> None:
    write = Write(lambda _t: {"error": None})
    await run_with_trace(TRACE_ID, lambda: write_with_trace_id(write))
    assert write.calls == [TRACE_ID]

  async def test_writes_again_without_the_trace_while_the_column_is_missing(self) -> None:
    for code in ("PGRST204", "42703"):
      write = Write(lambda t, code=code: {"error": {"code": code} if t else None})
      assert await run_with_trace(TRACE_ID, lambda write=write: write_with_trace_id(write)) == {"error": None}
      assert write.calls == [TRACE_ID, None]

  async def test_returns_any_other_failure_as_it_is_without_a_second_write(self) -> None:
    write = Write(lambda _t: {"error": {"code": "23505"}})
    assert await run_with_trace(TRACE_ID, lambda: write_with_trace_id(write)) == {"error": {"code": "23505"}}
    assert len(write.calls) == 1
