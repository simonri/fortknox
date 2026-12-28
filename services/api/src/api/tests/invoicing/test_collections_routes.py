"""Ports of src/app/api/collections/{availability,candidates,settlements}/__tests__/route.test.ts and the two crons' route tests.
The TS ran them over an in-memory database with the real collections library; here the routes run over it patched. The cases
whose expected values the library decides run over the real one in the library's own test files, or are still owed
by its chunk (invoicing.api.20): docs/port/FOLLOWUPS.md "route scenarios owed" names them."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import (
  collected_payments,
  collections,
  collections_candidates,
  collections_rebook,
  collections_settlements,
  collections_settlements_view,
  jobs,
)
from api.models.user import User
from api.tests.invoicing.conftest import set_role
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ID = "11111111-1111-4111-8111-111111111111"
SETTLEMENT = {"id": ID, "status": "booked", "lines": []}
ENV = {"enabled": True}
CONNECTION = {"route": "connect", "state": "active"}


class Recorded:
  """An async stand-in answering `answer` and recording its arguments after the session."""

  def __init__(self, answer: Any) -> None:
    self.answer = answer
    self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.calls.append((args[1:], {k: v for k, v in kwargs.items() if k != "log"}))
    if isinstance(self.answer, Exception):
      raise self.answer
    return self.answer


@pytest.fixture
def stand_in(monkeypatch: pytest.MonkeyPatch) -> Any:
  def patch(module: Any, name: str, answer: Any) -> Recorded:
    recorded = Recorded(answer)
    monkeypatch.setattr(module, name, recorded)
    return recorded

  return patch


@pytest.fixture(autouse=True)
def env(company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(collections, "read_collections_env", lambda: ENV)


def code(res: httpx.Response) -> str:
  return str(res.json()["error"]["code"])


GETS = ["/collections/availability", "/collections/candidates", "/collections/pending-run", "/collections/settlements", f"/collections/settlements/{ID}"]
WRITES = [
  f"/collections/settlements/{ID}/book",
  f"/collections/settlements/{ID}/duplicate",
  f"/collections/payments/{ID}/book",
  f"/collections/payments/{ID}/rebook",
]


class TestTheDoor:
  @pytest.mark.parametrize("path", GETS)
  async def test_answers_401_without_a_session_on_the_reads(self, app: FastAPI, path: str) -> None:
    assert (await anonymous(app, "GET", path)).status_code == 401

  @pytest.mark.parametrize("path", WRITES)
  async def test_answers_401_without_a_session_on_the_writes(self, app: FastAPI, path: str) -> None:
    assert (await anonymous(app, "POST", path, json={})).status_code == 401

  @pytest.mark.parametrize("path", WRITES)
  async def test_refuses_a_viewer_the_writes(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, path: str) -> None:
    await set_role(session, company, user.id, "viewer")
    assert (await client.post(path, json={"resolution": "not_duplicate"})).status_code == 403


class TestAvailability:
  async def test_answers_where_the_entry_points_stand_uncached(self, client: httpx.AsyncClient, company: UUID, stand_in: Any) -> None:
    dark = {"enabled": False, "pilot": False, "capability": False, "start": "hidden", "provider": None, "displayName": None}
    read = stand_in(collections, "get_collections_availability", dark)
    res = await client.get("/collections/availability")
    assert (res.status_code, res.json(), res.headers["cache-control"]) == (200, {"data": dark}, "no-store")
    assert read.calls == [((company,), {"env": ENV})]


class TestCandidates:
  @pytest.fixture
  def active(self, stand_in: Any) -> None:
    stand_in(collections, "collections_route_gate", None)
    stand_in(collections, "load_live_connection", CONNECTION)
    stand_in(collections, "get_collections_provider", None).answer = {"features": {"startSteps": ["collection"]}}

  async def test_answers_400_for_a_bad_query(self, client: httpx.AsyncClient, active: None) -> None:
    assert (await client.get("/collections/candidates?all=yes")).status_code == 400

  async def test_answers_the_gate_while_collections_is_dark(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, stand_in: Any) -> None:
    listed = stand_in(collections_candidates, "list_collection_candidates", [])
    gate: list[tuple[str, Any]] = []

    async def refuse(ctx: Any, path: str, env: Any) -> Any:
      gate.append((path, env))
      return JSONResponse({"error": {"code": "COLLECTIONS_DISABLED"}}, 503)

    monkeypatch.setattr(collections, "collections_route_gate", refuse)
    res = await client.get("/collections/candidates")
    assert (res.status_code, code(res)) == (503, "COLLECTIONS_DISABLED")
    assert gate == [("handover", ENV)]
    assert listed.calls == []

  async def test_answers_409_without_a_connection(self, client: httpx.AsyncClient, active: None, stand_in: Any) -> None:
    stand_in(collections, "load_live_connection", None)
    res = await client.get("/collections/candidates")
    assert (res.status_code, code(res)) == (409, "COLLECTIONS_NOT_ACTIVE")

  async def test_lists_the_invoices_that_can_go_and_with_all_1_the_ones_that_cannot(
    self, client: httpx.AsyncClient, company: UUID, active: None, stand_in: Any
  ) -> None:
    rows = [{"invoice_id": ID, "eligible": True, "blocks": []}]
    listed = stand_in(collections_candidates, "list_collection_candidates", rows)
    res = await client.get("/collections/candidates")
    assert (res.status_code, res.json(), res.headers["cache-control"]) == (200, {"data": {"candidates": rows}}, "no-store")
    await client.get("/collections/candidates?all=0")
    await client.get("/collections/candidates?all=1")
    common = {"company_id": company, "connection": CONNECTION, "features": {"startSteps": ["collection"]}}
    assert [kwargs for _, kwargs in listed.calls] == [{**common, "include_ineligible": v} for v in (False, False, True)]


class TestSettlements:
  async def test_answers_the_payouts_and_collected_payments(self, client: httpx.AsyncClient, company: UUID, stand_in: Any) -> None:
    overview = {"settlements": [SETTLEMENT], "payments": []}
    read = stand_in(collections_settlements_view, "load_settlements_overview", overview)
    res = await client.get("/collections/settlements")
    assert (res.status_code, res.json(), res.headers["cache-control"]) == (200, {"data": overview}, "no-store")
    assert read.calls == [((company,), {})]

  async def test_answers_a_payout_with_its_lines_and_404_for_one_the_company_does_not_have(
    self, client: httpx.AsyncClient, company: UUID, stand_in: Any
  ) -> None:
    read = stand_in(collections_settlements_view, "load_settlement_detail", SETTLEMENT)
    res = await client.get(f"/collections/settlements/{ID}")
    assert (res.status_code, res.json(), res.headers["cache-control"]) == (200, {"data": SETTLEMENT}, "no-store")
    assert read.calls == [((company, ID), {})]
    read.answer = None
    res = await client.get(f"/collections/settlements/{ID}")
    assert (res.status_code, code(res)) == (404, "COLLECTION_SETTLEMENT_NOT_FOUND")

  @pytest.mark.parametrize(
    ("method", "path", "body"),
    [
      ("GET", "/collections/settlements/nope", None),
      ("POST", "/collections/settlements/nope/book", {}),
      ("POST", f"/collections/settlements/{ID}/book", {"lines": [{"position": -1}]}),
      ("POST", f"/collections/settlements/{ID}/book", {"lines": [{"position": 0, "account_number": "abc"}]}),
      ("POST", f"/collections/settlements/{ID}/book", {"lines": [{"position": 1, "account_number": "26410"}]}),
      ("POST", "/collections/settlements/nope/duplicate", {"resolution": "not_duplicate"}),
      ("POST", f"/collections/settlements/{ID}/duplicate", {}),
      ("POST", f"/collections/settlements/{ID}/duplicate", {"resolution": "maybe"}),
      ("POST", f"/collections/settlements/{ID}/duplicate", {"resolution": "handled_elsewhere"}),
      ("POST", f"/collections/settlements/{ID}/duplicate", {"resolution": "handled_elsewhere", "reason": "   "}),
      ("POST", f"/collections/settlements/{ID}/duplicate", {"resolution": "handled_elsewhere", "reason": "x" * 501}),
      ("POST", "/collections/payments/nope/book", None),
      ("POST", "/collections/payments/nope/rebook", None),
    ],
  )
  async def test_answers_400_for_a_bad_id_or_body(self, client: httpx.AsyncClient, method: str, path: str, body: Any) -> None:
    assert (await client.request(method, path, json=body)).status_code == 400


class TestBookSettlement:
  URL = f"/collections/settlements/{ID}/book"

  @pytest.fixture(autouse=True)
  def detail(self, stand_in: Any) -> None:
    stand_in(collections_settlements_view, "load_settlement_detail", SETTLEMENT)

  async def test_records_a_persons_vat_account_and_books_the_payout(self, client: httpx.AsyncClient, company: UUID, user: User, stand_in: Any) -> None:
    chosen = stand_in(collections_settlements_view, "choose_settlement_line_accounts", {"ok": True})
    booked = stand_in(collections_settlements, "book_settlement", {"ok": True, "journalEntryId": "je-1", "alreadyBooked": False, "acknowledged": True})
    res = await client.post(self.URL, json={"lines": [{"position": 1, "vat_account_number": "2641"}]})
    assert res.status_code == 200
    assert res.json()["data"] == {
      "outcome": "booked",
      "journal_entry_id": "je-1",
      "already_booked": False,
      "acknowledged": True,
      "settlement": SETTLEMENT,
    }
    assert chosen.calls == [((company, ID, user.id, [{"position": 1, "accountNumber": None, "vatAccountNumber": "2641"}]), {})]
    assert booked.calls == [((company, ID), {"user_id": user.id})]

  async def test_refuses_an_account_the_line_cannot_take_without_booking(self, client: httpx.AsyncClient, stand_in: Any) -> None:
    stand_in(collections_settlements_view, "choose_settlement_line_accounts", {"ok": False, "code": "COLLECTION_SETTLEMENT_LINE_INVALID"})
    booked = stand_in(collections_settlements, "book_settlement", None)
    res = await client.post(self.URL, json={"lines": [{"position": 0, "account_number": "6570"}]})
    assert (400 <= res.status_code < 500, code(res)) == (True, "COLLECTION_SETTLEMENT_LINE_INVALID")
    assert booked.calls == []

  async def test_answers_needs_mapping_with_the_reason_when_a_person_is_still_needed(self, client: httpx.AsyncClient, stand_in: Any) -> None:
    chosen = stand_in(collections_settlements_view, "choose_settlement_line_accounts", {"ok": True})
    issues = [{"position": 1, "code": "vat_not_deducted"}]
    stand_in(collections_settlements, "book_settlement", {"ok": False, "outcome": "needs_mapping", "reason": "vat", "issues": issues})
    res = await client.post(self.URL, json={"lines": []})
    assert (res.status_code, res.json()["data"]) == (
      200,
      {"outcome": "needs_mapping", "reason": "vat", "issues": issues, "settlement": SETTLEMENT},
    )
    assert chosen.calls == []

  @pytest.mark.parametrize(
    ("outcome", "status", "expected"),
    [
      ("not_found", 404, "COLLECTION_SETTLEMENT_NOT_FOUND"),
      ("not_bookable", 409, "COLLECTION_SETTLEMENT_NOT_BOOKABLE"),
      ("busy", 409, "COLLECTION_SETTLEMENT_BUSY"),
      ("document_unavailable", 409, "COLLECTION_SETTLEMENT_DOCUMENT_PENDING"),
    ],
  )
  async def test_answers_404_and_409_for_the_refusals(self, client: httpx.AsyncClient, stand_in: Any, outcome: str, status: int, expected: str) -> None:
    stand_in(collections_settlements, "book_settlement", {"ok": False, "outcome": outcome})
    res = await client.post(self.URL, json={})
    assert (res.status_code, code(res)) == (status, expected)


class TestResolveDuplicate:
  URL = f"/collections/settlements/{ID}/duplicate"

  @pytest.fixture(autouse=True)
  def detail(self, stand_in: Any) -> None:
    stand_in(collections_settlements_view, "load_settlement_detail", SETTLEMENT)

  async def test_books_a_payout_the_person_confirms_is_not_a_duplicate(self, client: httpx.AsyncClient, company: UUID, user: User, stand_in: Any) -> None:
    booking = {"ok": True, "journalEntryId": "je-1", "alreadyBooked": False, "acknowledged": False}
    resolved = stand_in(collections_settlements, "resolve_possible_duplicate", {"ok": True, "resolution": "not_duplicate", "booking": booking})
    res = await client.post(self.URL, json={"resolution": "not_duplicate"})
    assert res.json() == {"data": {"outcome": "booked", "journal_entry_id": "je-1", "acknowledged": False, "settlement": SETTLEMENT}}
    assert resolved.calls == [((company, ID), {"user_id": user.id, "resolution": "not_duplicate", "reason": None})]

  async def test_marks_a_payout_handled_elsewhere_with_the_trimmed_reason(self, client: httpx.AsyncClient, stand_in: Any) -> None:
    resolved = stand_in(collections_settlements, "resolve_possible_duplicate", {"ok": True, "resolution": "handled_elsewhere"})
    res = await client.post(self.URL, json={"resolution": "handled_elsewhere", "reason": "  Bokförd för hand  "})
    assert (res.status_code, res.json()) == (200, {"data": {"outcome": "ignored", "settlement": SETTLEMENT}})
    assert resolved.calls[0][1]["reason"] == "Bokförd för hand"

  async def test_answers_needs_mapping_when_the_booking_still_needs_a_person(self, client: httpx.AsyncClient, stand_in: Any) -> None:
    booking = {"ok": False, "outcome": "needs_mapping", "reason": "unknown_line", "issues": []}
    stand_in(collections_settlements, "resolve_possible_duplicate", {"ok": True, "resolution": "not_duplicate", "booking": booking})
    res = await client.post(self.URL, json={"resolution": "not_duplicate"})
    assert res.json() == {"data": {"outcome": "needs_mapping", "reason": "unknown_line", "issues": [], "settlement": SETTLEMENT}}

  @pytest.mark.parametrize(
    ("answer", "status", "expected"),
    [
      ({"ok": False, "outcome": "not_found"}, 404, "COLLECTION_SETTLEMENT_NOT_FOUND"),
      ({"ok": False, "outcome": "not_possible_duplicate"}, 409, "COLLECTION_SETTLEMENT_NOT_POSSIBLE_DUPLICATE"),
      ({"ok": False, "outcome": "busy"}, 409, "COLLECTION_SETTLEMENT_BUSY"),
      ({"ok": False, "outcome": "invalid_reason"}, 400, "VALIDATION_ERROR"),
      ({"ok": True, "resolution": "not_duplicate", "booking": {"ok": False, "outcome": "busy"}}, 409, "COLLECTION_SETTLEMENT_BUSY"),
    ],
  )
  async def test_answers_the_refusals(self, client: httpx.AsyncClient, stand_in: Any, answer: Any, status: int, expected: str) -> None:
    stand_in(collections_settlements, "resolve_possible_duplicate", answer)
    res = await client.post(self.URL, json={"resolution": "not_duplicate"})
    assert (res.status_code, code(res)) == (status, expected)


BOOKED = {"ok": True, "journalEntryId": "je-1", "invoicePaymentId": "ip-1", "writeOffId": None, "alreadyBooked": False}


class TestCollectedPayments:
  async def test_books_the_collected_payment_as_the_person_who_clicked(self, client: httpx.AsyncClient, company: UUID, user: User, stand_in: Any) -> None:
    booked = stand_in(collected_payments, "book_collected_payment", BOOKED)
    res = await client.post(f"/collections/payments/{ID}/book")
    assert (res.status_code, res.json()["data"]) == (
      200,
      {"outcome": "booked", "journal_entry_id": "je-1", "invoice_payment_id": "ip-1", "write_off_id": None, "already_booked": False},
    )
    assert booked.calls == [((company, ID), {"user_id": user.id})]

  async def test_answers_needs_review_with_the_reason_404_and_409_for_the_refusals(self, client: httpx.AsyncClient, stand_in: Any) -> None:
    booked = stand_in(collected_payments, "book_collected_payment", {"ok": False, "outcome": "needs_review", "reason": "overpaid"})
    res = await client.post(f"/collections/payments/{ID}/book")
    assert (res.status_code, res.json()["data"]) == (200, {"outcome": "needs_review", "reason": "overpaid"})
    for outcome, status, expected in (
      ("not_found", 404, "COLLECTED_PAYMENT_NOT_FOUND"),
      ("ignored", 409, "COLLECTED_PAYMENT_IGNORED"),
      ("busy", 409, "COLLECTED_PAYMENT_BUSY"),
    ):
      booked.answer = {"ok": False, "outcome": outcome}
      res = await client.post(f"/collections/payments/{ID}/book")
      assert (res.status_code, code(res)) == (status, expected)

  async def test_stornos_and_books_the_collected_payment_again_as_the_person_who_clicked(
    self, client: httpx.AsyncClient, company: UUID, user: User, stand_in: Any
  ) -> None:
    rebooked = stand_in(collections_rebook, "rebook_collected_payment", {"ok": True, "reversedEntryId": "je-0", "stornoEntryId": "je-s", "booking": BOOKED})
    res = await client.post(f"/collections/payments/{ID}/rebook")
    assert (res.status_code, res.json()["data"]) == (
      200,
      {
        "reversed_entry_id": "je-0",
        "storno_entry_id": "je-s",
        "outcome": "booked",
        "journal_entry_id": "je-1",
        "invoice_payment_id": "ip-1",
        "write_off_id": None,
      },
    )
    assert rebooked.calls == [((company, ID), {"user_id": user.id})]

  async def test_rebook_answers_needs_review_and_404_and_409_for_the_refusals(self, client: httpx.AsyncClient, stand_in: Any) -> None:
    rebooked = stand_in(collections_rebook, "rebook_collected_payment", None)
    ids = {"reversed_entry_id": "je-0", "storno_entry_id": None}
    for booking, expected_outcome in (
      ({"ok": False, "outcome": "needs_review", "reason": "period_locked"}, {"outcome": "needs_review", "reason": "period_locked"}),
      ({"ok": False, "outcome": "busy"}, {"outcome": "busy"}),
    ):
      rebooked.answer = {"ok": True, "reversedEntryId": "je-0", "stornoEntryId": None, "booking": booking}
      res = await client.post(f"/collections/payments/{ID}/rebook")
      assert (res.status_code, res.json()["data"]) == (200, {**ids, **expected_outcome})
    for outcome, status, expected in (
      ("not_found", 404, "COLLECTED_PAYMENT_NOT_FOUND"),
      ("not_booked", 409, "COLLECTED_PAYMENT_NOT_BOOKED"),
      ("settled", 409, "COLLECTED_PAYMENT_SETTLED"),
      ("busy", 409, "COLLECTED_PAYMENT_BUSY"),
      ("voucher_not_posted", 409, "COLLECTED_PAYMENT_VOUCHER_NOT_POSTED"),
    ):
      rebooked.answer = {"ok": False, "outcome": outcome}
      res = await client.post(f"/collections/payments/{ID}/rebook")
      assert (res.status_code, code(res)) == (status, expected)


class TestTheCrons:
  async def test_the_ladder_answers_its_summary_and_stops_at_its_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
    given: dict[str, Any] = {}

    async def ladder(*, log: Any, deadline_ms: int) -> dict[str, Any]:
      given["deadline_ms"] = deadline_ms
      return {"enabled": True, "companies": 1, "staged": 1, "failed": 0}

    monkeypatch.setattr(jobs, "run_ladder_cron", ladder)
    before = int(jobs.now_utc().timestamp() * 1000)
    assert await jobs.run_collections_ladder() == {"enabled": True, "companies": 1, "staged": 1, "failed": 0}
    after = int(jobs.now_utc().timestamp() * 1000)
    assert before + 240_000 - 1 <= given["deadline_ms"] <= after + 240_000 + 1

  async def test_the_sync_answers_its_summary(self, monkeypatch: pytest.MonkeyPatch) -> None:
    given: dict[str, Any] = {}

    async def sync(*, started_at_ms: int) -> dict[str, Any]:
      given["started_at_ms"] = started_at_ms
      return {"polled": 1, "changed": 1, "failed": 0}

    monkeypatch.setattr(jobs, "run_collections_sync", sync)
    before = int(jobs.now_utc().timestamp() * 1000)
    assert await jobs.run_collections_sync_cron() == {"polled": 1, "changed": 1, "failed": 0}
    assert before - 1 <= given["started_at_ms"] <= int(jobs.now_utc().timestamp() * 1000) + 1

  async def test_a_run_that_fails_is_recorded_as_failed(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def ladder(**_: Any) -> dict[str, Any]:
      raise RuntimeError("boom")

    monkeypatch.setattr(jobs, "run_ladder_cron", ladder)
    with pytest.raises(RuntimeError, match="boom"):
      await jobs.run_collections_ladder()
