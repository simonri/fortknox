"""Ports of src/lib/invoices/__tests__/uncredit-invoice.test.ts (26) and
src/app/api/invoices/[id]/uncredit/__tests__/route.test.ts (7), over a credited invoice with its credit note's posted
verifikat: the storno is the engine's own.

Pins the rule: a credit is undone only while its credit note never reached the customer (an email the app sent refuses it, a
manual mark needs the person's word), the credit note's standing verifikat is stornoed (none when it already was), the credit
note is kept as cancelled with credit_undone_at, the original gets its status back from what is paid, and nothing is written
before every refusal has had its say."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.accounts.account_backfill import backfill_standard_bas_accounts
from api.bookkeeping import posting_port
from api.bookkeeping.service import EntryAlreadyReversedError, TargetPeriodLockedError
from api.invoices.service import OperationOutcome
from api.invoices.uncredit_invoice import credit_note_delivery, invoice_status_after_uncredit, uncredit_invoice
from api.models.user import User
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_fiscal_period, insert_posted_journal_entry
from api.tests.invoicing.conftest import insert_invoice, invoice_row
from api.tests.invoicing.invoice_file_rows import insert_delivery, insert_file
from api.tests.invoicing.test_invoice_id_route import spy_emits
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

MARKED_SENT = [{"channel": "manual", "status": "marked_sent"}]


class TestCreditNoteDelivery:
  def test_reads_an_email_the_app_sent_or_is_sending_as_delivered_whatever_the_provider_said_later(self) -> None:
    assert credit_note_delivery([{"channel": "email", "status": "sent"}], False) == "delivered"
    assert credit_note_delivery([{"channel": "email", "status": "pending"}], False) == "delivered"

  def test_reads_a_send_that_failed_as_no_delivery(self) -> None:
    assert credit_note_delivery([{"channel": "email", "status": "failed"}], False) == "none"
    assert credit_note_delivery([], False) == "none"

  def test_reads_a_manual_mark_and_an_imported_copy_as_marked_sent(self) -> None:
    assert credit_note_delivery(MARKED_SENT, False) == "marked_sent"
    assert credit_note_delivery([{"channel": "import", "status": "sent"}], False) == "marked_sent"

  def test_reads_a_credit_note_forwarded_to_the_collection_provider_as_delivered(self) -> None:
    assert credit_note_delivery([], True) == "delivered"

  def test_lets_an_email_win_over_a_manual_mark(self) -> None:
    assert credit_note_delivery([*MARKED_SENT, {"channel": "email", "status": "sent"}], False) == "delivered"


def restored(**columns: Any) -> tuple[str, Decimal]:
  result = invoice_status_after_uncredit({"total": 12500, **columns})
  return result.status, result.remaining_amount


class TestInvoiceStatusAfterUncredit:
  def test_gives_a_paid_invoice_back_its_paid_status_and_nothing_left_to_pay(self) -> None:
    assert restored(paid_amount=12500) == ("paid", 0)

  def test_gives_an_unpaid_invoice_back_sent_and_its_whole_amount(self) -> None:
    assert restored(paid_amount=0) == ("sent", 12500)

  def test_reads_a_part_payment_as_partly_paid(self) -> None:
    assert restored(paid_amount=2500) == ("partially_paid", 10000)

  def test_measures_a_rot_invoice_against_the_customer_share_not_the_gross_total(self) -> None:
    assert restored(paid_amount=8750, deduction_total=3750) == ("paid", 0)
    assert restored(paid_amount=0, deduction_total=3750) == ("sent", 8750)


@dataclass
class World:
  session: AsyncSession
  company: UUID
  user: User
  seeded: Seeded
  original: UUID
  credit: UUID
  credit_entry: UUID

  async def run(self, invoice: UUID | None = None, *, attest: bool = False, dry_run: bool = False) -> OperationOutcome:
    async with as_user(self.session, self.user.id, self.company):
      return await uncredit_invoice(
        self.session,
        self.company,
        self.user.id,
        structlog.get_logger("test"),
        str(invoice or self.original),
        attest_not_delivered=attest,
        dry_run=dry_run,
      )

  async def mark_sent(self) -> None:
    await insert_delivery(self.session, self.company, self.user.id, self.credit, status="marked_sent")

  async def email(self) -> None:
    await insert_delivery(self.session, self.company, self.user.id, self.credit, await insert_file(self.session, self.company, self.user.id))

  async def rows(self) -> tuple[dict[str, Any], dict[str, Any]]:
    return await invoice_row(self.session, self.original), await invoice_row(self.session, self.credit)

  async def stornos(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(
      text("SELECT id, reverses_id, entry_date, status FROM journal_entries WHERE company_id = :c AND source_type = 'storno'"), {"c": self.company}
    )
    return [dict(r) for r in rows.mappings()]

  @asynccontextmanager
  async def unguarded(self) -> AsyncIterator[None]:
    """Rows that only have to exist: their own triggers and foreign keys are off for the block."""
    await self.session.execute(text("SET LOCAL session_replication_role = replica"))
    yield
    await self.session.execute(text("SET LOCAL session_replication_role = origin"))

  @asynccontextmanager
  async def untouched(self) -> AsyncIterator[None]:
    """Nothing is written in the block: both invoices and the verifikat stay as they are."""
    before = await self.rows()
    yield
    assert await self.rows() == before
    assert await self.stornos() == []


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  seeded = Seeded(user.id, company, await insert_fiscal_period(session, user.id, company))
  await backfill_standard_bas_accounts(session, company, user.id, ["1510", "2611", "3001"])
  original = await insert_invoice(session, company, user.id, status="credited", invoice_number="1042", paid_amount=Decimal(12500), remaining_amount=Decimal(0))
  lines = (Line("3001", debit_amount=10000), Line("2611", debit_amount=2500), Line("1510", credit_amount=12500))
  entry = await insert_posted_journal_entry(
    session, seeded, voucher_series="B", voucher_number=2, entry_date=date(2026, 11, 6), source_type="credit_note", lines=lines
  )
  credit = await insert_invoice(
    session,
    company,
    user.id,
    status="sent",
    invoice_number="KR-1042",
    credited_invoice_id=original,
    journal_entry_id=entry,
    subtotal=Decimal(-10000),
    vat_amount=Decimal(-2500),
    total=Decimal(-12500),
  )
  return World(session, company, user, seeded, original, credit, entry)


@pytest.mark.asyncio
class TestUncreditInvoice:
  async def test_answers_not_found_for_an_unknown_invoice(self, world: World) -> None:
    result = await world.run(uuid4())
    assert (result.ok, result.code) == (False, "INVOICE_NOT_FOUND")

  async def test_changes_nothing_on_an_invoice_that_is_not_credited_a_credit_note_among_them(self, world: World) -> None:
    paid = await insert_invoice(world.session, world.company, world.user.id, status="paid", invoice_number="1050", paid_amount=Decimal(12500))
    for invoice in (paid, world.credit):
      before = await invoice_row(world.session, invoice)
      async with world.untouched():
        result = await world.run(invoice)
      assert (result.ok, result.data.changed, result.data.reversal_entry_id) == (True, False, None)
      assert await invoice_row(world.session, invoice) == before

  async def test_refuses_a_credit_note_the_app_emailed_to_the_customer_and_offers_the_copy(self, world: World) -> None:
    await world.email()
    async with world.untouched():
      result = await world.run(attest=True)
    assert (result.ok, result.code) == (False, "INVOICE_UNCREDIT_DELIVERED")
    assert result.details == {"credit_note_id": str(world.credit), "credit_note_number": "KR-1042", "copy_from_invoice_id": str(world.original)}

  async def test_refuses_a_credit_note_forwarded_to_the_collection_provider(self, world: World) -> None:
    async with world.unguarded():
      await world.session.execute(
        text("""
          INSERT INTO collection_payment_forwards (company_id, case_id, kind, credit_invoice_id, amount, payment_date, status, forwarded_at, sent_amount)
          VALUES (:c, :case, 'credit_note', :credit, 12500, '2026-11-06', 'forwarded', now(), 12500)
        """),
        {"c": world.company, "case": uuid4(), "credit": world.credit},
      )
    async with world.untouched():
      result = await world.run()
    assert (result.ok, result.code) == (False, "INVOICE_UNCREDIT_DELIVERED")

  async def test_needs_the_attestation_for_a_credit_note_marked_as_sent_and_writes_nothing_without_it(self, world: World) -> None:
    await world.mark_sent()
    async with world.untouched():
      result = await world.run()
    assert (result.ok, result.code) == (False, "INVOICE_UNCREDIT_ATTESTATION_REQUIRED")

  async def test_stornoes_the_credit_verifikat_keeps_the_credit_note_as_undone_and_restores_the_original_on_the_attestation(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await world.mark_sent()
    emitted = spy_emits(monkeypatch)

    result = await world.run(attest=True)

    assert result.ok, result
    [storno] = await world.stornos()
    # No reversal date is given: the storno is dated on the credit verifikat's own date.
    assert (storno["reverses_id"], storno["entry_date"], storno["status"]) == (world.credit_entry, date(2026, 11, 6), "posted")
    data = result.data
    assert (data.changed, data.credit_note_id, data.reversal_entry_id, data.invoice["status"]) == (True, str(world.credit), str(storno["id"]), "paid")
    original, credit = await world.rows()
    assert (original["status"], original["remaining_amount"]) == ("paid", 0)
    assert credit["status"] == "cancelled"
    assert credit["credit_undone_at"] is not None
    [payload] = [e.payload for e in emitted if e.type == "invoice.uncredited"]
    assert (payload.credit_note_id, payload.reversal_entry_id, payload.delivery_basis, payload.user_id, payload.company_id) == (
      str(world.credit),
      str(storno["id"]),
      "attested_not_delivered",
      str(world.user.id),
      str(world.company),
    )

  async def test_restores_without_a_storno_when_the_credit_verifikat_was_already_stornoed_by_hand(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await reverse(world, world.credit_entry)
    before = await world.stornos()
    emitted = spy_emits(monkeypatch)

    result = await world.run()

    assert result.ok, result
    assert (result.data.changed, result.data.reversal_entry_id) == (True, None)
    assert await world.stornos() == before
    original, credit = await world.rows()
    assert (original["status"], original["remaining_amount"], credit["status"]) == ("paid", 0, "cancelled")
    [payload] = [e.payload for e in emitted if e.type == "invoice.uncredited"]
    assert (payload.reversal_entry_id, payload.delivery_basis) == (None, "no_delivery")

  async def test_finishes_a_run_that_stopped_after_it_kept_the_credit_note_as_undone(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await reverse(world, world.credit_entry)
    undone_at = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)
    await world.session.execute(text("UPDATE invoices SET status = 'cancelled', credit_undone_at = :at WHERE id = :id"), {"at": undone_at, "id": world.credit})
    emitted = spy_emits(monkeypatch)

    result = await world.run()

    assert result.ok, result
    assert (result.data.changed, result.data.credit_note_id, result.data.reversal_entry_id) == (True, str(world.credit), None)
    original, credit = await world.rows()
    assert (original["status"], original["remaining_amount"], credit["credit_undone_at"]) == ("paid", 0, undone_at)
    assert len([e for e in emitted if e.type == "invoice.uncredited"]) == 1

  async def test_stornoes_the_live_correction_when_the_credit_verifikat_was_corrected(self, world: World) -> None:
    lines = (Line("3001", debit_amount=10000), Line("2611", debit_amount=2500), Line("1510", credit_amount=12500))
    await reverse(world, world.credit_entry)
    correction = await insert_posted_journal_entry(
      world.session,
      world.seeded,
      voucher_series="C",
      voucher_number=4,
      entry_date=date(2026, 11, 6),
      source_type="correction",
      correction_of_id=world.credit_entry,
      lines=lines,
    )

    result = await world.run()

    assert result.ok, result
    assert [s["reverses_id"] for s in await world.stornos() if str(s["id"]) == result.data.reversal_entry_id] == [correction]

  async def test_carries_on_when_the_verifikat_was_stornoed_between_the_read_and_the_storno(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    raise_on_reverse(monkeypatch, EntryAlreadyReversedError())
    result = await world.run()
    assert result.ok, result
    assert (result.data.changed, result.data.reversal_entry_id) == (True, None)
    original, credit = await world.rows()
    assert (original["status"], credit["status"]) == ("paid", "cancelled")

  async def test_stops_with_the_engine_refusal_when_the_storno_is_refused_and_leaves_both_rows_as_they_are(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    refusal = TargetPeriodLockedError("2026-11-06", "2026-11-30")
    raise_on_reverse(monkeypatch, refusal)
    async with world.untouched():
      result = await world.run()
    assert (result.ok, result.error) == (False, refusal)

  async def test_refuses_while_a_refund_of_the_credit_note_stands(self, world: World) -> None:
    async with world.unguarded():
      await world.session.execute(text("UPDATE invoices SET paid_amount = -12500 WHERE id = :id"), {"id": world.credit})
    async with world.untouched():
      result = await world.run()
    assert (result.ok, result.code) == (False, "INVOICE_UNCREDIT_REFUNDED")

  @pytest.mark.parametrize("reason", ["accrual_schedules", "customer_loss"])
  async def test_refuses_a_credit_that_ended_periodiseringar_or_touched_a_kundforlust_decision(self, world: World, reason: str) -> None:
    params = {"id": uuid4(), "u": world.user.id, "c": world.company, "i": world.original}
    async with world.unguarded():
      if reason == "accrual_schedules":
        await world.session.execute(
          text("""
            INSERT INTO accrual_schedules (id, user_id, company_id, direction, invoice_id, balance_account, target_account, total_amount, period_start,
                                           period_end, months, status)
            VALUES (:id, :u, :c, 'revenue', :i, '2970', '3001', 10000, '2026-01-01', '2026-12-31', 12, 'cancelled')
          """),
          params,
        )
      else:
        await world.session.execute(
          text("""
            INSERT INTO invoice_write_offs (id, company_id, invoice_id, kind, entry_date, amount, net_amount, vat_amount, journal_entry_id, reason, decided_by)
            VALUES (:id, :c, :i, 'doubtful', '2026-08-01', 10000, 10000, 0, :je, 'Konkurs', :u)
          """),
          {**params, "je": uuid4()},
        )
    async with world.untouched():
      result = await world.run()
    assert (result.ok, result.code) == (False, "INVOICE_UNCREDIT_NOT_REVERSIBLE")
    assert result.details["reason"] == reason

  @pytest.mark.parametrize("credit_notes", ["none", "two", "resting at credited"])
  async def test_refuses_an_original_whose_credit_is_not_one_issued_credit_note(self, world: World, credit_notes: str) -> None:
    async with world.unguarded():
      if credit_notes == "none":
        await world.session.execute(text("UPDATE invoices SET credited_invoice_id = NULL WHERE id = :id"), {"id": world.credit})
      elif credit_notes == "two":
        await insert_invoice(
          world.session, world.company, world.user.id, status="sent", invoice_number="KR-1043", credited_invoice_id=world.original, total=Decimal(-1)
        )
      else:
        await world.session.execute(text("UPDATE invoices SET status = 'credited' WHERE id = :id"), {"id": world.credit})
    async with world.untouched():
      result = await world.run()
    assert (result.ok, result.code, result.details["reason"]) == (False, "INVOICE_UNCREDIT_NOT_REVERSIBLE", "credit_note_state")

  async def test_fails_closed_when_the_delivery_history_cannot_be_read(self, world: World) -> None:
    async with world.untouched():
      # Without a signed-in user the history reader refuses (42501).
      result = await uncredit_invoice(world.session, world.company, world.user.id, structlog.get_logger("test"), str(world.original))
    assert (result.ok, result.code) == (False, "UNKNOWN_ERROR")

  async def test_dry_run_says_what_it_would_do_the_attestation_it_needs_and_the_storno_and_writes_nothing(self, world: World) -> None:
    await world.mark_sent()
    async with world.untouched():
      result = await world.run(dry_run=True)
    assert (result.ok, result.dry_run) == (True, True)
    expected = {
      "changed": True,
      "credit_note_id": str(world.credit),
      "credit_note_number": "KR-1042",
      "delivery": "marked_sent",
      "attestation_required": True,
      "posts_storno": True,
      "credit_voucher": "B2",
      "storno_date": "2026-11-06",
      "restored_status": "paid",
      "remaining_amount": 0,
    }
    assert {k: result.preview[k] for k in expected} == expected

  async def test_dry_run_refuses_a_storno_the_locked_period_would_refuse(self, world: World) -> None:
    async with world.unguarded():
      await world.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": world.seeded.fiscal_period_id})
    async with world.untouched():
      result = await world.run(dry_run=True)
    assert (result.ok, result.code) == (False, "PERIOD_LOCKED")
    assert result.details["entry_date"] == "2026-11-06"


async def reverse(world: World, entry_id: UUID) -> None:
  """The storno a person posted by hand."""
  from api.bookkeeping import engine

  async with as_user(world.session, world.user.id, world.company):
    await engine.reverse_entry(world.session, world.company, world.user.id, entry_id=str(entry_id))


def raise_on_reverse(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
  async def refuse(*_args: Any, **_kwargs: Any) -> Any:
    raise error

  monkeypatch.setattr(posting_port, "reverse_journal_entry", refuse)


@pytest.mark.asyncio
class TestUncreditRoute:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, world: World) -> None:
    async with world.untouched():
      assert (await anonymous(app, "POST", f"/invoices/{world.original}/uncredit")).status_code == 401

  async def test_returns_400_for_an_id_that_is_not_a_uuid(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/invoices/not-a-uuid/uncredit", json={})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "VALIDATION_ERROR")

  async def test_returns_400_for_a_body_of_the_wrong_shape(self, client: httpx.AsyncClient, world: World) -> None:
    async with world.untouched():
      assert (await client.post(f"/invoices/{world.original}/uncredit", json={"attest_not_delivered": "yes"})).status_code == 400

  async def test_returns_404_when_the_invoice_is_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(f"/invoices/{uuid4()}/uncredit", json={})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INVOICE_NOT_FOUND")

  async def test_answers_a_delivered_credit_note_with_409_and_its_details(self, client: httpx.AsyncClient, world: World) -> None:
    await world.email()
    res = await client.post(f"/invoices/{world.original}/uncredit", json={"attest_not_delivered": True})
    assert (res.status_code, res.json()["error"]["code"]) == (409, "INVOICE_UNCREDIT_DELIVERED")
    assert "kopia" in res.json()["error"]["message"]
    assert res.json()["error"]["details"]["copy_from_invoice_id"] == str(world.original)

  async def test_dry_run_hands_the_flag_through_and_answers_the_preview(self, client: httpx.AsyncClient, world: World) -> None:
    await world.mark_sent()
    async with world.untouched():
      res = await client.post(f"/invoices/{world.original}/uncredit", json={"dry_run": True})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["attestation_required"], data["posts_storno"], data["remaining_amount"]) == (True, True, 0)

  async def test_undoes_the_credit_with_the_attestation_and_answers_the_restored_invoice(self, client: httpx.AsyncClient, world: World) -> None:
    await world.mark_sent()
    res = await client.post(f"/invoices/{world.original}/uncredit", json={"attest_not_delivered": True})
    assert res.status_code == 200
    body = res.json()
    [storno] = await world.stornos()
    assert (body["data"]["id"], body["data"]["status"], body["data"]["remaining_amount"]) == (str(world.original), "paid", 0)
    assert (body["changed"], body["credit_note_id"], body["reversal_entry_id"]) == (True, str(world.credit), str(storno["id"]))
