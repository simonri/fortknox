"""Port of src/lib/salary/payslips/__tests__/send-digital-mailbox.test.ts (6 cases): payslip_mailbox_block and
payslip_statement, plus deliver_payslips_to_mailbox, which had no TS test.

The TS mocked getDigitalMailboxProviders and getConnection. The channels functions are stubs until that module lands, so
isActiveSender, sendingNotActiveRefusal and the identifiers are faked too (the refusal carries its state and the
provider's name; its texts are channels' to pin)."""

from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.notifications import digital_mailboxes
from api.salary.payslips.send_digital_mailbox import deliver_payslips_to_mailbox, payslip_mailbox_block, payslip_statement
from api.salary.personnummer import encrypt_personnummer
from api.tests.salary.conftest import insert_employee, insert_run, insert_run_employee, rename_table
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

CONTACT = {
  "address_line1": "Storgatan 1",
  "postal_code": "111 22",
  "city": "Stockholm",
  "country": "SE",
  "phone": "08-465 004 05",
  "email": "lon@example.test",
}
EMPLOYER_CONTACT = {
  "streetAddress": "Storgatan 1",
  "postalCode": "111 22",
  "city": "Stockholm",
  "country": "SE",
  "email": "lon@example.test",
  "phone": "08-465 004 05",
}


class Sender:
  def __init__(self, *, needs_contact: bool = False, reaches_non_users: bool = True, reachable: bool = True, error: str | None = None) -> None:
    self.payslip_needs_employer_contact = needs_contact
    self.payslip_reaches_non_users = reaches_non_users
    self.reachable = reachable
    self.error = error
    self.sent: list[tuple[str, str, dict[str, Any]]] = []

  async def is_reachable(self, _tenant_ref: str, _recipient: dict[str, str]) -> bool:
    return self.reachable

  async def send_payslip(self, tenant_ref: str, personnummer: str, payslip: dict[str, Any]) -> dict[str, str | None]:
    if self.error:
      raise RuntimeError(self.error)
    self.sent.append((tenant_ref, personnummer, payslip))
    return {"providerRef": "ref-1"}


