"""The receipt follows its invoice, on real rows. Port of src/lib/operations/__tests__/inbox-companion.test.ts; where the TS mocked the match
and the link, they run."""

from dataclasses import dataclass
from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.agent import service
from api.documents.repository import RpcError
from api.operations.inbox_companion import companion_context, follow_paired_receipt
from api.tests.agent.commit_world import CommitWorld
from api.tests.agent.rows import insert_row, scalars

pytestmark = pytest.mark.asyncio

MISSING = "00000000-0000-4000-8000-000000000000"
INVOICE = {
  "documentKind": "supplier_invoice",
  "supplier": {"name": "X Corp."},
  "invoice": {"invoiceNumber": "J0LVRPBD-0003", "invoiceDate": "2026-10-03", "dueDate": "2026-10-03", "currency": "SEK"},
  "totals": {"total": 83},
}
RECEIPT = {
  "documentKind": "receipt",
  "supplier": {"name": "X Corp."},
  "invoice": {"invoiceNumber": "J0LVRPBD-0003", "invoiceDate": "2026-10-03", "currency": "SEK"},
  "totals": {"total": 83},
  "payment": {"method": "card", "cardLast4": "3667"},
}
NOT_BOOKED, NO_RECEIPT = {"status": "waiting", "reason": "invoice_not_booked"}, {"status": "no_receipt"}


def completed(entry: str, row: str | None = None) -> dict[str, Any]:
  return {"status": "completed", "journal_entry_id": entry, "transaction_id": row}


@dataclass
class Mail:
  """An invoice and its receipt, attachments of one mail."""

  world: CommitWorld
  entry: str
  """A posted verifikat of the purchase."""
  invoice: str = ""
  receipt: str = ""

  async def arrives(self, invoice: dict[str, Any] | None = None, receipt: dict[str, Any] | None = None) -> None:
    self.invoice = await self.item(INVOICE, **(invoice or {}))
    self.receipt = await self.item(RECEIPT, **(receipt or {}))

  async def item(self, reading: dict[str, Any], **columns: Any) -> str:
    values = {"extracted_data": reading, "resend_email_id": "mail-x", "source": "email", **columns}
    if "document_id" not in values:
      values["document_id"] = await self.world.document()
    return await self.world.inbox_item(**values)

  async def bank_row(self, entry: str | None) -> str:
    return await self.world.transaction(-83, date(2026, 10, 3), journal_entry_id=entry)

  async def registered(self, *rows: str | None) -> str:
    """A supplier invoice with one payment per bank row."""
    invoice = await self.world.supplier_invoice(83)
    company = {"company_id": self.world.company, "user_id": self.world.tenant.user_id}
    for row in rows:
      payment = {"payment_date": date(2026, 10, 3), "amount": 83, "currency": "SEK", "transaction_id": row, "journal_entry_id": self.entry}
      await insert_row(self.world.session, "supplier_invoice_payments", supplier_invoice_id=invoice, **company, **payment)
    return invoice

  async def follow(self, invoice: str | None = None, receipt: str | None = None) -> Any:
    session, tenant = self.world.session, self.world.tenant
    return await service.follow_invoice_with_receipt(session, tenant.company_id, tenant.user_id, invoice or self.invoice, receipt or self.receipt)

  async def followed(self) -> Any:
    outcome = await self.follow()
    assert outcome["ok"], outcome
    return outcome["data"]

  async def paired(self, item: str) -> Any:
    world = self.world
    return await follow_paired_receipt(companion_context(world.session, world.company, world.tenant.user_id), item)

  async def settled(self, supplier_invoice: str) -> Any:
    world = self.world
    return await service.follow_receipts_of_supplier_invoice(world.session, str(world.company), str(world.tenant.user_id), supplier_invoice)

  async def state(self, item: str) -> tuple[str | None, str | None, str | None]:
    """(bank row, stamp, the verifikat of its document)."""
    row = await self.world.row("invoice_inbox_items", item)
    document = await self.world.row("document_attachments", row["document_id"])
    held = (row["matched_transaction_id"], row["created_journal_entry_id"], document["journal_entry_id"])
    return tuple(str(value) if value else None for value in held)  # type: ignore[return-value]


OPEN = (None, None, None)


@pytest_asyncio.fixture
async def mail(world: CommitWorld) -> Mail:
  return Mail(world, await world.voucher(("5410", 83, 0), ("1930", 0, 83), day="2026-10-03"))


