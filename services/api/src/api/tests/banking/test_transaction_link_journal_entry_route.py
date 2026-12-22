"""Port of src/app/api/transactions/[id]/link-journal-entry/__tests__/route.test.ts (14): POST
/transactions/{id}/link-journal-entry.

The TS mocked logMatchEvent, clearSettledInvoiceSuggestions and the event bus (recorded here by `recorder`) and
queued every Supabase answer; here the transaction, verifikat, invoice and payment rows are database rows, a lost
optimistic lock is a trigger skipping the invoice UPDATE, and a failed invoice_payments insert a trigger refusing
it with the queued code. The verifikat books the row's bank leg, and the 1510 credit where an invoice is settled, as
the TS queues them (enqueueBankLinkLeg, invoice_settlement_side).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.conftest import fetch_row, insert_transaction, refuse, replica
from api.tests.banking.match_fakes import Recorder, insert_invoice, recorder
from api.tests.ledger.conftest import insert_entry, insert_period
from api.transactions import match_endpoints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["recorder"]


def link(client: httpx.AsyncClient, tx_id: Any, body: Any) -> Any:
  return client.post(f"/transactions/{tx_id}/link-journal-entry", json=body)


async def entry(
  session: AsyncSession, company: UUID, user: User, *, status: str = "posted", voucher_number: int = 12, amount: int = 1000, credit: str = "3001"
) -> UUID:
  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar()
  period = period or await insert_period(session, company, user.id)
  je, _ = await insert_entry(session, company, user.id, period, [("1930", amount, 0), (credit, 0, amount)], status=status, voucher_number=voucher_number)
  return je


async def tx(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  async with replica(session):
    return await insert_transaction(session, company, user.id, amount=columns.pop("amount", 1000), tx_date=date(2026, 5, 15), **columns)


@asynccontextmanager
async def invoice_update_matches_nothing(session: AsyncSession) -> AsyncIterator[None]:
  """A concurrent settlement wins the race: the optimistic invoice UPDATE matches no row."""
  await session.execute(text("CREATE FUNCTION skip_inv_update() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"))
  await session.execute(text("CREATE TRIGGER skip_inv_update BEFORE UPDATE ON invoices FOR EACH ROW EXECUTE FUNCTION skip_inv_update()"))
  try:
    yield
  finally:
    await session.execute(text("DROP TRIGGER skip_inv_update ON invoices"))
    await session.execute(text("DROP FUNCTION skip_inv_update()"))


class TestLinkJournalEntry:
  async def test_returns_400_when_journal_entry_id_is_missing(self, client: httpx.AsyncClient, company: UUID, recorder: Recorder) -> None:
    assert (await link(client, uuid4(), {})).status_code == 400

  async def test_returns_404_when_transaction_not_found(self, client: httpx.AsyncClient, company: UUID, recorder: Recorder) -> None:
    res = await link(client, uuid4(), {"journal_entry_id": str(uuid4())})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_TX_NOT_FOUND"

  async def test_returns_400_when_transaction_is_already_linked_to_a_live_posted_entry(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, recorder: Recorder
  ) -> None:
    prior = await entry(session, company, user, voucher_number=1)
    target = await entry(session, company, user, voucher_number=2)
    t = await tx(session, company, user, journal_entry_id=prior)
    res = await link(client, t, {"journal_entry_id": str(target)})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "LINK_TX_TX_ALREADY_LINKED"

  async def test_re_links_a_transaction_stranded_on_a_reversed_entry(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, recorder: Recorder
  ) -> None:
    stale = await entry(session, company, user, voucher_number=1)
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": stale})
    target = await entry(session, company, user, voucher_number=7)
    t = await tx(session, company, user, journal_entry_id=stale)
    res = await link(client, t, {"journal_entry_id": str(target)})
    assert res.status_code == 200
    assert res.json()["success"] is True
    assert res.json()["voucher_label"] == "A-7"
    assert (await fetch_row(session, "transactions", t))["journal_entry_id"] == target

  async def test_returns_404_when_journal_entry_not_found(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user)
    res = await link(client, t, {"journal_entry_id": str(uuid4())})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "LINK_TX_JE_NOT_FOUND"

  async def test_returns_400_when_journal_entry_is_not_posted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, recorder: Recorder
  ) -> None:
    draft = await entry(session, company, user, status="draft")
    t = await tx(session, company, user)
    res = await link(client, t, {"journal_entry_id": str(draft)})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "LINK_TX_JE_NOT_POSTED"

  async def test_happy_path_links_tx_without_invoice_no_new_bookkeeping_created(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, recorder: Recorder
  ) -> None:
    target = await entry(session, company, user, voucher_number=12)
    t = await tx(session, company, user)
    entries_before = (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one()
    res = await link(client, t, {"journal_entry_id": str(target)})
    assert res.status_code == 200
    body = res.json()
    assert body["success"] is True
    assert body["journal_entry_id"] == str(target)
    # Canonical format from format_voucher_label: series-number with hyphen.
    assert body["voucher_label"] == "A-12"
    assert body["invoice_id"] is None
    assert body["invoice_status"] is None
    assert "sale_journal_entry_id" not in body
    entries_after = (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one()
    assert entries_after == entries_before
    assert [e[2] for e in recorder.match_log] == ["linked_to_existing_voucher"]

  async def test_happy_path_with_invoice_links_tx_flips_invoice_to_paid_inserts_invoice_payments(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, recorder: Recorder
  ) -> None:
    target = await entry(session, company, user, voucher_number=1, credit="1510")
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=1000, remaining_amount=1000, paid_amount=0, stripe_payment_link_id="plink_1")
    res = await link(client, t, {"journal_entry_id": str(target), "invoice_id": str(inv)})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["success"] is True
    assert body["invoice_status"] == "paid"
    assert body["paid_amount"] == 1000
    assert body["remaining_amount"] == 0
    invoice_row = await fetch_row(session, "invoices", inv)
    assert invoice_row["paid_at"].isoformat() == "2026-05-15T12:00:00+00:00"
    payments = (await session.execute(text("SELECT amount, journal_entry_id FROM invoice_payments WHERE invoice_id = :i"), {"i": inv})).all()
    assert [(float(p.amount), p.journal_entry_id) for p in payments] == [(1000.0, target)]

    confirmed = [e for e in recorder.events if e.type == "invoice.match_confirmed"]
    assert len(confirmed) == 1
    payload = confirmed[0].payload
    assert (payload.invoice["status"], payload.invoice["paid_at"], payload.invoice["paid_amount"], payload.invoice["remaining_amount"]) == (
      "paid",
      "2026-05-15T12:00:00Z",
      1000,
      0,
    )
    assert (payload.transaction["invoice_id"], payload.transaction["journal_entry_id"]) == (str(inv), str(target))
    # Issue #1259: the settled invoice is no longer anyone's suggestion.
    assert recorder.cleared == [(str(company), "invoice", str(inv), None)]
    # The invoice.paid transition: once, with the full committed row.
    paid = [e for e in recorder.events if e.type == "invoice.paid"]
    assert len(paid) == 1
    paid_payload = paid[0].payload
    assert (paid_payload.invoice["id"], paid_payload.invoice["status"], paid_payload.invoice["stripe_payment_link_id"]) == (str(inv), "paid", "plink_1")
    assert (paid_payload.payment_amount, paid_payload.payment_date, paid_payload.user_id, paid_payload.company_id) == (
      1000,
      "2026-05-15",
      str(user.id),
      str(company),
    )

  async def test_leaves_the_suggestions_alone_on_a_partial_payment(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, recorder: Recorder
  ) -> None:
    target = await entry(session, company, user, voucher_number=1, credit="1510", amount=400)
    t = await tx(session, company, user, amount=400)
    inv = await insert_invoice(session, company, user.id, status="sent", total=1000, remaining_amount=1000, paid_amount=0)
    res = await link(client, t, {"journal_entry_id": str(target), "invoice_id": str(inv)})
    assert res.status_code == 200
    assert res.json()["invoice_status"] == "partially_paid"
    assert recorder.cleared == []
    # Money is still owed: the match is confirmed, the invoice is not paid.
    assert "invoice.match_confirmed" in recorder.event_types()
    assert "invoice.paid" not in recorder.event_types()

  async def test_returns_404_when_invoice_id_supplied_but_invoice_not_found(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, recorder: Recorder
  ) -> None:
    target = await entry(session, company, user, credit="1510")
    t = await tx(session, company, user)
    res = await link(client, t, {"journal_entry_id": str(target), "invoice_id": str(uuid4())})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "LINK_TX_INVOICE_NOT_FOUND"

  async def test_returns_400_when_supplied_invoice_is_not_in_an_open_state(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, recorder: Recorder
  ) -> None:
    target = await entry(session, company, user, credit="1510")
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="paid")
    res = await link(client, t, {"journal_entry_id": str(target), "invoice_id": str(inv)})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "LINK_TX_INVOICE_NOT_OPEN"

  async def test_returns_400_before_linking_when_supplied_invoice_is_a_credit_note(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, recorder: Recorder
  ) -> None:
    target = await entry(session, company, user, credit="1510")
    t = await tx(session, company, user)
    original = await insert_invoice(session, company, user.id, invoice_number="F-0")
    credit = await insert_invoice(session, company, user.id, status="sent", total=-1000, remaining_amount=-1000, credited_invoice_id=original)
    res = await link(client, t, {"journal_entry_id": str(target), "invoice_id": str(credit)})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "LINK_TX_INVOICE_CREDIT_NOTE"
    assert (await fetch_row(session, "transactions", t))["journal_entry_id"] is None

  async def test_returns_409_link_tx_invoice_race_when_optimistic_lock_loses_and_rolls_back_the_tx_link(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, recorder: Recorder
  ) -> None:
    target = await entry(session, company, user, credit="1510")
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=1000, remaining_amount=1000)
    async with invoice_update_matches_nothing(session):
      res = await link(client, t, {"journal_entry_id": str(target), "invoice_id": str(inv)})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "LINK_TX_INVOICE_RACE"
    row = await fetch_row(session, "transactions", t)
    assert (row["journal_entry_id"], row["invoice_id"], row["is_business"]) == (None, None, None)

  async def test_rolls_back_both_the_tx_link_and_the_invoice_update_when_invoice_payments_insert_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, recorder: Recorder
  ) -> None:
    target = await entry(session, company, user, credit="1510")
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=1000, remaining_amount=1000, paid_amount=0)
    async with refuse(session, "invoice_payments", "INSERT", message="unexpected", errcode="XX000"):
      res = await link(client, t, {"journal_entry_id": str(target), "invoice_id": str(inv)})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "MATCH_INVOICE_RECORD_PAYMENT_FAILED"
    invoice_row = await fetch_row(session, "invoices", inv)
    assert (invoice_row["status"], float(invoice_row["paid_amount"]), float(invoice_row["remaining_amount"])) == ("sent", 0.0, 1000.0)
    assert (await fetch_row(session, "transactions", t))["journal_entry_id"] is None

  async def test_names_the_sale_verifikat_the_link_booked_first(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fortknox's own case: the TS suite mocks the sale-first rule away, so nothing there reads the route's field."""
    result = {
      "journalEntryId": "je-1",
      "voucherLabel": "A-12",
      "invoiceId": "inv-1",
      "invoiceStatus": "paid",
      "paidAmount": 1000,
      "remainingAmount": 0,
      "saleJournalEntryId": "je-sale",
    }

    async def linked(*_args: Any) -> dict[str, Any]:
      return {"ok": True, "result": result}

    monkeypatch.setattr(match_endpoints, "link_transaction_to_journal_entry", linked)
    res = await link(client, uuid4(), {"journal_entry_id": str(uuid4())})
    assert res.status_code == 200
    assert res.json()["sale_journal_entry_id"] == "je-sale"