@pytest.fixture
def channels(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  state: dict[str, Any] = {"providers": {}, "connection": {"send_state": "active", "tenant_ref": "tk1"}}

  async def connection(*_args: Any) -> dict[str, Any] | None:
    return state["connection"]

  def refusal(provider: str, conn: dict[str, Any] | None) -> dict[str, Any]:
    request = ((conn or {}).get("provider_meta") or {}).get("sender_request") or {}
    return {
      "code": "DIGITAL_MAILBOX_SENDING_NOT_ACTIVE",
      "details": {"state": request.get("status", "off")},
      "messageSv": f"Utskick via {provider.capitalize()} är inte aktivt.",
    }

  def contact(employer: dict[str, str | None]) -> dict[str, Any] | None:
    return employer if all(employer[k] for k in ("streetAddress", "postalCode", "city", "email", "phone")) else None

  monkeypatch.setattr(digital_mailboxes, "get_digital_mailbox_providers", lambda: state["providers"])
  monkeypatch.setattr(digital_mailboxes, "get_connection", connection)
  monkeypatch.setattr(digital_mailboxes, "is_active_sender", lambda c: bool(c and c["send_state"] == "active" and c["tenant_ref"]))
  monkeypatch.setattr(digital_mailboxes, "sending_not_active_refusal", refusal)
  monkeypatch.setattr(digital_mailboxes, "payslip_employer_contact", contact)
  monkeypatch.setattr(digital_mailboxes, "personnummer12", lambda v: v)
  monkeypatch.setattr(digital_mailboxes, "phone_to_e164", lambda v: v)
  return state


async def settings(session: AsyncSession, company: UUID, **values: Any) -> None:
  sets = ", ".join(f"{k} = :{k}" for k in values)
  await session.execute(text(f"UPDATE company_settings SET {sets} WHERE company_id = :c"), {"c": company, **values})


@pytest.mark.asyncio
class TestPayslipMailboxBlock:
  async def test_lets_kivra_send_when_the_settings_hold_the_address_email_and_phone(
    self, session: AsyncSession, company: UUID, channels: dict[str, Any]
  ) -> None:
    channels["providers"] = {"kivra": {"sender": Sender(needs_contact=True)}}
    await settings(session, company, **CONTACT)
    assert await payslip_mailbox_block(session, company, "kivra") is None

  async def test_refuses_kivra_up_front_while_the_employer_contact_is_incomplete(self, session: AsyncSession, company: UUID, channels: dict[str, Any]) -> None:
    channels["providers"] = {"kivra": {"sender": Sender(needs_contact=True)}}
    await settings(session, company, **{**CONTACT, "phone": None})
    assert await payslip_mailbox_block(session, company, "kivra") == {"code": "DIGITAL_MAILBOX_EMPLOYER_CONTACT_MISSING"}
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    assert await payslip_mailbox_block(session, company, "kivra") == {"code": "DIGITAL_MAILBOX_EMPLOYER_CONTACT_MISSING"}

  async def test_never_reads_the_contact_for_billo(self, session: AsyncSession, company: UUID, channels: dict[str, Any]) -> None:
    channels["providers"] = {"billo": {"sender": Sender()}}
    await rename_table(session, "company_settings")
    assert await payslip_mailbox_block(session, company, "billo") is None

  async def test_answers_not_configured_and_not_active_before_looking_at_the_contact(
    self, session: AsyncSession, company: UUID, channels: dict[str, Any]
  ) -> None:
    await rename_table(session, "company_settings")
    assert await payslip_mailbox_block(session, company, "kivra") == {"code": "DIGITAL_MAILBOX_NOT_CONFIGURED"}
    channels["providers"] = {"kivra": {"sender": Sender(needs_contact=True)}}
    channels["connection"] = {"send_state": "off", "tenant_ref": None, "provider_meta": {}}
    block = await payslip_mailbox_block(session, company, "kivra")
    assert block is not None
    assert (block["code"], block["details"]) == ("DIGITAL_MAILBOX_SENDING_NOT_ACTIVE", {"state": "off"})

  @pytest.mark.parametrize("status", ["pending", "rejected"])
  async def test_says_where_sending_stands_while_it_waits_or_was_declined(
    self, session: AsyncSession, company: UUID, channels: dict[str, Any], status: str
  ) -> None:
    channels["providers"] = {"kivra": {"sender": Sender(needs_contact=True)}}
    channels["connection"] = {"send_state": "off", "tenant_ref": None, "provider_meta": {"sender_request": {"ref": "req-1", "status": status}}}
    block = await payslip_mailbox_block(session, company, "kivra")
    assert block is not None
    assert (block["code"], block["details"]) == ("DIGITAL_MAILBOX_SENDING_NOT_ACTIVE", {"state": status})
    assert "Kivra" in block["messageSv"]


def test_statement_reads_the_figures_the_pdf_prints_and_spans_the_whole_pay_month() -> None:
  data = {
    "companyName": "Exempel AB",
    "companyOrgNumber": "442005-9208",
    "grossSalary": 32500,
    "taxWithheld": 6962.5,
    "netSalary": 25537.5,
    "ytdGross": 65000,
    "ytdTax": 13925,
  }
  assert payslip_statement(data, {"year": 2028, "month": 2, "paymentDate": "2028-02-25"}, EMPLOYER_CONTACT) == {
    "employer": {"name": "Exempel AB", "orgNumber": "442005-9208", **EMPLOYER_CONTACT},
    "periodStart": "2028-02-01",
    "periodEnd": "2028-02-29",
    "payoutDate": "2028-02-25",
    "grossPay": 32500,
    "taxDeducted": 6962.5,
    "netPay": 25537.5,
    "yearToDateGrossPay": 65000,
    "yearToDateTax": 13925,
  }
  december = payslip_statement(data, {"year": 2026, "month": 12, "paymentDate": "2026-12-23T00:00:00Z"}, EMPLOYER_CONTACT)
  assert (december["periodStart"], december["periodEnd"], december["payoutDate"]) == ("2026-12-01", "2026-12-31", "2026-12-23")


@pytest.mark.asyncio
class TestDeliverPayslipsToMailbox:
  async def _deliver(self, session: AsyncSession, user: User, company: UUID, sender: Sender, channels: dict[str, Any]) -> tuple[list[Any], list[Any]]:
    channels["providers"] = {"kivra": {"sender": sender}}
    run_id = await insert_run(session, company, user.id, period_month=6, payment_date="2026-06-25", status="approved")
    eid = await insert_employee(session, company, user.id, first_name="Anna", last_name="A", tax_table_number=34, tax_column=1)
    await insert_run_employee(session, company, run_id, eid, gross_salary=32500, tax_withheld=6962, net_salary=25538)
    person = {"first_name": "Anna", "last_name": "A", "email": None, "phone": None, "personnummer": encrypt_personnummer("199001011001")}
    results = await deliver_payslips_to_mailbox(
      session,
      company_id=company,
      user_id=user.id,
      log=get_logger("test"),
      provider="kivra",
      salary_run_id=str(run_id),
      period={"year": 2026, "month": 6, "paymentDate": "2026-06-25"},
      employees=[{"employee_id": str(eid), "employee": person}, {"employee_id": str(eid), "employee": {**person, "personnummer": None}}],
    )
    logged = await session.execute(
      text("SELECT status, provider, email_address, provider_message_id, error_message FROM salary_payslip_deliveries WHERE salary_run_id = :r"), {"r": run_id}
    )
    return results, [tuple(r) for r in logged]

  async def test_sends_the_pdf_with_its_figures_and_logs_the_delivery(self, session: AsyncSession, user: User, company: UUID, channels: dict[str, Any]) -> None:
    sender = Sender(needs_contact=True)
    await settings(session, company, **CONTACT)
    results, logged = await self._deliver(session, user, company, sender, channels)
    assert [(r["status"], r["error"]) for r in results] == [("sent", None)]
    # The employee without a personnummer is left to the email link.
    [(tenant_ref, personnummer, payslip)] = sender.sent
    assert (tenant_ref, personnummer, payslip["subject"]) == ("tk1", "199001011001", "Lönebesked 2026-06")
    assert payslip["pdf"]["bytes"].startswith(b"%PDF")
    assert payslip["statement"]["employer"]["streetAddress"] == "Storgatan 1"
    assert payslip["statement"]["grossPay"] == 32500
    assert logged == [("sent", "kivra", "(digital brevlåda)", "ref-1", None)]

  async def test_leaves_an_employee_the_mailbox_does_not_reach_to_the_email_link(
    self, session: AsyncSession, user: User, company: UUID, channels: dict[str, Any]
  ) -> None:
    assert await self._deliver(session, user, company, Sender(reaches_non_users=False, reachable=False), channels) == ([], [])

  async def test_logs_a_failed_send(self, session: AsyncSession, user: User, company: UUID, channels: dict[str, Any]) -> None:
    results, logged = await self._deliver(session, user, company, Sender(error="provider down"), channels)
    assert [(r["status"], r["error"]) for r in results] == [("failed", "provider down")]
    assert logged == [("failed", "kivra", "(digital brevlåda)", None, "provider down")]

  async def test_sends_nothing_without_an_active_connection(self, session: AsyncSession, user: User, company: UUID, channels: dict[str, Any]) -> None:
    channels["connection"] = {"send_state": "off", "tenant_ref": "tk1"}
    sender = Sender()
    assert await self._deliver(session, user, company, sender, channels) == ([], [])
    assert sender.sent == []
