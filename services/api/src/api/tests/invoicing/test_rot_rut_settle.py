"""Port of src/lib/invoices/__tests__/rot-rut-settle.test.ts (29): settle_rot_rut_payout_request,
settle_rot_rut_payout_request_set and attach_rot_rut_payout_voucher over real begäran, item, bank-row and verifikat rows.

The TS mocked the voucher writers (createRotRutPayoutEntry / createRotRutPayoutSetEntry), logMatchEvent,
clearSettledInvoiceSuggestions, propagateUnderlagForBookedTransaction and getPayoutOreRounding, and queued every
Supabase answer. Here those collaborators are recording fakes (a writer posts a real 1930/1513 verifikat, which the
foreign keys need) and the rest is the database: a queued CAS that "matched 0 rows" is a competing write the fake
writer makes while "booking", and where the TS asserted the update it captured, the case reads the row back.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import rot_rut_entries
from api.invoices import rot_rut_settle
from api.invoices.rot_rut_payout_recognition import PayoutRecognition, PayoutRecognitionResult
from api.invoices.rot_rut_settle import attach_rot_rut_payout_voucher, settle_rot_rut_payout_request, settle_rot_rut_payout_request_set
from api.models.user import User
from api.tests.fixtures.pg import insert_transaction
from api.tests.invoicing.conftest import insert_invoice
from api.tests.ledger.conftest import insert_entry, insert_period
from api.transactions import inbox_underlag
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REQUEST_ID = "22222222-2222-4222-8222-222222222222"
REQUEST_ID_2 = "33333333-3333-4333-8333-333333333333"


@dataclass
class World:
  session: AsyncSession
  company: UUID
  user: User
  period: UUID
  entry_calls: list[dict[str, Any]] = field(default_factory=list)
  set_calls: list[dict[str, Any]] = field(default_factory=list)
  ore_calls: list[tuple[Any, ...]] = field(default_factory=list)
  match_events: list[tuple[Any, ...]] = field(default_factory=list)
  cleared: list[tuple[Any, ...]] = field(default_factory=list)
  # Each payout's posting context (what the settle saw), and what getPayoutRecognition answers.
  postings: list[dict[str, Any]] = field(default_factory=list)
  recognition: PayoutRecognitionResult = field(default_factory=PayoutRecognitionResult)
  recognition_calls: list[tuple[Any, ...]] = field(default_factory=list)
  # What the writer does: "post" a verifikat, or raise this exception.
  entry_failure: Exception | None = None
  # A competing write made while the voucher is "booked" (the TS's CAS that matched 0 rows).
  during_booking: Callable[[], Awaitable[None]] | None = None
  ore: dict[str, Any] = field(default_factory=lambda: {"rounding": 0, "invoiceCount": 0})

  async def voucher(self, amount: Any = 3000) -> str:
    entry, _ = await insert_entry(
      self.session,
      self.company,
      self.user.id,
      self.period,
      [("1930", Decimal(str(amount)), 0), ("1513", 0, Decimal(str(amount)))],
      entry_date=date(2026, 7, 10),
    )
    return str(entry)

  async def request(self, request_id: str = REQUEST_ID, **columns: Any) -> str:
    """makeRequestRow: a submitted ROT begäran of 3 000 kr named 'ROT 2026-07'."""
    values: dict[str, Any] = {
      "id": UUID(request_id),
      "company_id": self.company,
      "user_id": self.user.id,
      "name": "ROT 2026-07",
      "deduction_type": "rot",
      "status": "submitted",
      "requested_total": 3000,
      "file_name": "begaran.xml",
      **columns,
    }
    await self.session.execute(text(f"INSERT INTO rot_rut_payout_requests ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
    return request_id

  async def second_request(self, **columns: Any) -> str:
    """makeSecondRequestRow: a submitted RUT begäran of 2 250 kr named 'RUT 2026-07'."""
    return await self.request(REQUEST_ID_2, **{"name": "RUT 2026-07", "deduction_type": "rut", "requested_total": 2250, **columns})

  async def item(self, request_id: str, amount: int) -> UUID:
    invoice_id = await insert_invoice(self.session, self.company, self.user.id, status="paid", invoice_number=f"F-{uuid4().hex[:6]}", deduction_total=amount)
    item_id = uuid4()
    await self.session.execute(
      text("INSERT INTO rot_rut_payout_request_items (id, request_id, invoice_id, requested_amount) VALUES (:id, :r, :i, :a)"),
      {"id": item_id, "r": UUID(request_id), "i": invoice_id, "a": amount},
    )
    return item_id

  async def bank_row(self, journal_entry_id: str | None = None) -> str:
    tx = await insert_transaction(
      self.session,
      self.company,
      self.user.id,
      amount=3000,
      transaction_date=date(2026, 7, 10),
      journal_entry_id=UUID(journal_entry_id) if journal_entry_id else None,
    )
    await self.session.execute(text("UPDATE transactions SET potential_rot_rut_payout_request_id = :r WHERE id = :t"), {"r": UUID(REQUEST_ID), "t": tx})
    return str(tx)

  async def settle_competing(self, request_id: str) -> None:
    """Another settle attaches its own voucher to `request_id` first."""
    other = await self.voucher()
    await self.session.execute(
      text("UPDATE rot_rut_payout_requests SET settlement_journal_entry_id = :je WHERE id = :id"), {"je": UUID(other), "id": UUID(request_id)}
    )

  async def request_row(self, request_id: str = REQUEST_ID) -> dict[str, Any]:
    return dict((await self.session.execute(text("SELECT * FROM rot_rut_payout_requests WHERE id = :id"), {"id": UUID(request_id)})).mappings().one())

  async def tx_row(self, tx: str) -> dict[str, Any]:
    return dict((await self.session.execute(text("SELECT * FROM transactions WHERE id = :id"), {"id": UUID(tx)})).mappings().one())

  async def decided_amount(self, item_id: UUID) -> Any:
    return await self.session.scalar(text("SELECT decided_amount FROM rot_rut_payout_request_items WHERE id = :id"), {"id": item_id})


@pytest_asyncio.fixture
async def w(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  world = World(session, company, user, await insert_period(session, company, user.id))

  async def book(params: dict[str, Any], calls: list[dict[str, Any]], amount: Any) -> dict[str, Any]:
    calls.append(params)
    if world.entry_failure is not None:
      raise world.entry_failure
    entry_id = await world.voucher(amount)
    if world.during_booking is not None:
      await world.during_booking()
    return {"id": entry_id}

  async def create_entry(_session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any], posting: Any) -> dict[str, Any]:
    assert (company_id, user_id) == (company, user.id)
    world.postings.append(posting())
    return await book(params, world.entry_calls, params["amount"])

  async def create_set_entry(_session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any], posting: Any) -> dict[str, Any]:
    assert (company_id, user_id) == (company, user.id)
    world.postings.append(posting())
    return await book(params, world.set_calls, sum(leg["amount"] for leg in params["legs"]))

  async def ore_rounding(_session: AsyncSession, company_id: Any, request: dict[str, Any], paid_amount: float) -> dict[str, Any]:
    world.ore_calls.append((company_id, request, paid_amount))
    return dict(world.ore)

  async def payout_recognition(_session: AsyncSession, company_id: Any, request: dict[str, Any], amount: float, payment_date: str) -> PayoutRecognitionResult:
    world.recognition_calls.append((company_id, str(request["id"]), amount, payment_date))
    return world.recognition

  async def log_match_event(_session: AsyncSession, user_id: Any, transaction_id: Any, action: str, opts: Any = None) -> None:
    world.match_events.append((user_id, transaction_id, action, opts))

  async def clear(_session: AsyncSession, company_id: Any, kind: str, target_id: Any, options: Any = None) -> None:
    world.cleared.append((company_id, kind, target_id, options))

  async def propagate(*_args: Any) -> None:
    return None

  monkeypatch.setattr(rot_rut_entries, "create_rot_rut_payout_entry", create_entry)
  monkeypatch.setattr(rot_rut_entries, "create_rot_rut_payout_set_entry", create_set_entry)
  monkeypatch.setattr(rot_rut_settle, "get_payout_ore_rounding", ore_rounding)
  # Which invoices take kontantmetodens second step is test_rot_rut_payout_recognition.py's.
  monkeypatch.setattr(rot_rut_settle, "get_payout_recognition", payout_recognition)
  monkeypatch.setattr(rot_rut_settle, "log_match_event", log_match_event)
  monkeypatch.setattr(rot_rut_settle, "clear_settled_invoice_suggestions", clear)
  monkeypatch.setattr(inbox_underlag, "propagate_underlag_for_booked_transaction", propagate)
  return world


async def settle(w: World, **params: Any) -> dict[str, Any]:
  return await settle_rot_rut_payout_request(w.session, w.user.id, w.company, {"requestId": REQUEST_ID, "paymentDate": "2026-07-10", **params})


class TestPayoutRecognition:
  """Kontantmetoden: the payout books the deduction share it recognises."""

  RECOGNITION = PayoutRecognition(
    amount=Decimal(3000),
    lines=[
      {"account_number": "3001", "debit_amount": 0, "credit_amount": 2400, "line_description": "Försäljning faktura 1042, ROT-avdrag"},
      {"account_number": "2611", "debit_amount": 0, "credit_amount": 600, "line_description": "Utgående moms 25% faktura 1042, ROT-avdrag"},
    ],
    invoices=[{"invoiceId": "inv-1", "paid": Decimal(3000)}],
  )

  async def test_hands_the_recognition_to_the_voucher_writer_for_the_payment_date(self, w: World) -> None:
    w.recognition = PayoutRecognitionResult(recognition=self.RECOGNITION)
    await w.request()
    assert (await settle(w))["ok"] is True
    assert w.recognition_calls == [(w.company, REQUEST_ID, 3000, "2026-07-10")]
    [params] = w.entry_calls
    assert (params["amount"], params["recognition"]) == (3000, {"amount": 3000, "lines": self.RECOGNITION.lines})
    assert w.postings == [{"link_basis": {"link_basis": "user_created", "link_evidence": None}, "bank_line": False}]

  async def test_refuses_before_booking_when_the_per_invoice_split_is_unknown(self, w: World) -> None:
    w.recognition = PayoutRecognitionResult(code="ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN", details={"request_id": REQUEST_ID})
    refusal = {"ok": False, "kind": "code", "code": "ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN", "details": {"request_id": REQUEST_ID}}
    await w.request()
    assert await settle(w) == refusal
    await w.second_request()
    assert await settle_set(w) == refusal
    assert (w.entry_calls, w.set_calls) == ([], [])


class TestSettleRotRutPayoutRequest:
  async def test_refuses_a_date_ahead_of_today_typed_by_hand_before_anything_is_read_or_booked(self, w: World) -> None:
    # No begäran exists: a read would have answered ROT_RUT_REQUEST_NOT_FOUND.
    outcome = await settle(w, paymentDate="2099-01-01", amount=3000)
    assert (outcome["ok"], outcome["kind"], outcome["code"]) == (False, "code", "PAYMENT_DATE_IN_FUTURE")
    assert w.entry_calls == []

  async def test_does_not_judge_a_bank_row_its_date_is_the_banks_fact(self, w: World) -> None:
    await w.request()
    tx = await w.bank_row()
    assert (await settle(w, paymentDate="2099-01-01", amount=3000, bankAccount="1930", transactionId=tx))["ok"] is True

  async def test_returns_rot_rut_request_not_found_for_an_unknown_request(self, w: World) -> None:
    assert await settle(w) == {"ok": False, "kind": "code", "code": "ROT_RUT_REQUEST_NOT_FOUND"}
    assert w.entry_calls == []

  async def test_refuses_an_already_settled_or_cancelled_request_before_booking_anything(self, w: World) -> None:
    await w.request(status="paid", decided_total=3000, settlement_journal_entry_id=UUID(await w.voucher()))
    settled = await settle(w)
    assert settled["ok"] is False
    assert settled["code"] == "ROT_RUT_SETTLE_INVALID_STATE"

    await w.session.execute(
      text("UPDATE rot_rut_payout_requests SET status = 'cancelled', settlement_journal_entry_id = NULL, decided_total = NULL WHERE id = :id"),
      {"id": UUID(REQUEST_ID)},
    )
    cancelled = await settle(w)
    assert (cancelled["ok"], cancelled["code"]) == (False, "ROT_RUT_SETTLE_INVALID_STATE")
    assert w.entry_calls == []

  async def test_refuses_a_partial_payout_when_no_beslut_is_recorded(self, w: World) -> None:
    await w.request()
    outcome = await settle(w, amount=2500)
    assert (outcome["ok"], outcome["code"]) == (False, "ROT_RUT_SETTLE_INVALID_STATE")
    assert w.entry_calls == []

  async def test_refuses_a_payout_above_the_requested_or_decided_amount_before_booking(self, w: World) -> None:
    await w.request()
    assert await settle(w, amount=12500) == {
      "ok": False,
      "kind": "code",
      "code": "ROT_RUT_SETTLE_AMOUNT_EXCEEDS",
      "details": {"amount": 12500, "expected_amount": 3000, "status": "submitted"},
    }
    # With a beslut recorded, the beslut is the ceiling.
    await w.session.execute(text("UPDATE rot_rut_payout_requests SET decided_total = 2500 WHERE id = :id"), {"id": UUID(REQUEST_ID)})
    over_decided = await settle(w, amount=3000)
    assert (over_decided["ok"], over_decided["code"]) == (False, "ROT_RUT_SETTLE_AMOUNT_EXCEEDS")
    assert w.entry_calls == []

  async def test_reports_rot_rut_settle_race_when_another_settle_attached_first_keeping_the_voucher(self, w: World) -> None:
    await w.request()
    tx = await w.bank_row()
    w.during_booking = lambda: w.settle_competing(REQUEST_ID)
    outcome = await settle(w, transactionId=tx)
    [booked] = w.entry_calls
    assert outcome["kind"] == "code"
    journal_entry_id = outcome["details"]["journal_entry_id"]
    assert outcome == {"ok": False, "kind": "code", "code": "ROT_RUT_SETTLE_RACE", "details": {"journal_entry_id": journal_entry_id, "request_id": REQUEST_ID}}
    # The voucher stands (immutable), and the request keeps the competitor's.
    assert await w.session.scalar(text("SELECT status FROM journal_entries WHERE id = :id"), {"id": UUID(journal_entry_id)}) == "posted"
    assert str((await w.request_row())["settlement_journal_entry_id"]) != journal_entry_id
    assert booked["amount"] == 3000
    # The loser never touches the bank row.
    assert (await w.tx_row(tx))["journal_entry_id"] is None

  async def test_locks_the_link_on_a_stale_pointer_when_the_route_passes_one(self, w: World) -> None:
    # issue #988 rows: the bank row still points at a reversed verifikat.
    await w.request()
    reversed_entry = await w.voucher()
    tx = await w.bank_row(reversed_entry)
    outcome = await settle(w, amount=3000, transactionId=tx, previousJournalEntryId=reversed_entry)
    assert outcome["ok"] is True
    assert str((await w.tx_row(tx))["journal_entry_id"]) == outcome["journalEntryId"]

  async def test_books_the_voucher_completes_the_request_and_mirrors_decided_amount_headless(self, w: World) -> None:
    await w.request()
    item = await w.item(REQUEST_ID, 3000)
    outcome = await settle(w, bankAccount="1920")
    assert {k: outcome[k] for k in ("ok", "amount", "fullyPaid")} == {"ok": True, "amount": 3000, "fullyPaid": True}
    journal_entry_id = outcome["journalEntryId"]
    [params] = w.entry_calls
    assert {k: params[k] for k in ("requestId", "amount", "paymentDate", "bankAccount")} == {
      "requestId": REQUEST_ID,
      "amount": 3000,
      "paymentDate": "2026-07-10",
      "bankAccount": "1920",
    }
    row = await w.request_row()
    assert (str(row["settlement_journal_entry_id"]), row["status"], row["decided_total"]) == (journal_entry_id, "paid", Decimal(3000))
    assert await w.decided_amount(item) == Decimal(3000)
    # No transaction was passed: no bank row was written and no match event logged.
    assert w.match_events == []
    assert w.cleared == [(w.company, "rot_rut_payout_request", REQUEST_ID, {"exceptTransactionId": None})]

  async def test_links_the_bank_transaction_to_the_settlement_voucher_and_clears_its_hints(self, w: World) -> None:
    await w.request()
    tx = await w.bank_row()
    outcome = await settle(w, amount=3000, bankAccount="1930", transactionId=tx)
    assert outcome["ok"] is True
    journal_entry_id = outcome["journalEntryId"]
    row = await w.tx_row(tx)
    assert {
      k: row[k]
      for k in (
        "is_business",
        "category",
        "potential_invoice_id",
        "potential_supplier_invoice_id",
        "potential_rot_rut_payout_request_id",
        "reconciliation_method",
        "link_basis",
        "link_evidence",
      )
    } == {
      "is_business": True,
      "category": "income_other",
      "potential_invoice_id": None,
      "potential_supplier_invoice_id": None,
      "potential_rot_rut_payout_request_id": None,
      "reconciliation_method": None,
      "link_basis": "user_confirmed",
      "link_evidence": None,
    }
    assert str(row["journal_entry_id"]) == journal_entry_id
    [(user_id, tx_id, action, opts)] = w.match_events
    assert (user_id, tx_id, action, opts["matchMethod"]) == (w.user.id, tx, "matched", "rot_rut_payout_manual_confirm")
    assert opts["newState"]["journal_entry_id"] == journal_entry_id
    assert opts["newState"]["rot_rut_payout_request_id"] == REQUEST_ID
    assert w.postings == [{"link_basis": {"link_basis": "user_confirmed", "link_evidence": None}, "bank_line": True}]
    assert w.cleared == [(w.company, "rot_rut_payout_request", REQUEST_ID, {"exceptTransactionId": tx})]

  async def test_reports_rot_rut_match_tx_link_failed_when_the_optimistic_lock_loses_keeping_the_voucher(self, w: World) -> None:
    await w.request()
    # Someone booked the row meanwhile: its pointer is no longer free.
    tx = await w.bank_row(await w.voucher())
    outcome = await settle(w, amount=3000, transactionId=tx)
    journal_entry_id = outcome["details"]["journal_entry_id"]
    assert outcome == {
      "ok": False,
      "kind": "code",
      "code": "ROT_RUT_MATCH_TX_LINK_FAILED",
      "details": {"journal_entry_id": journal_entry_id, "request_id": REQUEST_ID},
    }
    assert str((await w.request_row())["settlement_journal_entry_id"]) == journal_entry_id
    assert w.match_events == []

  async def test_records_a_partial_payout_as_partially_paid_once_a_beslut_exists(self, w: World) -> None:
    decided_at = datetime(2026, 7, 1, tzinfo=UTC)
    await w.request(decided_total=2500, decided_at=decided_at)
    item = await w.item(REQUEST_ID, 3000)
    outcome = await settle(w, amount=2500)
    assert {k: outcome[k] for k in ("ok", "amount", "fullyPaid")} == {"ok": True, "amount": 2500, "fullyPaid": False}
    row = await w.request_row()
    assert (str(row["settlement_journal_entry_id"]), row["status"], row["decided_total"], row["decided_at"]) == (
      outcome["journalEntryId"],
      "partially_paid",
      Decimal(2500),
      decided_at,
    )
    # No item mirror on a partial payout.
    assert await w.decided_amount(item) is None

  async def test_clears_the_ore_remainder_on_a_fully_paid_begaran(self, w: World) -> None:
    await w.request(requested_total=671)
    w.ore = {"rounding": 0.25, "invoiceCount": 1}
    outcome = await settle(w, amount=671)
    assert {k: outcome[k] for k in ("ok", "amount", "fullyPaid")} == {"ok": True, "amount": 671, "fullyPaid": True}
    [(company_id, request, paid_amount)] = w.ore_calls
    assert (company_id, request["id"], paid_amount) == (w.company, REQUEST_ID, 671)
    [params] = w.entry_calls
    assert (params["amount"], params["oreRounding"], params["invoiceCount"]) == (671, 0.25, 1)

  async def test_never_rounds_a_partial_payout_its_remainder_stays_on_1513(self, w: World) -> None:
    await w.request(decided_total=2500, decided_at=datetime(2026, 7, 1, tzinfo=UTC))
    await settle(w, amount=2500)
    assert w.ore_calls == []
    [params] = w.entry_calls
    assert (params["amount"], params["oreRounding"]) == (2500, 0)

  async def test_surfaces_an_engine_failure_as_a_raw_error_without_touching_the_request(self, w: World) -> None:
    await w.request()
    w.entry_failure = Exception("No open fiscal period")
    outcome = await settle(w)
    assert (outcome["ok"], outcome["kind"], outcome["stage"]) == (False, "error", "book")
    row = await w.request_row()
    assert (row["status"], row["settlement_journal_entry_id"], row["decided_total"]) == ("submitted", None, None)


# ── Bundled payout: several begäran paid in ONE transfer (#2239) ────────────────────────────────────────────────


async def settle_set(w: World, **params: Any) -> dict[str, Any]:
  return await settle_rot_rut_payout_request_set(
    w.session, w.user.id, w.company, {"requestIds": [REQUEST_ID, REQUEST_ID_2], "paymentDate": "2026-07-10", "amount": 5250, "bankAccount": "1930", **params}
  )


class TestSettleRotRutPayoutRequestSet:
  async def test_returns_rot_rut_request_not_found_naming_the_begaran_that_are_missing(self, w: World) -> None:
    await w.request()
    assert await settle_set(w) == {"ok": False, "kind": "code", "code": "ROT_RUT_REQUEST_NOT_FOUND", "details": {"request_ids": [REQUEST_ID_2]}}
    assert w.set_calls == []

  async def test_refuses_when_any_begaran_is_settled_or_cancelled_before_booking_anything(self, w: World) -> None:
    await w.request()
    await w.second_request(settlement_journal_entry_id=UUID(await w.voucher(2250)))
    outcome = await settle_set(w)
    assert (outcome["ok"], outcome["code"]) == (False, "ROT_RUT_SETTLE_INVALID_STATE")
    assert {k: outcome["details"][k] for k in ("request_id", "already_settled")} == {"request_id": REQUEST_ID_2, "already_settled": True}
    assert w.set_calls == []

  async def test_refuses_a_transfer_that_is_not_the_exact_sum_of_the_expected_payouts(self, w: World) -> None:
    await w.request()
    await w.second_request()
    assert await settle_set(w, amount=5000) == {
      "ok": False,
      "kind": "code",
      "code": "ROT_RUT_SETTLE_SET_AMOUNT",
      "details": {"amount": 5000, "expected_total": 5250, "request_ids": [REQUEST_ID, REQUEST_ID_2]},
    }
    assert w.set_calls == []
    assert [(await w.request_row(r))["status"] for r in (REQUEST_ID, REQUEST_ID_2)] == ["submitted", "submitted"]

  async def test_sums_against_the_recorded_beslut_not_the_requested_total(self, w: World) -> None:
    await w.request(decided_total=2500)
    await w.second_request()
    outcome = await settle_set(w)
    assert (outcome["code"], outcome["details"]["expected_total"]) == ("ROT_RUT_SETTLE_SET_AMOUNT", 4750)

  async def test_books_one_voucher_with_a_1513_leg_per_begaran_marks_every_begaran_paid_and_links_the_row(self, w: World) -> None:
    await w.request()
    await w.second_request()
    item = await w.item(REQUEST_ID, 3000)
    tx = await w.bank_row()
    outcome = await settle_set(w, transactionId=tx)
    assert (outcome["ok"], outcome["amount"]) == (True, 5250)
    journal_entry_id = outcome["journalEntryId"]
    assert [r["id"] for r in outcome["requests"]] == [REQUEST_ID, REQUEST_ID_2]
    assert w.set_calls == [
      {
        "paymentDate": "2026-07-10",
        "bankAccount": "1930",
        "legs": [
          {
            "requestId": REQUEST_ID,
            "requestName": "ROT 2026-07",
            "deductionType": "rot",
            "amount": 3000,
            "oreRounding": 0,
            "invoiceCount": 0,
            "recognition": None,
          },
          {
            "requestId": REQUEST_ID_2,
            "requestName": "RUT 2026-07",
            "deductionType": "rut",
            "amount": 2250,
            "oreRounding": 0,
            "invoiceCount": 0,
            "recognition": None,
          },
        ],
      }
    ]
    # The single-request writer is never used for a bundle.
    assert w.entry_calls == []
    for request_id in (REQUEST_ID, REQUEST_ID_2):
      row = await w.request_row(request_id)
      assert (str(row["settlement_journal_entry_id"]), row["status"]) == (journal_entry_id, "paid")
    assert await w.decided_amount(item) == Decimal(3000)
    row = await w.tx_row(tx)
    assert (str(row["journal_entry_id"]), row["is_business"], row["category"], row["potential_rot_rut_payout_request_id"]) == (
      journal_entry_id,
      True,
      "income_other",
      None,
    )
    [(user_id, tx_id, action, opts)] = w.match_events
    assert (user_id, tx_id, action, opts["matchMethod"]) == (w.user.id, tx, "matched", "rot_rut_payout_manual_confirm")
    assert (opts["newState"]["journal_entry_id"], opts["newState"]["rot_rut_payout_request_ids"]) == (journal_entry_id, [REQUEST_ID, REQUEST_ID_2])
    assert len(w.cleared) == 2
    assert (w.company, "rot_rut_payout_request", REQUEST_ID_2, {"exceptTransactionId": tx}) in w.cleared

  async def test_reports_rot_rut_settle_race_with_the_begaran_that_did_attach_when_a_later_lock_loses(self, w: World) -> None:
    await w.request()
    await w.second_request()
    tx = await w.bank_row()
    w.during_booking = lambda: w.settle_competing(REQUEST_ID_2)
    outcome = await settle_set(w, transactionId=tx)
    journal_entry_id = outcome["details"]["journal_entry_id"]
    assert outcome == {
      "ok": False,
      "kind": "code",
      "code": "ROT_RUT_SETTLE_RACE",
      "details": {"journal_entry_id": journal_entry_id, "request_id": REQUEST_ID_2, "settled_request_ids": [REQUEST_ID]},
    }
    # The loser never touches the bank row.
    assert (await w.tx_row(tx))["journal_entry_id"] is None

  async def test_reports_rot_rut_match_tx_link_failed_when_the_optimistic_lock_loses_keeping_the_voucher(self, w: World) -> None:
    await w.request()
    await w.second_request()
    tx = await w.bank_row(await w.voucher())
    outcome = await settle_set(w, transactionId=tx)
    journal_entry_id = outcome["details"]["journal_entry_id"]
    assert outcome == {
      "ok": False,
      "kind": "code",
      "code": "ROT_RUT_MATCH_TX_LINK_FAILED",
      "details": {"journal_entry_id": journal_entry_id, "request_ids": [REQUEST_ID, REQUEST_ID_2]},
    }
    assert w.match_events == []

  async def test_leaves_a_partially_decided_begaran_partially_paid_and_un_mirrored_inside_a_bundle(self, w: World) -> None:
    # Skatteverket decided 2 500 of the 3 000 requested on the first begäran: the bundle is 2 500 + 2 250 = 4 750.
    await w.request(decided_total=2500, decided_at=datetime(2026, 7, 1, tzinfo=UTC))
    await w.second_request()
    first_item = await w.item(REQUEST_ID, 3000)
    second_item = await w.item(REQUEST_ID_2, 2250)
    outcome = await settle_set(w, amount=4750)
    assert (outcome["ok"], outcome["amount"]) == (True, 4750)
    assert [r["status"] for r in outcome["requests"]] == ["partially_paid", "paid"]
    [params] = w.set_calls
    assert [(leg["requestId"], leg["amount"]) for leg in params["legs"]] == [(REQUEST_ID, 2500), (REQUEST_ID_2, 2250)]
    first, second = await w.request_row(REQUEST_ID), await w.request_row(REQUEST_ID_2)
    assert (first["status"], first["decided_total"]) == ("partially_paid", Decimal(2500))
    assert (second["status"], second["decided_total"]) == ("paid", Decimal(2250))
    # Only the fully paid begäran mirrors requested_amount onto its items.
    assert (await w.decided_amount(first_item), await w.decided_amount(second_item)) == (None, Decimal(2250))
    # Both carry a voucher now, so both retire their sibling hints.
    assert len(w.cleared) == 2

  async def test_rounds_only_the_fully_paid_leg_of_a_bundle_with_a_reduced_beslut(self, w: World) -> None:
    await w.request(decided_total=2500, decided_at=datetime(2026, 7, 1, tzinfo=UTC))
    await w.second_request()
    w.ore = {"rounding": 0.75, "invoiceCount": 1}
    await settle_set(w, amount=4750)
    [(company_id, request, paid_amount)] = w.ore_calls
    assert (company_id, request["id"], paid_amount) == (w.company, REQUEST_ID_2, 2250)
    [params] = w.set_calls
    assert [(leg["requestId"], leg["amount"], leg["oreRounding"]) for leg in params["legs"]] == [(REQUEST_ID, 2500, 0), (REQUEST_ID_2, 2250, 0.75)]

  async def test_surfaces_an_engine_failure_as_a_raw_error_without_touching_any_request(self, w: World) -> None:
    await w.request()
    await w.second_request()
    w.entry_failure = Exception("No open fiscal period")
    outcome = await settle_set(w)
    assert (outcome["ok"], outcome["kind"], outcome["stage"]) == (False, "error", "book")
    assert [(await w.request_row(r))["settlement_journal_entry_id"] for r in (REQUEST_ID, REQUEST_ID_2)] == [None, None]


class TestAttachRotRutPayoutVoucher:
  """Issue #93: a set-off on the skattekonto is the payout, booked by the skattekonto booking with the payout's lines;
  this points the begäran at it with the settle's own writes."""

  @staticmethod
  async def attach(w: World, journal_entry_id: str) -> dict[str, Any]:
    return await attach_rot_rut_payout_voucher(w.session, w.company, {"requestId": REQUEST_ID, "journalEntryId": journal_entry_id, "amount": 3000})

  async def test_settles_the_begaran_on_the_verifikat_mirrors_a_full_payout_and_clears_hints(self, w: World) -> None:
    await w.request()
    item = await w.item(REQUEST_ID, 3000)
    voucher = await w.voucher()
    outcome = await self.attach(w, voucher)
    assert (outcome["ok"], outcome["fullyPaid"], outcome["request"]["status"]) == (True, True, "paid")
    row = await w.request_row()
    assert (str(row["settlement_journal_entry_id"]), row["status"], row["decided_total"]) == (voucher, "paid", Decimal(3000))
    assert row["decided_at"] is not None
    assert await w.decided_amount(item) == Decimal(3000)
    assert w.cleared == [(w.company, "rot_rut_payout_request", REQUEST_ID, {"exceptTransactionId": None})]

  async def test_refuses_a_begaran_that_is_already_settled_or_lost_the_cas_and_one_not_found(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    voucher = await w.voucher()
    assert await self.attach(w, voucher) == {"ok": False, "kind": "code", "code": "ROT_RUT_REQUEST_NOT_FOUND"}

    await w.request()
    # Another settle attaches between the read and the CAS.
    settleable = rot_rut_settle._attach_settlement_voucher

    async def after_a_competing_settle(*args: Any) -> Any:
      await w.settle_competing(REQUEST_ID)
      return await settleable(*args)

    with monkeypatch.context() as patched:
      patched.setattr(rot_rut_settle, "_attach_settlement_voucher", after_a_competing_settle)
      assert await self.attach(w, voucher) == {"ok": False, "kind": "code", "code": "ROT_RUT_SETTLE_RACE"}
    assert str((await w.request_row())["settlement_journal_entry_id"]) != voucher

    assert await self.attach(w, voucher) == {"ok": False, "kind": "code", "code": "ROT_RUT_SETTLE_INVALID_STATE"}
    assert (w.entry_calls, w.cleared) == ([], [])