class TestTheReceiptFollowsItsInvoice:
  async def test_onto_the_payment_of_the_supplier_invoice_it_was_registered_as(self, mail: Mail) -> None:
    row = await mail.bank_row(mail.entry)
    await mail.arrives({"created_supplier_invoice_id": await mail.registered(row)})
    assert await mail.followed() == completed(mail.entry, row)
    assert await mail.state(mail.receipt) == (row, mail.entry, mail.entry)

  async def test_onto_the_bank_row_the_invoice_is_matched_to(self, mail: Mail) -> None:
    row = await mail.bank_row(mail.entry)
    await mail.arrives({"matched_transaction_id": row, "created_journal_entry_id": mail.entry})
    assert await mail.followed() == completed(mail.entry, row)
    assert await mail.state(mail.receipt) == (row, mail.entry, mail.entry)

  async def test_onto_the_invoices_own_verifikat(self, mail: Mail) -> None:
    await mail.arrives({"created_journal_entry_id": mail.entry})
    assert await mail.followed() == completed(mail.entry)
    assert await mail.state(mail.receipt) == (None, mail.entry, mail.entry)
    document = (await mail.world.row("invoice_inbox_items", mail.receipt))["document_id"]
    linked = await mail.world.row("document_attachments", document)
    assert (linked["link_basis"], linked["link_evidence"]["rule_id"]) == ("user_confirmed", "inbox_receipt_pair:invoice_number")

  async def test_onto_the_verifikat_that_holds_the_invoices_document_without_a_stamp(self, mail: Mail) -> None:
    await mail.arrives({"document_id": await mail.world.document(mail.entry)})
    assert await mail.followed() == completed(mail.entry)
    assert await mail.state(mail.receipt) == (None, mail.entry, mail.entry)

  async def test_a_reversed_verifikat_holds_nothing(self, mail: Mail) -> None:
    await mail.arrives({"document_id": await mail.world.document(mail.entry)})
    await mail.world.done("reverse_entry", {"entry_id": mail.entry})
    assert await mail.followed() == NOT_BOOKED
    assert await mail.state(mail.receipt) == OPEN

  async def test_a_receipt_whose_document_cannot_be_linked_stays(self, mail: Mail) -> None:
    other = await mail.world.voucher(("5410", 83, 0), ("1930", 0, 83), day="2026-10-04")
    held = {"document_id": await mail.world.document(other)}
    await mail.world.done("reverse_entry", {"entry_id": other})
    await mail.arrives({"created_journal_entry_id": mail.entry}, held)
    assert await mail.followed() == {"status": "waiting", "reason": "receipt_not_linked"}
    assert await mail.state(mail.receipt) == (None, None, other)
    # On a bank row: matched, and not completed on its verifikat.
    row = await mail.bank_row(mail.entry)
    await mail.world.execute("UPDATE invoice_inbox_items SET matched_transaction_id = :row WHERE id = :id", row=row, id=mail.invoice)
    assert await mail.followed() == {"status": "waiting", "reason": "receipt_not_linked"}

  async def test_waits_while_the_invoice_is_not_booked(self, mail: Mail) -> None:
    await mail.arrives()
    assert await mail.followed() == NOT_BOOKED
    open_row = await mail.bank_row(None)
    await mail.world.execute("UPDATE invoice_inbox_items SET matched_transaction_id = :row WHERE id = :id", row=open_row, id=mail.invoice)
    assert await mail.followed() == NOT_BOOKED
    assert await mail.state(mail.receipt) == OPEN

  async def test_waits_while_it_is_unpaid_or_settled_by_several_rows(self, mail: Mail) -> None:
    await mail.arrives({"created_supplier_invoice_id": await mail.registered(None)})
    assert await mail.followed() == {"status": "waiting", "reason": "invoice_unpaid"}
    several = await mail.registered(await mail.bank_row(mail.entry), await mail.bank_row(None))
    await mail.world.execute("UPDATE invoice_inbox_items SET created_supplier_invoice_id = :s WHERE id = :id", s=several, id=mail.invoice)
    assert await mail.followed() == {"status": "waiting", "reason": "several_payments"}
    assert await mail.state(mail.receipt) == OPEN

  @pytest.mark.parametrize("receipt", [{"resend_email_id": "another-mail"}, {"extracted_data": {**RECEIPT, "totals": {"total": 166}}}])
  async def test_refuses_two_items_that_are_not_one_purchase(self, mail: Mail, receipt: dict[str, Any]) -> None:
    await mail.arrives({"created_journal_entry_id": mail.entry}, receipt)
    assert await mail.follow() == {"ok": False, "code": "INBOX_COMPANION_NOT_PAIRED"}
    assert await mail.state(mail.receipt) == OPEN

  async def test_the_receipt_is_not_the_invoices_invoice(self, mail: Mail) -> None:
    await mail.arrives()
    assert await mail.follow(mail.receipt, mail.invoice) == {"ok": False, "code": "INBOX_COMPANION_NOT_PAIRED"}

  async def test_a_receipt_already_handled(self, mail: Mail) -> None:
    booked = {"created_journal_entry_id": mail.entry}
    await mail.arrives(booked, booked)
    assert await mail.followed() == {"status": "already_done"}

  async def test_an_item_of_another_company_or_none(self, mail: Mail) -> None:
    await mail.arrives()
    assert await mail.follow(receipt=MISSING) == {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}
    session, tenant = mail.world.session, mail.world.tenant
    other = await service.follow_invoice_with_receipt(session, MISSING, tenant.user_id, mail.invoice, mail.receipt)
    assert other == {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}

  async def test_a_failed_read_is_an_error_never_a_guess(self, mail: Mail) -> None:
    outcome = await mail.follow("no id", "no id")
    assert (outcome["ok"], outcome["code"], outcome["error"] is not None) == (False, "UNKNOWN_ERROR", True)


