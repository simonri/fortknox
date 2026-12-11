"""Accounted's src/lib/supabase/__tests__/proxy-timing.test.ts and fetch-all.test.ts (same scenarios, same expected
values)."""

import asyncio
from typing import Any

import pytest
from api.auth.fetch_all import PAGE_SIZE, PAGES_IN_FLIGHT, fetch_all_rows
from api.auth.proxy_timing import (
  ProxyTimings,
  classify_proxy_request,
  create_proxy_timings,
  format_proxy_server_timing,
  proxy_route_template,
  should_log_proxy_completion,
  timed,
)
from api.common.db_error import DatabaseError

pytestmark = pytest.mark.asyncio


# ── proxy-timing.test.ts ─────────────────────────────────────────────────────────────────────────────────────


class TestClassifyProxyRequest:
  async def test_treats_api_paths_as_api_regardless_of_headers(self) -> None:
    assert classify_proxy_request("/api/settings", {"next-router-prefetch": "1", "rsc": "1"}) == "api"

  async def test_recognises_app_router_prefetch_and_rsc_requests_by_header(self) -> None:
    assert classify_proxy_request("/invoices", {"Next-Router-Prefetch": "1", "RSC": "1"}) == "prefetch"
    assert classify_proxy_request("/invoices", {"RSC": "1"}) == "rsc"

  async def test_falls_back_to_page_for_a_plain_document_request(self) -> None:
    assert classify_proxy_request("/invoices", {}) == "page"


class TestShouldLogProxyCompletion:
  """The cookie names Accounted read become whether the request brought a web session (the Auth0 bearer of the web
  app); the PKCE-verifier cookie of the third case has no counterpart."""

  async def test_always_logs_pages_rsc_and_prefetches_signed_in_or_not(self) -> None:
    assert should_log_proxy_completion("page", False) is True
    assert should_log_proxy_completion("rsc", False) is True
    assert should_log_proxy_completion("prefetch", False) is True

  async def test_logs_an_api_call_that_brings_the_session(self) -> None:
    assert should_log_proxy_completion("api", True) is True

  async def test_skips_a_sessionless_api_call(self) -> None:
    assert should_log_proxy_completion("api", False) is False


class TestProxyRouteTemplate:
  async def test_replaces_uuid_and_numeric_segments_with_placeholders(self) -> None:
    assert proxy_route_template("/invoices/6f1c2a3e-1234-4bcd-9abc-0123456789ab/edit") == "/invoices/:id/edit"
    assert proxy_route_template("/salary/runs/42") == "/salary/runs/:n"

  async def test_collapses_token_carrying_prefixes_so_secrets_never_reach_the_log(self) -> None:
    assert proxy_route_template("/invite/9f8e7d6c5b4a3928171605f4e3d2c1b0") == "/invite/*"
    assert proxy_route_template("/payslip/abc") == "/payslip/*"
    assert proxy_route_template("/auth/callback") == "/auth/*"
    assert proxy_route_template("/auth") == "/auth/*"

  async def test_masks_long_opaque_segments_outside_the_known_prefixes(self) -> None:
    assert proxy_route_template("/e/sector/aVeryLongOpaqueSlugThatLooksLikeAToken") == "/e/sector/:token"

  async def test_keeps_ordinary_routes_and_the_root_untouched(self) -> None:
    assert proxy_route_template("/settings/company") == "/settings/company"
    assert proxy_route_template("/") == "/"


class TestFormatProxyServerTiming:
  async def test_emits_one_mw_metric_per_phase_plus_the_total(self) -> None:
    timing = ProxyTimings(authMs=12, sessionMs=3, companyMs=40, mfaMs=0)
    assert format_proxy_server_timing(timing, 61) == "mw-auth;dur=12, mw-session;dur=3, mw-company;dur=40, mw-mfa;dur=0, mw-total;dur=61"


