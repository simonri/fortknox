"""Accounted's src/lib/supabase/__tests__/proxy-timing.test.ts and fetch-all.test.ts (same scenarios, same expected
values)."""

from typing import Any

import pytest
from api.auth.fetch_all import PAGE_SIZE, fetch_all_rows
from api.auth.proxy_timing import ProxyTimings, classify_proxy_request, create_proxy_timings, format_proxy_server_timing, proxy_route_template, timed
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
