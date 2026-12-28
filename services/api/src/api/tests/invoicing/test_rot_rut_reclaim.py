"""Port of src/lib/invoices/__tests__/rot-rut-reclaim.test.ts (23): compute_refused_shares (pure) and
reclaim_rot_rut_refusal over real begäran, item and invoice rows with the apply_rot_rut_reclaim_invoice RPC run for
real. createRotRutReclaimEntry is recorded as the TS mocked it (answering a real verifikat, which the request's
reclaim pointer references); the engine path is test_rot_rut_reclaim_route.py's."""

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import rot_rut_entries
from api.invoices.rot_rut_reclaim import compute_refused_shares, reclaim_rot_rut_refusal
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.invoicing.conftest import insert_invoice, refuse
from api.tests.invoicing.test_rot_rut_payout_request_routes import REQUEST_ID, insert_request, request_row
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

INVOICE_A = "11111111-1111-4111-8111-111111111111"
INVOICE_B = "33333333-3333-4333-8333-333333333333"


def item(id_: str, invoice_id: str, requested: int, decided: int | None) -> dict[str, Any]:
  return {"id": id_, "invoice_id": invoice_id, "requested_amount": requested, "decided_amount": decided}


class TestComputeRefusedShares:
  def test_needs_a_recorded_beslut(self) -> None:
    assert compute_refused_shares({"requested_total": 5000, "decided_total": None, "decided_at": None}, [item("i1", INVOICE_A, 5000, None)]) == {
      "ok": False,
      "code": "ROT_RUT_RECLAIM_NO_BESLUT",
    }

  def test_refuses_every_item_on_a_full_avslag_even_without_per_item_amounts(self) -> None:
    result = compute_refused_shares(
      {"requested_total": 5000, "decided_total": 0, "decided_at": "2026-08-20"}, [item("i1", INVOICE_A, 3000, None), item("i2", INVOICE_B, 2000, None)]
    )
    assert result == {
      "ok": True,
      "total": 5000,
      "shares": [{"item_id": "i1", "invoice_id": INVOICE_A, "refused": 3000}, {"item_id": "i2", "invoice_id": INVOICE_B, "refused": 2000}],
    }

  def test_uses_the_request_total_for_a_single_item_begaran_recorded_without_a_per_item_amount(self) -> None:
    result = compute_refused_shares({"requested_total": 5000, "decided_total": 3000, "decided_at": "2026-08-20"}, [item("i1", INVOICE_A, 5000, None)])
    assert (result["ok"], result["total"], [s["refused"] for s in result["shares"]]) == (True, 2000, [2000])

  def test_refuses_to_guess_the_split_of_a_multi_item_partial_beslut_without_per_item_amounts(self) -> None:
    result = compute_refused_shares(
      {"requested_total": 5000, "decided_total": 3000, "decided_at": "2026-08-20"}, [item("i1", INVOICE_A, 3000, None), item("i2", INVOICE_B, 2000, None)]
    )
    assert result == {"ok": False, "code": "ROT_RUT_RECLAIM_SPLIT_UNKNOWN"}

  def test_takes_per_item_beslut_amounts_when_the_beslutsfil_recorded_them(self) -> None:
    result = compute_refused_shares(
      {"requested_total": 5000, "decided_total": 3000, "decided_at": "2026-08-20"}, [item("i1", INVOICE_A, 3000, 3000), item("i2", INVOICE_B, 2000, 0)]
    )
    assert (result["ok"], result["total"]) == (True, 2000)
    assert [(s["item_id"], s["refused"]) for s in result["shares"]] == [("i1", 0), ("i2", 2000)]

  def test_refuses_per_item_amounts_that_do_not_reconcile_with_the_request_level_beslut(self) -> None:
    # Items say 4 000 refused, the header says 2 000: an inconsistent beslut must not book legs for a different sum
    # than it displays.
    result = compute_refused_shares(
      {"requested_total": 5000, "decided_total": 3000, "decided_at": "2026-08-20"}, [item("i1", INVOICE_A, 3000, 1000), item("i2", INVOICE_B, 2000, 0)]
    )
    assert result == {"ok": False, "code": "ROT_RUT_RECLAIM_SPLIT_UNKNOWN"}

  def test_reports_nothing_refused_on_a_fully_approved_beslut(self) -> None:
    result = compute_refused_shares({"requested_total": 5000, "decided_total": 5000, "decided_at": "2026-08-20"}, [item("i1", INVOICE_A, 5000, 5000)])
    assert (result["ok"], result["total"]) == (True, 0)


