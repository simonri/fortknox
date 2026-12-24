"""Port of src/lib/supplier-invoices/__tests__/attest-notify.test.ts (7 cases) against real rows. Anna and Bo attest,
Cilla registers (attest_fakes). The case for a database without the queue's table has no counterpart: the table ships
with the schema."""

import re
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
import structlog
from api.accounts.ops import DbResult
from api.events import bus as bus_module
from api.events.bus import EventBus
from api.events.consumers import subscribe_event_consumers
from api.events.types import SupplierInvoiceRegistered, event
from api.supplier_invoices import attest_links, attest_notify, attest_policy_read
from api.supplier_invoices.attest_notify import (
  ATTEST_NOTIFY_CONSUMER,
  AttestNotifyResult,
  ask_attesters_of_invoice,
  notify_attesters_of_invoice,
)
from api.tests.banking.categorize_fakes import set_settings
from api.tests.events.conftest import capture_log
from api.tests.purchasing.attest_fakes import AttestCompany, fail_reads, make_attest_company
from api.tests.purchasing.si_fakes import put, rows
from api.transactions.bank_feed_invites import hash_invite_token
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TOTAL = 12500


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: Any, user: Any, other_user: Any) -> AttestCompany:
  books = await make_attest_company(session, company, user, other_user)
  await session.execute(text("UPDATE companies SET name = 'Testbolaget AB' WHERE id = :c"), {"c": company})
  await books.policy([books.anna, books.bo, books.cilla], mode="any", threshold_amount=1000)
  return books


class Mails(list[dict[str, Any]]):
  answer = True

  async def send(self, **call: Any) -> bool:
    self.append(call)
    return self.answer

  @property
  def addresses(self) -> set[str]:
    return {call["email"] for call in self}


@pytest.fixture(autouse=True)
def mails(monkeypatch: pytest.MonkeyPatch) -> Mails:
  sent = Mails()

  async def base_url(_company_id: Any) -> str:
    return "https://app.example.se"

  monkeypatch.setattr(attest_notify, "send_attest_request_mail", sent.send)
  monkeypatch.setattr(attest_notify, "get_base_url_for_company", base_url)
  return sent


async def email_of(books: AttestCompany, user: str) -> str:
  return (await rows(books.session, "SELECT email FROM profiles WHERE id = CAST(:u AS uuid)", u=user))[0]["email"]


async def mail_off(books: AttestCompany, user: str) -> None:
  await put(books.session, "notification_settings", {"user_id": user, "attest_request_email_enabled": False})


async def queued(books: AttestCompany) -> list[str]:
  return [str(row["id"]) for row in await rows(books.session, "SELECT supplier_invoice_id AS id FROM supplier_invoice_attest_mail_state")]


async def links(books: AttestCompany) -> list[dict[str, Any]]:
  return [dict(row) for row in await rows(books.session, "SELECT * FROM supplier_invoice_attest_links")]


async def invoices_that_need_no_attest(books: AttestCompany, act: Any) -> None:
  """Run `act` for an invoice under the threshold, an attested one, one kept by kontantmetoden, and with the policy off."""
  await act(await books.invoice(total=999))
  await act(await books.invoice(total=TOTAL, approved_at=datetime(2026, 10, 1, 9, tzinfo=UTC)))
  await act(await books.invoice(total=TOTAL, status="paid"))
  waiting = await books.invoice(total=TOTAL)
  await set_settings(books.session, books.id, accounting_method="cash")
  await act(waiting)
  await set_settings(books.session, books.id, accounting_method="accrual")
  await books.policy(enabled=False)
  await act(waiting)


