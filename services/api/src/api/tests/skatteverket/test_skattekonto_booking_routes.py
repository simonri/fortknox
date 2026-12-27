"""Ports of src/extensions/general/skatteverket/__tests__/skattekonto-bokfor-batch-route.test.ts and skattekonto-bokfor-route.test.ts:
what the booking doors accept, hand on and answer. The booking itself is recorded, as the TS stubbed it; test_skattekonto_booking.py
runs it."""

from typing import Any
from uuid import uuid4

import pytest
from api.skatteverket import commit_services, skattekonto_routes
from api.skatteverket.extension import skatteverket_extension
from api.skatteverket.skattekonto_booking import SkattekontoBookingError
from api.tests.skatteverket.doors import Doors, make_request

pytestmark = pytest.mark.asyncio

BATCH = "/skattekonto/transaktioner/bokfor-batch"
BOOK = "/skattekonto/transaktioner/:id/bokfor"
A, B, ROW = (str(uuid4()) for _ in range(3))
TWICE = "Debiterades två gånger"
TWIN = {
  "journal_entry_id": "je-185",
  "voucher_series": "A",
  "voucher_number": 185,
  "entry_date": "2026-01-15",
  "description": "Kostnadsränta",
  "status": "posted",
}


class Booking:
  """Stands in for the two booking functions: records what it is asked, answers `result` or raises it."""

  def __init__(self) -> None:
    self.calls: list[dict[str, Any]] = []
    self.result: Any = {"results": [], "summary": {"total": 0, "succeeded": 0, "failed": 0}}

  async def __call__(self, _session: Any, company_id: str, user_id: str, what: Any, **options: Any) -> Any:
    self.calls.append({"company_id": company_id, "user_id": user_id, "what": what, **options})
    if isinstance(self.result, Exception):
      raise self.result
    return self.result


@pytest.fixture
def booking(monkeypatch: pytest.MonkeyPatch) -> Booking:
  booking = Booking()
  monkeypatch.setattr(skattekonto_routes, "bokfor_skattekonto_transaction", booking)
  monkeypatch.setattr(skattekonto_routes, "bokfor_skattekonto_transactions_batch", booking)
  monkeypatch.setattr(commit_services, "bokfor_skattekonto_transactions_batch", booking)
  return booking


def asked(doors: Doors, what: Any, **options: Any) -> list[dict[str, Any]]:
  return [{"company_id": doors.company_id, "user_id": doors.user_id, "what": what, "voucher_series": None, "duplicate_reason": None, **options}]


