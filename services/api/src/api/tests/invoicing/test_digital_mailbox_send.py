"""Port of src/lib/invoices/__tests__/digital-mailbox-send.test.ts (16 cases, invoicing.api.23), plus the options and the
earlier sends, which had no TS test.

The TS mocked the providers, the connection, the sandbox guard, the usage gate, the issue path and the PDF render. Here the
issue path and the dispatch rows are real against the database, with the template as `render_spy`; the channels functions are
stubs until that module lands, so they are faked with their TS behavior (the refusal's own sentences are channels' to pin)."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.billing import service as billing_service
from api.invoices.digital_mailbox_send import (
  check_invoice_mailbox_send,
  invoice_mailbox_block,
  invoice_mailbox_options,
  invoice_mailbox_payment,
  invoice_mailbox_recipient,
  list_invoice_mailbox_dispatches,
  send_invoice_to_digital_mailbox,
)
from api.models.user import User
from api.notifications import digital_mailboxes
from api.onboarding import service as onboarding_service
from api.salary import service as salary_service
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.conftest import RenderSpy, refuse, upsert_settings
from api.tests.invoicing.test_mark_sent_route import INVOICE_ID, documents, entries, row, seed
from api.tests.parties.owner_fakes import encrypt_personnummer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

INVOICE = str(INVOICE_ID)
NAMES = {"kivra": "Kivra", "billo": "Billo"}


# src/lib/digital-mailboxes/identifiers.ts personnummer12
def personnummer12(value: str | None) -> str | None:
  twelve = salary_service.expand_personnummer_to12(value) if value else None
  return twelve if twelve and salary_service.validate_personnummer(twelve)["valid"] else None


# src/lib/digital-mailboxes/sending-not-active.ts sendingNotActiveRefusal: the start of each state's texts
def sending_not_active_refusal(provider: str, connection: dict[str, Any] | None) -> dict[str, Any]:
  request = ((connection or {}).get("provider_meta") or {}).get("sender_request") or {}
  state, name = request.get("status", "off"), NAMES[provider]
  message = {
    "off": f"Utskick via {name} är inte påslaget för företaget.",
    "pending": f"Utskick via {name} är påslaget men väntar på att {name} godkänner det",
    "rejected": f"{name} nekade att Fortknox skickar för företaget",
  }[state]
  return {
    "code": "DIGITAL_MAILBOX_SENDING_NOT_ACTIVE",
    "details": {"state": state},
    "messageSv": message,
    "messageEn": message,
    "remediation": {"description": f"details.state {state}: ..."},
  }


class Sender:
  def __init__(self) -> None:
    self.reachable: bool | Exception = True
    self.error: Exception | None = None
    self.matched: list[tuple[str, dict[str, str]]] = []
    self.sent: list[tuple[str, dict[str, str], dict[str, Any]]] = []

  async def is_reachable(self, tenant_ref: str, recipient: dict[str, str]) -> bool:
    self.matched.append((tenant_ref, recipient))
    if isinstance(self.reachable, Exception):
      raise self.reachable
    return self.reachable

  async def send_invoice(self, tenant_ref: str, recipient: dict[str, str], invoice: dict[str, Any]) -> dict[str, str | None]:
    if self.error:
      raise self.error
    self.sent.append((tenant_ref, recipient, invoice))
    return {"providerRef": "content-1"}


class Channels:
  """The provider, the connection and the usage gate, as the TS's hoisted mocks."""

  def __init__(self) -> None:
    self.sender = Sender()
    self.providers: dict[str, Any] = {"kivra": {"sender": self.sender}}
    self.connection: dict[str, Any] | None = {"send_state": "active", "tenant_ref": "tk1"}
    self.gate: dict[str, Any] | None = None
    self.gated: list[tuple[Any, str]] = []

  async def get_connection(self, _session: AsyncSession, _company_id: Any, _provider: str) -> dict[str, Any] | None:
    return self.connection

  async def usage_gate_refusal(self, _session: AsyncSession, company_id: Any, kind: str) -> dict[str, Any] | None:
    self.gated.append((company_id, kind))
    return self.gate


