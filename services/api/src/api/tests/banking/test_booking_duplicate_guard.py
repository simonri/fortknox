"""Port of src/lib/transactions/__tests__/booking-duplicate-guard.test.ts (11, one it.each of 2):
run_booking_duplicate_guard (api.transactions.booking_duplicate_guard), at the f55bc8614 pin.

The detector and the behandlingshistorik append are faked, as the TS stubbed them (the detector's queries are covered
by test_booking_duplicate_detection.py); this pins the verdicts, the force binding and the dismissal record.
"""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.audit.processing_history import AppendEventInput
from api.transactions import booking_duplicate
from api.transactions.booking_duplicate_guard import run_booking_duplicate_guard

pytestmark = pytest.mark.asyncio

SESSION: Any = object()
TX_ID = "tx-target"
SIBLING_TX = "11111111-1111-4111-8111-111111111111"
SIBLING_JE = "22222222-2222-4222-8222-222222222222"
FORCED = {"ok": True, "verdict": {"kind": "forced", "journal_entry_id": SIBLING_JE, "transaction_id": SIBLING_TX}}
TARGET = {"id": TX_ID, "date": "2026-05-12", "amount": -349.5, "currency": "SEK", "amount_sek": None, "exchange_rate": None, "cash_account_id": "ca-1"}
CANDIDATE = {
  "transaction_id": SIBLING_TX,
  "journal_entry_id": SIBLING_JE,
  "voucher_label": "A12",
  "entry_date": "2026-05-12",
  "description": "ICA",
  "amount": -349.5,
  "account_number": None,
  "currency": None,
  "amount_in_currency": None,
  "amount_verified": True,
  "unverified_reason": None,
}


class Log:
  def __init__(self) -> None:
    self.calls: list[tuple[str, str, dict[str, Any]]] = []

  def _rec(self, level: str, message: str, **kw: Any) -> None:
    self.calls.append((level, message, kw))

  def info(self, message: str, **kw: Any) -> None:
    self._rec("info", message, **kw)

  def warning(self, message: str, **kw: Any) -> None:
    self._rec("warning", message, **kw)

  def error(self, message: str, **kw: Any) -> None:
    self._rec("error", message, **kw)


class World:
  def __init__(self) -> None:
    self.detected: Any = None
    self.detect_calls: list[tuple[Any, ...]] = []
    self.history: list[AppendEventInput] = []
    self.history_error: BaseException | None = None
    self.log = Log()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
  w = World()

  async def detect(session: Any, company_id: Any, target: Any, exclude: Any = None) -> Any:
    w.detect_calls.append((session, company_id, target, exclude))
    if isinstance(w.detected, BaseException):
      raise w.detected
    return w.detected

  async def append(_session: Any, evt: AppendEventInput) -> UUID:
    if w.history_error is not None:
      raise w.history_error
    w.history.append(evt)
    return uuid4()

  monkeypatch.setattr(booking_duplicate, "detect_booking_duplicate", detect)
  monkeypatch.setattr(booking_duplicate, "append_processing_history_with_session", append)
  return w


async def guard(w: World, override: dict[str, Any], **opts: Any) -> dict[str, Any]:
  return await run_booking_duplicate_guard(SESSION, "company-1", "user-1", TARGET, override, w.log, **opts)  # type: ignore[arg-type]


async def test_passes_when_nothing_in_the_ledger_books_this_bank_line(world: World) -> None:
  assert await guard(world, {}) == {"ok": True, "verdict": {"kind": "clear"}}
  assert world.detect_calls == [(SESSION, "company-1", TARGET, None)]


async def test_refuses_with_possible_duplicate_and_the_candidate_when_no_force_is_given(world: World) -> None:
  world.detected = CANDIDATE
  assert await guard(world, {}) == {"ok": False, "code": "TRANSACTION_BOOK_POSSIBLE_DUPLICATE", "details": {"candidate": CANDIDATE}}
  assert world.history == []


async def test_passes_the_same_batch_exclusions_through_to_the_detector(world: World) -> None:
  exclude = {"excludeTransactionIds": ["tx-a"], "excludeJournalEntryIds": ["je-a"]}
  await guard(world, {}, exclude=exclude)
  assert world.detect_calls == [(SESSION, "company-1", TARGET, exclude)]