class TestBatch:
  async def test_needs_a_company_context(self, booking: Booking) -> None:
    """The TS answered 500 itself; the dispatcher always hands a context here."""
    route = next(route for route in skatteverket_extension.api_routes or [] if route.path == BATCH)
    with pytest.raises(RuntimeError, match="company context"):
      await route.handler(make_request("POST", BATCH, {"ids": [A]}), None)
    assert booking.calls == []

  async def test_rejects_invalid_json(self, doors: Doors, booking: Booking) -> None:
    assert await doors.raw_call("POST", BATCH, b"not json{") == (400, {"error": "Ogiltig JSON i förfrågan."})
    assert booking.calls == []

  @pytest.mark.parametrize(
    "body",
    [
      pytest.param({"ids": []}, id="an empty ids list"),
      pytest.param({"ids": ["abc; drop table"]}, id="non-uuid ids"),
      pytest.param({"ids": [str(uuid4()) for _ in range(201)]}, id="more than 200 ids"),
      pytest.param({"ids": [A], "allow_duplicate_ids": ["nope"]}, id="non-uuid allow_duplicate_ids"),
      pytest.param({"ids": [A], "voucher_series": "AA"}, id="an invalid series"),
      pytest.param({"ids": [A], "duplicate_reason": "x" * 501}, id="a too long reason"),
      pytest.param([A], id="a list"),
    ],
  )
  async def test_rejects(self, doors: Doors, booking: Booking, body: Any) -> None:
    assert await doors.call("POST", BATCH, body) == (400, {"error": "Ogiltiga parametrar: ids måste vara en lista med 1-200 transaktions-id."})
    assert booking.calls == []

  async def test_runs_the_batch_and_returns_its_results(self, doors: Doors, booking: Booking) -> None:
    booking.result = {
      "results": [
        {"id": A, "ok": True, "journal_entry_id": "je-1", "voucher_number": 7, "voucher_series": "A"},
        {"id": B, "ok": False, "error_code": "PERIOD_LOCKED", "error_message": "Låst period"},
      ],
      "summary": {"total": 2, "succeeded": 1, "failed": 1},
    }
    assert await doors.call("POST", BATCH, {"ids": [A, B]}) == (200, {"data": booking.result})
    assert booking.calls == asked(doors, [A, B], allow_duplicate_ids=[])

  async def test_passes_an_explicit_series_through(self, doors: Doors, booking: Booking) -> None:
    await doors.call("POST", BATCH, {"ids": [A], "voucher_series": "S"})
    assert booking.calls == asked(doors, [A], allow_duplicate_ids=[], voucher_series="S")

  async def test_passes_the_per_row_override_with_its_reason(self, doors: Doors, booking: Booking) -> None:
    await doors.call("POST", BATCH, {"ids": [A, B], "allow_duplicate_ids": [A], "duplicate_reason": TWICE})
    assert booking.calls == asked(doors, [A, B], allow_duplicate_ids=[A], duplicate_reason=TWICE)

  @pytest.mark.parametrize("reason", [{}, {"duplicate_reason": "   "}])
  async def test_refuses_an_override_without_a_reason(self, doors: Doors, booking: Booking, reason: dict[str, str]) -> None:
    status, body = await doors.call("POST", BATCH, {"ids": [A], "allow_duplicate_ids": [A], **reason})
    assert status == 400
    assert "duplicate_reason" in body["error"]
    assert booking.calls == []

  async def test_a_twin_is_the_rows_outcome_not_the_requests(self, doors: Doors, booking: Booking) -> None:
    refused = {"id": A, "ok": False, "error_code": "LEDGER_TWIN_EXISTS", "error_message": "Händelsen finns redan i bokföringen", "ledger_twins": [TWIN]}
    booking.result = {"results": [refused], "summary": {"total": 1, "succeeded": 0, "failed": 1}}
    assert await doors.call("POST", BATCH, {"ids": [A]}) == (200, {"data": booking.result})

  async def test_dedupes_repeated_ids(self, doors: Doors, booking: Booking) -> None:
    await doors.call("POST", BATCH, {"ids": [A, A]})
    assert booking.calls == asked(doors, [A], allow_duplicate_ids=[])

  async def test_a_batch_that_cannot_run_answers_500(self, doors: Doors, booking: Booking) -> None:
    booking.result = RuntimeError("relation missing")
    status, body = await doors.call("POST", BATCH, {"ids": [A]})
    assert status == 500
    assert "relation" not in body["error"]


class TestApprovedOperation:
  """commitBookSkattekontoRows, the commit half of the staged MCP operation."""

  async def test_books_with_the_guard_on_without_an_override(self, doors: Doors, booking: Booking) -> None:
    result = await doors.service("commitBookSkattekontoRows", {"ids": [A]})
    assert result == {"ok": True, **booking.result}
    assert booking.calls == asked(doors, [A], allow_duplicate_ids=[])

  async def test_passes_the_overrides_with_the_staged_reason(self, doors: Doors, booking: Booking) -> None:
    await doors.service("commitBookSkattekontoRows", {"ids": [A, B], "allow_duplicate_ids": [B, "not-in-this-op"], "duplicate_reason": TWICE})
    assert booking.calls == asked(doors, [A, B], allow_duplicate_ids=[B], duplicate_reason=TWICE)

  async def test_passes_the_staged_series(self, doors: Doors, booking: Booking) -> None:
    await doors.service("commitBookSkattekontoRows", {"ids": [A], "voucher_series": "S"})
    await doors.service("commitBookSkattekontoRows", {"ids": [A], "voucher_series": "SS"})
    assert [call["voucher_series"] for call in booking.calls] == ["S", None]

  async def test_passes_no_reason_for_an_operation_staged_without_one(self, doors: Doors, booking: Booking) -> None:
    await doors.service("commitBookSkattekontoRows", {"ids": [A], "allow_duplicate_ids": [A]})
    assert booking.calls == asked(doors, [A], allow_duplicate_ids=[A])

  @pytest.mark.parametrize("ids", [None, "x", [], [""], [f"id-{i}" for i in range(201)]])
  async def test_refuses_other_than_1_to_200_ids(self, doors: Doors, booking: Booking, ids: Any) -> None:
    result = await doors.service("commitBookSkattekontoRows", {"ids": ids})
    assert (result["code"], result["http_status"], result["recoverable"], booking.calls) == ("INVALID_PARAMS", 400, False, [])

  async def test_books_nothing_where_the_web_app_could_not(self, doors: Doors, booking: Booking) -> None:
    doors.world.configure(SKATTEVERKET_ENABLED="false")
    result = await doors.service("commitBookSkattekontoRows", {"ids": [A]})
    assert (result["code"], result["recoverable"], booking.calls) == ("EXTENSION_DISABLED", True, [])

  async def test_keeps_a_batch_failure_out_of_the_answer(self, doors: Doors, booking: Booking) -> None:
    booking.result = RuntimeError("relation missing")
    result = await doors.service("commitBookSkattekontoRows", {"ids": [A]})
    assert (result["code"], result["http_status"]) == ("SKATTEKONTO_BOOKING_FAILED", 500)
    assert "relation" not in result["error"]