# ── reclaimRotRutRefusal ────────────────────────────────────────────────────────────────────────────────────────

DECIDED_AT = datetime(2026, 8, 20, 10, tzinfo=UTC)


class World:
  """makeRequestRow / makeItem / makeInvoiceRow as rows: a RUT begäran of 5 000 kr decided at 3 000 kr, invoices of
  10 000 kr with a 5 000 kr deduction and the customer's 5 000 kr paid, booked on a verifikat."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.period: UUID | None = None
    self.entry_calls: list[tuple[Any, ...]] = []
    # The reclaim entry's posting context.
    self.postings: list[dict[str, Any]] = []
    self.entry_error: Exception | None = None
    self.before_answer: Callable[[], Awaitable[None]] | None = None

  async def voucher(self) -> UUID:
    if self.period is None:
      self.period = await insert_period(self.session, self.company, self.user.id)
    entry, _ = await insert_entry(self.session, self.company, self.user.id, self.period, [("1510", 100, 0), ("3001", 0, 100)], entry_date=date(2026, 8, 1))
    return entry

  async def request(self, **columns: Any) -> None:
    values: dict[str, Any] = {
      "name": "RUT 2026-08",
      "deduction_type": "rut",
      "status": "partially_paid",
      "requested_total": 5000,
      "decided_total": 3000,
      "decided_at": DECIDED_AT,
      **columns,
    }
    async with replica(self.session):
      await insert_request(self.session, self.company, self.user, **values)

  async def item(self, item_id: str, invoice_id: str, requested: int, decided: int | None, *, reclaimed: int | None = None, **invoice: Any) -> None:
    values: dict[str, Any] = {
      "id": UUID(invoice_id),
      "invoice_number": "2026-001" if invoice_id == INVOICE_A else "2026-002",
      "status": "paid",
      "subtotal": Decimal(8000),
      "vat_amount": Decimal(2000),
      "total": Decimal(10000),
      "paid_amount": Decimal(5000),
      "deduction_total": Decimal(5000),
      "deduction_reclaimed_total": Decimal(0),
      "remaining_amount": Decimal(0),
      **invoice,
    }
    if "journal_entry_id" not in values:
      values["journal_entry_id"] = await self.voucher()
    await insert_invoice(self.session, self.company, self.user.id, **values)
    await self.session.execute(
      text("""
        INSERT INTO rot_rut_payout_request_items (id, request_id, invoice_id, requested_amount, decided_amount, reclaimed_amount)
        VALUES (:id, :r, :i, :a, :d, :rc)
      """),
      {"id": UUID(item_id), "r": REQUEST_ID, "i": UUID(invoice_id), "a": requested, "d": decided, "rc": reclaimed},
    )

  async def invoice(self, invoice_id: str) -> tuple[str, float, float]:
    row = (
      await self.session.execute(text("SELECT status, remaining_amount, deduction_reclaimed_total FROM invoices WHERE id = :i"), {"i": UUID(invoice_id)})
    ).one()
    return row.status, float(row.remaining_amount), float(row.deduction_reclaimed_total)

  async def marker(self, item_id: str) -> Any:
    return (await self.session.execute(text("SELECT reclaimed_amount FROM rot_rut_payout_request_items WHERE id = :i"), {"i": UUID(item_id)})).scalar()


I1 = "a1000000-0000-4000-8000-000000000001"
I2 = "a1000000-0000-4000-8000-000000000002"


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  w = World(session, company, user)

  async def create_reclaim_entry(session: AsyncSession, company_id: Any, user_id: Any, input_: Any, posting: Any) -> dict[str, Any]:
    w.postings.append(posting())
    w.entry_calls.append((company_id, user_id, input_))
    if w.entry_error is not None:
      raise w.entry_error
    entry = await w.voucher()
    if w.before_answer is not None:
      await w.before_answer()
    return {"id": entry}

  monkeypatch.setattr(rot_rut_entries, "create_rot_rut_reclaim_entry", create_reclaim_entry)
  return w


async def reclaim(w: World) -> dict[str, Any]:
  return await reclaim_rot_rut_refusal(w.session, w.user.id, w.company, request_id=str(REQUEST_ID), booking_date="2026-08-21")


def refusal(outcome: dict[str, Any]) -> tuple[Any, Any]:
  return outcome["ok"], outcome.get("code")


@pytest.mark.asyncio
class TestReclaimRotRutRefusal:
  async def test_returns_rot_rut_request_not_found_for_an_unknown_request(self, world: World) -> None:
    assert await reclaim(world) == {"ok": False, "kind": "code", "code": "ROT_RUT_REQUEST_NOT_FOUND"}
    assert world.entry_calls == []

  async def test_refuses_before_booking_when_the_beslut_is_not_recorded(self, world: World) -> None:
    await world.request(status="submitted", decided_total=None, decided_at=None)
    await world.item(I1, INVOICE_A, 5000, None)
    assert refusal(await reclaim(world)) == (False, "ROT_RUT_RECLAIM_NO_BESLUT")
    assert world.entry_calls == []

  async def test_refuses_a_request_whose_reclaim_voucher_and_every_leg_are_already_applied(self, world: World) -> None:
    await world.request(reclaim_journal_entry_id=await world.voucher())
    await world.item(I1, INVOICE_A, 5000, None, reclaimed=2000, deduction_reclaimed_total=Decimal(2000))
    assert refusal(await reclaim(world)) == (False, "ROT_RUT_RECLAIM_ALREADY_DONE")
    assert world.entry_calls == []

  async def test_refuses_a_fully_approved_beslut_nothing_to_reclaim(self, world: World) -> None:
    await world.request(status="paid", decided_total=5000)
    await world.item(I1, INVOICE_A, 5000, 5000)
    assert refusal(await reclaim(world)) == (False, "ROT_RUT_RECLAIM_NOTHING_REFUSED")
    assert world.entry_calls == []

  async def test_refuses_an_unknown_split_instead_of_guessing_it(self, world: World) -> None:
    await world.request()
    await world.item(I1, INVOICE_A, 3000, None)
    await world.item(I2, INVOICE_B, 2000, None)
    assert refusal(await reclaim(world)) == (False, "ROT_RUT_RECLAIM_SPLIT_UNKNOWN")
    assert world.entry_calls == []

  async def test_refuses_while_an_invoice_is_re_requested_in_a_later_live_begaran(self, world: World) -> None:
    # Avslag on this begäran, the invoice re-requested in another (submitted): the refused share stays at Skatteverket
    # until that one is decided. A cancelled begäran holding it does not count.
    await world.request(status="rejected", decided_total=0)
    await world.item(I1, INVOICE_A, 5000, None)
    async with replica(world.session):
      for status in ("submitted", "cancelled"):
        other = uuid4()
        await insert_request(world.session, world.company, world.user, id=other, name=f"RUT {status}", status=status)
        await world.session.execute(
          text("INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount) VALUES (:r, :i, 5000)"),
          {"r": other, "i": UUID(INVOICE_A)},
        )
    outcome = await reclaim(world)
    assert (refusal(outcome), outcome["details"]) == ((False, "ROT_RUT_RECLAIM_INVOICE_REREQUESTED"), {"invoice_ids": [INVOICE_A]})
    assert world.entry_calls == []

  async def test_refuses_an_invoice_without_a_verifikat_no_1513_debit_exists_to_move(self, world: World) -> None:
    await world.request()
    await world.item(I1, INVOICE_A, 5000, None, journal_entry_id=None)
    assert refusal(await reclaim(world)) == (False, "ROT_RUT_RECLAIM_INVOICE_NOT_BOOKED")
    assert world.entry_calls == []

  async def test_refuses_a_credited_or_cancelled_invoice_and_a_non_sek_invoice(self, world: World) -> None:
    await world.request()
    await world.item(I1, INVOICE_A, 5000, None, status="credited")
    assert refusal(await reclaim(world)) == (False, "ROT_RUT_RECLAIM_INVOICE_NOT_OPEN")

    await world.session.execute(text("UPDATE invoices SET status = 'paid', currency = 'EUR', exchange_rate = 11.5 WHERE id = :i"), {"i": UUID(INVOICE_A)})
    assert refusal(await reclaim(world)) == (False, "ROT_RUT_RECLAIM_CURRENCY")
    assert world.entry_calls == []

  async def test_books_one_voucher_and_reopens_every_invoice_for_its_refused_share(self, world: World) -> None:
    # Two invoices, beslutsfil split: A fully approved (3 000), B refused (2 000).
    await world.request()
    small = {"subtotal": Decimal(4800), "vat_amount": Decimal(1200)}
    await world.item(I1, INVOICE_A, 3000, 3000, total=Decimal(6000), paid_amount=Decimal(3000), deduction_total=Decimal(3000), **small)
    await world.item(I2, INVOICE_B, 2000, 0, total=Decimal(4000), paid_amount=Decimal(2000), deduction_total=Decimal(2000), **small)

    outcome = await reclaim(world)
    [(_, _, entry_input)] = world.entry_calls
    assert [p["link_basis"]["link_basis"] for p in world.postings] == ["user_created"]
    assert outcome == {
      "ok": True,
      "journal_entry_id": outcome["journal_entry_id"],
      "reclaimed_total": 2000,
      "invoices": [{"invoice_id": INVOICE_B, "invoice_number": "2026-002", "reclaimed_amount": 2000, "remaining_amount": 2000, "status": "partially_paid"}],
    }
    # Only the refused invoice gets a leg.
    assert entry_input == {
      "requestId": str(REQUEST_ID),
      "requestName": "RUT 2026-08",
      "deductionType": "rut",
      "bookingDate": "2026-08-21",
      "legs": [{"invoiceId": INVOICE_B, "invoiceNumber": "2026-002", "amount": 2000}],
    }
    # The request carries the voucher (the CAS on reclaim_journal_entry_id IS NULL won).
    assert str((await request_row(world.session))["reclaim_journal_entry_id"]) == outcome["journal_entry_id"]
    # B reopened through the RPC (its marker set); A untouched.
    assert await world.invoice(INVOICE_B) == ("partially_paid", 2000, 2000)
    assert await world.marker(I2) == 2000
    assert await world.invoice(INVOICE_A) == ("paid", 0, 0)
    assert await world.marker(I1) is None

  async def test_resumes_a_reclaim_whose_voucher_exists_but_whose_invoice_legs_were_not_applied(self, world: World) -> None:
    # Voucher and marker on the request landed, then the leg failed for B. The second call books nothing, skips the
    # CAS, and applies B only. Full avslag on both invoices: A's leg applied (marker 3 000), B's not.
    voucher = await world.voucher()
    await world.request(reclaim_journal_entry_id=voucher, status="rejected", decided_total=0)
    small = {"subtotal": Decimal(4800), "vat_amount": Decimal(1200)}
    await world.item(
      I1,
      INVOICE_A,
      3000,
      None,
      reclaimed=3000,
      total=Decimal(6000),
      paid_amount=Decimal(3000),
      deduction_total=Decimal(3000),
      deduction_reclaimed_total=Decimal(3000),
      remaining_amount=Decimal(3000),
      status="partially_paid",
      **small,
    )
    await world.item(I2, INVOICE_B, 2000, None, total=Decimal(4000), paid_amount=Decimal(2000), deduction_total=Decimal(2000), **small)

    outcome = await reclaim(world)
    assert (outcome["ok"], outcome["journal_entry_id"], outcome["reclaimed_total"]) == (True, str(voucher), 2000)
    assert [(i["invoice_id"], i["reclaimed_amount"], i["remaining_amount"], i["status"]) for i in outcome["invoices"]] == [
      (INVOICE_B, 2000, 2000, "partially_paid")
    ]
    assert world.entry_calls == []
    assert await world.invoice(INVOICE_A) == ("partially_paid", 3000, 3000)

  async def test_reports_already_done_once_every_leg_carries_its_marker(self, world: World) -> None:
    voucher = await world.voucher()
    await world.request(reclaim_journal_entry_id=voucher)
    await world.item(I1, INVOICE_A, 5000, None, reclaimed=2000, deduction_reclaimed_total=Decimal(2000))
    outcome = await reclaim(world)
    assert (refusal(outcome), outcome["details"]) == ((False, "ROT_RUT_RECLAIM_ALREADY_DONE"), {"journal_entry_id": str(voucher)})
    assert world.entry_calls == []
    assert await world.invoice(INVOICE_A) == ("paid", 0, 2000)

  async def test_surfaces_a_failed_invoice_leg_as_an_update_stage_error_and_leaves_the_voucher_standing(self, world: World) -> None:
    await world.request()
    await world.item(I1, INVOICE_A, 5000, None)
    async with refuse(world.session, "rot_rut_payout_request_items", "UPDATE", "deadlock detected"):
      outcome = await reclaim(world)
    assert (outcome["ok"], outcome["kind"], outcome["stage"]) == (False, "error", "update")
    assert len(world.entry_calls) == 1
    assert (await request_row(world.session))["reclaim_journal_entry_id"] is not None

  async def test_reopens_a_full_avslag_on_a_never_paid_customer_share_as_sent(self, world: World) -> None:
    await world.request(status="rejected", decided_total=0)
    await world.item(I1, INVOICE_A, 5000, None, status="sent", paid_amount=Decimal(0), remaining_amount=Decimal(5000), due_date=date(2099, 1, 31))
    outcome = await reclaim(world)
    assert (outcome["ok"], outcome["reclaimed_total"]) == (True, 5000)
    assert [(i["invoice_id"], i["reclaimed_amount"], i["remaining_amount"], i["status"]) for i in outcome["invoices"]] == [(INVOICE_A, 5000, 10000, "sent")]

  async def test_reports_what_the_rpc_derived_for_the_reopened_invoice_never_its_own_arithmetic(self, world: World) -> None:
    # The database derives remaining/status (a NULL paid_amount on a paid invoice counts the customer share as paid
    # there); the service relays it.
    await world.request()
    await world.item(I1, INVOICE_A, 5000, None, status="paid", paid_amount=None)
    outcome = await reclaim(world)
    assert (outcome["ok"], outcome["reclaimed_total"]) == (True, 2000)
    assert [(i["invoice_id"], i["reclaimed_amount"], i["remaining_amount"], i["status"]) for i in outcome["invoices"]] == [
      (INVOICE_A, 2000, 2000, "partially_paid")
    ]

  async def test_reports_a_lost_cas_as_rot_rut_reclaim_race_and_never_unbooks(self, world: World) -> None:
    await world.request()
    await world.item(I1, INVOICE_A, 5000, None)
    rival = await world.voucher()

    async def concurrent_reclaim() -> None:
      await world.session.execute(text("UPDATE rot_rut_payout_requests SET reclaim_journal_entry_id = :v WHERE id = :r"), {"v": rival, "r": REQUEST_ID})

    world.before_answer = concurrent_reclaim
    outcome = await reclaim(world)
    assert refusal(outcome) == (False, "ROT_RUT_RECLAIM_RACE")
    assert outcome["details"]["request_id"] == str(REQUEST_ID)
    assert outcome["details"]["journal_entry_id"] != str(rival)
    assert await world.invoice(INVOICE_A) == ("paid", 0, 0)

  async def test_surfaces_an_engine_failure_as_a_book_stage_error_without_touching_any_row(self, world: World) -> None:
    await world.request()
    await world.item(I1, INVOICE_A, 5000, None)
    world.entry_error = RuntimeError("Bokföringen är låst")
    outcome = await reclaim(world)
    assert (outcome["ok"], outcome["kind"], outcome["stage"]) == (False, "error", "book")
    assert (await request_row(world.session))["reclaim_journal_entry_id"] is None
    assert await world.invoice(INVOICE_A) == ("paid", 0, 0)