@pytest.fixture(autouse=True)
def channels(monkeypatch: pytest.MonkeyPatch, render_spy: RenderSpy) -> Channels:
  render_spy.buffer = b"%PDF-1.4\n%fake-pdf\n"
  fake = Channels()
  monkeypatch.setattr(digital_mailboxes, "personnummer12", personnummer12)
  monkeypatch.setattr(digital_mailboxes, "get_digital_mailbox_providers", lambda: fake.providers)
  monkeypatch.setattr(digital_mailboxes, "get_connection", fake.get_connection)
  monkeypatch.setattr(digital_mailboxes, "is_active_sender", lambda c: bool(c and c["send_state"] == "active" and c["tenant_ref"]))
  monkeypatch.setattr(digital_mailboxes, "sending_not_active_refusal", sending_not_active_refusal)
  monkeypatch.setattr(billing_service, "usage_gate_refusal", fake.usage_gate_refusal)
  return fake


class TestInvoiceMailboxBlock:
  def test_lets_a_sek_invoice_through_from_draft_and_from_issued_unpaid_states(self) -> None:
    for status in ("draft", "sent", "overdue", "partially_paid"):
      assert invoice_mailbox_block(make_invoice(status=status)) is None

  def test_refuses_credit_notes_other_documents_settled_invoices_and_foreign_currency(self) -> None:
    for overrides in ({"credited_invoice_id": "x"}, {"total": -500}, {"document_type": "quote"}, {"status": "paid"}):
      assert invoice_mailbox_block(make_invoice(**overrides)) == "DIGITAL_MAILBOX_INVOICE_NOT_SENDABLE", overrides
    assert invoice_mailbox_block(make_invoice(currency="EUR")) == "DIGITAL_MAILBOX_CURRENCY_UNSUPPORTED"


class TestInvoiceMailboxRecipient:
  def test_addresses_a_company_by_organisationsnummer_and_a_sole_trader_by_personnummer(self) -> None:
    company = make_customer(customer_type="swedish_business", org_number="442005-9208")
    assert invoice_mailbox_recipient(company) == {"kind": "company", "orgNumber": "4420059208"}
    sole_trader = make_customer(customer_type="swedish_business", org_number="500118-2046")
    assert invoice_mailbox_recipient(sole_trader) == {"kind": "person", "personnummer": "195001182046"}

  def test_addresses_a_private_person_by_a_plaintext_or_stored_personnummer_and_nothing_else(self) -> None:
    def person(personal_number: str | None) -> dict[str, str] | None:
      return invoice_mailbox_recipient(make_customer(customer_type="individual", personal_number=personal_number))

    expected = {"kind": "person", "personnummer": "195001182046"}
    assert person("500118-2046") == expected
    assert person(encrypt_personnummer("195001182046")) == expected
    assert person("not-a-ciphertext") is None
    assert person(None) is None
    assert invoice_mailbox_recipient(make_customer(customer_type="eu_business", org_number="442005-9208")) is None
    assert invoice_mailbox_recipient(None) is None