class TestOneRow:
  async def book(self, doors: Doors, body: Any = None) -> tuple[int, Any]:
    return await doors.call("POST", BOOK.replace(":id", ROW), body, route=BOOK)

  async def test_needs_a_company_context(self, booking: Booking) -> None:
    route = next(route for route in skatteverket_extension.api_routes or [] if route.path == BOOK)
    with pytest.raises(RuntimeError, match="company context"):
      await route.handler(make_request("POST", BOOK), None)
    assert booking.calls == []

  async def test_rejects_a_missing_id(self, doors: Doors, booking: Booking) -> None:
    assert await doors.raw_call("POST", BOOK, b"", with_id=False) == (400, {"error": "Saknar transaktions-id"})

  async def test_rejects_invalid_json(self, doors: Doors, booking: Booking) -> None:
    assert await doors.raw_call("POST", BOOK, b"not json{") == (400, {"error": "Ogiltig JSON i förfrågan."})
    assert booking.calls == []

  @pytest.mark.parametrize(
    ("body", "names"),
    [
      ({"allow_duplicate": "yes"}, "allow_duplicate"),
      ({"allow_duplicate": True}, "duplicate_reason"),
      ({"allow_duplicate": True, "duplicate_reason": 42}, "duplicate_reason"),
      ({"allow_duplicate": True, "duplicate_reason": "x" * 501}, "500"),
      ({"voucher_series": "a"}, "voucher_series"),
    ],
  )
  async def test_rejects(self, doors: Doors, booking: Booking, body: Any, names: str) -> None:
    status, answer = await self.book(doors, body)
    assert status == 400
    assert names in answer["error"]
    assert booking.calls == []

  @pytest.mark.parametrize(
    ("code", "status"),
    [("TRANSACTION_NOT_FOUND", 404), ("ALREADY_BOOKED", 409), ("ROW_IGNORED", 409), ("PERIOD_LOCKED", 423), ("NO_COUNTER_ACCOUNT", 422), ("NOT_SETTLED", 400)],
  )
  async def test_maps_the_refusals(self, doors: Doors, booking: Booking, code: Any, status: int) -> None:
    booking.result = SkattekontoBookingError("Nej.", code)
    assert await self.book(doors) == (status, {"error": "Nej.", "code": code})

  async def test_drafts_with_the_guard_on_without_a_body(self, doors: Doors, booking: Booking) -> None:
    booking.result = {"id": "je-draft-1"}
    assert await self.book(doors) == (200, {"data": {"entry": {"id": "je-draft-1"}}})
    assert booking.calls == asked(doors, ROW)

  async def test_passes_the_override_with_its_trimmed_reason(self, doors: Doors, booking: Booking) -> None:
    await self.book(doors, {"allow_duplicate": True, "duplicate_reason": f" {TWICE} ", "voucher_series": "S"})
    await self.book(doors, {"duplicate_reason": TWICE})
    assert [(call["duplicate_reason"], call["voucher_series"]) for call in booking.calls] == [(TWICE, "S"), (None, None)]

  @pytest.mark.parametrize(
    ("code", "holders"),
    [
      ("LEDGER_TWIN_EXISTS", {"ledger_twins": [TWIN]}),
      ("LEDGER_DIRECT_EXISTS", {"ledger_direct": [TWIN]}),
      (
        "LEDGER_COVER_EXISTS",
        {"ledger_cover": {"account_number": "1630", "kind": "planned_link", "event_ids": [ROW], "entries": [{**TWIN, "open_amount": -5100}]}},
      ),
    ],
  )
  async def test_answers_409_with_what_already_holds_the_event(self, doors: Doors, booking: Booking, code: Any, holders: dict[str, Any]) -> None:
    booking.result = SkattekontoBookingError("Händelsen finns redan i bokföringen.", code, holders)
    assert await self.book(doors) == (409, {"error": "Händelsen finns redan i bokföringen.", "code": code, **holders})
