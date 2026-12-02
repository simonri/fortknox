"""Port of src/lib/api/__tests__/door-trace.test.ts: the request trace at the with_route_context and with_cron_context
doors (lib/observability/trace-context.ts). The handler runs in the trace of a valid traceparent header, or a new one,
and the response names it in X-Trace-Id, refusals included. The request id is unchanged.

The doors take the trace with lib/api/with-route-context.ts and with-cron-context.ts at the pin, and trace-context.ts
(platform.api.10) with them: every case is behind_pin until platform.delta.03 closes. Fortknox crons are Dramatiq
actors (PLAN 4.5): a run has no request, so no traceparent header, no X-Trace-Id and no CRON_SECRET refusal to name
it on. The cron case keeps what an actor has, a new trace per run; the header-and-secret case has no counterpart.
"""

import re
from typing import Any

import pytest
from api.common.route_context import RouteContext, with_route_context
from api.tests.platform.test_with_route_context import Collaborators, collab, make_client  # noqa: F401 (fixtures)
from api.tests.port_manifest import behind_pin
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = f"00-{TRACE_ID}-00f067aa0ba902b7-01"
HEX32 = re.compile(r"^[0-9a-f]{32}$")

pytestmark = [pytest.mark.asyncio, behind_pin("files", "src/lib/api/with-route-context.ts", "the request trace at the route and cron doors")]


def get_trace_id() -> str | None:
  from api.common.observability.trace_context import get_trace_id as current  # type: ignore[import-not-found]

  return current()


class TestWithRouteContextTrace:
  async def test_runs_the_handler_in_the_trace_of_a_valid_traceparent_header_and_names_it_in_x_trace_id(self, make_client: Any) -> None:  # noqa: F811 (fixture)
    seen: list[str | None] = []

    async def handler(request: Request, ctx: RouteContext) -> Response:
      seen.append(get_trace_id())
      return JSONResponse({"ok": True})

    client = make_client("/api/test", with_route_context("test.trace")(handler))
    res = await client.get("/api/test", headers={"traceparent": TRACEPARENT})
    assert seen == [TRACE_ID]
    assert res.headers["x-trace-id"] == TRACE_ID
    assert res.headers["x-request-id"].startswith("req_")
    assert get_trace_id() is None

  async def test_mints_a_trace_when_the_header_is_missing_or_invalid(self, make_client: Any) -> None:  # noqa: F811 (fixture)
    seen: list[str | None] = []

    async def handler(request: Request, ctx: RouteContext) -> Response:
      seen.append(get_trace_id())
      return JSONResponse({"ok": True})

    client = make_client("/api/test", with_route_context("test.trace")(handler))
    missing = await client.get("/api/test")
    invalid = await client.get("/api/test", headers={"traceparent": f"00-{'0' * 32}-00f067aa0ba902b7-01"})
    assert all(s is not None and HEX32.match(s) for s in seen)
    assert seen[0] != seen[1]
    assert missing.headers["x-trace-id"] == seen[0]
    assert invalid.headers["x-trace-id"] == seen[1]

  async def test_names_the_trace_on_a_refusal_before_the_handler(self, collab: Collaborators, make_client: Any) -> None:  # noqa: F811 (fixtures)
    collab.user = None
    calls: list[RouteContext] = []

    async def handler(request: Request, ctx: RouteContext) -> Response:
      calls.append(ctx)
      return JSONResponse({"ok": True})

    client = make_client("/api/test", with_route_context("test.trace")(handler))
    res = await client.get("/api/test", headers={"traceparent": TRACEPARENT})
    assert res.status_code == 401
    assert calls == []
    assert res.headers["x-trace-id"] == TRACE_ID


class TestWithCronContextTrace:
  async def test_runs_the_job_in_a_new_trace(self) -> None:
    from api.common.cron_context import CronContext, with_cron_context

    seen: list[str | None] = []

    @with_cron_context("cron.test")
    async def job(ctx: CronContext) -> None:
      seen.append(get_trace_id())

    await job()
    await job()
    assert all(s is not None and HEX32.match(s) for s in seen)
    assert seen[0] != seen[1]
    assert get_trace_id() is None
