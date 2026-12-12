"""Ports of the retro-tagging workbench route tests:

- src/app/api/dimensions/tagging/__tests__/apply.test.ts (10: POST /dimensions/tagging/apply)
- src/app/api/dimensions/tagging/__tests__/lines.test.ts (14: GET /dimensions/tagging/lines)

The retag_line_dimensions RPC is ported (api.dimensions.retag_service), so the apply cases run it for real against
posted lines; the TS's queued RPC results ({changed}, a Swedish refusal) are what the retag answers for those rows (a
line already carrying the bag is unchanged, a draft or a period locked after the lock check refuses). The browse
cases insert the vouchers the TS queued; a failing query is the module's statement helper made to fail for that one
statement. Every case that judges a found line's lock (api.dimensions.retag_lock) waits for bookkeeping's
period_lock_verdict (needs_stub); the lock read failing is answered before that and runs now.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.accounts.ops import DbResult
from api.dimensions import endpoints as dimension_endpoints
from api.dimensions import retag_lock, retag_service
from api.models.user import User
from api.tests.ledger.conftest import anonymous, insert_dimension, insert_dimension_value, insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
NEEDS_VERDICT = pytest.mark.needs_stub("api.bookkeeping.period_status.period_lock_verdict")

REASON = "Rättelse av projektkod"
BAG = {"1": "KS01", "6": "P001"}


async def registry(session: AsyncSession, company: UUID) -> None:
  kst = await insert_dimension(session, company, 1, "Kostnadsställe", is_system=True)
  projekt = await insert_dimension(session, company, 6, "Projekt", is_system=True, resets_annually=False)
  await insert_dimension_value(session, company, kst, "KS01")
  await insert_dimension_value(session, company, projekt, "P001")


async def line_bag(session: AsyncSession, line_id: UUID) -> dict[str, str]:
  return (await session.execute(text("SELECT dimensions FROM journal_entry_lines WHERE id = :id"), {"id": line_id})).scalar_one()


def fail_nth_attempt(monkeypatch: pytest.MonkeyPatch, n: int) -> None:
  """The n-th statement the module runs through `attempt` answers a database error (the TS's queued `{ error }`)."""
  real = dimension_endpoints.attempt
  calls = {"count": 0}

  async def attempt(*args: Any, **kwargs: Any) -> DbResult:
    calls["count"] += 1
    if calls["count"] == n:
      return DbResult(rows=[], error=DBAPIError("SELECT", {}, Exception("relation missing")))
    return await real(*args, **kwargs)

  monkeypatch.setattr(dimension_endpoints, "attempt", attempt)


class TestTaggingApply:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", "/dimensions/tagging/apply", json={"line_ids": [str(uuid4())], "dimensions": BAG, "reason": REASON})
    assert res.status_code == 401

  async def test_rejects_viewers_via_require_write(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user, role="viewer")
    period = await insert_period(session, company, user.id)
    _, (line, _) = await insert_entry(session, company, user.id, period, [("5010", 100, 0), ("1930", 0, 100)])
    res = await client.post("/dimensions/tagging/apply", json={"line_ids": [str(line)], "dimensions": BAG, "reason": REASON})
    assert res.status_code == 403
    assert await line_bag(session, line) == {}

  async def test_returns_400_when_line_ids_is_empty(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/dimensions/tagging/apply", json={"line_ids": [], "dimensions": BAG, "reason": REASON})).status_code == 400

  async def test_returns_400_when_the_reason_is_shorter_than_3_chars(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/dimensions/tagging/apply", json={"line_ids": [str(uuid4())], "dimensions": BAG, "reason": "ab"})).status_code == 400

  async def test_returns_400_for_a_malformed_dimensions_bag(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/dimensions/tagging/apply", json={"line_ids": [str(uuid4())], "dimensions": {"0": "KS01"}, "reason": REASON})
    assert res.status_code == 400

  @NEEDS_VERDICT
  async def test_retags_once_per_line_and_aggregates_changed_unchanged(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await registry(session, company)
    period = await insert_period(session, company, user.id)
    # Line A changes; line B already carries the bag (the retag's idempotent no-op).
    _, (line_a, _) = await insert_entry(session, company, user.id, period, [("5010", 100, 0), ("1930", 0, 100)])
    _, (line_b, _) = await insert_entry(session, company, user.id, period, [("5010", 100, 0, BAG), ("1930", 0, 100)])

    res = await client.post("/dimensions/tagging/apply", json={"line_ids": [str(line_a), str(line_b)], "dimensions": BAG, "reason": REASON})
    assert res.status_code == 200
    assert res.json()["data"] == {"outcome": "complete", "retagged": 1, "unchanged": 1, "failed": [], "failed_by_reason": []}
    assert await line_bag(session, line_a) == BAG
    log = (
      (
        await session.execute(
          text("SELECT line_id, old_dimensions, new_dimensions, actor, reason FROM dimension_retag_log WHERE company_id = :c"), {"c": company}
        )
      )
      .mappings()
      .all()
    )
    # One audit row per changed line, attributed to the caller.
    assert [dict(r) for r in log] == [{"line_id": line_a, "old_dimensions": {}, "new_dimensions": BAG, "actor": user.id, "reason": REASON}]

  @NEEDS_VERDICT
  async def test_accepts_an_empty_dimensions_bag_replace_mode_clears_the_tags(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await registry(session, company)
    period = await insert_period(session, company, user.id)
    _, (line, _) = await insert_entry(session, company, user.id, period, [("5010", 100, 0, BAG), ("1930", 0, 100)])
    res = await client.post("/dimensions/tagging/apply", json={"line_ids": [str(line)], "dimensions": {}, "reason": "Tar bort felaktig tagg"})
    assert res.status_code == 200
    assert res.json()["data"]["retagged"] == 1
    assert await line_bag(session, line) == {}

  @NEEDS_VERDICT
  async def test_returns_200_with_per_line_errors_on_partial_failure(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await registry(session, company)
    open_period = await insert_period(session, company, user.id)
    later_locked = await insert_period(session, company, user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))
    _, (line_a, _) = await insert_entry(session, company, user.id, open_period, [("5010", 100, 0), ("1930", 0, 100)])
    _, (line_b, _) = await insert_entry(session, company, user.id, later_locked, [("5010", 100, 0), ("1930", 0, 100)], entry_date=date(2025, 3, 1))
    # Locked after the lock check: the lock read saw the period open, and the retag is still the gate.
    read = retag_service.fetch_retag_lock_facts

    async def lock_after_the_read(*args: Any, **kwargs: Any) -> Any:
      facts = await read(*args, **kwargs)
      await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": later_locked})
      return facts

    monkeypatch.setattr(retag_service, "fetch_retag_lock_facts", lock_after_the_read)

    res = await client.post("/dimensions/tagging/apply", json={"line_ids": [str(line_a), str(line_b)], "dimensions": BAG, "reason": REASON})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["retagged"], data["unchanged"]) == (1, 0)
    assert data["outcome"] == "partial"
    # The retag's Swedish refusal passes through untouched.
    assert data["failed"] == [
      {
        "line_id": str(line_b),
        "error": "Perioden är låst: använd rättelseverifikat (storno) för att ändra dimensioner.",
        "reason": "refused",
        "entry_date": "2025-03-01",
      }
    ]
    assert await line_bag(session, line_b) == {}

  @NEEDS_VERDICT
  async def test_leaves_a_line_in_a_closed_period_untagged_without_a_retag_call_and_counts_it_by_reason(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await registry(session, company)
    open_period = await insert_period(session, company, user.id)
    closed_period = await insert_period(session, company, user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))
    _, (line_a, _) = await insert_entry(session, company, user.id, closed_period, [("5010", 100, 0), ("1930", 0, 100)], entry_date=date(2025, 12, 20))
    _, (line_b, _) = await insert_entry(session, company, user.id, open_period, [("5010", 100, 0), ("1930", 0, 100)])
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, locked_at = now() WHERE id = :id"), {"id": closed_period})
    real = retag_service.retag_line_dimensions
    retagged_ids: list[str] = []

    async def retag(session_: AsyncSession, company_id: UUID, line_id: str, *args: Any, **kwargs: Any) -> Any:
      retagged_ids.append(str(line_id))
      return await real(session_, company_id, line_id, *args, **kwargs)

    monkeypatch.setattr(retag_service, "retag_line_dimensions", retag)

    res = await client.post("/dimensions/tagging/apply", json={"line_ids": [str(line_a), str(line_b)], "dimensions": BAG, "reason": REASON})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["outcome"] == "partial"
    assert data["retagged"] == 1
    closed = "Perioden är stängd: använd rättelseverifikat (storno) för att ändra dimensioner."
    assert data["failed"] == [{"line_id": str(line_a), "error": closed, "reason": "period_closed", "entry_date": "2025-12-20"}]
    assert data["failed_by_reason"] == [{"reason": "period_closed", "lines": 1, "message": closed, "date_from": "2025-12-20", "date_to": "2025-12-20"}]
    # The retag ran for the open line only.
    assert retagged_ids == [str(line_b)]

  @NEEDS_VERDICT
  async def test_keeps_processing_after_a_failure(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await registry(session, company)
    period = await insert_period(session, company, user.id)
    _, (draft_line, _) = await insert_entry(session, company, user.id, period, [("5010", 100, 0), ("1930", 0, 100)], status="draft")
    _, (line_b, _) = await insert_entry(session, company, user.id, period, [("5010", 100, 0), ("1930", 0, 100)])
    res = await client.post("/dimensions/tagging/apply", json={"line_ids": [str(draft_line), str(line_b)], "dimensions": BAG, "reason": REASON})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["retagged"] == 1
    assert data["failed"] == [
      {
        "line_id": str(draft_line),
        "error": "Endast rader på bokförda verifikat kan taggas om (utkast redigeras direkt).",
        "reason": "refused",
        "entry_date": "2026-03-01",
      }
    ]
    assert await line_bag(session, line_b) == BAG

  async def test_refuses_the_whole_retag_when_the_period_locks_cannot_be_read(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Not a TS case: the lock read failing is answered before any line is judged, so nothing is retagged.
    await registry(session, company)
    period = await insert_period(session, company, user.id)
    _, (line, _) = await insert_entry(session, company, user.id, period, [("5010", 100, 0), ("1930", 0, 100)])
    monkeypatch.setattr(retag_lock, "_SETTINGS", text("SELECT no_such_column FROM company_settings WHERE company_id = :c"))
    res = await client.post("/dimensions/tagging/apply", json={"line_ids": [str(line)], "dimensions": BAG, "reason": REASON})
    assert res.status_code == 500
    assert await line_bag(session, line) == {}


async def voucher(
  session: AsyncSession,
  company: UUID,
  user: User,
  period: UUID,
  lines: list[Any],
  *,
  entry_date: date = date(2026, 3, 10),
  number: int | None = None,
  description: str = "Inköp material",
) -> tuple[UUID, list[UUID]]:
  return await insert_entry(session, company, user.id, period, lines, entry_date=entry_date, voucher_number=number, description=description)


async def reversal_pair(session: AsyncSession, company: UUID, user: User, period: UUID, original_date: date, storno_date: date) -> tuple[UUID, UUID]:
  """An original and its storno, linked both ways (reverses_id on the storno, reversed_by_id on the original)."""
  original, _ = await insert_entry(
    session, company, user.id, period, [("4010", 100, 0), ("1930", 0, 100)], entry_date=original_date, status="draft", description="Original"
  )
  storno, _ = await insert_entry(
    session, company, user.id, period, [("1930", 100, 0), ("4010", 0, 100)], entry_date=storno_date, status="draft", description="Storno"
  )
  await session.execute(text("UPDATE journal_entries SET reverses_id = :o WHERE id = :s"), {"o": original, "s": storno})
  await session.execute(text("UPDATE journal_entries SET reversed_by_id = :s WHERE id = :o"), {"o": original, "s": storno})
  for entry_id, number in ((original, 40), (storno, 41)):
    await session.execute(text("UPDATE journal_entries SET status = 'posted', voucher_number = :n WHERE id = :id"), {"id": entry_id, "n": number})
  return original, storno


class TestTaggingLines:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/dimensions/tagging/lines")).status_code == 401

  async def test_returns_400_for_an_out_of_range_limit(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/dimensions/tagging/lines", params={"limit": "9999"})).status_code == 400

  async def test_returns_400_for_a_malformed_account_filter(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/dimensions/tagging/lines", params={"account_from": "30"})).status_code == 400

  async def test_returns_400_for_a_malformed_date_filter(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/dimensions/tagging/lines", params={"date_from": "2026-13-45"})).status_code == 400

  @NEEDS_VERDICT
  async def test_groups_complete_line_sets_under_their_vouchers(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    period = await insert_period(session, company, user.id)
    first, (line_1, line_2) = await voucher(session, company, user, period, [("4010", 100, 0, {"1": "KS01"}), ("1930", 0, 100)], number=42)
    second, (line_3, line_4) = await voucher(
      session, company, user, period, [("4010", 100, 0), ("1930", 0, 100)], entry_date=date(2026, 4, 1), number=50, description="Senare verifikat"
    )
    # A posted voucher of another company never shows.
    other = await make_company(session, user, name="Other AB", active=False)
    other_period = await insert_period(session, other, user.id)
    await voucher(session, other, user, other_period, [("4010", 100, 0), ("1930", 0, 100)])

    # The account filter selects vouchers HAVING a 4010 line; each comes back with its complete line set.
    res = await client.get("/dimensions/tagging/lines", params={"account_from": "4010", "account_to": "4010"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["total_capped"] is False
    assert len(data["vouchers"]) == 2
    v1, v2 = data["vouchers"]
    assert {k: v1[k] for k in ("journal_entry_id", "entry_date", "voucher_number", "voucher_series", "description", "annulled")} == {
      "journal_entry_id": str(first),
      "entry_date": "2026-03-10",
      "voucher_number": 42,
      "voucher_series": "A",
      "description": "Inköp material",
      "annulled": False,
    }
    assert [(line["id"], line["account_number"], line["dimensions"]) for line in v1["lines"]] == [
      (str(line_1), "4010", {"1": "KS01"}),
      (str(line_2), "1930", {}),
    ]
    assert v2["journal_entry_id"] == str(second)
    assert [line["id"] for line in v2["lines"]] == [str(line_3), str(line_4)]

  @NEEDS_VERDICT
  async def test_orders_each_vouchers_lines_by_sort_order_regardless_of_fetch_order(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    period = await insert_period(session, company, user.id)
    entry, line_ids = await insert_entry(session, company, user.id, period, [("4010", 80, 0), ("2641", 20, 0), ("1930", 0, 100)], status="draft")
    # Sort orders that disagree with the id order, set while the entry is a draft.
    for line_id, sort_order in zip(line_ids, (2, 0, 1), strict=True):
      await session.execute(text("UPDATE journal_entry_lines SET sort_order = :s WHERE id = :id"), {"s": sort_order, "id": line_id})
    await session.execute(text("UPDATE journal_entries SET status = 'posted', voucher_number = 1 WHERE id = :id"), {"id": entry})
    res = await client.get("/dimensions/tagging/lines")
    assert res.status_code == 200
    assert [line["account_number"] for line in res.json()["data"]["vouchers"][0]["lines"]] == ["2641", "1930", "4010"]

  @NEEDS_VERDICT
  async def test_caps_the_result_at_limit_vouchers_and_reports_total_capped(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    period = await insert_period(session, company, user.id)
    ids = [(await voucher(session, company, user, period, [("4010", 100, 0), ("1930", 0, 100)], number=n))[0] for n in (1, 2, 3)]
    res = await client.get("/dimensions/tagging/lines", params={"limit": "2"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert [v["journal_entry_id"] for v in data["vouchers"]] == [str(ids[0]), str(ids[1])]
    assert data["total_capped"] is True

  async def test_short_circuits_an_empty_entry_page(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    period = await insert_period(session, company, user.id)
    # Every line tagged: nothing qualifies for only_untagged.
    await voucher(session, company, user, period, [("4010", 100, 0, {"1": "KS01"}), ("1930", 0, 100, {"1": "KS01"})])
    res = await client.get("/dimensions/tagging/lines", params={"only_untagged": "1"})
    assert res.status_code == 200
    assert res.json()["data"] == {"vouchers": [], "total_capped": False}

  @NEEDS_VERDICT
  async def test_include_annulled_pulls_in_a_counter_voucher_that_fell_outside_the_filters(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    period = await insert_period(session, company, user.id)
    original, storno = await reversal_pair(session, company, user, period, date(2026, 2, 1), date(2026, 5, 1))
    # Only the storno is in the date range; its original must come along for the motverifikat guard.
    res = await client.get("/dimensions/tagging/lines", params={"include_annulled": "1", "date_from": "2026-04-01"})
    assert res.status_code == 200
    vouchers = res.json()["data"]["vouchers"]
    # Sorted by entry_date: the pulled-in original first.
    assert [v["journal_entry_id"] for v in vouchers] == [str(original), str(storno)]
    assert all(v["annulled"] for v in vouchers)
    assert len(vouchers[0]["lines"]) == 2
    # The default view hides reversal pairs.
    default = await client.get("/dimensions/tagging/lines")
    assert default.json()["data"]["vouchers"] == []

  @NEEDS_VERDICT
  async def test_include_annulled_skips_the_counter_fetch_when_both_legs_already_qualified(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await insert_period(session, company, user.id)
    await reversal_pair(session, company, user, period, date(2026, 3, 10), date(2026, 3, 10))
    statements: list[str] = []
    real = dimension_endpoints.attempt

    async def attempt(session: AsyncSession, statement: Any, params: Any = None) -> DbResult:
      statements.append(str(statement))
      return await real(session, statement, params)

    monkeypatch.setattr(dimension_endpoints, "attempt", attempt)
    res = await client.get("/dimensions/tagging/lines", params={"include_annulled": "1"})
    assert res.status_code == 200
    vouchers = res.json()["data"]["vouchers"]
    assert len(vouchers) == 2
    assert all(v["annulled"] for v in vouchers)
    # The browse and the line read, no counter query.
    assert len(statements) == 2

  @NEEDS_VERDICT
  async def test_marks_the_vouchers_behind_a_period_lock_with_the_reason_and_leaves_the_open_ones_unmarked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    closed_period = await insert_period(session, company, user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))
    period = await insert_period(session, company, user.id)
    closed, _ = await voucher(session, company, user, closed_period, [("4010", 100, 0), ("1930", 0, 100)], entry_date=date(2025, 12, 20), number=1)
    locked, _ = await voucher(session, company, user, period, [("4010", 100, 0), ("1930", 0, 100)], entry_date=date(2026, 1, 15), number=2)
    open_, _ = await voucher(session, company, user, period, [("4010", 100, 0), ("1930", 0, 100)], entry_date=date(2026, 3, 10), number=3)
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, locked_at = now() WHERE id = :id"), {"id": closed_period})
    await session.execute(
      text(
        "INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, '2026-01-31')"
        + " ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = excluded.bookkeeping_locked_through"
      ),
      {"u": user.id, "c": company},
    )

    res = await client.get("/dimensions/tagging/lines")
    assert res.status_code == 200
    assert [(v["journal_entry_id"], v["retag_block"]) for v in res.json()["data"]["vouchers"]] == [
      (str(closed), {"reason": "period_closed", "message": "Perioden är stängd: använd rättelseverifikat (storno) för att ändra dimensioner."}),
      (str(locked), {"reason": "company_lock_date", "message": "Bokföringen är låst t.o.m. 2026-01-31: använd rättelseverifikat (storno)."}),
      (str(open_), None),
    ]

  async def test_returns_500_when_the_period_locks_cannot_be_read_no_voucher_is_shown_as_taggable_unread(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await insert_period(session, company, user.id)
    await voucher(session, company, user, period, [("4010", 100, 0), ("1930", 0, 100)])
    monkeypatch.setattr(retag_lock, "_SETTINGS", text("SELECT no_such_column FROM company_settings WHERE company_id = :c"))
    assert (await client.get("/dimensions/tagging/lines")).status_code == 500

  async def test_returns_500_when_the_entry_query_fails(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    fail_nth_attempt(monkeypatch, 1)
    assert (await client.get("/dimensions/tagging/lines")).status_code == 500

  async def test_returns_500_when_the_line_query_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await insert_period(session, company, user.id)
    await voucher(session, company, user, period, [("4010", 100, 0), ("1930", 0, 100)])
    fail_nth_attempt(monkeypatch, 2)
    assert (await client.get("/dimensions/tagging/lines")).status_code == 500