class TestTimed:
  async def test_returns_the_wrapped_value_and_accumulates_elapsed_time_on_the_key(self) -> None:
    timing = create_proxy_timings()

    async def ok() -> str:
      return "ok"

    async def nothing() -> None:
      return None

    assert await timed(timing, "sessionMs", ok) == "ok"
    await timed(timing, "sessionMs", nothing)
    assert timing.sessionMs >= 0
    assert timing.authMs == 0

  async def test_still_records_time_when_the_wrapped_call_throws(self) -> None:
    timing = create_proxy_timings()

    async def boom() -> None:
      raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
      await timed(timing, "authMs", boom)
    assert timing.authMs >= 0


# ── fetch-all.test.ts ────────────────────────────────────────────────────────────────────────────────────────

type Row = dict[str, Any]


def paged_query(pages: dict[int, list[Row]]) -> Any:
  """A query_fn serving predefined pages keyed by the `from` offset, as fetch_all_rows drives `.range(from, to)`."""

  async def query(from_: int, _to: int) -> dict[str, Any]:
    return {"data": pages.get(from_, []), "error": None}

  return query


def failing(error: Any) -> Any:
  async def query(_from: int, _to: int) -> dict[str, Any]:
    return {"data": None, "error": error}

  return query


def make_rows(start: int, count: int) -> list[Row]:
  return [{"id": str(start + i), "value": 1} for i in range(count)]


class TestFetchAllRows:
  async def test_returns_a_single_page_as_is_and_stops(self) -> None:
    out = await fetch_all_rows(paged_query({0: make_rows(0, 3)}))
    assert len(out) == 3
    assert [r["id"] for r in out] == ["0", "1", "2"]

  async def test_paginates_across_multiple_pages_and_concatenates_in_order(self) -> None:
    out = await fetch_all_rows(paged_query({0: make_rows(0, PAGE_SIZE), PAGE_SIZE: make_rows(PAGE_SIZE, 5)}))
    assert len(out) == PAGE_SIZE + 5
    assert out[0]["id"] == "0"
    assert out[-1]["id"] == str(PAGE_SIZE + 4)

  async def test_throws_when_the_query_returns_an_error(self) -> None:
    with pytest.raises(DatabaseError, match="boom"):
      await fetch_all_rows(failing({"message": "boom"}))

  async def test_propagates_the_driver_sqlstate_so_a_timeout_stays_dispatchable(self) -> None:
    with pytest.raises(DatabaseError) as raised:
      await fetch_all_rows(failing({"message": "canceling statement due to statement timeout", "code": "57014"}))
    assert raised.value.code == "57014"
    # The message stays verbatim: query_journal's sanitizeDbError matches on the existing text.
    assert str(raised.value) == "canceling statement due to statement timeout"

  async def test_does_not_render_undefined_when_the_driver_sends_no_message(self) -> None:
    with pytest.raises(DatabaseError) as raised:
      await fetch_all_rows(failing({"code": "08006"}))
    assert "undefined" not in str(raised.value)

  async def test_returns_an_empty_list_when_the_first_page_is_empty(self) -> None:
    assert await fetch_all_rows(paged_query({0: []})) == []

  async def test_dedupe_by_drops_a_row_duplicated_across_page_boundaries_keeping_the_first(self) -> None:
    page2 = [{"id": "999", "value": 1}, {"id": "1000", "value": 1}]
    out = await fetch_all_rows(paged_query({0: make_rows(0, PAGE_SIZE), PAGE_SIZE: page2}), dedupe_by=lambda r: r["id"])
    assert len(out) == PAGE_SIZE + 1
    ids = [r["id"] for r in out]
    assert ids.count("999") == 1
    assert len(set(ids)) == len(out)

  async def test_without_dedupe_by_cross_page_duplicates_pass_through(self) -> None:
    out = await fetch_all_rows(paged_query({0: make_rows(0, PAGE_SIZE), PAGE_SIZE: [{"id": "999", "value": 1}]}))
    assert len(out) == PAGE_SIZE + 1
    assert [r["id"] for r in out].count("999") == 2

  async def test_dedupe_by_is_a_no_op_for_a_single_page(self) -> None:
    rows = [{"id": "a"}, {"id": "b"}, {"id": "a"}]
    out = await fetch_all_rows(paged_query({0: rows}), dedupe_by=lambda r: r["id"])
    assert len(out) == 3

  async def test_max_rows_stops_paging_once_the_cap_is_reached_and_returns_exactly_the_cap(self) -> None:
    pages = {0: make_rows(0, PAGE_SIZE), PAGE_SIZE: make_rows(PAGE_SIZE, PAGE_SIZE), 2 * PAGE_SIZE: make_rows(2 * PAGE_SIZE, PAGE_SIZE)}
    offsets: list[int] = []

    async def query(from_: int, to: int) -> dict[str, Any]:
      offsets.append(from_)
      return await paged_query(pages)(from_, to)

    out = await fetch_all_rows(query, max_rows=1500)
    assert len(out) == 1500
    assert out[1499]["id"] == "1499"
    assert offsets == [0, PAGE_SIZE]

  async def test_max_rows_above_what_exists_returns_everything(self) -> None:
    out = await fetch_all_rows(paged_query({0: make_rows(0, PAGE_SIZE), PAGE_SIZE: make_rows(PAGE_SIZE, 1)}), max_rows=5000)
    assert len(out) == PAGE_SIZE + 1


