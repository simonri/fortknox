"""Approved sends of an invoice and markings as sent. Ports of src/lib/pending-operations/__tests__/{invoice-issue-executors,
send-invoice-mailbox-executor,send-invoice-payment-link,commit-duplicate-guard}.test.ts and the send and mark-sent parts of executors.test.ts:
the invoice is issued and booked for real, the email service and the PDF template are stand-ins."""

from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.agent.pending.commit import invoice_send
from api.invoices.invoice_attachments import list_invoice_attachments
from api.mailer.service import EmailAttachment, SendEmailResult
from api.tests.agent.commit_world import CommitWorld
from api.tests.agent.conftest import Calls, scalars
from api.tests.invoicing.conftest import FakeEmailService, RenderSpy, email_service, render_spy

pytestmark = pytest.mark.asyncio

__all__ = ["email_service", "render_spy"]

MISSING = "00000000-0000-4000-8000-000000000000"
BOTH = pytest.mark.parametrize("operation_type", ["send_invoice", "mark_invoice_sent"])


@pytest_asyncio.fixture(autouse=True)
async def company(world: CommitWorld, email_service: FakeEmailService, render_spy: RenderSpy) -> None:
  render_spy.buffer = b"%PDF-1.4\n%%EOF"
  await world.chart("1510", "1930", "2611", "3001")
  await world.settings(company_name="Byrån AB", bankgiro="5050-1055", org_number="5560360793", vat_number="SE556036079301", invoice_prefix="F-")


def many(name: str, count: int) -> list[str]:
  return [f"{name}{i}@example.se" for i in range(count)]


async def draft(world: CommitWorld, *, customer: dict[str, Any] | None = None, **columns: Any) -> str:
  """An unnumbered draft to a customer with an email address."""
  dates = {"invoice_date": date(2026, 5, 4), "due_date": date(2026, 6, 3)}
  customer_id = await world.customer(**{"email": "kund@example.se", **(customer or {})})
  return await world.invoice(**{"status": "draft", "invoice_number": None, "customer_id": customer_id, "remaining_amount": 1250, **dates, **columns})


async def deliveries(world: CommitWorld, invoice: str) -> list[Any]:
  return await scalars(world.session, "SELECT row_to_json(d) FROM invoice_deliveries d WHERE invoice_id = CAST(:id AS uuid)", id=invoice)


async def untouched(world: CommitWorld, invoice: str) -> bool:
  """Still an unbooked draft."""
  row = await world.row("invoices", invoice)
  return (row["status"], row["journal_entry_id"], await world.count("journal_entries")) == ("draft", None, 0)