class TestAfterADoorBookedTheInvoice:
  async def test_on_its_own_verifikat(self, mail: Mail) -> None:
    await mail.arrives({"created_journal_entry_id": mail.entry})
    assert await mail.paired(mail.invoice) == completed(mail.entry)
    assert await mail.state(mail.receipt) == (None, mail.entry, mail.entry)
    # A second run finds the receipt booked.
    assert await mail.paired(mail.invoice) == NO_RECEIPT

  async def test_with_its_bank_row(self, mail: Mail) -> None:
    row = await mail.bank_row(mail.entry)
    await mail.arrives({"matched_transaction_id": row, "created_journal_entry_id": mail.entry})
    assert await mail.paired(mail.invoice) == completed(mail.entry, row)
    assert await mail.state(mail.receipt) == (row, mail.entry, mail.entry)

  async def test_nothing_for_an_invoice_that_came_alone_the_open_receipt_or_no_item(self, mail: Mail) -> None:
    await mail.arrives({"created_journal_entry_id": mail.entry})
    assert await mail.paired(mail.receipt) == NO_RECEIPT
    assert await mail.paired(MISSING) == NO_RECEIPT
    await mail.world.execute("UPDATE invoice_inbox_items SET resend_email_id = 'another-mail' WHERE id = :id", id=mail.receipt)
    assert await mail.paired(mail.invoice) == NO_RECEIPT
    assert await mail.state(mail.receipt) == OPEN

  async def test_never_raises(self, mail: Mail) -> None:
    assert await mail.paired("no id") == {"status": "failed", "code": "UNKNOWN_ERROR"}
    # The caller's transaction lives on.
    assert await scalars(mail.world.session, "SELECT 1") == [1]


class TestAfterASupplierInvoiceWasSettled:
  async def test_the_receipt_joins_the_payments_verifikat(self, mail: Mail) -> None:
    row = await mail.bank_row(mail.entry)
    registered = await mail.registered(row)
    await mail.arrives({"created_supplier_invoice_id": registered})
    assert await mail.settled(registered) == [completed(mail.entry, row)]
    assert await mail.state(mail.receipt) == (row, mail.entry, mail.entry)

  async def test_still_unpaid_it_waits(self, mail: Mail) -> None:
    registered = await mail.registered()
    await mail.arrives({"created_supplier_invoice_id": registered})
    assert await mail.settled(registered) == [{"status": "waiting", "reason": "invoice_unpaid"}]
    assert await mail.state(mail.receipt) == OPEN

  async def test_a_supplier_invoice_registered_from_no_item_has_nothing_to_follow(self, mail: Mail) -> None:
    await mail.arrives()
    assert await mail.settled(await mail.registered()) == []

  async def test_a_failed_read_of_the_items_raises_to_the_event_consumer(self, mail: Mail) -> None:
    with pytest.raises(RpcError, match="could not be read: "):
      await mail.settled("no id")


class TestTheOtherWayRoundAndALockedPeriod:
  async def test_a_receipt_booked_first_takes_the_open_invoice_onto_its_verifikat(self, mail: Mail) -> None:
    await mail.arrives(receipt={"created_journal_entry_id": mail.entry})
    assert await mail.followed() == completed(mail.entry)
    assert await mail.state(mail.invoice) == (None, mail.entry, mail.entry)

  async def test_a_receipt_booked_on_its_bank_row_takes_the_invoice_onto_the_row(self, mail: Mail) -> None:
    row = await mail.bank_row(mail.entry)
    await mail.arrives(receipt={"matched_transaction_id": row, "created_journal_entry_id": mail.entry})
    assert await mail.followed() == completed(mail.entry, row)
    assert await mail.state(mail.invoice) == (row, mail.entry, mail.entry)

  async def test_the_door_that_booked_the_receipt_takes_the_invoice_along(self, mail: Mail) -> None:
    await mail.arrives(receipt={"created_journal_entry_id": mail.entry})
    assert await mail.paired(mail.receipt) == completed(mail.entry)

  @pytest.mark.parametrize("on_row", [False, True])
  async def test_a_verifikat_in_a_locked_period_takes_nothing_not_even_the_match(self, mail: Mail, on_row: bool) -> None:
    booked = {"created_journal_entry_id": mail.entry, **({"matched_transaction_id": await mail.bank_row(mail.entry)} if on_row else {})}
    await mail.arrives(receipt=booked)
    await mail.world.lock()
    assert await mail.followed() == {"status": "waiting", "reason": "entry_locked"}
    assert await mail.state(mail.invoice) == OPEN

  async def test_two_halves_with_different_amounts_are_no_purchase(self, mail: Mail) -> None:
    await mail.arrives(receipt={"created_journal_entry_id": mail.entry, "extracted_data": {**RECEIPT, "totals": {"total": 90}}})
    assert await mail.follow() == {"ok": False, "code": "INBOX_COMPANION_NOT_PAIRED"}
    assert await mail.state(mail.invoice) == OPEN