def gated_query(pages: dict[int, list[Row]]) -> tuple[Any, list[int], Any]:
  """A deferred page: answers only when the test releases it, to see what is in flight."""
  asked: list[int] = []
  gates: dict[int, asyncio.Event] = {}

  async def query(from_: int, _to: int) -> dict[str, Any]:
    asked.append(from_)
    gate = gates.setdefault(from_, asyncio.Event())
    await gate.wait()
    return {"data": pages.get(from_, []), "error": None}

  async def release(from_: int) -> None:
    for _ in range(3):
      await asyncio.sleep(0)
    gates.setdefault(from_, asyncio.Event()).set()
    for _ in range(5):
      await asyncio.sleep(0)

  return query, asked, release


class TestFetchAllRowsOnALargeRead:
  """Accounted reads the later pages side by side (PAGES_IN_FLIGHT); Fortknox's callers on one AsyncSession read them
  one at a time (the default), with the same pages and the same rows."""

  async def test_reads_the_first_two_pages_one_by_one_then_three_at_a_time_and_keeps_the_rows_in_order(self) -> None:
    pages = {i * PAGE_SIZE: make_rows(i * PAGE_SIZE, PAGE_SIZE) for i in range(5)}
    pages[5 * PAGE_SIZE] = make_rows(5 * PAGE_SIZE, 500)
    query, asked, release = gated_query(pages)

    result = asyncio.ensure_future(fetch_all_rows(query, pages_in_flight=PAGES_IN_FLIGHT))
    await asyncio.sleep(0)
    assert asked == [0]
    await release(0)
    # The second page only once the first came back full: nothing speculative while the read may still be small.
    assert asked == [0, PAGE_SIZE]
    await release(PAGE_SIZE)
    assert asked == [0, PAGE_SIZE, 2 * PAGE_SIZE, 3 * PAGE_SIZE, 4 * PAGE_SIZE]
    # Out of order on purpose: the rows still come back in page order.
    await release(4 * PAGE_SIZE)
    await release(2 * PAGE_SIZE)
    await release(3 * PAGE_SIZE)
    assert asked[5:] == [5 * PAGE_SIZE, 6 * PAGE_SIZE, 7 * PAGE_SIZE]
    await release(7 * PAGE_SIZE)
    await release(6 * PAGE_SIZE)
    await release(5 * PAGE_SIZE)

    out = await result
    assert len(out) == 5 * PAGE_SIZE + 500
    assert [int(r["id"]) for r in out] == list(range(5500))

  async def test_reads_the_same_pages_one_at_a_time_by_default(self) -> None:
    pages = {i * PAGE_SIZE: make_rows(i * PAGE_SIZE, PAGE_SIZE) for i in range(5)}
    pages[5 * PAGE_SIZE] = make_rows(5 * PAGE_SIZE, 500)
    offsets: list[int] = []
    in_flight = 0

    async def query(from_: int, to: int) -> dict[str, Any]:
      nonlocal in_flight
      in_flight += 1
      assert in_flight == 1
      offsets.append(from_)
      await asyncio.sleep(0)
      in_flight -= 1
      return await paged_query(pages)(from_, to)

    out = await fetch_all_rows(query)
    assert [int(r["id"]) for r in out] == list(range(5500))
    assert offsets == [i * PAGE_SIZE for i in range(6)]

  async def test_never_reads_past_max_rows_and_returns_exactly_the_cap(self) -> None:
    pages = {i * PAGE_SIZE: make_rows(i * PAGE_SIZE, PAGE_SIZE) for i in range(8)}
    offsets: list[int] = []

    async def query(from_: int, to: int) -> dict[str, Any]:
      offsets.append(from_)
      return await paged_query(pages)(from_, to)

    out = await fetch_all_rows(query, max_rows=3500, pages_in_flight=PAGES_IN_FLIGHT)
    assert len(out) == 3500
    assert offsets == [0, PAGE_SIZE, 2 * PAGE_SIZE, 3 * PAGE_SIZE]

  async def test_throws_the_error_of_a_page_read_side_by_side(self) -> None:
    pages = {0: make_rows(0, PAGE_SIZE), PAGE_SIZE: make_rows(PAGE_SIZE, PAGE_SIZE)}

    async def query(from_: int, _to: int) -> dict[str, Any]:
      if from_ == 3 * PAGE_SIZE:
        return {"data": None, "error": {"message": "canceling statement due to statement timeout", "code": "57014"}}
      return {"data": pages.get(from_) or make_rows(from_, PAGE_SIZE), "error": None}

    with pytest.raises(DatabaseError, match="statement timeout"):
      await fetch_all_rows(query, pages_in_flight=PAGES_IN_FLIGHT)