class TestSend:
  async def test_numbers_books_and_then_emails(self, world: CommitWorld, email_service: FakeEmailService, render_spy: RenderSpy) -> None:
    invoice = await draft(world)
    data = await world.done("send_invoice", {"invoice_id": invoice})
    row = await world.row("invoices", invoice)
    assert (row["status"], bool(row["invoice_number"])) == ("sent", True)
    assert await world.lines(row["journal_entry_id"]) == {"1510": 1250, "2611": -250, "3001": -1000}
    (mail,) = email_service.sent
    assert (mail.to in ("kund@example.se", ["kund@example.se"]), row["invoice_number"] in mail.subject) == (True, True)
    assert data
    (delivery,) = await deliveries(world, invoice)
    assert delivery["status"] in ("sent", "accepted")
    # The customer's PDF carries no UTKAST stamp.
    assert render_spy.last.invoice["status"] == "sent"
    again = await world.approve("send_invoice", {"invoice_id": invoice})
    assert (again.refusal, len(email_service.sent)) == ((409, None, "rejected"), 1)

  async def test_a_refused_verifikat_emails_nothing(self, world: CommitWorld, email_service: FakeEmailService) -> None:
    invoice = await draft(world)
    await world.lock()
    approved = await world.approve("send_invoice", {"invoice_id": invoice})
    assert (approved.result["status"] != "committed", email_service.sent, await untouched(world, invoice)) == (True, [], True)

  async def test_an_email_that_fails_after_the_verifikat_names_it(self, world: CommitWorld, email_service: FakeEmailService) -> None:
    email_service.result = SendEmailResult(success=False, error="smtp down")
    invoice = await draft(world)
    approved = await world.approve("send_invoice", {"invoice_id": invoice})
    row = await world.row("invoices", invoice)
    assert (row["status"], approved.row["status"]) == ("sent", "failed_partial")
    assert approved.row["result_data"]["posted_ids"] == {"journal_entry_id": str(row["journal_entry_id"])}

  async def test_a_pdf_that_cannot_be_made_takes_no_number(self, world: CommitWorld, email_service: FakeEmailService, render_spy: RenderSpy) -> None:
    render_spy.fail = RuntimeError("font")
    invoice = await draft(world)
    approved = await world.approve("send_invoice", {"invoice_id": invoice})
    assert (approved.result["http_status"], (await world.row("invoices", invoice))["invoice_number"], email_service.sent) == (500, None, [])

  async def test_attaches_the_staged_documents_and_emails_them_after_the_pdf(
    self, world: CommitWorld, email_service: FakeEmailService, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    extra = EmailAttachment(filename="avtal.pdf", content=b"%PDF-1.4", content_type="application/pdf")
    monkeypatch.setattr(invoice_send, "load_invoice_email_attachments", Calls([extra]))
    invoice, document = await draft(world), await world.document()
    await world.done("send_invoice", {"invoice_id": invoice, "attachment_document_ids": [document]})
    attached = await list_invoice_attachments(world.session, world.company, invoice)
    assert [str(row["document_id"]) for row in attached] == [document]
    assert [item.filename for item in email_service.sent[0].attachments][1:] == ["avtal.pdf"]

  async def test_a_document_that_is_gone_stops_it_before_anything_is_issued(self, world: CommitWorld, email_service: FakeEmailService) -> None:
    invoice = await draft(world)
    approved = await world.approve("send_invoice", {"invoice_id": invoice, "attachment_document_ids": [MISSING]})
    assert (approved.result["http_status"], approved.row["status"]) == (404, "rejected")
    assert (email_service.sent, await untouched(world, invoice)) == ([], True)

  @pytest.mark.parametrize(
    ("customer", "columns", "settings", "status"),
    [
      ({"email": None}, {}, {}, 400),
      ({}, {"document_type": "delivery_note"}, {}, 400),
      ({}, {"status": "cancelled"}, {}, 400),
      ({}, {"currency": "EUR", "exchange_rate": 11}, {}, 400),
      ({}, {}, {"vat_number": None}, 400),
      ({"invoice_email_cc_addresses": many("a", 9), "invoice_email_bcc_addresses": many("b", 9)}, {}, {"invoice_email_cc_addresses": many("c", 9)}, 400),
    ],
    ids=["no address", "delivery note", "makulerad", "no account in the currency", "no VAT number", "too many recipients"],
  )
  async def test_refuses_before_anything_is_issued(
    self, world: CommitWorld, email_service: FakeEmailService, customer: dict[str, Any], columns: dict[str, Any], settings: dict[str, Any], status: int
  ) -> None:
    if settings:
      await world.settings(**settings)
    invoice = await draft(world, customer=customer, **columns)
    approved = await world.approve("send_invoice", {"invoice_id": invoice})
    assert (approved.result["http_status"], approved.row["status"], email_service.sent) == (status, "rejected", [])
    assert await world.count("journal_entries") == 0

  async def test_refuses_without_an_email_service_or_an_invoice(self, world: CommitWorld, email_service: FakeEmailService) -> None:
    assert (await world.approve("send_invoice", {"invoice_id": MISSING})).refusal == (404, None, "rejected")
    email_service.configured = False
    assert (await world.approve("send_invoice", {"invoice_id": await draft(world)})).result["http_status"] == 500


class TestMailbox:
  PARAMS = {"invoice_id": MISSING, "channel": "kivra"}

  async def test_sends_to_the_staged_provider(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    send = Calls({"ok": True, "data": {"status": "sent", "delivery_id": "d1"}})
    monkeypatch.setattr(invoice_send, "send_invoice_to_digital_mailbox", send)
    data = await world.done("send_invoice", self.PARAMS)
    assert data == {"invoice_id": MISSING, "channel": "kivra", "status": "sent", "delivery_id": "d1"}
    assert send.seen[0][0][1:] == (world.company, world.tenant.user_id, MISSING, "kivra")

  async def test_keeps_the_sends_own_code_and_names_what_it_booked(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = {"ok": False, "code": "INVOICE_SEND_CANCELLED", "messageSv": "Kunden saknar Kivra."}
    monkeypatch.setattr(invoice_send, "send_invoice_to_digital_mailbox", Calls(refusal))
    approved = await world.approve("send_invoice", self.PARAMS)
    assert (approved.result["code"], approved.result["error"], approved.row["status"]) == ("INVOICE_SEND_CANCELLED", "Kunden saknar Kivra.", "rejected")
    monkeypatch.setattr(invoice_send, "send_invoice_to_digital_mailbox", Calls({**refusal, "details": {"journal_entry_id": "je-1"}}))
    approved = await world.approve("send_invoice", self.PARAMS)
    assert (approved.row["status"], approved.row["result_data"]["posted_ids"]) == ("failed_partial", {"journal_entry_id": "je-1"})

  async def test_refuses_a_tampered_channel(self, world: CommitWorld) -> None:
    for channel in ("fax", "", 0, False):
      approved = await world.approve("send_invoice", {**self.PARAMS, "channel": channel})
      assert (approved.refusal, approved.result["error"]) == ((400, "VALIDATION_ERROR", "rejected"), "Invalid channel"), channel


class TestPaymentLink:
  async def send(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, answer: Any) -> Any:
    self.apply = Calls(answer)
    monkeypatch.setattr(invoice_send, "apply_payment_link_to_invoice", self.apply)
    return await world.done("send_invoice", {"invoice_id": await draft(world)})

  async def test_a_failed_link_never_stops_the_send(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, email_service: FakeEmailService) -> None:
    plain = await self.send(world, monkeypatch, {})
    email_service.result = SendEmailResult(success=True, message_id="msg-2", provider="resend")
    failed = await self.send(world, monkeypatch, {"failure": "provider_error"})
    assert ("warning" in plain, len(email_service.sent)) == (False, 2)
    assert failed["warning"] == "Betalningslänken kunde inte skapas. Fakturan skickades utan betalningslänk."

  async def test_the_link_follows_into_the_email_and_the_pdf(
    self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, email_service: FakeEmailService, render_spy: RenderSpy
  ) -> None:
    def add_link(*args: Any) -> dict[str, Any]:
      args[3]["payment_link_url"] = "https://pay.example/x"
      return {}

    await self.send(world, monkeypatch, add_link)
    assert "https://pay.example/x" in email_service.sent[0].html
    assert "https://pay.example/x" in str(vars(render_spy.last) if hasattr(render_spy.last, "__dict__") else render_spy.last)


class TestMarkSent:
  async def test_books_and_records_the_delivery_by_hand(self, world: CommitWorld, email_service: FakeEmailService) -> None:
    invoice = await draft(world)
    data = await world.done("mark_invoice_sent", {"invoice_id": invoice})
    row = await world.row("invoices", invoice)
    assert (row["status"], bool(row["invoice_number"]), bool(data), email_service.sent) == ("sent", True, True, [])
    assert await world.lines(row["journal_entry_id"]) == {"1510": 1250, "2611": -250, "3001": -1000}
    assert len(await deliveries(world, invoice)) == 1

  async def test_a_deferring_company_books_nothing_yet(self, world: CommitWorld) -> None:
    await world.settings(defer_invoice_booking=True)
    invoice = await draft(world)
    await world.done("mark_invoice_sent", {"invoice_id": invoice})
    row = await world.row("invoices", invoice)
    assert (row["status"], row["journal_entry_id"]) == ("sent", None)

  async def test_a_refused_verifikat_leaves_the_draft(self, world: CommitWorld) -> None:
    invoice = await draft(world)
    await world.lock()
    assert (await world.approve("mark_invoice_sent", {"invoice_id": invoice})).result["status"] != "committed"
    assert (await untouched(world, invoice), await deliveries(world, invoice)) == (True, [])

  async def test_issued_as_already_paid(self, world: CommitWorld) -> None:
    invoice = await draft(world)
    await world.done("mark_invoice_sent", {"invoice_id": invoice, "paid_at_issue": {"account_number": "1930"}})
    row = await world.row("invoices", invoice)
    assert (row["status"], await world.count("journal_entries")) == ("paid", 1)

  @pytest.mark.parametrize("account", ["bank", "5410"])
  async def test_refuses_to_issue_it_paid_from_an_account_that_takes_no_payment(self, world: CommitWorld, account: str) -> None:
    invoice = await draft(world)
    approved = await world.approve("mark_invoice_sent", {"invoice_id": invoice, "paid_at_issue": {"account_number": account}})
    assert (approved.result["http_status"], approved.row["status"], await untouched(world, invoice)) == (400, "rejected", True)


class TestBothRefuse:
  @BOTH
  async def test_a_credit_note_goes_by_its_own_door(self, world: CommitWorld, operation_type: str) -> None:
    original = await world.invoice(invoice_number="F-1")
    for status, code in (
      ("draft", "INVOICE_SEND_CREDIT_NOTE_DRAFT"),
      ("sent", "INVOICE_SEND_CREDIT_NOTE_ISSUED"),
      ("cancelled", "INVOICE_SEND_CANCELLED"),
    ):
      credit = await draft(world, credited_invoice_id=original, status=status, invoice_number=f"K-{status}")
      approved = await world.approve(operation_type, {"invoice_id": credit})
      assert approved.refusal == (409, code, "rejected")
      assert ("gnubok_get_invoice_deliveries" in approved.result["error"]) is (code == "INVOICE_SEND_CREDIT_NOTE_ISSUED")
      await world.execute("UPDATE invoices SET credited_invoice_id = NULL WHERE id = CAST(:id AS uuid)", id=credit)

  @BOTH
  async def test_an_invoice_without_a_customer(self, world: CommitWorld, operation_type: str) -> None:
    invoice = await draft(world)
    await world.execute("UPDATE invoices SET customer_id = NULL WHERE id = CAST(:id AS uuid)", id=invoice)
    approved = await world.approve(operation_type, {"invoice_id": invoice})
    assert (approved.result["code"], approved.row["status"], await untouched(world, invoice)) == ("INVOICE_CUSTOMER_MISSING", "rejected", True)
