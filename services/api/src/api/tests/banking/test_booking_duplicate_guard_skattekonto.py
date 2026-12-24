"""Port of src/lib/transactions/__tests__/booking-duplicate-guard.skattekonto.test.ts (8): the skattekonto half of the
booking guard (api.transactions.booking_duplicate_guard, issue #50) runs once the categorize door knows its kontering.
It shares the bank-line halves' code and override, so a force reviewed on its candidate passes the first call (deferred)
and is bound by the second. The detectors and the behandlingshistorik append are faked, as the TS stubbed them.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.audit.processing_history import AppendEventInput
from api.tests.banking.test_booking_duplicate_guard import Log
from api.transactions import booking_duplicate, skattekonto_tax_double
from api.transactions.booking_duplicate_guard import run_booking_duplicate_guard, run_skattekonto_tax_guard

pytestmark = pytest.mark.asyncio

SESSION: Any = object()
TARGET = {"id": "tx-1", "date": "2026-07-10", "amount": -12225, "currency": "SEK"}
TAX_CANDIDATE: dict[str, Any] = {
  "transaction_id": None,
  "journal_entry_id": "je-moms",
  "voucher_label": "A12",
  "entry_date": "2026-07-12",
  "description": None,
  "amount": 12225,
  "account_number": None,
  "currency": None,
  "amount_in_currency": None,
  "amount_verified": True,
  "unverified_reason": None,
  "skattekonto": {"tax_account": "2650", "skattekonto_account": "1630"},
}


class World:
  def __init__(self) -> None:
    self.bank: Any = None
    self.tax: Any = None
    self.plausible = False
    self.plausible_calls: list[tuple[Any, ...]] = []
    self.history: list[AppendEventInput] = []
    self.log: Any = Log()

  async def guard(self, override: dict[str, Any], **opts: Any) -> dict[str, Any]:
    return await run_booking_duplicate_guard(SESSION, "c1", "u1", TARGET, override, self.log, **opts)

  async def tax_guard(self, override: dict[str, Any], **opts: Any) -> dict[str, Any]:
    return await run_skattekonto_tax_guard(SESSION, "c1", "u1", TARGET, override, self.log, **opts)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
  w = World()

  async def detect_bank(*_a: Any) -> Any:
    return w.bank

  async def detect_tax(*_a: Any) -> Any:
    return w.tax

  async def plausible(*args: Any) -> bool:
    w.plausible_calls.append(args)
    return w.plausible

  async def append(_session: Any, evt: AppendEventInput) -> UUID:
    w.history.append(evt)
    return uuid4()

  monkeypatch.setattr(booking_duplicate, "detect_booking_duplicate", detect_bank)
  monkeypatch.setattr(booking_duplicate, "append_processing_history_with_session", append)
  monkeypatch.setattr(skattekonto_tax_double, "detect_skattekonto_tax_double", detect_tax)
  monkeypatch.setattr(skattekonto_tax_double, "is_skattekonto_tax_candidate_for", plausible)
  return w


class TestAForceOnTheSkattekontoCandidate:
  async def test_is_deferred_when_no_bank_line_candidate_exists_and_the_verifikat_can_be_one(self, world: World) -> None:
    world.plausible = True
    result = await world.guard({"force": True, "expected_duplicate_journal_entry_id": "je-moms"}, defer_force_to_skattekonto=True)
    assert result == {"ok": True, "verdict": {"kind": "clear"}, "deferredForce": "je-moms"}
    assert world.plausible_calls == [(SESSION, "c1", "2026-07-10", "je-moms")]
    assert world.history == []

  async def test_is_still_refused_when_the_verifikat_cannot_be_a_skattekonto_candidate(self, world: World) -> None:
    result = await world.guard({"force": True, "expected_duplicate_journal_entry_id": "je-guess"}, defer_force_to_skattekonto=True)
    assert (result["ok"], result["code"]) == (False, "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH")

  async def test_never_defers_without_the_option_or_when_a_bank_line_candidate_exists(self, world: World) -> None:
    world.plausible = True
    force = {"force": True, "expected_duplicate_journal_entry_id": "je-moms"}
    without = await world.guard(force)
    assert (without["ok"], without["code"]) == (False, "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH")
    assert world.plausible_calls == []

    world.bank = {**{k: v for k, v in TAX_CANDIDATE.items() if k != "skattekonto"}, "journal_entry_id": "je-twin", "transaction_id": "tx-twin"}
    twin = await world.guard(force, defer_force_to_skattekonto=True)
    assert (twin["ok"], twin["code"]) == (False, "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH")


class TestRunSkattekontoTaxGuard:
  async def test_refuses_a_candidate_with_the_shared_duplicate_code(self, world: World) -> None:
    world.tax = TAX_CANDIDATE
    assert await world.tax_guard({}) == {"ok": False, "code": "TRANSACTION_BOOK_POSSIBLE_DUPLICATE", "details": {"candidate": TAX_CANDIDATE}}

  async def test_lets_the_booking_through_with_no_verdict_when_nothing_is_found(self, world: World) -> None:
    assert await world.tax_guard({}) == {"ok": True, "verdict": None}

  async def test_binds_a_deferred_force_to_exactly_the_re_detected_verifikat_and_records_the_dismissal(self, world: World) -> None:
    world.tax = TAX_CANDIDATE
    result = await world.tax_guard({}, deferred_force="je-moms", via="api_force")
    assert result == {"ok": True, "verdict": {"kind": "forced", "journal_entry_id": "je-moms", "transaction_id": None}}
    (evt,) = world.history
    assert evt.event_type == "BankTransactionDuplicateDismissed"
    assert (evt.payload["dismissed_journal_entry_id"], evt.payload["amount_ore"], evt.payload["via"]) == ("je-moms", 1222500, "api_force")

  async def test_refuses_a_deferred_force_the_half_no_longer_detects(self, world: World) -> None:
    gone = await world.tax_guard({}, deferred_force="je-moms")
    assert (gone["ok"], gone["code"]) == (False, "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH")
    assert (gone["details"]["expected_duplicate_journal_entry_id"], gone["details"]["detected_journal_entry_id"]) == ("je-moms", None)
    world.tax = {**TAX_CANDIDATE, "journal_entry_id": "je-other"}
    other = await world.tax_guard({}, deferred_force="je-moms")
    assert (other["ok"], other["code"]) == (False, "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH")
    assert world.history == []

  async def test_books_over_a_candidate_on_allow_duplicate_with_the_record_on_a_live_call_only(self, world: World) -> None:
    world.tax = TAX_CANDIDATE
    live = await world.tax_guard({"allow_duplicate": True})
    assert live == {"ok": True, "verdict": {"kind": "allowed", "journal_entry_id": "je-moms", "transaction_id": None}}
    (evt,) = world.history
    assert (evt.payload["via"], evt.payload["dismissed_journal_entry_id"]) == ("allow_duplicate", "je-moms")

    world.history.clear()
    assert await world.tax_guard({"allow_duplicate": True}, record_dismissal=False) == {"ok": True, "verdict": None}
    assert world.history == []
