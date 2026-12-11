"""Port of src/lib/observability/__tests__/trace-context.test.ts (ported early by platform.delta.03 with its subject)."""

import asyncio
import re

import pytest
from api.common.observability.trace_context import (
  TRACE_ID_HEADER,
  get_trace_id,
  new_trace_id,
  parse_traceparent,
  run_request_in_trace,
  run_with_trace,
  stamp_trace_id_header,
  trace_id_from_request,
)
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
PARENT_ID = "00f067aa0ba902b7"
VALID = f"00-{TRACE_ID}-{PARENT_ID}-01"
HEX32 = re.compile(r"^[0-9a-f]{32}$")


def request(headers: dict[str, str] | None = None) -> Request:
  raw = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
  return Request({"type": "http", "method": "GET", "path": "/api/x", "headers": raw, "query_string": b""})


class TestParseTraceparent:
  def test_returns_the_trace_id_of_a_valid_version_00_header(self) -> None:
    assert parse_traceparent(VALID) == TRACE_ID
    assert parse_traceparent(f"00-{TRACE_ID}-{PARENT_ID}-00") == TRACE_ID

  def test_returns_null_for_a_missing_value(self) -> None:
    assert parse_traceparent(None) is None
    assert parse_traceparent("") is None

  def test_refuses_an_all_zero_trace_id_or_parent_id(self) -> None:
    assert parse_traceparent(f"00-{'0' * 32}-{PARENT_ID}-01") is None
    assert parse_traceparent(f"00-{TRACE_ID}-{'0' * 16}-01") is None

  def test_refuses_any_version_but_00(self) -> None:
    assert parse_traceparent(f"01-{TRACE_ID}-{PARENT_ID}-01") is None
    assert parse_traceparent(f"ff-{TRACE_ID}-{PARENT_ID}-01") is None
    # A future version may append fields; version 00 has exactly four.
    assert parse_traceparent(f"{VALID}-extra") is None

  def test_refuses_wrong_field_lengths(self) -> None:
    assert parse_traceparent(f"00-{TRACE_ID[1:]}-{PARENT_ID}-01") is None
    assert parse_traceparent(f"00-{TRACE_ID}0-{PARENT_ID}-01") is None
    assert parse_traceparent(f"00-{TRACE_ID}-{PARENT_ID[1:]}-01") is None
    assert parse_traceparent(f"00-{TRACE_ID}-{PARENT_ID}-1") is None
    assert parse_traceparent(f"0-{TRACE_ID}-{PARENT_ID}-01") is None

  def test_refuses_uppercase_and_non_hex_characters(self) -> None:
    assert parse_traceparent(VALID.upper()) is None
    assert parse_traceparent(f"00-{TRACE_ID.upper()}-{PARENT_ID}-01") is None
    assert parse_traceparent(f"00-{TRACE_ID[:31]}g-{PARENT_ID}-01") is None
    assert parse_traceparent(f" {VALID}") is None
    # `$` without the m flag ends at the string's end only (Python's `$` also matched before a final newline).
    assert parse_traceparent(f"{VALID}\n") is None


class TestNewTraceId:
  def test_mints_32_lowercase_hex_characters_not_all_zeros_different_each_time(self) -> None:
    a = new_trace_id()
    b = new_trace_id()
    assert HEX32.match(a)
    assert not re.fullmatch(r"0+", a)
    assert a != b
    # A minted id is itself a valid trace-id.
    assert parse_traceparent(f"00-{a}-{PARENT_ID}-01") == a


class TestTraceIdFromRequest:
  def test_takes_the_trace_of_a_valid_traceparent_header(self) -> None:
    assert trace_id_from_request(request({"traceparent": VALID})) == TRACE_ID

  def test_mints_one_when_the_header_is_missing_or_invalid(self) -> None:
    missing = trace_id_from_request(request())
    invalid = trace_id_from_request(request({"traceparent": VALID.upper()}))
    assert HEX32.match(missing)
    assert HEX32.match(invalid)
    assert invalid != TRACE_ID


@pytest.mark.asyncio
class TestTraceScope:
  async def test_returns_undefined_outside_a_run_with_trace_scope(self) -> None:
    assert get_trace_id() is None

  async def test_exposes_the_trace_inside_the_scope_across_awaits_and_not_after_it(self) -> None:
    seen: list[str | None] = []

    async def body() -> None:
      seen.append(get_trace_id())
      await asyncio.sleep(0)
      seen.append(get_trace_id())

    await run_with_trace(TRACE_ID, body)
    assert seen == [TRACE_ID, TRACE_ID]
    assert get_trace_id() is None

  async def test_keeps_concurrent_scopes_isolated(self) -> None:
    other = new_trace_id()

    async def slow() -> str | None:
      await asyncio.sleep(0.005)
      return get_trace_id()

    async def fast() -> str | None:
      return get_trace_id()

    results = await asyncio.gather(run_with_trace(TRACE_ID, slow), run_with_trace(other, fast))
    assert results == [TRACE_ID, other]

  async def test_lets_a_nested_scope_override_the_outer_one_and_restores_it_afterwards(self) -> None:
    inner = new_trace_id()

    async def nested() -> str | None:
      await asyncio.sleep(0)
      return get_trace_id()

    async def outer() -> dict[str, str | None]:
      value = await run_with_trace(inner, nested)
      return {"nested": value, "after": get_trace_id()}

    assert await run_with_trace(TRACE_ID, outer) == {"nested": inner, "after": TRACE_ID}

  async def test_propagates_into_nested_calls_without_parameter_threading(self) -> None:
    async def deep_read() -> str | None:
      return get_trace_id()

    async def middle() -> str | None:
      return await deep_read()

    assert await run_with_trace(TRACE_ID, middle) == TRACE_ID


@pytest.mark.asyncio
class TestXTraceId:
  async def test_run_request_in_trace_runs_the_handling_in_the_scope_and_names_the_trace_on_the_response(self) -> None:
    inside: list[str | None] = []

    async def handle() -> Response:
      inside.append(get_trace_id())
      return PlainTextResponse("ok")

    response = await run_request_in_trace(TRACE_ID, handle)
    assert inside == [TRACE_ID]
    assert response.headers.get(TRACE_ID_HEADER) == TRACE_ID

  async def test_keeps_the_trace_a_nested_door_already_named(self) -> None:
    inner = new_trace_id()

    async def nested() -> Response:
      return PlainTextResponse("ok")

    async def outer() -> Response:
      return await run_request_in_trace(inner, nested)

    response = await run_request_in_trace(TRACE_ID, outer)
    assert response.headers.get(TRACE_ID_HEADER) == inner

  async def test_leaves_a_response_with_immutable_headers_as_it_is(self) -> None:
    class Immutable(RedirectResponse):
      @property  # type: ignore[override]
      def headers(self) -> MutableHeaders:
        raw = self.raw_headers

        class Refusing(MutableHeaders):
          def __setitem__(self, name: str, value: str) -> None:
            raise TypeError("immutable")

        return Refusing(raw=raw)

    redirect = RedirectResponse("https://app.example/elsewhere", status_code=302)
    redirect.__class__ = Immutable  # headers refuse changes from here on, as a fetched Response's do
    assert stamp_trace_id_header(redirect, TRACE_ID) is redirect