class TestInvoiceMailboxPayment:
  SETTINGS = make_company_settings(bankgiro="991-2346", plusgiro=None)

  def test_pays_the_frozen_payee_giro_with_the_ocr_the_pdf_prints(self) -> None:
    invoice = make_invoice(
      status="sent",
      invoice_number="1042",
      due_date="2026-11-18",
      total=1250,
      remaining_amount=1250,
      payment_details={"bankgiro": "123-4567", "plusgiro": None},
    )
    assert invoice_mailbox_payment(invoice, self.SETTINGS, "sv") == {
      "amount": 1250,
      "dueDate": "2026-11-18",
      "method": "bankgiro",
      "account": "123-4567",
      "reference": "10421",
      "referenceType": "ocr",
    }

  def test_pays_under_the_ocr_with_the_length_digit_when_the_companys_invoices_print_it(self) -> None:
    invoice = make_invoice(status="sent", invoice_number="1042", total=100, remaining_amount=100)
    payment = invoice_mailbox_payment(invoice, {**self.SETTINGS, "invoice_ocr_length_digit": True}, "sv")
    assert payment is not None
    assert (payment["reference"], payment["referenceType"]) == ("104265", "ocr")

  def test_uses_the_invoice_number_when_the_pdf_prints_no_ocr_and_nothing_without_a_giro(self) -> None:
    invoice = make_invoice(status="sent", invoice_number="1042", total=100, remaining_amount=100)
    payment = invoice_mailbox_payment(invoice, self.SETTINGS, "en")
    assert payment is not None
    assert (payment["reference"], payment["referenceType"]) == ("1042", "invoice_number")
    assert invoice_mailbox_payment(invoice, make_company_settings(bankgiro=None, plusgiro=None), "sv") is None
    plusgiro = invoice_mailbox_payment(invoice, make_company_settings(bankgiro=None, plusgiro=" 4 77 22-4 "), "sv")
    assert plusgiro is not None
    assert (plusgiro["method"], plusgiro["account"]) == ("plusgiro", "4 77 22-4")


async def draft(session: AsyncSession, company: UUID, user: User, **invoice: Any) -> None:
  address = {"address_line1": "Storgatan 1", "postal_code": "111 22", "city": "Stockholm"}
  customer = await seed(session, company, user, settings={"bankgiro": "991-2346", **address}, **{"invoice_number": None, **invoice})
  await session.execute(
    text("""
      UPDATE customers SET customer_type = 'swedish_business', org_number = '442005-9208', address_line1 = :address_line1,
        postal_code = :postal_code, city = :city WHERE id = :c
    """),
    {"c": customer, **address},
  )


async def dispatches(session: AsyncSession) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text("SELECT * FROM digital_mailbox_dispatches ORDER BY created_at"))).mappings()]


async def untouched(session: AsyncSession, company: UUID) -> bool:
  invoice = await row(session)
  return (invoice["status"], invoice["invoice_number"]) == ("draft", None) and await entries(session, company) == 0 and await dispatches(session) == []