class TestFetchAllRowsOnFirstPage:
  async def test_hands_over_the_first_page_before_the_rest_is_fetched_and_still_returns_every_row(self) -> None:
    seen: list[dict[str, int]] = []
    requests = 0
    pages = {0: make_rows(0, PAGE_SIZE), PAGE_SIZE: make_rows(PAGE_SIZE, 5)}

    async def query(from_: int, _to: int) -> dict[str, Any]:
      nonlocal requests
      requests += 1
      return {"data": pages.get(from_, []), "error": None}

    out = await fetch_all_rows(query, on_first_page=lambda rows: seen.append({"rows": len(rows), "requestedSoFar": requests}))
    assert seen == [{"rows": PAGE_SIZE, "requestedSoFar": 1}]
    assert len(out) == PAGE_SIZE + 5
    assert out[PAGE_SIZE]["id"] == str(PAGE_SIZE)

  async def test_is_not_called_when_everything_fits_in_one_page(self) -> None:
    calls: list[int] = []
    out = await fetch_all_rows(paged_query({0: make_rows(0, 3)}), on_first_page=lambda rows: calls.append(len(rows)))
    assert calls == []
    assert len(out) == 3

  async def test_is_not_called_when_max_rows_is_met_by_the_first_page(self) -> None:
    calls: list[int] = []
    out = await fetch_all_rows(
      paged_query({0: make_rows(0, PAGE_SIZE), PAGE_SIZE: make_rows(PAGE_SIZE, PAGE_SIZE)}),
      max_rows=PAGE_SIZE,
      on_first_page=lambda rows: calls.append(len(rows)),
    )
    assert calls == []
    assert len(out) == PAGE_SIZE