@pytest.mark.parametrize(
  ("label", "binding"),
  [("journal entry id", {"expected_duplicate_journal_entry_id": SIBLING_JE}), ("transaction id", {"expected_duplicate_transaction_id": SIBLING_TX})],
)
async def test_honours_force_bound_by_the_id_and_records_the_dismissal(world: World, label: str, binding: dict[str, Any]) -> None:
  world.detected = CANDIDATE

  verdict = await guard(world, {"force": True, **binding}, via="api_force")

  assert verdict == FORCED, label
  (evt,) = world.history
  assert (evt.company_id, evt.correlation_id, evt.aggregate_type, evt.aggregate_id, evt.event_type) == (
    "company-1",
    TX_ID,
    "BankTransaction",
    TX_ID,
    "BankTransactionDuplicateDismissed",
  )
  assert evt.payload == {
    "transaction_id": TX_ID,
    "dismissed_transaction_id": SIBLING_TX,
    "dismissed_journal_entry_id": SIBLING_JE,
    "amount_ore": -34950,
    "dismissed_currency": None,
    "dismissed_amount_in_currency": None,
    "entry_date": "2026-05-12",
    "amount_verified": True,
    "unverified_reason": None,
    "via": "api_force",
  }
  assert evt.actor == {"type": "user", "id": "user-1"}
  assert isinstance(evt.occurred_at, datetime)


async def test_omits_via_from_the_record_when_the_door_names_none(world: World) -> None:
  world.detected = CANDIDATE
  await guard(world, {"force": True, "expected_duplicate_journal_entry_id": SIBLING_JE})
  assert "via" not in world.history[0].payload


async def test_verifies_the_binding_but_writes_no_record_when_record_dismissal_is_false(world: World) -> None:
  world.detected = CANDIDATE
  verdict = await guard(world, {"force": True, "expected_duplicate_journal_entry_id": SIBLING_JE}, record_dismissal=False)
  assert verdict == FORCED
  assert world.history == []


async def test_refuses_a_force_bound_to_an_id_that_no_longer_matches_the_detected_candidate(world: World) -> None:
  world.detected = CANDIDATE
  verdict = await guard(world, {"force": True, "expected_duplicate_journal_entry_id": "33333333-3333-4333-8333-333333333333"})
  assert verdict == {
    "ok": False,
    "code": "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH",
    "details": {
      "expected_duplicate_transaction_id": None,
      "expected_duplicate_journal_entry_id": "33333333-3333-4333-8333-333333333333",
      "detected_transaction_id": SIBLING_TX,
      "detected_journal_entry_id": SIBLING_JE,
    },
  }
  assert world.history == []


async def test_refuses_a_force_when_the_candidate_is_gone_at_request_time(world: World) -> None:
  verdict = await guard(world, {"force": True, "expected_duplicate_journal_entry_id": SIBLING_JE})
  assert verdict["ok"] is False
  assert verdict["code"] == "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH"


async def test_fails_open_on_a_detection_error_without_force(world: World) -> None:
  world.detected = RuntimeError("statement timeout")
  assert await guard(world, {}) == {"ok": True, "verdict": {"kind": "detection_failed"}}
  assert [(level, message) for level, message, _ in world.log.calls] == [("warning", "booking-time duplicate detection failed (continuing)")]


async def test_fails_closed_on_a_detection_error_with_force(world: World) -> None:
  # The bypass cannot be re-verified.
  world.detected = RuntimeError("statement timeout")
  verdict = await guard(world, {"force": True, "expected_duplicate_journal_entry_id": SIBLING_JE})
  assert verdict == {"ok": False, "code": "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH", "details": {"detection_failed": True}}


async def test_still_honours_the_force_when_the_behandlingshistorik_write_fails(world: World) -> None:
  world.detected = CANDIDATE
  world.history_error = RuntimeError("service role down")
  verdict = await guard(world, {"force": True, "expected_duplicate_journal_entry_id": SIBLING_JE})
  assert verdict == FORCED
  assert any(level == "error" for level, _, _ in world.log.calls)