@pytest.mark.asyncio
class TestSendInvoiceToDigitalMailbox:
  @pytest_asyncio.fixture(autouse=True)
  async def _draft(self, session: AsyncSession, company: UUID, user: User) -> None:
    await draft(session, company, user)

  async def test_refuses_an_unreachable_recipient_before_anything_is_issued(self, session: AsyncSession, company: UUID, user: User, channels: Channels) -> None:
    channels.sender.reachable = False
    outcome = await send_invoice_to_digital_mailbox(session, company, user.id, INVOICE, "kivra")
    assert (outcome["ok"], outcome["code"]) == (False, "DIGITAL_MAILBOX_RECIPIENT_NOT_REACHABLE")
    assert channels.sender.sent == []
    assert await untouched(session, company)

  async def test_stops_at_what_the_month_includes_before_anything_is_matched_issued_or_sent_and_asks_the_gate_for_this_provider(
    self, session: AsyncSession, company: UUID, user: User, channels: Channels
  ) -> None:
    channels.gate = {"code": "USAGE_LIMIT_REACHED", "details": {"kind": "kivra_send", "included": 0, "unit_price_ore": 300}, "messageSv": "x"}
    assert await send_invoice_to_digital_mailbox(session, company, user.id, INVOICE, "kivra") == {"ok": False, **channels.gate}
    assert channels.gated == [(company, "kivra_send")]
    assert channels.sender.matched == channels.sender.sent == []
    assert await untouched(session, company)

  async def test_refuses_without_an_active_sender_and_in_the_demo_company(
    self, session: AsyncSession, company: UUID, user: User, channels: Channels, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def sandbox(*_: Any) -> bool:
      return True

    async def refusal() -> dict[str, Any]:
      return await send_invoice_to_digital_mailbox(session, company, user.id, INVOICE, "kivra")

    channels.connection = None
    off = await refusal()
    assert (off["code"], off["details"]) == ("DIGITAL_MAILBOX_SENDING_NOT_ACTIVE", {"state": "off"})
    assert off["messageSv"].startswith("Utskick via Kivra är inte påslaget")
    monkeypatch.setattr(onboarding_service, "is_sandbox_company", sandbox)
    assert (await refusal())["code"] == "DIGITAL_MAILBOX_SANDBOX"
    channels.providers = {"kivra": {"sender": None}}
    assert (await refusal())["code"] == "DIGITAL_MAILBOX_NOT_CONFIGURED"
    channels.providers = {}
    assert (await refusal())["code"] == "DIGITAL_MAILBOX_NOT_CONFIGURED"

  async def test_issues_a_draft_then_sends_it_and_records_the_dispatch(self, session: AsyncSession, company: UUID, user: User, channels: Channels) -> None:
    outcome = await send_invoice_to_digital_mailbox(session, company, user.id, INVOICE, "kivra")
    assert outcome["ok"], outcome
    invoice = await row(session)
    [dispatch] = await dispatches(session)
    assert outcome == {
      "ok": True,
      "data": {
        "dispatch_id": str(dispatch["id"]),
        "provider": "kivra",
        "provider_ref": "content-1",
        "recipient_kind": "company",
        "issued": True,
        "journal_entry_id": str(invoice["journal_entry_id"]),
      },
    }
    # Numbered, booked and archived once.
    assert (invoice["status"], await entries(session, company), len(await documents(session, company))) == ("sent", 1, 1)
    [(tenant_ref, recipient, sent)] = channels.sender.sent
    number = invoice["invoice_number"]
    assert number is not None
    assert (tenant_ref, recipient) == ("tk1", {"kind": "company", "orgNumber": "4420059208"})
    assert (sent["subject"], sent["generatedAt"], sent["invoiceNumber"]) == (f"Faktura {number} från Test Firma", "2024-06-15", number)
    assert sent["pdf"]["bytes"].startswith(b"%PDF")
    assert number in sent["pdf"]["name"]
    assert {k: sent["payment"][k] for k in ("amount", "method", "account", "referenceType")} == {
      "amount": 12500,
      "method": "bankgiro",
      "account": "991-2346",
      "referenceType": "ocr",
    }
    expected = {"provider": "kivra", "invoice_id": INVOICE_ID, "status": "sent", "provider_ref": "content-1", "recipient_kind": "company", "sent_by": user.id}
    assert {k: dispatch[k] for k in expected} == expected

    # Sending again is a resend of the issued invoice, never a second issue.
    again = await send_invoice_to_digital_mailbox(session, company, user.id, INVOICE, "kivra")
    assert (again["data"]["issued"], again["data"]["journal_entry_id"]) == (False, None)
    assert ((await row(session))["invoice_number"], await entries(session, company), len(await dispatches(session))) == (number, 1, 2)

  async def test_keeps_the_issue_and_logs_a_failed_dispatch_when_the_delivery_fails(
    self, session: AsyncSession, company: UUID, user: User, channels: Channels
  ) -> None:
    channels.sender.error = RuntimeError("provider down" + "x" * 600)
    outcome = await send_invoice_to_digital_mailbox(session, company, user.id, INVOICE, "kivra")
    invoice = await row(session)
    assert invoice["status"] == "sent"
    assert outcome == {
      "ok": False,
      "code": "DIGITAL_MAILBOX_SEND_FAILED",
      "details": {"issued": True, "journal_entry_id": str(invoice["journal_entry_id"])},
    }
    [dispatch] = await dispatches(session)
    assert (dispatch["status"], dispatch["error_code"], len(dispatch["error_message"])) == ("failed", "DIGITAL_MAILBOX_SEND_FAILED", 500)

  @pytest.mark.parametrize(("status", "provider_code"), [(413, None), (400, "too_large")])
  async def test_names_a_document_the_provider_finds_too_large(
    self, session: AsyncSession, company: UUID, user: User, channels: Channels, status: int, provider_code: str | None
  ) -> None:
    channels.sender.error = digital_mailboxes.DigitalMailboxApiError("kivra", "rejected", "too big", status, provider_code)
    outcome = await send_invoice_to_digital_mailbox(session, company, user.id, INVOICE, "kivra")
    assert outcome["code"] == "DIGITAL_MAILBOX_DOCUMENT_TOO_LARGE"
    assert [d["error_code"] for d in await dispatches(session)] == ["DIGITAL_MAILBOX_DOCUMENT_TOO_LARGE"]

  async def test_reports_the_send_as_it_went_when_the_dispatch_cannot_be_recorded(
    self, session: AsyncSession, company: UUID, user: User, channels: Channels
  ) -> None:
    async with refuse(session, "digital_mailbox_dispatches"):
      outcome = await send_invoice_to_digital_mailbox(session, company, user.id, INVOICE, "kivra")
    assert (outcome["ok"], outcome["data"]["dispatch_id"], outcome["data"]["provider_ref"]) == (True, None, "content-1")

  async def test_checks_what_the_send_checks_the_mailbox_match_included_and_issues_sends_and_logs_nothing(
    self, session: AsyncSession, company: UUID, user: User, channels: Channels, render_spy: RenderSpy
  ) -> None:
    assert await check_invoice_mailbox_send(session, company, INVOICE, "kivra") == {
      "ok": True,
      "data": {"provider": "kivra", "recipient_kind": "company", "will_issue": True},
    }
    assert channels.sender.matched == [("tk1", {"kind": "company", "orgNumber": "4420059208"})]
    assert channels.gated == [(company, "kivra_send")]
    assert render_spy.calls == channels.sender.sent == []
    assert await untouched(session, company)

    await session.execute(text("UPDATE invoices SET status = 'sent', invoice_number = '1042' WHERE id = :i"), {"i": INVOICE_ID})
    assert (await check_invoice_mailbox_send(session, company, INVOICE, "kivra"))["data"]["will_issue"] is False

  async def test_refuses_in_the_check_with_the_sends_codes(self, session: AsyncSession, company: UUID, channels: Channels) -> None:
    async def check(invoice_id: str = INVOICE) -> dict[str, Any]:
      return await check_invoice_mailbox_send(session, company, invoice_id, "kivra")

    channels.sender.reachable = False
    assert await check() == {"ok": False, "code": "DIGITAL_MAILBOX_RECIPIENT_NOT_REACHABLE", "details": {"recipient_kind": "company"}}
    channels.sender.reachable = RuntimeError("timeout")
    assert (await check())["code"] == "DIGITAL_MAILBOX_PROVIDER_FAILED"
    assert (await check(str(uuid4())))["code"] == "INVOICE_NOT_FOUND"
    await session.execute(text("UPDATE customers SET org_number = NULL WHERE company_id = :c"), {"c": company})
    assert (await check())["code"] == "DIGITAL_MAILBOX_RECIPIENT_UNIDENTIFIED"
    await session.execute(text("UPDATE invoices SET currency = 'EUR' WHERE id = :i"), {"i": INVOICE_ID})
    assert await check() == {"ok": False, "code": "DIGITAL_MAILBOX_CURRENCY_UNSUPPORTED", "details": {"status": "draft"}}
    channels.connection = {"send_state": "off", "tenant_ref": None, "provider_meta": {}}
    assert (await check())["code"] == "DIGITAL_MAILBOX_SENDING_NOT_ACTIVE"
    assert await dispatches(session) == []

  @pytest.mark.parametrize(
    ("status", "message"),
    [("pending", "Utskick via Kivra är påslaget men väntar på att Kivra godkänner det"), ("rejected", "Kivra nekade att Fortknox skickar för företaget")],
  )
  async def test_names_a_sender_access_request_with_its_own_message_and_next_step_before_anything_else(
    self, session: AsyncSession, company: UUID, user: User, channels: Channels, status: str, message: str
  ) -> None:
    channels.connection = {"send_state": "off", "tenant_ref": None, "provider_meta": {"sender_request": {"ref": "req-1", "status": status}}}
    refusal = await send_invoice_to_digital_mailbox(session, company, user.id, INVOICE, "kivra")
    assert (refusal["ok"], refusal["code"], refusal["details"]) == (False, "DIGITAL_MAILBOX_SENDING_NOT_ACTIVE", {"state": status})
    assert refusal["messageSv"] == message
    assert refusal["remediation"]["description"].startswith(f"details.state {status}:")
    assert channels.gated == []
    assert await untouched(session, company)

  async def test_passes_the_issue_paths_refusal_through_untouched(self, session: AsyncSession, company: UUID, user: User, channels: Channels) -> None:
    await upsert_settings(session, company, user.id, bankgiro=None)
    refusal = await send_invoice_to_digital_mailbox(session, company, user.id, INVOICE, "kivra")
    assert (refusal["ok"], refusal["code"]) == (False, "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING")
    assert channels.sender.sent == []
    assert await untouched(session, company)


@pytest.mark.asyncio
class TestOptionsAndEarlierSends:
  """invoiceMailboxOptions and listInvoiceMailboxDispatches."""

  async def test_offers_the_providers_the_company_activated_with_why_the_invoice_cannot_go(
    self, session: AsyncSession, company: UUID, user: User, channels: Channels
  ) -> None:
    await draft(session, company, user)
    channels.providers = {"kivra": {"sender": channels.sender}, "billo": {"sender": None}}
    assert await invoice_mailbox_options(session, company, INVOICE) == [{"provider": "kivra", "available": True, "reason": None}]
    await session.execute(text("UPDATE customers SET org_number = NULL WHERE company_id = :c"), {"c": company})
    [option] = await invoice_mailbox_options(session, company, INVOICE) or []
    assert option == {"provider": "kivra", "available": False, "reason": "DIGITAL_MAILBOX_RECIPIENT_UNIDENTIFIED"}
    assert channels.sender.matched == []
    channels.connection = {"send_state": "off", "tenant_ref": "tk1"}
    assert await invoice_mailbox_options(session, company, INVOICE) == []
    assert await invoice_mailbox_options(session, company, str(uuid4())) is None

  async def test_lists_the_invoices_sends_newest_first_and_no_other_companys(self, session: AsyncSession, company: UUID, user: User) -> None:
    await draft(session, company, user)
    for minute, status, error in ((1, "failed", "DIGITAL_MAILBOX_SEND_FAILED"), (2, "sent", None)):
      await session.execute(
        text("""
          INSERT INTO digital_mailbox_dispatches (company_id, provider, invoice_id, recipient_kind, status, error_code, created_at)
          VALUES (:c, 'kivra', :i, 'company', :s, :e, timestamptz '2026-12-01 10:00Z' + make_interval(mins => :m))
        """),
        {"c": company, "i": INVOICE_ID, "s": status, "e": error, "m": minute},
      )
    newest, oldest = await list_invoice_mailbox_dispatches(session, company, INVOICE)
    assert set(newest) == {"id", "provider", "recipient_kind", "status", "error_code", "created_at"}
    assert (newest["status"], newest["error_code"], oldest["status"], oldest["error_code"]) == ("sent", None, "failed", "DIGITAL_MAILBOX_SEND_FAILED")
    assert await list_invoice_mailbox_dispatches(session, uuid4(), INVOICE) == []