class TestNotifyAttestersOfInvoice:
  async def test_mails_each_attester_who_may_attest_skips_the_registrant_and_whoever_switched_the_mail_off(self, books: AttestCompany, mails: Mails) -> None:
    await mail_off(books, books.bo)
    invoice = await books.invoice(supplier="Kontorsvaror AB", total=TOTAL)
    assert await notify_attesters_of_invoice(books.session, books.id, invoice) == AttestNotifyResult(mailed=1, skipped_opted_out=1)
    [call] = mails
    data = call["data"]
    assert call["email"] == await email_of(books, books.anna)
    assert (data.supplier_name, data.total, data.registered_by, data.company_name) == ("Kontorsvaror AB", TOTAL, "Cilla", "Testbolaget AB")
    approve = re.fullmatch(r"https://app\.example\.se/attest/([A-Za-z0-9_-]{43})\?beslut=godkann", data.approve_url)
    assert approve is not None
    assert data.reject_url.endswith("?beslut=neka")
    # The link is stored by its hash; the clear token only travels in the mail.
    [link] = await links(books)
    assert (str(link["attester_user_id"]), str(link["supplier_invoice_id"])) == (books.anna, invoice)
    assert link["token_hash"] == hash_invite_token(approve[1])
    assert link["token_hash"] not in data.approve_url
    assert link["mail_sent_at"] is not None

  async def test_levels_mails_only_whom_the_invoice_needs_those_whose_limit_covers_it_unless_it_needs_two(self, books: AttestCompany, mails: Mails) -> None:
    # Anna attests up to 10 000 kr, Bo without a limit; the invoice is 12 500 kr.
    invoice = await books.invoice(total=TOTAL)
    await books.limit(books.anna, 10000)
    assert (await notify_attesters_of_invoice(books.session, books.id, invoice)).mailed == 1
    assert mails.addresses == {await email_of(books, books.bo)}

    mails.clear()
    await books.policy([books.anna, books.bo, books.cilla], mode="any", threshold_amount=1000, two_step_from_sek=10000)
    await books.limit(books.anna, 10000)
    assert (await notify_attesters_of_invoice(books.session, books.id, invoice)).mailed == 2
    assert mails.addresses == {await email_of(books, books.anna), await email_of(books, books.bo)}

  async def test_sends_nothing_when_the_policy_is_off_the_invoice_is_under_the_threshold_or_it_is_attested_already(
    self, books: AttestCompany, mails: Mails
  ) -> None:
    async def act(invoice: str) -> None:
      assert await notify_attesters_of_invoice(books.session, books.id, invoice) == AttestNotifyResult()

    await invoices_that_need_no_attest(books, act)
    assert mails == []

  async def test_a_mail_that_did_not_go_or_has_no_address_is_not_counted_as_sent(self, books: AttestCompany, mails: Mails) -> None:
    await books.session.execute(text("UPDATE profiles SET email = ' ' WHERE id = CAST(:u AS uuid)"), {"u": books.bo})
    mails.answer = False
    invoice = await books.invoice(total=TOTAL)
    assert await notify_attesters_of_invoice(books.session, books.id, invoice) == AttestNotifyResult(skipped_no_email=1)
    assert [link["mail_sent_at"] for link in await links(books)] == [None]

  async def test_a_link_whose_mail_is_not_logged_on_the_row_still_counts_as_mailed(self, books: AttestCompany, monkeypatch: pytest.MonkeyPatch) -> None:
    real = attest_links.attempt

    async def lost(session: AsyncSession, sql: str, params: Any = None) -> DbResult:
      if "SET mail_sent_at" in sql:
        return DbResult(rows=[], error=DBAPIError(sql, params, Exception("connection reset")))
      return await real(session, sql, params)

    monkeypatch.setattr(attest_links, "attempt", lost)
    await mail_off(books, books.bo)
    with structlog.testing.capture_logs() as logs:
      result = await notify_attesters_of_invoice(books.session, books.id, await books.invoice(total=TOTAL), structlog.get_logger("test"))
    assert result.mailed == 1
    assert [entry["event"] for entry in logs] == ["attest link mail not logged on the row"]

  async def test_runs_on_supplier_invoice_registered_and_never_raises_at_the_emitter_a_failure_reaches_the_bus_as_an_error(
    self, books: AttestCompany, mails: Mails, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    bus = EventBus()
    subscribe_event_consumers([ATTEST_NOTIFY_CONSUMER], bus)
    invoice = await books.invoice(total=TOTAL)
    registered = event(SupplierInvoiceRegistered(supplier_invoice={"id": invoice}, user_id=books.cilla, company_id=str(books.id)))
    with monkeypatch.context() as failing:
      fail_reads(failing, attest_policy_read, "company_attest_policies")
      errors = capture_log(failing, bus_module)
      await bus.emit(registered, session=books.session)
    [record] = [r for r in errors.records if r["msg"] == "handler failed"]
    assert (record["eventType"], record["handler"], record["companyId"]) == ("supplier_invoice.registered", "attest-notify", str(books.id))
    assert await queued(books) == []

    await bus.emit(registered, session=books.session)
    assert await queued(books) == [invoice]
    assert mails == []


class TestAskAttestersOfInvoice:
  """A registration queues the batched mail (crm#1569)."""

  async def test_queues_an_invoice_that_waits_for_attest_and_mails_nobody_at_registration(self, books: AttestCompany, mails: Mails) -> None:
    invoice = await books.invoice(total=TOTAL)
    assert await ask_attesters_of_invoice(books.session, books.id, invoice) == "queued"
    assert await ask_attesters_of_invoice(books.session, books.id, invoice) == "queued"
    assert await queued(books) == [invoice]
    assert mails == []

  async def test_queues_nothing_when_the_policy_is_off_the_invoice_is_under_the_threshold_attested_or_the_company_keeps_kontantmetoden(
    self, books: AttestCompany, mails: Mails
  ) -> None:
    async def act(invoice: str) -> None:
      assert await ask_attesters_of_invoice(books.session, books.id, invoice) == "not_needed"

    await invoices_that_need_no_attest(books, act)
    assert await queued(books) == []
    assert mails == []
