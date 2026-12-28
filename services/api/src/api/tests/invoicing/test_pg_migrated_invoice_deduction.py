"""Port of tests/pg/migrated-invoice-deduction.pg.test.ts: the reclassification voucher's one live row per invoice,
apply_migrated_invoice_deduction and revert_migrated_invoice_deduction, over a migrated invoice of 8 000 net + 2 000
moms = 10 000. The work row is 6 000 + 1 500 moms, so a 50 % RUT deduction is 3 750 and the buyer's share 6 250."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.accounts.chart_of_accounts_service import activate_accounts
from api.accounts.ops import LedgerOperationContext
from api.bookkeeping.engine import reverse_entry
from api.bookkeeping.service import MigratedDeductionHeldByRequestError
from api.invoices import migrated_deduction_rpc
from api.invoices.migrated_deduction_plan import PlanExpected, PlannedItemDeduction
from api.invoices.migrated_deduction_rpc import (
  MigratedDeduction,
  MigratedDeductionResult,
  MigratedDeductionTrail,
  RevertResult,
  apply_migrated_invoice_deduction,
  revert_migrated_invoice_deduction,
)
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_posted_journal_entry, insert_user, refused, scalar, seed_company
from api.tests.invoicing.conftest import insert_customer, insert_invoice, insert_items, invoice_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

WORK = {"line_total": Decimal(6000), "vat_rate": 25, "vat_amount": Decimal(1500), "line_type": "product"}
EXPECTED = PlanExpected(status="sent", total=Decimal(10000), paid_amount=Decimal(0), payment_count=0, item_count=3)


@dataclass
class Case:
  session: AsyncSession
  s: Seeded
  invoice_id: UUID
  work_item: UUID
  material_item: UUID
  text_item: UUID

  @property
  def row(self) -> PlannedItemDeduction:
    return PlannedItemDeduction(
      id=str(self.work_item),
      line_total=Decimal(6000),
      vat_amount=Decimal(1500),
      deduction_amount=Decimal(3750),
      labor_hours=Decimal(12),
      work_type="STAD",
    )

  def deduction(self, **overrides: Any) -> MigratedDeduction:
    base = MigratedDeduction(
      deduction_type="rut",
      deduction_total=Decimal(3750),
      personnummer_encrypted="aabbccddeeff",
      personnummer_last4="1234",
      paid_on="2026-09-01",
      items=[self.row],
    )
    return replace(base, **overrides)

  async def voucher(self, amount: int = 3750, *, number: int = 1, source_id: UUID | None = None, beside: tuple[Line, ...] = ()) -> UUID:
    return await insert_posted_journal_entry(
      self.session,
      self.s,
      voucher_number=number,
      voucher_series="C",
      entry_date=date(2026, 10, 14),
      description="Omföring av RUT-avdrag, migrerad faktura",
      source_type="rot_rut_reclassification",
      source_id=source_id or self.invoice_id,
      lines=(Line("1513", debit_amount=amount), Line("1510", credit_amount=amount), *beside),
    )

  async def apply(
    self, *, deduction: MigratedDeduction | None | Any = ..., voucher: UUID | None = None, dry_run: bool = False, **expected: Any
  ) -> MigratedDeductionResult:
    return await apply_migrated_invoice_deduction(
      self.session,
      self.s.company_id,
      self.invoice_id,
      expected=replace(EXPECTED, **expected),
      deduction=self.deduction() if deduction is ... else deduction,
      journal_entry_id=voucher,
      dry_run=dry_run,
      trail=MigratedDeductionTrail(provider="visma", consent_id=None, correlation_id=str(uuid4())),
    )

  async def refusal(self, **options: Any) -> str | None:
    result = await self.apply(**options)
    assert (result.ok, result.applied) == (False, False)
    return result.code

  async def invoice(self) -> dict[str, Any]:
    return await invoice_row(self.session, self.invoice_id)

  async def items(self) -> Sequence[Any]:
    return (await self.session.execute(text("SELECT * FROM invoice_items WHERE invoice_id = :i ORDER BY sort_order"), {"i": self.invoice_id})).all()

  async def events(self) -> Sequence[Any]:
    return (
      await self.session.execute(
        text("SELECT payload, actor FROM processing_history WHERE aggregate_id = :i AND event_type = 'InvoiceDeductionMigrated' ORDER BY seq"),
        {"i": self.invoice_id},
      )
    ).all()

  async def hold(self, status: str = "generated") -> UUID:
    request_id = uuid4()
    await self.session.execute(
      text("""
        INSERT INTO rot_rut_payout_requests (id, company_id, user_id, deduction_type, name, status, requested_total, file_name)
        VALUES (:id, :c, :u, 'rut', 'RUT 2026-10', :status, 3750, 'rut.xml')
      """),
      {"id": request_id, "c": self.s.company_id, "u": self.s.user_id, "status": status},
    )
    await self.session.execute(
      text("INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount) VALUES (:r, :i, 3750)"),
      {"r": request_id, "i": self.invoice_id},
    )
    return request_id

  async def cancel(self, request_id: UUID) -> None:
    await self.session.execute(text("UPDATE rot_rut_payout_requests SET status = 'cancelled' WHERE id = :id"), {"id": request_id})

  async def storno(self, voucher: UUID) -> None:
    storno = await insert_posted_journal_entry(
      self.session,
      self.s,
      voucher_number=2,
      voucher_series="C",
      entry_date=date(2026, 10, 14),
      description="Makulering: omföring",
      source_type="storno",
      source_id=self.invoice_id,
      reverses_id=voucher,
      lines=(Line("1510", debit_amount=3750), Line("1513", credit_amount=3750)),
    )
    await self.session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :v"), {"s": storno, "v": voucher})

  async def revert(self, voucher: UUID, *, check_only: bool = False) -> RevertResult:
    return await revert_migrated_invoice_deduction(self.session, self.s.company_id, self.invoice_id, voucher, check_only=check_only)


async def seed_case(session: AsyncSession, *, paid: int = 0, status: str = "sent", currency: str = "SEK") -> Case:
  s = await seed_company(session)
  invoice_id = await insert_invoice(
    session,
    s.company_id,
    s.user_id,
    status=status,
    invoice_number="1042",
    customer_id=await insert_customer(session, s.company_id, s.user_id, "Privatkund", customer_type="individual"),
    invoice_date=date(2026, 8, 28),
    due_date=date(2026, 9, 27),
    currency=currency,
    subtotal=Decimal(8000),
    vat_amount=Decimal(2000),
    total=Decimal(10000),
    paid_amount=Decimal(paid),
    remaining_amount=Decimal(10000 - paid),
  )
  work, material, note = uuid4(), uuid4(), uuid4()
  await insert_items(
    session,
    invoice_id,
    [
      {"id": work, "description": "Städning", "quantity": 12, "unit": "tim", "unit_price": 500, **WORK},
      {"id": material, "description": "Material", "quantity": 1, "unit": "st", "unit_price": 2000, **WORK, "line_total": 2000, "vat_amount": 500},
      {"id": note, "description": "Tack", "quantity": 0, "unit": "st", "unit_price": 0, "line_total": 0, "vat_rate": 0, "vat_amount": 0, "line_type": "text"},
    ],
  )
  return Case(session, s, invoice_id, work, material, note)


class TestReclassificationVoucher:
  async def test_accepts_the_source_type_and_allows_exactly_one_live_voucher_per_invoice(self, session: AsyncSession) -> None:
    c = await seed_case(session)
    await c.voucher()
    async with refused(session) as refusal:
      await c.voucher(number=2)
    assert refusal.constraint == "journal_entries_rot_rut_reclassification_live_unique"
    # Another invoice is not blocked.
    await c.voucher(number=3, source_id=uuid4())


class TestApplyMigratedInvoiceDeduction:
  async def test_writes_the_deduction_once_a_buyer_who_paid_their_share_makes_it_paid_that_day(self, session: AsyncSession) -> None:
    c = await seed_case(session, paid=6250)
    voucher = await c.voucher()
    assert await c.apply(voucher=voucher, paid_amount=Decimal(6250)) == MigratedDeductionResult(
      ok=True, applied=True, status="paid", remaining_amount=Decimal(0)
    )
    invoice = await c.invoice()
    assert (invoice["status"], invoice["remaining_amount"], invoice["deduction_total"]) == ("paid", 0, 3750)
    assert (invoice["deduction_personnummer_encrypted"], invoice["deduction_personnummer_last4"]) == ("aabbccddeeff", "1234")
    assert invoice["paid_at"].isoformat() == "2026-09-01T12:00:00+00:00"

    work, material, note = await c.items()
    assert (work.deduction_type, work.work_type, work.deduction_amount, work.labor_hours) == ("rut", "STAD", 3750, 12)
    # The material and text rows carry no deduction.
    assert (material.deduction_type, note.deduction_type) == (None, None)

    [event] = await c.events()
    assert event.payload == {
      "action": "applied",
      "provider": "visma",
      "journal_entry_id": str(voucher),
      "deduction_type": "rut",
      "deduction_total": 3750,
      "status_before": "sent",
      "status_after": "paid",
      "remaining_before": 3750,
      "remaining_after": 0,
      "work_rows": 1,
    }
    assert event.actor == {"type": "system", "id": "migrated-deduction"}

    # Idempotent: the same voucher again is a no-op, not a second write.
    second = await c.apply(voucher=voucher, paid_amount=Decimal(6250))
    assert (second.ok, second.applied, second.status) == (True, False, "paid")
    assert len(await c.events()) == 1
    assert await c.refusal(voucher=None, paid_amount=Decimal(6250)) == "ALREADY_HAS_DEDUCTION"

  async def test_a_part_payment_becomes_partially_paid_nothing_paid_keeps_the_status(self, session: AsyncSession) -> None:
    part = await seed_case(session, paid=1000)
    result = await part.apply(voucher=await part.voucher(), paid_amount=Decimal(1000))
    assert (result.applied, result.status, result.remaining_amount) == (True, "partially_paid", 5250)
    assert (await part.invoice())["paid_at"] is None
    unpaid = await seed_case(session, status="overdue")
    result = await unpaid.apply(voucher=await unpaid.voucher(), status="overdue")
    assert (result.applied, result.status, result.remaining_amount) == (True, "overdue", 6250)

  async def test_a_dry_run_checks_everything_but_the_voucher_and_writes_nothing(self, session: AsyncSession) -> None:
    c = await seed_case(session)
    before = await c.invoice()
    assert await c.apply(dry_run=True) == MigratedDeductionResult(ok=True, applied=False, status="sent", remaining_amount=Decimal(6250))
    assert await c.invoice() == before
    assert await c.events() == []

  async def test_refuses_any_drift_from_the_state_the_preview_saw(self, session: AsyncSession) -> None:
    c = await seed_case(session, paid=1000)
    voucher = await c.voucher()
    drifts: list[dict[str, Any]] = [{"paid_amount": Decimal(0)}, {"status": "overdue"}, {"total": Decimal(9000)}, {"payment_count": 1}, {"item_count": 2}]
    for drift in drifts:
      assert await c.refusal(voucher=voucher, **{"paid_amount": Decimal(1000), **drift}) == "DRIFT"
    assert (await c.invoice())["deduction_total"] == 0

  async def test_refuses_a_voucher_that_did_not_move_exactly_this_deduction(self, session: AsyncSession) -> None:
    c = await seed_case(session)
    assert await c.refusal(voucher=await c.voucher(3000)) == "VOUCHER_INVALID"
    other = await seed_case(session)
    assert await c.refusal(voucher=await other.voucher()) == "VOUCHER_INVALID"
    assert await c.refusal(voucher=None) == "VOUCHER_INVALID"
    more = await seed_case(session)
    voucher = await more.voucher(beside=(Line("6110", debit_amount=100), Line("1930", credit_amount=100)))
    assert await more.refusal(voucher=voucher) == "VOUCHER_INVALID"

  async def test_refuses_rows_that_are_not_this_invoices_unchanged_work_rows(self, session: AsyncSession) -> None:
    c, other = await seed_case(session), await seed_case(session)
    zero = Decimal(0)
    for items in (
      [replace(c.row, id=str(other.work_item))],
      [replace(c.row, id=str(c.text_item), line_total=zero, vat_amount=zero, deduction_amount=zero)],
      [replace(c.row, line_total=Decimal(5000))],
      [c.row, c.row],
    ):
      assert await c.refusal(deduction=c.deduction(items=items), dry_run=True) == "ITEMS_MISMATCH"

  async def test_refuses_a_deduction_not_whole_kronor_not_adding_up_or_above_what_is_open(self, session: AsyncSession) -> None:
    c = await seed_case(session, paid=7000)
    paid = Decimal(7000)
    half = Decimal("3750.5")
    not_whole = c.deduction(deduction_total=half, items=[replace(c.row, deduction_amount=half)])
    assert await c.refusal(deduction=not_whole, dry_run=True, paid_amount=paid) == "DEDUCTION_INVALID"
    assert await c.refusal(deduction=c.deduction(deduction_total=Decimal(3000)), dry_run=True, paid_amount=paid) == "DEDUCTION_INVALID"
    above_the_row = c.deduction(deduction_total=Decimal(7501), items=[replace(c.row, deduction_amount=Decimal(7501))])
    assert await c.refusal(deduction=above_the_row, dry_run=True, paid_amount=paid) == "DEDUCTION_INVALID"
    # 10 000 - 7 000 paid leaves 3 000 open: a 3 750 deduction cannot fit.
    assert await c.refusal(dry_run=True, paid_amount=paid) == "DEDUCTION_EXCEEDS_REMAINING"

  async def test_refuses_a_held_invoice_a_foreign_currency_a_missing_personnummer_and_payment_date(self, session: AsyncSession) -> None:
    held = await seed_case(session)
    await held.hold()
    assert await held.refusal(dry_run=True) == "HELD_BY_REQUEST"
    released = await seed_case(session)
    await released.hold("cancelled")
    assert (await released.apply(dry_run=True)).ok
    assert await (await seed_case(session, currency="EUR")).refusal(dry_run=True) == "CURRENCY"
    c = await seed_case(session)
    assert await c.refusal(deduction=c.deduction(personnummer_last4=""), dry_run=True) == "PERSONNUMMER_MISSING"
    paid = await seed_case(session, paid=6250)
    assert await paid.refusal(deduction=paid.deduction(paid_on=None), dry_run=True, paid_amount=Decimal(6250)) == "PAYMENT_DATE_MISSING"

  async def test_takes_a_payment_dated_the_swedish_today_and_refuses_the_day_after_it(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    c = await seed_case(session, paid=6250)
    monkeypatch.setattr(migrated_deduction_rpc, "today_iso_stockholm", lambda: "2031-06-15")
    paid = Decimal(6250)
    assert (await c.apply(deduction=c.deduction(paid_on="2031-06-15"), dry_run=True, paid_amount=paid)).status == "paid"
    assert await c.refusal(deduction=c.deduction(paid_on="2031-06-16"), dry_run=True, paid_amount=paid) == "PAYMENT_DATE_MISSING"

  async def test_answers_forbidden_to_a_user_outside_the_company_and_runs_for_a_member(self, session: AsyncSession) -> None:
    c = await seed_case(session)
    async with as_user(session, await insert_user(session)):
      assert await c.refusal(dry_run=True) == "FORBIDDEN"
    voucher = await c.voucher()
    async with as_user(session, c.s.user_id, c.s.company_id):
      assert (await c.apply(voucher=voucher)).applied
    # A session caller is the actor.
    assert (await c.events())[0].actor == {"type": "user", "id": str(c.s.user_id)}

  async def test_status_only_mode_moves_a_part_paid_import_from_sent_to_partially_paid_once(self, session: AsyncSession) -> None:
    c = await seed_case(session, paid=1000)
    result = await c.apply(deduction=None, paid_amount=Decimal(1000))
    assert (result.applied, result.status, result.remaining_amount) == (True, "partially_paid", 9000)
    invoice = await c.invoice()
    assert (invoice["status"], invoice["deduction_total"], invoice["remaining_amount"]) == ("partially_paid", 0, 9000)
    [event] = await c.events()
    assert event.payload["action"] == "status_repaired"
    assert "work_rows" not in event.payload
    again = await c.apply(deduction=None, status="partially_paid", paid_amount=Decimal(1000))
    assert (again.ok, again.applied) == (True, False)
    assert await (await seed_case(session)).refusal(deduction=None) == "STATUS_NOT_REPAIRABLE"

  async def test_leaves_the_callers_timeouts_as_they_were(self, session: AsyncSession) -> None:
    c = await seed_case(session)
    await session.execute(text("SET LOCAL lock_timeout = '7s'"))
    await c.apply(dry_run=True)
    assert await scalar(session, "SELECT current_setting('lock_timeout')") == "7s"


class TestRevertMigratedInvoiceDeduction:
  @pytest.mark.parametrize(("today", "status"), [("2026-09-27", "sent"), ("2026-09-28", "overdue")])
  async def test_with_nothing_paid_the_invoice_is_sent_on_the_due_date_and_overdue_the_day_after(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, today: str, status: str
  ) -> None:
    c = await seed_case(session)
    voucher = await c.voucher()
    await c.apply(voucher=voucher)
    await c.storno(voucher)
    monkeypatch.setattr(migrated_deduction_rpc, "today_iso_stockholm", lambda: today)
    assert await c.revert(voucher) == RevertResult(ok=True, reverted=True, status=status, remaining_amount=Decimal(10000))

  async def test_refuses_while_a_begaran_holds_the_invoice_then_reverts_once_the_voucher_is_reversed(self, session: AsyncSession) -> None:
    c = await seed_case(session, paid=6250)
    voucher = await c.voucher()
    await c.apply(voucher=voucher, paid_amount=Decimal(6250))

    assert await c.revert(voucher, check_only=True) == RevertResult(ok=True)
    request_id = await c.hold()
    assert await c.revert(voucher, check_only=True) == RevertResult(ok=False, code="HELD_BY_REQUEST")
    await c.cancel(request_id)
    # Not reversed yet: the write mode needs the storno to stand.
    assert await c.revert(voucher) == RevertResult(ok=False, code="VOUCHER_INVALID")
    assert (await c.invoice())["deduction_total"] == 3750

    await c.storno(voucher)
    assert await c.revert(voucher) == RevertResult(ok=True, reverted=True, status="partially_paid", remaining_amount=Decimal(3750))
    invoice = await c.invoice()
    assert (invoice["status"], invoice["remaining_amount"], invoice["deduction_total"]) == ("partially_paid", 3750, 0)
    assert (invoice["deduction_personnummer_encrypted"], invoice["deduction_personnummer_last4"], invoice["paid_at"]) == (None, None, None)
    for item in await c.items():
      assert (item.deduction_type, item.deduction_amount, item.labor_hours, item.work_type) == (None, 0, None, None)
    applied, reverted = await c.events()
    assert applied.payload["action"] == "applied"
    assert reverted.payload == {
      "action": "reverted",
      "journal_entry_id": str(voucher),
      "deduction_total": 3750,
      "status_before": "paid",
      "status_after": "partially_paid",
      "remaining_before": 0,
      "remaining_after": 3750,
    }
    # Already reverted.
    assert await c.revert(voucher) == RevertResult(ok=True)

  async def test_an_invoice_paid_in_full_stays_paid_on_its_day(self, session: AsyncSession) -> None:
    c = await seed_case(session, paid=6250)
    voucher = await c.voucher()
    await c.apply(voucher=voucher, paid_amount=Decimal(6250))
    await c.storno(voucher)
    await session.execute(text("UPDATE invoices SET paid_amount = 10000 WHERE id = :i"), {"i": c.invoice_id})
    assert await c.revert(voucher) == RevertResult(ok=True, reverted=True, status="paid", remaining_amount=Decimal(0))
    assert (await c.invoice())["paid_at"].isoformat() == "2026-09-01T12:00:00+00:00"

  async def test_answers_forbidden_to_a_user_outside_the_company_and_refuses_another_invoices_voucher(self, session: AsyncSession) -> None:
    c, other = await seed_case(session), await seed_case(session)
    voucher = await c.voucher()
    async with as_user(session, await insert_user(session)):
      assert await c.revert(voucher, check_only=True) == RevertResult(ok=False, code="FORBIDDEN")
    assert await c.revert(await other.voucher(), check_only=True) == RevertResult(ok=False, code="VOUCHER_INVALID")

  async def test_reverse_entry_refuses_a_held_invoice_and_reverts_a_released_one(self, session: AsyncSession) -> None:
    c = await seed_case(session)
    await activate_accounts(LedgerOperationContext(session, c.s.company_id, structlog.get_logger(), c.s.user_id), ["1510", "1513"])
    voucher = await c.voucher(number=100)
    await c.apply(voucher=voucher)
    request_id = await c.hold()
    with pytest.raises(MigratedDeductionHeldByRequestError):
      await reverse_entry(session, c.s.company_id, c.s.user_id, str(voucher))
    assert await scalar(session, "SELECT status FROM journal_entries WHERE id = :v", v=voucher) == "posted"

    await c.cancel(request_id)
    await reverse_entry(session, c.s.company_id, c.s.user_id, str(voucher))
    assert await scalar(session, "SELECT status FROM journal_entries WHERE id = :v", v=voucher) == "reversed"
    invoice = await c.invoice()
    assert (invoice["deduction_total"], invoice["remaining_amount"]) == (0, 10000)
