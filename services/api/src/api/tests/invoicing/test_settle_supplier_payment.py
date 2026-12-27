"""Port of src/lib/invoices/__tests__/settle-supplier-payment.test.ts (28; the it.each counted once): "Markera som betald"
for a supplier invoice, the one definition behind the dashboard POST, its preview and the v1 POST. Each door keeps its own
test that it still asks (tests/purchasing/test_supplier_invoice_mark_paid_*.py).

The invoice, its settings, periods, bank payment order and cash accounts are rows, and the payment row, the compare-and-set
and the cancelled voucher are read back from the database. The generators, the detector, the recorder, the suggestion
cleanup, the anchor and the event bus are `Pay` seams (tests/purchasing/mark_paid_fakes); the registration is a fake where
a case scripts it. A lost race is a payment made while the voucher is booked, and a refused statement is conftest's `refuse`.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
import structlog
from api.bookkeeping import supplier_invoice_entries
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_row
from api.invoices.settle_supplier_payment import book_supplier_settlement, plan_supplier_settlement, supplier_settlement_input
from api.supplier_invoices import registration_first
from api.tests.banking.categorize_fakes import set_settings
from api.tests.fixtures.pg import insert_cash_account, insert_fiscal_period
from api.tests.invoicing.conftest import refuse
from api.tests.purchasing.mark_paid_fakes import Pay, pay, registration_voucher
from api.tests.purchasing.si_fakes import insert_payment_order, insert_si
from sqlalchemy import text

__all__ = ["pay"]

DAY = "2026-05-12"


class World:
  def __init__(self, pay: Pay) -> None:
    self.pay, self.session, self.company, self.user = pay, pay.session, pay.company, pay.user
    self.actor = {"user_id": str(pay.user.id), "actor_type": "user"}
    self.ctx = OperationContext(session=pay.session, company_id=pay.company, user_id=pay.user.id, log=structlog.get_logger("test"))

  async def read(self, si: str) -> dict[str, Any]:
    row = await self.session.execute(
      text("""
        SELECT si.*, (SELECT row_to_json(s) FROM suppliers s WHERE s.id = si.supplier_id) AS supplier, '[]'::json AS items
          FROM supplier_invoices si WHERE si.id = CAST(:id AS uuid)
      """),
      {"id": si},
    )
    return pg_row(row.mappings().one())

  async def invoice(self, *, booked: bool = True, **columns: Any) -> dict[str, Any]:
    """A part-paid invoice of 2 440 kr with 1 000 left, registered on its verifikat."""
    registration = await registration_voucher(self.session, self.company, self.user, 2440) if booked else None
    values: dict[str, Any] = {
      "status": "partially_paid",
      "total": Decimal(2440),
      "paid_amount": Decimal(1440),
      "remaining_amount": Decimal(1000),
      "registration_journal_entry_id": registration,
      **columns,
    }
    return await self.read(await insert_si(self.session, self.company, self.user.id, **values))

  async def plan(self, si: dict[str, Any], input_: dict[str, Any], method: str = "accrual") -> OperationOutcome:
    await set_settings(self.session, self.company, accounting_method=method, last_supplier_payment_account="1931")
    return await plan_supplier_settlement(self.ctx, si, input_)  # type: ignore[arg-type]

  async def planned(self, si: dict[str, Any], input_: dict[str, Any], method: str = "accrual") -> Any:
    outcome = await self.plan(si, input_, method)
    assert outcome.ok, outcome.code
    return outcome.data

  async def book(self, input_: dict[str, Any] | None = None) -> tuple[dict[str, Any], OperationOutcome]:
    si = await self.invoice()
    return si, await book_supplier_settlement(self.ctx, await self.planned(si, input_ or {"payment_date": DAY}), self.actor)

  async def payments(self) -> list[dict[str, Any]]:
    read = await self.session.execute(text("SELECT * FROM supplier_invoice_payments WHERE company_id = :c"), {"c": self.company})
    return [dict(row) for row in read.mappings()]

  async def vouchers(self) -> dict[str, tuple[str, str | None]]:
    """The payment vouchers' status and the explanation of the number each cancelled one leaves."""
    read = await self.session.execute(
      text("""
        SELECT je.id::text AS id, je.status::text AS status, g.explanation FROM journal_entries je
          LEFT JOIN voucher_gap_explanations g ON g.company_id = je.company_id AND je.voucher_number BETWEEN g.gap_start AND g.gap_end
         WHERE je.id = ANY(CAST(:ids AS uuid[]))
      """),
      {"ids": self.pay.entry_ids},
    )
    return {row.id: (row.status, row.explanation) for row in read}


@pytest.fixture
def world(pay: Pay) -> World:
  return World(pay)


def refusal(outcome: OperationOutcome) -> tuple[bool, str | None, Any]:
  return outcome.ok, outcome.code, outcome.details


def registration(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]) -> None:
  async def book(*_args: Any) -> dict[str, Any]:
    return answer

  monkeypatch.setattr(registration_first, "book_registration_before_settlement", book)


@pytest.mark.asyncio
class TestPlanRefusals:
  async def test_an_amount_above_what_is_owed_1500_on_a_remaining_1000_clears_nothing(self, world: World) -> None:
    outcome = await world.plan(await world.invoice(), {"amount": 1500, "payment_date": DAY})
    assert refusal(outcome) == (
      False,
      "MATCH_SI_AMOUNT_EXCEEDS_REMAINING",
      {"transaction_amount": 1500, "remaining_amount": 1000, "excess": 500},
    )

  async def test_takes_the_half_ore_a_rounded_amount_can_carry_never_a_whole_one(self, world: World) -> None:
    si = await world.invoice()
    assert (await world.plan(si, {"amount": Decimal("1000.004"), "payment_date": DAY})).ok
    assert (await world.plan(si, {"amount": Decimal("1000.01"), "payment_date": DAY})).code == "MATCH_SI_AMOUNT_EXCEEDS_REMAINING"

  async def test_a_whole_krona_amount_above_an_ore_total(self, world: World) -> None:
    si = await world.invoice(total=Decimal("533.75"), paid_amount=Decimal(0), remaining_amount=Decimal("533.75"))
    assert (await world.plan(si, {"amount": 534, "payment_date": DAY})).code == "MATCH_SI_AMOUNT_EXCEEDS_REMAINING"

  async def test_a_credit_note(self, world: World) -> None:
    si = {**await world.invoice(), "is_credit_note": True, "status": "registered"}
    assert refusal(await world.plan(si, {"amount": 500})) == (False, "SI_PAID_NOT_PAYABLE", {"reason": "credit_note"})

  @pytest.mark.parametrize("status", ["paid", "credited", "reversed"])
  async def test_an_invoice_already_settled(self, world: World, status: str) -> None:
    si = {**await world.invoice(), "status": status}
    assert refusal(await world.plan(si, {})) == (False, "SI_PAID_ALREADY", {"current_status": status})

  async def test_a_status_that_was_never_payable(self, world: World) -> None:
    si = {**await world.invoice(), "status": "draft"}
    assert refusal(await world.plan(si, {})) == (False, "SI_PAID_NOT_PAYABLE", {"current_status": "draft"})

  async def test_a_payment_date_ahead_of_today(self, world: World) -> None:
    outcome = await world.plan(await world.invoice(), {"payment_date": "2099-01-01"})
    assert (outcome.code, outcome.details["attempted"]) == ("PAYMENT_DATE_IN_FUTURE", "2099-01-01")

  async def test_a_signed_bank_payment_force_or_no_force(self, world: World) -> None:
    si = await world.invoice()
    order = await insert_payment_order(
      world.session, world.company, world.user, si["id"], status="accepted", requested_execution_date=date(2026, 10, 30), provider="open_payments"
    )
    assert refusal(await world.plan(si, {"force": True, "payment_date": DAY})) == (
      False,
      "SI_BANK_PAYMENT_UNDER_WAY",
      {"payment_order_id": order, "payment_order_status": "accepted", "requested_execution_date": "2026-10-30"},
    )

  async def test_a_locked_period_before_the_registration_or_the_voucher(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def plan_registration(*_args: Any, **_kwargs: Any) -> Any:
      raise AssertionError("planned a registration in a locked period")

    monkeypatch.setattr(registration_first, "plan_registration_before_settlement", plan_registration)
    si = await world.invoice()
    period = await insert_fiscal_period(world.session, world.user.id, world.company)
    await world.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": period})
    assert refusal(await world.plan(si, {"payment_date": DAY})) == (
      False,
      "SI_PAID_PERIOD_LOCKED",
      {"reason": "period_locked_at_set", "fiscal_period_id": str(period), "payment_date": DAY},
    )

  async def test_kontantmetoden_a_partial_of_a_never_booked_invoice(self, world: World) -> None:
    si = await world.invoice(booked=False, paid_amount=Decimal(0), total=Decimal(1000))
    assert (await world.plan(si, {"amount": 400, "payment_date": DAY}, "cash")).code == "SI_CASH_PARTIAL_UNSUPPORTED"

  async def test_edited_rows_that_do_not_balance(self, world: World) -> None:
    lines = [
      {"account_number": "2440", "debit_amount": 1000, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 900},
    ]
    assert refusal(await world.plan(await world.invoice(), {"payment_date": DAY, "lines": lines})) == (
      False,
      "INVOICE_PAID_LINES_UNBALANCED",
      {"totalDebit": 1000, "totalCredit": 900},
    )


@pytest.mark.asyncio
class TestThePlan:
  async def test_the_rest_of_a_part_paid_invoice_settles_it(self, world: World) -> None:
    plan = await world.planned(await world.invoice(), {"payment_date": DAY})
    expected = {
      "payment_amount": 1000,
      "new_paid_amount": 2440,
      "new_remaining": 0,
      "new_status": "paid",
      "paid_at": "2026-05-12T12:00:00Z",
      "clearing_sek": 1000,
      "use_cash_entry": False,
      "last_payment_account": "1931",
    }
    assert {key: plan[key] for key in expected} == expected

  async def test_with_no_account_named_the_plan_credits_the_primary_bank_account_not_the_last_used_one(self, world: World) -> None:
    await insert_cash_account(world.session, world.company, "1941", is_primary=True)
    assert (await world.planned(await world.invoice(), {"payment_date": DAY}))["payment_account"] == "1941"

  async def test_a_named_account_is_credited_as_named(self, world: World) -> None:
    await insert_cash_account(world.session, world.company, "1941", is_primary=True)
    assert (await world.planned(await world.invoice(), {"payment_date": DAY, "payment_account": "2893"}))["payment_account"] == "2893"

  async def test_a_part_payment_leaves_the_rest_open_and_no_paid_at(self, world: World) -> None:
    plan = await world.planned(await world.invoice(), {"amount": 400, "payment_date": DAY})
    assert (plan["new_paid_amount"], plan["new_remaining"], plan["new_status"], plan["paid_at"]) == (1840, 600, "partially_paid", None)

  async def test_the_duplicate_guard_is_the_last_word_on_a_full_settlement_only(self, world: World) -> None:
    si = await world.invoice()
    world.pay.candidates = [{"id": "tx-1"}]
    assert refusal(await world.plan(si, {"payment_date": DAY})) == (False, "SI_PAID_LIKELY_DUPLICATE", {"candidates": [{"id": "tx-1"}]})
    world.pay.detector_calls.clear()
    await world.planned(si, {"amount": 400, "payment_date": DAY})
    assert world.pay.detector_calls == []

  async def test_force_overrides_the_guard_only_where_the_guard_had_something_to_say(self, world: World) -> None:
    si = await world.invoice()
    assert (await world.planned(si, {"force": True, "payment_date": DAY}))["overrides_duplicate_guard"] is True
    assert world.pay.detector_calls == []
    assert (await world.planned(si, {"force": True, "amount": 400, "payment_date": DAY}))["overrides_duplicate_guard"] is False

  async def test_writes_nothing(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def book(*_args: Any) -> Any:
      raise AssertionError("booked while planning")

    monkeypatch.setattr(registration_first, "book_registration_before_settlement", book)
    si = await world.invoice()
    await world.planned(si, {"payment_date": DAY})
    assert await world.read(si["id"]) == si
    assert await world.payments() == []
    assert world.pay.payment_calls == []


@pytest.mark.asyncio
class TestBook:
  async def test_books_the_voucher_then_the_row_then_the_status_and_only_then_what_follows(self, world: World) -> None:
    si, outcome = await world.book()
    [entry] = world.pay.entry_ids
    assert outcome.ok
    assert outcome.data == {
      "new_status": "paid",
      "new_paid_amount": 2440,
      "new_remaining": 0,
      "paid_at": "2026-05-12T12:00:00Z",
      "journal_entry_id": entry,
      "registration_journal_entry_id": None,
    }
    [row] = await world.payments()
    assert (row["amount"], str(row["journal_entry_id"]), row["link_basis"]) == (1000, entry, "user_created")
    after = await world.read(si["id"])
    assert (after["status"], after["remaining_amount"], after["paid_amount"], after["payment_journal_entry_id"]) == ("paid", 0, 2440, entry)
    paid_at = await world.session.scalar(text("SELECT paid_at FROM supplier_invoices WHERE id = CAST(:id AS uuid)"), {"id": si["id"]})
    assert paid_at == datetime(2026, 5, 12, 12, tzinfo=UTC)
    assert world.pay.cleared == [(str(world.company), "supplier_invoice", si["id"], None)]
    assert [args[1:] for args in world.pay.anchor_calls] == [(world.company, si["id"])]
    [event] = world.pay.paid_events()
    assert event.payload.payment_amount == 1000
    settled = event.payload.supplier_invoice
    assert (settled["status"], settled["paid_amount"], settled["remaining_amount"]) == ("paid", 2440, 0)
    assert await world.vouchers() == {entry: ("posted", None)}

  async def test_a_row_that_cannot_be_written_the_voucher_is_cancelled_and_the_invoice_never_moved(self, world: World) -> None:
    async with refuse(world.session, "supplier_invoice_payments", "INSERT"):
      si, outcome = await world.book()
    assert refusal(outcome) == (False, "SI_PAID_FAILED", {"reason": "payment_record_insert_failed"})
    assert await world.vouchers() == {world.pay.entry_ids[0]: ("cancelled", "Automatiskt makulerad: betalningspost kunde inte registreras")}
    after = await world.read(si["id"])
    assert (after["status"], after["paid_amount"], after["payment_journal_entry_id"]) == ("partially_paid", 1440, None)
    assert world.pay.paid_events() == []

  async def test_a_lost_race_the_voucher_goes_first_then_the_row_and_the_winner_stands(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    booked = supplier_invoice_entries.create_supplier_invoice_payment_entry

    async def during_booking(*args: Any, **kwargs: Any) -> Any:
      # A part payment, still in a payable status: only the paid_amount half of the compare-and-set sees it.
      await world.session.execute(
        text("UPDATE supplier_invoices SET paid_amount = 1540, remaining_amount = 900 WHERE id = CAST(:id AS uuid)"), {"id": args[3]["id"]}
      )
      return await booked(*args, **kwargs)

    monkeypatch.setattr(supplier_invoice_entries, "create_supplier_invoice_payment_entry", during_booking)
    si, outcome = await world.book()
    assert refusal(outcome) == (False, "SI_PAID_ALREADY", {"reason": "race"})
    assert await world.vouchers() == {world.pay.entry_ids[0]: ("cancelled", "Automatiskt makulerad: dubblettbokning förhindrad av samtidighetsskydd")}
    assert await world.payments() == []
    after = await world.read(si["id"])
    assert (after["status"], after["paid_amount"], after["remaining_amount"]) == ("partially_paid", 1540, 900)
    assert (world.pay.paid_events(), world.pay.cleared) == ([], [])

  async def test_a_failed_status_update_the_same_way_out(self, world: World) -> None:
    si = await world.invoice()
    plan = await world.planned(si, {"payment_date": DAY})
    async with refuse(world.session, "supplier_invoices", "UPDATE"):
      outcome = await book_supplier_settlement(world.ctx, plan, world.actor)
    assert refusal(outcome) == (False, "SI_PAID_FAILED", {"reason": "si_update_failed"})
    assert await world.vouchers() == {world.pay.entry_ids[0]: ("cancelled", "Automatiskt makulerad: fakturauppdatering misslyckades efter bokförd betalning")}
    assert await world.payments() == []

  async def test_a_helper_that_posts_nothing_no_row_no_status(self, world: World) -> None:
    world.pay.entry_answer = None
    si, outcome = await world.book()
    assert refusal(outcome) == (False, "SI_PAID_FAILED", {"reason": "no_journal_entry_created"})
    assert await world.payments() == []
    assert await world.read(si["id"]) == si

  async def test_names_a_registration_it_booked_first_when_the_payment_then_fails(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    registration(monkeypatch, {"ok": True, "journalEntryId": "je-reg-new", "bookedHere": True, "warnings": []})
    async with refuse(world.session, "supplier_invoice_payments", "INSERT"):
      _, outcome = await world.book()
    assert refusal(outcome) == (False, "SI_PAID_FAILED", {"reason": "payment_record_insert_failed", "registration_journal_entry_id": "je-reg-new"})

  async def test_a_refused_registration_refuses_the_payment_before_any_voucher(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    registration(monkeypatch, {"ok": False, "code": "SI_BOOK_FAILED", "details": {"registration_first": True}})
    _, outcome = await world.book()
    assert refusal(outcome) == (False, "SI_BOOK_FAILED", {"registration_first": True})
    assert world.pay.payment_calls == []

  async def test_kontantmetoden_books_the_cash_entry_with_the_sek_that_left_the_account(self, world: World) -> None:
    si = await world.invoice(booked=False, currency="USD", paid_amount=Decimal(0), total=Decimal(1000), status="approved")
    plan = await world.planned(si, {"payment_date": DAY, "amount_sek": 9500}, "cash")
    assert (await book_supplier_settlement(world.ctx, plan, world.actor)).ok
    [call] = world.pay.cash_calls
    assert call[9] == 9500
    assert world.pay.payment_calls == []

  async def test_the_override_goes_in_the_behandlingshistorik_once_the_voucher_exists_a_partial_has_none(self, world: World) -> None:
    await world.book({"payment_date": DAY, "force": True, "payment_account": "1931"})
    [recorded] = world.pay.bypass_calls
    assert (recorded["journalEntryId"], recorded["paymentAmount"], recorded["paymentAccount"]) == (world.pay.entry_ids[0], 1000, "1931")
    assert recorded["actor"] == world.actor
    world.pay.bypass_calls.clear()
    _, partial = await world.book({"payment_date": DAY, "force": True, "amount": 400})
    assert partial.ok
    assert world.pay.bypass_calls == []


def test_supplier_settlement_input_reads_a_request_body_the_way_both_post_doors_do() -> None:
  body = {"amount": 100, "payment_date": DAY, "amount_sek": 90, "payment_account": "1931", "notes": "n", "force": True}
  assert supplier_settlement_input(body) == {**body, "exchange_rate_difference": None, "lines": None}
